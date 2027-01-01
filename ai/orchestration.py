"""Unified CLI entry point for BookWeaver translation.

This is the **composition root** — it wires ports, core, and adapters
together.  It lives outside the hexagonal boundary modules and is
allowed to import from all layers.

Usage:
    uv run bookweaver book.epub --output translated.epub [options]
"""

from __future__ import annotations

import os
import json
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from contextlib import ExitStack
from types import TracebackType
from ai.checkpoint_store import (
    CheckpointError as CheckpointError,  # re-exported for ai.cli (tach)
    FileSystemCheckpointStoreFactory,
    ICheckpointStoreFactory,
)
from ai.identity import (
    ACTIVE_EPUB_SEGMENTER_SIGNATURE,
    compute_content_signature,
    compute_input_signature,
    resolve_default_batch_chars,
)

# Preset, enabled_presets and find_preset are the named-preset surface for entry points (SPEC-026).
from ai.model_profiles import (
    TRIAL_CLI_RUNTIMES as TRIAL_CLI_RUNTIMES,
    ResolvedModel,
    Preset as Preset,
    enabled_presets as enabled_presets,
    find_preset as find_preset,
    disabled_runtimes,
    is_metered,
    refuse_disabled_runtime,
    resolve_preset,
    resolve_profile,
)
from ai.resume import (
    BatchBounds,
    BookFingerprint,
    ResumeSession,
    checkpoint_directory,
    checkpoint_progress as checkpoint_progress,
)
from ai.runtime_factory import DefaultProviderFactory, IProviderFactory
from ai.runtime_config import load_runtime_config, validate_config
from ai.term_panel import PanelError, plan_panel, resolve_panel, run_panel
from ai.term_panel import ProviderFactory as PanelProviderFactory
from ai.prompt_preparation import PromptPreparation
from ai.term_extraction import (
    announce_extraction,
    extract_glossary,
    index_document,
    panel_term_limits,
    plan_glossary,
    report_reuse,
)
from ai.ports.source import IBookSource

from ai.adapters.providers._delimiter import PROTOCOL_SEGMENT_TAGS, segment_overhead
from ai.adapters.sources.epub_adapter import EpubSourceAdapter
from ai.core.engine import EngineConfig, TranslationEngine
from ai.core.glossary import GlossaryManager
from ai.core.source_checks import SourceCheck, check_source, source_report
from ai.core.term_report import build_term_report

# TranslationError is re-exported for ai.cli, which may import only this module (tach).
from ai.ports.provider import ITranslationProvider, TranslationError as TranslationError
from ai.ports.source import TranslatedSegment
from ai.shared.atomic_write import atomic_write


# The one error for any input that is not an EPUB file (ADR-0003).
EPUB_ONLY_MESSAGE = "BookWeaver translates EPUB only; the input must be an .epub file"


@dataclass(frozen=True)
class TranslationSpec:
    output_lang: str = "zh"
    custom_prompt: str | None = None


@dataclass(frozen=True)
class ModelSpec:
    requested: str = "flash"
    effort: str | None = None
    explicit: bool = False
    # A named preset fixes the exact model, which a tier and an effort alone cannot.
    preset: str | None = None


@dataclass(frozen=True)
class ProviderSpec:
    name: str = "cli"
    allow_paid_api: bool = False


@dataclass(frozen=True)
class QualityPolicy:
    sanity_probe: bool = True
    max_batch_chars: int | None = None
    max_batch_segments: int | None = None


@dataclass(frozen=True)
class ResumePolicy:
    enabled: bool = True
    force: bool = False
    checkpoint_dir: Path | None = None


@dataclass(frozen=True)
class GlossarySpec:
    path: Path | None = None
    mode: str | None = None
    extract: bool = False
    min_priority: str | None = None
    max_terms: int | None = None
    extraction_model: str | None = None
    # A named Term Panel (SPEC-028 §3.10); it replaces single-model extraction.
    term_panel: str | None = None


@dataclass(frozen=True)
class EpubTranslationOptions:
    spec: TranslationSpec = field(default_factory=TranslationSpec)
    model: ModelSpec = field(default_factory=ModelSpec)
    provider: ProviderSpec = field(default_factory=ProviderSpec)
    quality: QualityPolicy = field(default_factory=QualityPolicy)
    config: dict[str, object] | None = None
    glossary: GlossarySpec = field(default_factory=GlossarySpec)
    resume: ResumePolicy = field(default_factory=ResumePolicy)


@dataclass(frozen=True)
class TranslationSummary:
    output_path: Path
    total_segments: int
    translated_segments: int
    resumed_segments: int
    total_batches: int
    model_used: str
    glossary_used: Path | None


class TranslationOrchestrator:
    """Own one invocation's provider construction and checkpoint lifetime."""

    def __init__(
        self,
        *,
        provider_factory: IProviderFactory | None = None,
        checkpoint_factory: ICheckpointStoreFactory | None = None,
    ) -> None:
        self._provider_factory = provider_factory
        self._checkpoint_factory = checkpoint_factory or FileSystemCheckpointStoreFactory()

    def translate(
        self,
        input_path: str | Path,
        output_path: str | Path,
        options: EpubTranslationOptions,
        *,
        input_format: str,
    ) -> TranslationSummary:
        input_file, output_file = Path(input_path).resolve(), Path(output_path).resolve()
        if not input_file.exists():
            raise FileNotFoundError(f"Input path does not exist: {input_path}")
        if input_format != "epub" or not input_file.is_file():
            raise ValueError(EPUB_ONLY_MESSAGE)
        if input_file == output_file or (
            output_file.exists() and os.path.samefile(input_file, output_file)
        ):
            # samefile also catches Book.epub vs book.epub on a case-insensitive volume.
            raise ValueError("Output must not overwrite the source publication")
        model = (
            resolve_preset(options.model.preset)
            if options.model.preset is not None
            else resolve_profile(
                options.model.requested,
                effort=options.model.effort,
                provider=options.provider.name,
            )
        )
        if options.provider.allow_paid_api and not is_metered(model.provider):
            raise ValueError("--allow-paid-api requires a metered --provider")
        config = (
            validate_config(options.config) if options.config is not None else load_runtime_config()
        )
        refuse_disabled_runtime(model, config, "translation model")
        prompt_preparation = PromptPreparation.from_config(
            config,
            output_lang=options.spec.output_lang,
            custom_prompt=options.spec.custom_prompt,
            immersive=True,
        )
        if options.glossary.path or options.glossary.extract or options.glossary.term_panel:
            # Before any extraction call is spent on terms the prompt would not carry.
            prompt_preparation.require_glossary_placeholder()
        resilience_config = config.get("epub_resilience", {})
        resilience = resilience_config if isinstance(resilience_config, dict) else {}
        split_depth = resilience.get("max_split_depth", 10)
        if not isinstance(split_depth, int):
            raise ValueError("Invalid split depth")
        factory = self._provider_factory or DefaultProviderFactory(
            audit_directory=output_file.parent / ".bookweaver_runs"
        )
        source: IBookSource = EpubSourceAdapter(input_file)
        segments = source.get_segments()
        segment_ids = {segment.id for segment in segments}
        if len(segment_ids) != len(segments):
            raise ValueError("Source segment IDs must be unique")
        source_chars = sum(len(segment.text) for segment in segments)
        glossary = options.glossary
        resume = options.resume
        batch_chars = (
            options.quality.max_batch_chars
            if options.quality.max_batch_chars is not None
            else resolve_default_batch_chars(is_pro=model.profile == "pro", config=config)
        )
        if batch_chars <= 0:
            raise ValueError("max_batch_chars must be positive")
        batch_segments = options.quality.max_batch_segments
        if batch_segments is None:
            batch_segments = resilience.get("max_batch_segments", 200)
        if batch_segments is not None and (type(batch_segments) is not int or batch_segments <= 0):
            raise ValueError("max_batch_segments must be a positive integer")
        bounds = BatchBounds(batch_chars, batch_segments, segment_overhead(PROTOCOL_SEGMENT_TAGS))
        content_signature = compute_content_signature(input_file)
        book = BookFingerprint(
            content_signature, compute_input_signature(input_file), frozenset(segment_ids)
        )
        with ExitStack() as stack:
            active_provider: ITranslationProvider | None = None
            active_model = model
            active_requested_effort = options.model.effort
            # Extraction may run on another preset; keep it visible in the audit (SPEC-025 §3.8).
            extraction_used: ResolvedModel | None = None
            # A Term Panel calls several members; the audit names each (owner, 2026-11-10).
            panel_used: dict[str, object] | None = None

            def finalize_audit(
                exc_type: type[BaseException] | None,
                exc: BaseException | None,
                traceback: TracebackType | None,
            ) -> None:
                try:
                    factory.persist_audit(
                        {
                            "runtime": active_model.runtime,
                            "model": active_model.model_id,
                            "profile": active_model.profile,
                            "requested_effort": active_requested_effort,
                            "effective_effort": active_model.effort,
                            "provider": active_model.provider,
                            "preset_status": active_model.status,
                            "extraction_model": extraction_used.model_id
                            if extraction_used is not None
                            else None,
                            "extraction_preset_status": extraction_used.status
                            if extraction_used is not None
                            else None,
                            "term_panel": panel_used,
                            "runtime_version": active_provider.runtime_version
                            if active_provider is not None
                            else None,
                        }
                    )
                except Exception as audit_error:
                    if exc is None:
                        raise
                    exc.add_note(f"Invocation audit also failed: {type(audit_error).__name__}")

            stack.push(finalize_audit)
            session = stack.enter_context(
                ResumeSession(
                    store_factory=self._checkpoint_factory,
                    directory=checkpoint_directory(
                        explicit=resume.checkpoint_dir,
                        input_file=input_file,
                        output_file=output_file,
                    )
                    if resume.enabled or resume.force
                    else None,
                    book=book,
                    model=model,
                    requested_effort=options.model.effort,
                    output_lang=options.spec.output_lang,
                    bounds=bounds,
                    segmenter_signature=ACTIVE_EPUB_SEGMENTER_SIGNATURE,
                    force=resume.force,
                    usage_snapshot=lambda: factory.usage_snapshot(),
                )
            )
            # Before any external work: the glossary step cannot be planned without it.
            verified = session.verify()

            def artifact(name: str) -> Path:
                """A file about this run, beside its checkpoint or beside the output."""
                if session.directory is not None:
                    return session.directory / name
                return output_file.with_name(f"{output_file.name}.{name}")

            source_check = check_source((segment.id, segment.text) for segment in segments)
            _report_source_check(source_check, artifact("source-check.json"))
            glossary_plan = plan_glossary(
                glossary_path=glossary.path,
                requested_mode=glossary.mode,
                extract=glossary.extract,
                max_terms=glossary.max_terms,
                extraction_model=glossary.extraction_model,
                config=config,
                translation_model=model,
                book_dir=output_file.parent,
                source_signature=content_signature,
                may_reuse=verified.may_reuse,
                term_panel=glossary.term_panel,
                panel_dir=input_file.parent,
            )
            if glossary_plan.panel is not None:
                # Recorded before any member exists, so a refused member still shows in the audit.
                panel_used = glossary_plan.panel.audit()
                run_panel(input_file, glossary_plan.panel, config=config, factory=factory)
            planned = glossary_plan.extraction
            if planned is not None and not glossary_plan.needs_extraction:
                report_reuse(planned)
            if planned is not None and glossary_plan.needs_extraction:
                active_model = planned.model
                extraction_used = planned.model
                active_requested_effort = None
                active_provider = None
                announce_extraction(planned, model)
                extractor = factory.create(
                    planned.model,
                    protocol="delimiter",
                    config=config,
                    allow_paid_api=options.provider.allow_paid_api,
                    remaining_chars=source_chars,
                )
                active_provider = extractor
                extract_glossary(planned, epub_path=input_file, provider=extractor)
            glossary_path = glossary_plan.path
            effective_prompt = prompt_preparation.render(
                glossary_path, min_priority=glossary.min_priority
            )
            prompt = effective_prompt.text
            records = session.restore(verified, effective_prompt.sha256)
            remaining_chars = sum(
                len(segment.text) for segment in segments if segment.id not in records
            )

            class DeferredProvider(ITranslationProvider):
                delegate: ITranslationProvider | None = None

                def translate_batch(
                    self, segments: Sequence[str], *, system_prompt: str
                ) -> list[str]:
                    nonlocal active_model, active_provider, active_requested_effort
                    if self.delegate is None:
                        active_model = model
                        active_requested_effort = options.model.effort
                        active_provider = None
                        self.delegate = factory.create(
                            model,
                            protocol="segment_tags",
                            config=config,
                            allow_paid_api=options.provider.allow_paid_api,
                            remaining_chars=remaining_chars,
                        )
                    active_provider = self.delegate
                    return self.delegate.translate_batch(segments, system_prompt=system_prompt)

            probe = (
                _load_probe_config(config)
                if options.quality.sanity_probe
                else _SanityProbeConfig(enabled=False)
            )
            total_batches = 0
            deferred_provider = DeferredProvider()

            def loaded(total: int, restored: int, batches: int) -> None:
                nonlocal total_batches
                total_batches = batches
                _log_progress("source", segments=total, resumed=restored, batches=batches)

            warning_log = (
                _SanityWarningLog(
                    artifact("warnings.json"),
                    restored=_sanity_check_segments(
                        [
                            TranslatedSegment(
                                segment.id, segment.text, records[segment.id].translated
                            )
                            for segment in segments
                            if segment.id in records
                        ],
                        options.spec.output_lang,
                        probe,
                        "restored",
                    ),
                )
                if probe.enabled
                else None
            )

            translated_text = {key: record.translated for key, record in records.items()}

            def persist(index: int, batch: list[TranslatedSegment]) -> None:
                translated_text.update((item.id, item.translated) for item in batch)
                batch_warnings: list[SanityWarning] = []
                if probe.enabled:
                    batch_warnings = _sanity_check_batch(
                        batch, options.spec.output_lang, probe, index, total_batches
                    )
                    _log_sanity_warnings(batch_warnings)
                    _emit_batch_sample(batch, probe, index, total_batches)
                if session.commit(batch, deferred_provider.delegate):
                    _log_progress(
                        "checkpoint",
                        bytes=session.last_save_bytes,
                        seconds=round(session.last_save_seconds, 4),
                        segments=session.saved_segments,
                    )
                if warning_log is not None:
                    # After the checkpoint save, so a warning never outlives lost work.
                    warning_log.record([item.id for item in batch], batch_warnings)

            engine = TranslationEngine(
                deferred_provider,
                EngineConfig(
                    system_prompt=prompt,
                    max_batch_chars=bounds.max_chars,
                    max_batch_segments=bounds.max_segments,
                    separator_overhead=bounds.separator_overhead,
                    max_split_depth=0 if is_metered(model.provider) else split_depth,
                    resume_translations={key: record.translated for key, record in records.items()},
                    on_checkpoint_batch=persist,
                ),
            )
            result = engine.translate(source, str(output_file), on_source_loaded=loaded)
            if glossary_path is not None:
                _report_term_usage(
                    glossary_path,
                    input_file,
                    [
                        TranslatedSegment(
                            segment.id,
                            segment.text,
                            translated_text[segment.id],
                        )
                        for segment in segments
                        if segment.id in translated_text
                    ],
                    source_check,
                    artifact("term-consistency.json"),
                )
            if warning_log is not None:
                _log_progress(
                    "sanity_summary",
                    flagged=warning_log.count,
                    warnings=warning_log.path if warning_log.path.exists() else None,
                )
        _log_progress(
            "done",
            output=output_file,
            model=model.model_id,
            effort=model.effort,
            resumed=result.resumed_segments,
        )
        return TranslationSummary(
            output_file,
            result.total_segments,
            result.translated_segments,
            result.resumed_segments,
            result.total_batches,
            model.model_id,
            glossary_path,
        )


NO_TERM_PANEL = "none"


def configured_term_panels() -> tuple[str, ...]:
    """Panels the local API upload offers (SPEC-028 Phase 4): configured and valid.

    A panel that names an unknown or paid preset is left out, as is a panel called
    ``none``, the upload's choice for no panel.
    """
    config = load_runtime_config()
    panels = config.get("terminology_panels")
    names: list[str] = []
    for name in sorted(panels) if isinstance(panels, dict) else []:
        try:
            resolve_panel(name, config)
        except PanelError:
            continue
        if name != NO_TERM_PANEL:
            names.append(name)
    return tuple(names)


@dataclass(frozen=True)
class PanelUploadPlan:
    """What the local API shows and names for a Term Panel upload (SPEC-028 §3.10, §3.14)."""

    folder_id: str  # first eight characters of the panel cache identity
    lines: tuple[str, ...]  # the resolved plan, as `bookweaver terms` prints it


def panel_upload_plan(input_path: str | Path, panel_name: str) -> PanelUploadPlan:
    """The panel plan a ``--term-panel`` run of this EPUB will use, with no model call.

    Computed exactly as the translate command plans it (the EPUB's folder, the configured
    term limits, ``auto`` mode). The local API names the output folder after the identity, so
    editing a panel's members gives a new folder, and returns the plan in its response.
    """
    source = Path(input_path)
    config = load_runtime_config()
    limit, nominator_terms = panel_term_limits(config, None)
    plan = plan_panel(
        resolve_panel(panel_name, config),
        book_dir=source.parent,
        source_signature=compute_content_signature(source),
        max_terms=limit,
        nominator_terms=nominator_terms,
        mode="auto",
    )
    return PanelUploadPlan(plan.identity[:8], tuple(plan.describe()))


def run_term_panel(
    input_path: str | Path,
    panel_name: str,
    *,
    output_dir: str | Path | None = None,
    mode: str = "auto",
    max_terms: int | None = None,
    allow_paid_api: bool = False,
    config: dict[str, object] | None = None,
    provider_factory: PanelProviderFactory | None = None,
) -> Path:
    """`bookweaver terms`: run a named Term Panel and return its tiered glossary (SPEC-028).

    No translation. The glossary is cached per book and panel, so a rerun makes no call.
    """
    if allow_paid_api:
        raise PanelError("Paid Term Panel members are not supported yet (SPEC-028 Phase 3)")
    source = Path(input_path)
    if source.suffix.lower() != ".epub" or not source.is_file():
        raise PanelError(f"A Term Panel needs an EPUB file: {source}")
    runtime_config = validate_config(config) if config is not None else load_runtime_config()
    panel = resolve_panel(panel_name, runtime_config)
    limit, nominator_terms = panel_term_limits(runtime_config, max_terms)
    book_dir = Path(output_dir) if output_dir is not None else source.parent
    plan = plan_panel(
        panel,
        book_dir=book_dir,
        source_signature=compute_content_signature(source),
        max_terms=limit,
        nominator_terms=nominator_terms,
        mode=mode,
    )
    # No audit directory: panels refuse paid members, and the audit records only metered usage.
    factory = provider_factory or DefaultProviderFactory()
    return run_panel(source, plan, config=runtime_config, factory=factory).glossary_path


def configured_disabled_runtimes() -> frozenset[str]:
    """``runtimes.disabled`` from the runtime configuration, for preset listings (SPEC-028 §3.12)."""
    return disabled_runtimes(load_runtime_config())


def translate_epub(
    input_path: str | Path,
    output_path: str | Path,
    options: EpubTranslationOptions | None = None,
) -> TranslationSummary:
    return TranslationOrchestrator().translate(
        input_path, output_path, options or EpubTranslationOptions(), input_format="epub"
    )


def count_epub_segments(input_path: Path) -> int:
    """Segments a run of this EPUB will plan, from the same segmenter the run uses."""
    return len(EpubSourceAdapter(input_path).get_segments())


def default_epub_checkpoint_dir(input_path: Path, output_path: Path) -> Path:
    """Where an EPUB run without ``--checkpoint-dir`` keeps its checkpoint."""
    return checkpoint_directory(explicit=None, input_file=input_path, output_file=output_path)


# ── Sanity probe ──────────────────────────────────────────────


@dataclass(frozen=True)
class _SanityProbeConfig:
    enabled: bool = True
    max_length_ratio: float = 2.0
    min_length_ratio: float = 0.15
    min_source_length: int = 20
    min_cjk_density: float = 0.30
    min_cjk_source_length: int = 40
    heartbeat_chars: int = 60


def _load_probe_config(runtime_config: dict[str, object]) -> _SanityProbeConfig:
    raw = runtime_config.get("sanity_probe", {})
    if not isinstance(raw, dict):
        return _SanityProbeConfig()
    d = _SanityProbeConfig()
    try:
        return _SanityProbeConfig(
            enabled=bool(raw.get("enabled", d.enabled)),
            max_length_ratio=float(raw.get("max_length_ratio", d.max_length_ratio)),
            min_length_ratio=float(raw.get("min_length_ratio", d.min_length_ratio)),
            min_source_length=int(raw.get("min_source_length", d.min_source_length)),
            min_cjk_density=float(raw.get("min_cjk_density", d.min_cjk_density)),
            min_cjk_source_length=int(raw.get("min_cjk_source_length", d.min_cjk_source_length)),
            heartbeat_chars=int(raw.get("heartbeat_chars", d.heartbeat_chars)),
        )
    except (TypeError, ValueError):
        import sys

        print("Warning: invalid sanity_probe config value; using defaults.", file=sys.stderr)
        return _SanityProbeConfig()


def _count_cjk(text: str) -> int:
    """Count characters in the CJK Unified Ideographs block (U+4E00–U+9FFF).

    Covers ~99% of everyday Simplified/Traditional Chinese.
    Extension A and Compatibility Ideographs are excluded intentionally.
    """
    return sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")


# Matches source patterns that legitimately keep Latin characters in the
# translation, diluting CJK density.  Bypass the CJK density check when
# any of these are present in the source segment.
_URL_HINT_RE = re.compile(
    r"https?://|www\.|\.com\b|\.org\b|\.net\b|\.co\.\w{2}\b|@\w"  # URLs / handles
    r"|©|ISBN\b|First\s+published\b",  # copyright metadata
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SanityWarning:
    """One observational quality signal; never a reason to stop translation."""

    segment_id: str
    batch: str
    check: str
    detail: str
    source_excerpt: str
    translation_excerpt: str


_WARNING_EXCERPT_CHARS = 120


def _excerpt(text: str) -> str:
    return text[:_WARNING_EXCERPT_CHARS] + ("..." if len(text) > _WARNING_EXCERPT_CHARS else "")


def _sanity_check_batch(
    translated: list[TranslatedSegment],
    output_lang: str,
    probe_config: _SanityProbeConfig,
    batch_index: int,
    total_batches: int,
) -> list[SanityWarning]:
    """Return per-segment quality signals for later human review.

    Static thresholds produce frequent false positives (abbreviations, short
    dialogue, mixed-language passages), so the probe observes and never halts.
    """
    return _sanity_check_segments(
        translated, output_lang, probe_config, f"{batch_index + 1}/{total_batches}"
    )


def _sanity_check_segments(
    translated: Sequence[TranslatedSegment],
    output_lang: str,
    probe_config: _SanityProbeConfig,
    batch_label: str,
) -> list[SanityWarning]:
    check_cjk = output_lang.startswith("zh")
    warnings: list[SanityWarning] = []

    def flag(seg: TranslatedSegment, check: str, detail: str) -> None:
        warnings.append(
            SanityWarning(
                seg.id, batch_label, check, detail, _excerpt(seg.original), _excerpt(seg.translated)
            )
        )

    for seg in translated:
        tgt = seg.translated
        src = seg.original
        if not tgt.strip():
            flag(seg, "empty_output", "translation is empty")
            continue
        if len(src) >= probe_config.min_source_length:
            ratio = len(tgt) / len(src)
            if ratio < probe_config.min_length_ratio or ratio > probe_config.max_length_ratio:
                flag(
                    seg,
                    "length_ratio",
                    f"length_ratio={ratio:.2f} not in "
                    f"[{probe_config.min_length_ratio}, {probe_config.max_length_ratio}]",
                )
        if (
            check_cjk
            and len(src) >= probe_config.min_cjk_source_length
            and not _URL_HINT_RE.search(src)
        ):
            tgt_stripped = tgt.strip()
            cjk_count = _count_cjk(tgt_stripped)
            # Subtract ASCII letters (preserved proper nouns / company names) from the
            # denominator: they are untranslated *intentionally* and must not penalise
            # the density score.  Zero-CJK targets still yield density = 0.
            ascii_letters = sum(1 for c in tgt_stripped if c.isascii() and c.isalpha())
            effective_len = max(len(tgt_stripped) - ascii_letters, 1)
            density = cjk_count / effective_len
            if density < probe_config.min_cjk_density:
                flag(
                    seg,
                    "cjk_density",
                    f"cjk_density={density:.2f} < {probe_config.min_cjk_density}",
                )
    return warnings


def _log_sanity_warnings(warnings: Sequence[SanityWarning]) -> None:
    for item in warnings:
        _log_progress(
            "sanity_warning",
            batch=item.batch,
            segment=item.segment_id,
            check=item.check,
            detail=item.detail,
        )


class _SanityWarningLog:
    """Persist probe warnings beside the run so they survive interruption and resume.

    The checkpoint is the source of truth: warnings for restored segments are
    recomputed from their committed translations rather than read back from a
    previous file, so a crash or write failure between the checkpoint save and
    the warning write cannot hide a committed suspicious segment. A
    retranslated segment's entries are replaced by its newest result. Write
    and cleanup failures are reported but never stop translation.
    """

    def __init__(self, path: Path, *, restored: Sequence[SanityWarning] = ()) -> None:
        self.path = path
        self._by_segment: dict[str, list[SanityWarning]] = {}
        for item in restored:
            self._by_segment.setdefault(item.segment_id, []).append(item)
        if restored or path.exists():
            # Replace any stale, partial, or missing file with the recomputed state.
            self._write()

    @property
    def count(self) -> int:
        return sum(len(items) for items in self._by_segment.values())

    def record(self, segment_ids: Sequence[str], warnings: Sequence[SanityWarning]) -> None:
        for segment_id in segment_ids:
            self._by_segment.pop(segment_id, None)
        for item in warnings:
            self._by_segment.setdefault(item.segment_id, []).append(item)
        if warnings or self.path.exists():
            self._write()

    def _write(self) -> None:
        payload = {
            "schema_version": 1,
            "note": "Observational sanity-probe signals for manual review; translation was not halted.",
            "warning_count": self.count,
            "warnings": [asdict(item) for items in self._by_segment.values() for item in items],
        }
        try:
            atomic_write(self.path, json.dumps(payload, ensure_ascii=False, indent=2))
        except OSError as exc:
            for error in (str(exc), *getattr(exc, "__notes__", ())):
                _log_progress("sanity_warning_log", stderr=True, path=self.path, error=error)


def _emit_batch_sample(
    translated: list[TranslatedSegment],
    probe_config: _SanityProbeConfig,
    batch_index: int,
    total_batches: int,
) -> None:
    if not translated:
        return
    first = translated[0]
    doc_path = first.id.split("::")[0] if "::" in first.id else None
    n = probe_config.heartbeat_chars
    src = first.original
    tgt = first.translated
    src_snippet = src[:n] + ("..." if len(src) > n else "")
    tgt_snippet = tgt[:n] + ("..." if len(tgt) > n else "")
    _log_progress(
        "batch_sample",
        batch=f"{batch_index + 1}/{total_batches}",
        doc=doc_path,
        src=src_snippet,
        tgt=tgt_snippet,
    )


# ── Progress helpers ──────────────────────────────────────────


def _format_progress_value(value: object) -> str:
    text = str(value)
    if not text:
        return '""'
    if any(ch.isspace() for ch in text) or "=" in text or '"' in text:
        return json.dumps(text, ensure_ascii=False)
    return text


def _save_report(path: Path, report: dict[str, object]) -> None:
    """Replace an earlier report, but never a glossary or an unreadable file under its name."""
    if path.exists():
        try:
            earlier = json.loads(path.read_bytes())
        except ValueError:
            earlier = None
        if not isinstance(earlier, dict) or "critical_terminology" in earlier:
            raise FileExistsError(f"Not an earlier report: {path}")
    atomic_write(path, json.dumps(report, ensure_ascii=False, indent=2))


def _report_source_check(check: SourceCheck, report_path: Path) -> None:
    """Record split words and page markers before any model call. It never stops a run."""
    try:
        _save_report(report_path, source_report(check))
    except OSError as exc:
        _log_progress("source_check_not_saved", error=type(exc).__name__)
        return
    _log_progress(
        "source_check",
        split_words=len(check.split_words),
        page_markers=len(check.page_markers),
        report=report_path,
    )


def _report_term_usage(
    glossary_path: Path,
    epub_path: Path,
    translated: Sequence[TranslatedSegment],
    check: SourceCheck,
    report_path: Path,
) -> None:
    """Record how each term was translated. A finished book never fails for this report."""
    try:
        report = build_term_report(
            GlossaryManager.from_json_file(glossary_path).terms,
            translated,
            index_document=index_document(epub_path),
            rejoined={
                item.id: check.rejoined(item.id, item.original)
                for item in translated
                if item.id in check.segment_ids
            },
        )
        _save_report(report_path, report)
    except (OSError, ValueError) as exc:
        _log_progress("term_usage_not_saved", error=type(exc).__name__)
        return
    summary = report["summary"]
    _log_progress(
        "term_usage",
        terms=summary["terms"],
        inconsistent=summary["inconsistent"],
        unlisted_concepts=len(report["unlisted_concepts"]),
        report=report_path,
    )


def _log_progress(event: str, *, stderr: bool = False, **fields: object) -> None:
    parts = [
        f"{key}={_format_progress_value(value)}"
        for key, value in fields.items()
        if value is not None
    ]
    line = f"[progress:{event}]"
    if parts:
        line = f"{line} {' '.join(parts)}"
    if stderr:
        import sys

        print(line, file=sys.stderr)
        return
    print(line)
