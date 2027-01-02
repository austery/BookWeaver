"""Test a fidelity-check prompt on translation pairs whose errors are already known.

One model call looks for errors in a batch of pairs, and a second call tries to refute what the
first one found. Cases, replies and results hold book text, so they stay outside Git checkouts.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import random
import re
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ai.bench.blind import read_json, refuse_checkout
from ai.core.model_json import parse_json_reply
from ai.model_profiles import refuse_disabled_runtime, resolve_preset
from ai.runtime_config import load_runtime_config
from ai.runtime_factory import create_subscription_provider
from ai.shared.atomic_write import atomic_write

_BATCH = 11
# How much a finding matters, from a nuance to the main point of the passage.
_LEVELS = (1, 2, 3, 4, 5)
_KINDS = ("omission", "rewrite", "softened", "mistranslation")
# Models often type these for the printed form; the words are still the same.
_PLAIN = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "—": "-", "–": "-"})


@dataclass(frozen=True)
class Case:
    id: str
    split: str
    source: str
    translation: str
    # None marks a faithful pair.
    kind: str | None
    # The English words whose meaning the translation lost or changed.
    spans: tuple[str, ...]
    # The paragraph before, in both languages. It helps to read the case and is not checked.
    context_source: str = ""
    context_translation: str = ""


def _plain(text: str) -> str:
    return re.sub(r"\s+", "", text.translate(_PLAIN))


def _is_level(value: object) -> bool:
    return type(value) is int and value in _LEVELS


def load_cases(path: Path) -> list[Case]:
    data = read_json(path)
    try:
        cases = [
            Case(
                item["id"],
                item["split"],
                item["source"],
                item["translation"],
                item["kind"],
                tuple(item["spans"]),
                item.get("context_source", ""),
                item.get("context_translation", ""),
            )
            for item in data["cases"]
        ]
        if not all(isinstance(item["spans"], list) for item in data["cases"]):
            raise TypeError("spans must be a list")
    except (KeyError, TypeError) as exc:
        raise ValueError(f"Cannot read the cases in {path}") from exc
    for case in cases:
        texts = (case.id, case.source, case.translation, *case.spans)
        if not all(isinstance(text, str) and text.strip() for text in texts):
            raise ValueError(f"Case {case.id} needs text in every field and span")
        context = (case.context_source, case.context_translation)
        if context != ("", "") and not all(isinstance(t, str) and t.strip() for t in context):
            raise ValueError(f"Case {case.id} needs its context in both languages or in neither")
        if case.split not in ("dev", "test"):
            raise ValueError(f"Case {case.id} needs the split dev or test")
        if case.kind is not None and case.kind not in _KINDS:
            raise ValueError(f"Case {case.id} has an unknown kind")
        if bool(case.spans) != (case.kind is not None):
            raise ValueError(f"Case {case.id} needs spans exactly when it has a known error")
        if any(not _plain(span) or _plain(span) not in _plain(case.source) for span in case.spans):
            raise ValueError(f"A span of case {case.id} is not in its source")
    if len({case.id for case in cases}) != len(cases):
        raise ValueError("Case IDs must be distinct")
    if not cases:
        raise ValueError("No cases")
    return cases


def plan_batches(cases: Sequence[Case], seed: str) -> list[list[Case]]:
    """Shuffle, then deal into the fewest batches of similar size."""
    shuffled = sorted(cases, key=lambda case: case.id)
    random.Random(seed).shuffle(shuffled)
    count = -(-len(shuffled) // _BATCH)
    return [shuffled[index::count] for index in range(count)]


def _render(instructions: str, batch: Sequence[Case], findings: Sequence[dict[str, Any]]) -> str:
    parts = [instructions.strip(), ""]
    for number, case in enumerate(batch, 1):
        parts.append(f"=== Case {number} ===")
        if case.context_source:
            parts += [
                f"English before (context only):\n{case.context_source}",
                f"Chinese before (context only):\n{case.context_translation}",
            ]
        parts += [
            f"English:\n{case.source}",
            f"Chinese:\n{case.translation}",
            "",
        ]
    if findings:
        shown = [
            {"finding": number, **{key: value for key, value in finding.items() if key != "id"}}
            for number, finding in enumerate(findings, 1)
        ]
        parts += ["=== Findings ===", json.dumps(shown, ensure_ascii=False, indent=1)]
    return "\n".join(parts)


def _parse_findings(raw: str, batch: Sequence[Case]) -> tuple[list[dict[str, Any]], int]:
    """Return findings whose quotes are in the texts, and how many were void."""
    reply = parse_json_reply(raw)
    if not isinstance(reply, dict) or not isinstance(reply.get("findings"), list):
        raise ValueError("The reply has no list of findings")
    findings, void = [], 0
    for item in reply["findings"]:
        if not isinstance(item, dict):
            raise ValueError("A finding is not an object")
        number = item.get("case")
        if type(number) is not int or not 1 <= number <= len(batch):
            raise ValueError("A finding names an unknown case")
        finding = {
            key: item.get(key)
            for key in ("type", "source_quote", "translation_quote", "explanation")
        }
        if not all(isinstance(value, str) for value in finding.values()) or finding["type"] not in (
            "omission",
            "distortion",
            "addition",
        ):
            raise ValueError("A finding has an invalid field")
        case = batch[number - 1]
        source_quote = _plain(finding["source_quote"])
        translation_quote = _plain(finding["translation_quote"])
        if (
            source_quote not in _plain(case.source)
            or translation_quote not in _plain(case.translation)
            # Only words without a counterpart may leave the other side empty.
            or (not source_quote and finding["type"] != "addition")
            or (not translation_quote and finding["type"] != "omission")
        ):
            void += 1
            continue
        findings.append({"id": case.id, "case": number, **finding})
    return findings, void


def _parse_verdicts(raw: str, count: int) -> list[dict[str, Any]]:
    reply = parse_json_reply(raw)
    if not isinstance(reply, dict) or not isinstance(reply.get("verdicts"), list):
        raise ValueError("The reply has no list of verdicts")
    verdicts: dict[int, dict[str, Any]] = {}
    for item in reply["verdicts"]:
        if (
            not isinstance(item, dict)
            or type(item.get("finding")) is not int
            or item.get("verdict") not in ("upheld", "refuted", "unsure")
            or (item["verdict"] == "upheld" and not _is_level(item.get("severity")))
            or item["finding"] in verdicts
        ):
            raise ValueError("A verdict has an invalid field")
        verdicts[item["finding"]] = item
    if verdicts.keys() != set(range(1, count + 1)):
        raise ValueError("The verdicts do not cover every finding")
    return [verdicts[number] for number in range(1, count + 1)]


class CallLedger:
    """Count every model call for one output folder, across all commands that use it."""

    def __init__(self, path: Path, limit: int) -> None:
        self._path = path
        self._limit = limit
        self.used = read_json(path)["used"] if path.exists() else 0

    def reserve(self) -> None:
        if self.used >= self._limit:
            raise ValueError(f"The limit of {self._limit} model calls is used up")
        self.used += 1
        atomic_write(self._path, json.dumps({"used": self.used}) + "\n")


@contextmanager
def _exclusive(output: Path) -> Iterator[None]:
    """Let one command at a time use the folder, so that the call count stays right."""
    with (output / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError(f"Another judge run is using {output}") from exc
        yield


def run_judge(
    cases_path: Path,
    output: Path,
    *,
    split: str,
    prompt_path: Path,
    refute_path: Path,
    preset: str,
    run: str,
    max_calls: int,
) -> tuple[Path, int]:
    """Check one split once. Saved replies are reused, so a stopped run can go on."""
    output = output.expanduser().resolve()
    refuse_checkout(output / "result")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", run):
        raise ValueError("The run name takes lowercase letters, digits and hyphens")
    if f"{split}-{run}" == "test-inputs":
        raise ValueError("The run name inputs is taken")
    cases = load_cases(cases_path)
    selected = [case for case in cases if case.split == split]
    if not selected:
        raise ValueError(f"No {split} cases")
    instructions = prompt_path.read_text(encoding="utf-8")
    refutation = refute_path.read_text(encoding="utf-8")
    model = resolve_preset(preset)
    if model.provider != "cli":
        raise ValueError("The judge runs on subscription presets only")
    config = load_runtime_config()
    refuse_disabled_runtime(model, config, "benchmark")
    pins = {
        "preset": preset,
        "model": model.model_id,
        "prompt_sha256": hashlib.sha256(instructions.encode()).hexdigest(),
        "refute_sha256": hashlib.sha256(refutation.encode()).hexdigest(),
        "cases_sha256": hashlib.sha256(cases_path.read_bytes()).hexdigest(),
    }
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _exclusive(output):
        result_path = output / f"{split}-{run}.json"
        if result_path.exists():
            raise ValueError(f"{result_path} exists; choose another run name")
        if split == "test":
            # Otherwise the held-out cases would help to choose the prompt. Saved before the first
            # call, so a stopped run counts too.
            pinned = output / "test-inputs.json"
            if not pinned.exists():
                atomic_write(pinned, json.dumps(pins, indent=2) + "\n")
            elif read_json(pinned) != pins:
                raise ValueError(
                    "The test split already ran with other inputs; it accepts one prompt"
                )

        ledger = CallLedger(output / "calls.json", max_calls)
        provider = create_subscription_provider(
            model, protocol="delimiter", config=config, before_model_call=ledger.reserve
        )

        def ask[T](prompt: str, parse: Callable[[str], T]) -> T:
            digest = hashlib.sha256(f"{model.model_id}\n{run}\n{prompt}".encode()).hexdigest()
            saved = output / "replies" / f"{split}-{run}-{digest[:24]}.txt"
            if saved.exists():
                return parse(saved.read_text(encoding="utf-8"))
            for attempt in range(2):
                raw = provider.translate_batch([prompt], system_prompt="")[0]
                try:
                    parsed = parse(raw)
                except ValueError as exc:
                    # Kept for inspection under a name that is never reused.
                    atomic_write(saved.with_suffix(f".bad{ledger.used}"), raw)
                    problem = exc
                    continue
                atomic_write(saved, raw)
                return parsed
            raise ValueError(f"The judge's reply was unusable twice: {problem}")

        outcomes: dict[str, list[dict[str, Any]]] = {case.id: [] for case in selected}
        void = 0
        # The same order for every prompt, a new one for every test run.
        for batch in plan_batches(selected, f"{split}:{run if split == 'test' else ''}"):
            findings, voided = ask(
                _render(instructions, batch, ()),
                lambda raw, batch=batch: _parse_findings(raw, batch),
            )
            void += voided
            if not findings:
                continue
            verdicts = ask(
                _render(refutation, batch, findings),
                lambda raw, count=len(findings): _parse_verdicts(raw, count),
            )
            for finding, verdict in zip(findings, verdicts, strict=True):
                outcomes[finding["id"]].append(
                    {
                        **finding,
                        "verdict": verdict["verdict"],
                        "severity": verdict.get("severity"),
                        "reason": str(verdict.get("reason", "")),
                    }
                )
        result = {
            "split": split,
            "run": run,
            "prompt": prompt_path.stem,
            "pins": pins,
            "runtime_version": provider.runtime_version,
            "void_findings": void,
            "cases": [
                {**asdict(case), "findings": outcomes[case.id]}
                for case in sorted(selected, key=lambda case: case.id)
            ],
        }
        atomic_write(result_path, json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        return result_path, ledger.used


def _located(case: dict[str, Any], finding: dict[str, Any]) -> bool:
    """True when the quoted English overlaps words that are known to be lost or changed."""
    source = _plain(case["source"])

    def places(text: str) -> list[range]:
        plain = _plain(text)
        if not plain:
            return []
        return [
            range(match.start(), match.start() + len(plain))
            for match in re.finditer(f"(?={re.escape(plain)})", source)
        ]

    return any(
        quote.start < span.stop and span.start < quote.stop
        for quote in places(finding["source_quote"])
        for known in case["spans"]
        for span in places(known)
    )


def _standing(case: dict[str, Any], serious: int) -> str:
    """What the check says about one case: only an upheld serious finding flags it."""
    upheld = [finding for finding in case["findings"] if finding["verdict"] == "upheld"]
    if not all(_is_level(finding.get("severity")) for finding in upheld):
        raise ValueError(f"The result for case {case['id']} has no severity from 1 to 5")
    major = [finding for finding in upheld if finding["severity"] >= serious]
    if case["kind"] is None:
        return "flagged" if major else "minor only" if upheld else "clear"
    if any(_located(case, finding) for finding in major):
        return "caught"
    if any(_located(case, finding) for finding in upheld):
        return "minor only"
    return "elsewhere" if major else "missed"


def report(paths: Sequence[Path], serious: int = 4) -> str:
    """Summarise results with case IDs and counts, without book text.

    A finding counts as serious from the severity `serious` upwards.
    """
    lines = [
        "| Run | Prompt | Known errors caught | Caught as minor | Flagged elsewhere | Missed "
        "| Faithful flagged | Faithful, minor only | Void quotes |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    kinds = ["", "| Run | Kind | Caught |", "| --- | --- | --- |"]
    standings: dict[str, dict[str, str]] = {}
    for path in paths:
        result = read_json(path)
        name = f"{result['split']}-{result['run']}"
        if name in standings:
            raise ValueError(f"Two results are named {name}; report each folder on its own")
        standing = standings[name] = {
            case["id"]: _standing(case, serious) for case in result["cases"]
        }
        bad = [case for case in result["cases"] if case["kind"] is not None]
        good = [case for case in result["cases"] if case["kind"] is None]
        wrong = Counter(standing[case["id"]] for case in bad)
        fine = Counter(standing[case["id"]] for case in good)
        lines.append(
            f"| {name} | {result['prompt']} | {wrong['caught']} of {len(bad)} "
            f"| {wrong['minor only']} | {wrong['elsewhere']} | {wrong['missed']} "
            f"| {fine['flagged']} of {len(good)} | {fine['minor only']} | {result['void_findings']} |"
        )
        for kind in _KINDS:
            of_kind = [case for case in bad if case["kind"] == kind]
            if of_kind:
                caught = sum(standing[case["id"]] == "caught" for case in of_kind)
                kinds.append(f"| {name} | {kind} | {caught} of {len(of_kind)} |")
    open_cases = ["", "Cases to read:"]
    for name, standing in standings.items():
        for outcome in ("missed", "elsewhere", "minor only", "flagged"):
            ids = [case for case, value in standing.items() if value == outcome]
            if ids:
                open_cases.append(f"- {name}, {outcome}: {', '.join(ids)}")
    return "\n".join([*lines, *kinds, *open_cases]) + "\n"
