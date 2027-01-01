"""Compose two benchmark arms and publish only schema-validated metrics."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from importlib.metadata import version
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Any
from uuid import uuid4

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import ValidationError

from ai.bench.failures import Evidence, FailureClass, attribute_failures
from ai.bench.graders import (
    GraderConfig,
    Metric,
    grade_alignment,
    grade_epub_structure,
    grade_format_leakage,
    grade_non_empty,
    grade_omission,
    grade_term_usage,
    grade_untranslated_english,
)
from ai.bench.inputs import (
    PRODUCTION_DESIGN,
    SINGLE_SEGMENT_DESIGN,
    Chapter,
    engine_config,
    estimate_batches,
    load_prompts,
    load_suite,
    model_pin,
    resolve_arm_model,
)
from ai.bench.plan import CallBudget, load_plan, validate_plan
from ai.core.engine import EngineConfig, TranslationEngine
from ai.epub_package import load_epub_package
from ai.model_profiles import (
    enabled_presets,
    model_runtime,
    refuse_disabled_runtime,
    resolve_preset,
)
from ai.ports.provider import (
    ITranslationProvider,
    ProviderAuthenticationError,
    ProviderQuotaError,
)
from ai.ports.source import TranslatedSegment
from ai.runtime_config import load_runtime_config
from ai.runtime_factory import DefaultProviderFactory, create_subscription_provider

_PLAN_SCHEMA = "config/schemas/bench-plan.schema.json"
_BASELINE_SCHEMA = "config/schemas/bench-baseline.schema.json"


def _executable(root: Path, variable: str) -> str | None:
    location = os.environ.get(variable)
    return str(root / Path(location).expanduser()) if location else None


def _executables(root: Path, axis: str) -> tuple[str | None, str | None]:
    reference = _executable(root, "BOOKWEAVER_BENCH_RUNTIME")
    if axis != "runtime":
        return reference, reference
    candidate = _executable(root, "BOOKWEAVER_BENCH_CANDIDATE_RUNTIME")
    if candidate is None:
        raise ValueError("Set BOOKWEAVER_BENCH_CANDIDATE_RUNTIME to the alternate CLI executable")
    return reference, candidate


def _version_pin(output: str) -> str:
    # For example, Codex prints "codex-cli 0.42.0" and Claude adds "(Claude Code)".
    match = re.search(r"\bv?(\d+\.\d+(?:\.\d+)*(?:[-+][A-Za-z0-9.+-]+)?)\b", output)
    if match is None:
        raise ValueError("Cannot identify the runtime version")
    return match[1].replace("+", ":")


def create_plan(
    root: Path,
    *,
    axis: str,
    suite: str,
    candidate: str,
    repeat: int,
    max_usd: Decimal | None = None,
    api_call_ceiling_usd: Decimal | None = None,
) -> tuple[Path, str, int]:
    candidate_model = resolve_preset(candidate)
    metered = candidate_model.provider != "cli"
    amounts = {}
    if metered:
        if axis == "runtime":
            raise ValueError("Runtime version comparisons require a subscription CLI preset")
        if any(
            value is None or not value.is_finite() or value <= 0
            for value in (max_usd, api_call_ceiling_usd)
        ):
            raise ValueError(
                "Metered presets require positive --max-usd and --api-call-ceiling-usd"
            )
        amounts = {"max_usd": max_usd, "api_call_ceiling_usd": api_call_ceiling_usd}
    elif max_usd is not None or api_call_ceiling_usd is not None:
        raise ValueError("USD amounts apply to metered presets")
    reference_model = candidate_model
    if axis == "model":
        reference = next(
            (
                preset
                for preset in enabled_presets()
                if preset.runtime == model_runtime(candidate_model) and preset.name != candidate
            ),
            None,
        )
        if reference is None:
            raise ValueError("No reference model exists on the candidate's runtime")
        reference_model = resolve_preset(reference.name)

    suite_id, chapters = load_suite(root, suite)
    prompts = load_prompts(root)
    reference_prompt, *alternates = prompts.by_hash
    config = load_runtime_config()
    for model in (reference_model, candidate_model):
        refuse_disabled_runtime(model, config, "benchmark")

    reference_executable, candidate_executable = _executables(root, axis)
    reference_version = (
        version("any-llm-sdk")
        if metered
        else create_subscription_provider(
            reference_model, protocol="segment_tags", config=config, executable=reference_executable
        ).inspect_version()
    )
    reference_pins = {
        "model": model_pin(reference_model),
        "prompt": {"prompt_sha256": reference_prompt},
        "runtime": {
            "id": model_runtime(reference_model),
            "version": _version_pin(reference_version),
        },
        "design": {"segmenter_version": PRODUCTION_DESIGN},
    }
    match axis:
        case "model":
            candidate_pin = model_pin(candidate_model)
        case "prompt":
            if not alternates:
                raise ValueError("The candidate prompt must change the effective prompt")
            candidate_pin = {"prompt_sha256": alternates[0]}
        case "runtime":
            candidate_version = create_subscription_provider(
                candidate_model,
                protocol="segment_tags",
                config=config,
                executable=candidate_executable,
            ).inspect_version()
            candidate_pin = {
                "id": model_runtime(candidate_model),
                "version": _version_pin(candidate_version),
            }
        case "design":
            candidate_pin = {"segmenter_version": SINGLE_SEGMENT_DESIGN}
        case _:
            raise ValueError("Invalid benchmark axis")
    plan = validate_plan(
        {
            "axis": axis,
            "suite": suite,
            "suite_id": suite_id,
            "profile": "production",
            "repeat": repeat,
            "order": "alternate",
            "glossary_sha256": prompts.glossary_sha256,
            "reference": reference_pins,
            "candidate": candidate_pin,
            **amounts,
        },
        schema_path=root / _PLAN_SCHEMA,
        allow_paid_api=metered,  # Planning can pin USD amounts. Run needs separate consent.
    )
    candidate_design = SINGLE_SEGMENT_DESIGN if axis == "design" else PRODUCTION_DESIGN
    # Each adapter may dispatch a compatibility probe on first use.
    estimate = repeat * (
        estimate_batches(chapters, PRODUCTION_DESIGN) + estimate_batches(chapters, candidate_design)
    ) + (0 if metered else 2)
    path = root / "bench/plans" / f"local-{uuid4().hex}.json"
    with path.open("xb") as stream:
        stream.write(plan.canonical_json + b"\n")
    return path, plan.plan_sha256, estimate


def _evidence_root(root: Path) -> Path:
    override = os.environ.get("BOOKWEAVER_BENCH_EVIDENCE_ROOT")
    evidence = (
        root / Path(override).expanduser()
        if override
        else Path.home() / "Documents/BookWeaver/_benchmarks"
    ).resolve()
    if evidence.is_relative_to(root):
        raise ValueError("Benchmark evidence root must be outside the checkout")
    evidence.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_private_directory(evidence)
    return evidence


def _check_private_directory(path: Path) -> None:
    if path.is_symlink() or (path.stat().st_mode & 0o777) != 0o700:
        raise ValueError(f"Benchmark evidence directory must have mode 0700: {path}")


def _write_json(path: Path, data: object) -> None:
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class _ObservedProvider(ITranslationProvider):
    def __init__(
        self, provider: ITranslationProvider, before_batch: Callable[[], None] | None = None
    ) -> None:
        self.provider = provider
        self.before_batch = before_batch
        self.attempts: list[Evidence] = []

    def translate_batch(self, segments: Sequence[str], *, system_prompt: str) -> list[str]:
        try:
            if self.before_batch is not None:
                self.before_batch()
            return self.provider.translate_batch(segments, system_prompt=system_prompt)
        except Exception as exc:
            self.attempts.append(exc)
            raise


@dataclass
class _ChapterResults:
    trials: list[dict[str, Any]] = field(default_factory=list)
    failure_classes: dict[FailureClass, None] = field(default_factory=dict)
    metrics: dict[str, Metric] = field(default_factory=dict)


@dataclass
class _Arm:
    pins: dict[str, Any]
    provider: _ObservedProvider
    config: EngineConfig
    directory: Path
    result_path: Path
    chapters: dict[int, _ChapterResults] = field(default_factory=dict)


def _account_failure(error: BaseException | None) -> BaseException | None:
    """The quota or sign-in failure behind ``error``, which no later call can get past."""
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        if isinstance(error, (ProviderQuotaError, ProviderAuthenticationError)):
            return error
        seen.add(id(error))
        error = error.__cause__ or error.__context__
    return None


def _run_chapter(
    arm: _Arm, index: int, chapter: Chapter, terms: list[dict[str, object]], grading: GraderConfig
) -> BaseException | None:
    """Run one chapter trial; return the terminal failure, if any."""
    results = arm.chapters.setdefault(index, _ChapterResults())
    translated: list[TranslatedSegment] = []
    terminal = None
    arm.provider.attempts.clear()
    config = replace(arm.config, on_checkpoint_batch=lambda _index, batch: translated.extend(batch))
    graders = []
    try:
        with TemporaryDirectory(dir=arm.directory) as scratch:
            output = Path(scratch) / "translated.epub"
            TranslationEngine(arm.provider, config).translate(chapter.source, str(output))
            graders = [
                grade_alignment(chapter.segments, translated),
                grade_non_empty(translated),
                grade_omission(translated, grading),
                grade_untranslated_english(translated, grading),
                grade_format_leakage(translated),
                grade_term_usage(translated, terms, grading),
                grade_epub_structure(load_epub_package(output)),
            ]
    except Exception as exc:
        terminal = exc

    attribution = attribute_failures([*arm.provider.attempts, *graders], terminal=terminal)
    results.failure_classes.update(dict.fromkeys(attribution.contributing_classes))
    if not results.trials:
        results.metrics = {
            key: value for grader in graders for key, value in grader.metrics.items()
        }
    passed = terminal is None and all(grader.passed for grader in graders)
    results.trials.append(
        {
            "passed": passed,
            "failure_classes": attribution.contributing_classes,
            "terminal_failure": asdict(attribution.terminal) if attribution.terminal else None,
            "translations": [asdict(item) for item in translated],
        }
    )
    _write_evidence(arm, index)
    return terminal


def _write_evidence(arm: _Arm, index: int) -> None:
    _write_json(arm.directory / f"chapter-{index}.json", arm.chapters[index].trials)


def _metrics(arm: _Arm, chapters: list[Chapter], shared: dict[str, Any]) -> dict[str, Any]:
    finished = {index: results for index, results in arm.chapters.items() if results.trials}
    return {
        **shared,
        "runtime": arm.pins["runtime"],
        "model": arm.pins["model"],
        "prompt_sha256": arm.pins["prompt"]["prompt_sha256"],
        "segmenter_version": arm.pins["design"]["segmenter_version"],
        "chapters_not_run": [
            chapter.id for index, chapter in enumerate(chapters) if index not in finished
        ],
        "chapters": [
            {
                "chapter_id": chapters[index].id,
                "pass@1": results.trials[0]["passed"],
                "pass^k": len(results.trials) == shared["repeat"]
                and all(trial["passed"] for trial in results.trials),
                "completed_trials": len(results.trials),
                "failure_classes": list(results.failure_classes),
                "metrics": results.metrics,
                "private_evidence_path": f"runs/{arm.directory.name}/chapter-{index}.json",
            }
            for index, results in sorted(finished.items())
        ],
    }


def _publish(
    arm: _Arm, chapters: list[Chapter], shared: dict[str, Any], validator: Draft202012Validator
) -> None:
    """Replace the arm's metrics file with every trial that has ended so far."""
    report = _metrics(arm, chapters, shared)
    try:
        validator.validate(report)
    except ValidationError as exc:
        raise ValueError(f"Invalid benchmark metrics at {exc.json_path} ({exc.validator})") from exc
    _write_json(arm.result_path, report)


def run_plan(
    root: Path, path: Path, *, approve: str, allow_paid_api: bool
) -> tuple[list[Path], CallBudget]:
    plan = load_plan(path, allow_paid_api=allow_paid_api, schema_path=root / _PLAN_SCHEMA)
    if approve != plan.plan_sha256:
        raise ValueError("Approval hash does not match the benchmark plan")
    data = json.loads(plan.canonical_json, parse_float=Decimal)
    suite_id, chapters = load_suite(root, data["suite"])
    if suite_id != data["suite_id"]:
        raise ValueError("The suite or EPUB content changed; generate and approve a new plan")
    prompts = load_prompts(root)
    if prompts.glossary_sha256 != data["glossary_sha256"]:
        raise ValueError("The glossary changed; generate and approve a new plan")
    config = load_runtime_config()
    budget = CallBudget(plan)
    arm_inputs = []
    reference = data["reference"]
    candidate = {**reference, data["axis"]: data["candidate"]}
    for pins, executable in zip(
        (reference, candidate), _executables(root, data["axis"]), strict=True
    ):
        prompt = prompts.by_hash.get(pins["prompt"]["prompt_sha256"])
        if prompt is None:
            raise ValueError("The approved prompt is unavailable in this checkout")
        engine = engine_config(prompt, pins["design"]["segmenter_version"])
        model = resolve_arm_model(pins["model"], pins["runtime"]["id"])
        refuse_disabled_runtime(model, config, "benchmark")
        if model.provider == "cli":
            subscription = create_subscription_provider(
                model,
                protocol="segment_tags",
                config=config,
                executable=executable,
                before_model_call=budget.reserve_cli_call,
            )
            installed_version = subscription.inspect_version()
            observed = _ObservedProvider(subscription)
        else:
            ceiling = data.get("api_call_ceiling_usd")
            if not allow_paid_api or plan.max_usd <= 0 or ceiling is None:
                raise ValueError("Metered runs require --allow-paid-api and approved USD ceilings")
            installed_version = version("any-llm-sdk")
            provider = DefaultProviderFactory().create(
                model,
                protocol="segment_tags",
                config=config,
                allow_paid_api=allow_paid_api,
                remaining_chars=sum(
                    len(segment.text) for chapter in chapters for segment in chapter.segments
                ),
            )
            observed = _ObservedProvider(
                provider, partial(budget.reserve_api_call, Decimal(ceiling))
            )
        if _version_pin(installed_version) != pins["runtime"]["version"]:
            raise ValueError("The installed runtime version differs from the approved plan")
        arm_inputs.append((pins, observed, engine))

    validator = Draft202012Validator(
        json.loads((root / _BASELINE_SCHEMA).read_text(encoding="utf-8")),
        format_checker=FormatChecker(),
    )
    shared = {
        key: data[key] for key in ("profile", "repeat", "order", "suite_id", "glossary_sha256")
    }
    shared.update(
        date=datetime.now(UTC).date().isoformat(),
        plan_sha256=plan.plan_sha256,
        git_commit=subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True
        ).stdout.strip(),
    )
    results_dir = root / "bench/results"
    if results_dir.resolve() != results_dir:
        raise ValueError("Benchmark results directory must be inside the checkout")
    results_dir.mkdir(exist_ok=True)
    evidence = _evidence_root(root) / "runs"
    evidence.mkdir(mode=0o700, exist_ok=True)
    _check_private_directory(evidence)
    arms = []
    for pins, provider, engine in arm_inputs:
        directory = evidence / uuid4().hex
        directory.mkdir(mode=0o700)
        arms.append(_Arm(pins, provider, engine, directory, results_dir / f"{directory.name}.json"))

    grading = (
        GraderConfig(min_cjk_density=0.5, omission_median_fraction=0.85)
        if data["profile"] == "strict"
        else GraderConfig()
    )
    schedule = (
        (index, chapter, arm)
        for trial in range(data["repeat"])
        for index, chapter in enumerate(chapters)
        for arm in (
            reversed(arms)
            if data["order"] == "reverse" or (data["order"] == "alternate" and trial % 2 == 1)
            else arms
        )
    )
    try:
        for index, chapter, arm in schedule:
            terminal = _run_chapter(arm, index, chapter, prompts.terms, grading)
            # Publish now: a later interruption must not lose calls that are already paid for.
            _publish(arm, chapters, shared, validator)
            # A used-up quota or a lost sign-in fails every later call too (audit B23).
            stopped = _account_failure(terminal)
            if stopped is not None:
                print(
                    "bookweaver bench: stopped early, no further calls: "
                    f"{type(stopped).__name__}: {stopped}",
                    file=sys.stderr,
                )
            if budget.budget_exhausted or stopped is not None:
                break
    except KeyboardInterrupt:
        # The interruption may have hit a write, so save every ended trial again.
        for arm in arms:
            ended = [index for index, results in arm.chapters.items() if results.trials]
            for index in ended:
                _write_evidence(arm, index)
            if ended:
                _publish(arm, chapters, shared, validator)
        saved = [str(arm.result_path) for arm in arms if arm.result_path.exists()]
        print(
            f"bookweaver bench: interrupted. Metrics saved: {', '.join(saved) or 'none'}",
            file=sys.stderr,
        )
        raise SystemExit(130) from None
    return [arm.result_path for arm in arms if arm.chapters], budget
