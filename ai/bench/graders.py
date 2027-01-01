"""Deterministic benchmark checks with text-free metrics."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from fractions import Fraction
from statistics import median
from typing import Literal

from ai.epub_package import EpubPackageModel, validate_package_structure
from ai.ports.source import Segment, TranslatedSegment
from ai.shared.output_checks import count_cjk

type GraderClass = Literal["output_contract", "content_check"]
type Metric = int | float | None

_ARTIFACT_REFERENCE = re.compile(
    r"""(?:file://|antigravity-cli/brain/)[^\s<>"'`()\[\]，。；：！？、]*"""
)

# Signs of source code, where unchanged text is a correct translation.
_CODE = re.compile(
    r"[{}]|;\s*$|\w\(|\s[=<>!]?=\s|(?<!:)//|/\*|^\s*#"
    r"|^\s*(?:for|if|elif|while|assert|return)\s+[\w.]+\s+(?:not\s+in|in|is\s+not|is)\s+[\w.]+:?\s*$",
    re.MULTILINE,
)
# A line inside a block comment. A footnote can look the same, so only an exact copy is exempt.
_COMMENT_LINE = re.compile(r"\s*\*\s")
_LOWERCASE_WORD = re.compile(r"(?<![\w./])(?:a|[a-z]{2,})(?![\w/])")
_FUNCTION_WORD = re.compile(
    r"\b(?:the|an?(?=\s)|of|to|that|this|it|its|is|was|were|are|be|which|his|her|their|they|we|you"
    r"|have|has)\b",
    re.IGNORECASE,
)
# Words that stay lowercase in a title, such as "The Lion, the Witch and the Wardrobe".
_TITLE_WORDS = frozenset(
    "a an the and but or nor of in on to for from by at as with into over".split()
)


@dataclass(frozen=True)
class GraderConfig:
    """Owner-adjustable thresholds for chapter content checks."""

    omission_source_chars: int = 200
    omission_median_fraction: float = 0.70
    min_cjk_density: float = 0.30
    english_run_words: int = 4
    english_word_min_letters: int = 4
    min_prose_words: int = 3
    min_cjk_per_prose_word: float = 0.5
    min_fixed_term_usage: float = 1.0


@dataclass(frozen=True)
class GraderResult:
    """One verdict with aggregate metrics and segment IDs for diagnosis."""

    passed: bool
    failure_class: GraderClass
    metrics: dict[str, Metric]
    offending_segment_ids: tuple[str, ...] = ()


def _grade_segments(
    failure_class: GraderClass,
    metrics: dict[str, Metric],
    offending_ids: Iterable[str],
) -> GraderResult:
    ids = tuple(dict.fromkeys(offending_ids))
    return GraderResult(not ids, failure_class, metrics, ids)


def grade_alignment(
    source: Sequence[Segment], translations: Sequence[TranslatedSegment]
) -> GraderResult:
    """G1: require exactly one translation per source ID, in any order."""
    expected = Counter(segment.id for segment in source)
    actual = Counter(segment.id for segment in translations)
    return _grade_segments(
        "output_contract",
        {"source_count": len(source), "translation_count": len(translations)},
        (
            segment_id
            for segment_id in dict.fromkeys((*expected, *actual))
            if expected[segment_id] != 1 or actual[segment_id] != 1
        ),
    )


def grade_non_empty(translations: Sequence[TranslatedSegment]) -> GraderResult:
    """G2: reject empty and whitespace-only translations."""
    ids = [segment.id for segment in translations if not segment.translated.strip()]
    return _grade_segments("output_contract", {"empty_count": len(ids)}, ids)


def grade_omission(
    translations: Sequence[TranslatedSegment], config: GraderConfig = GraderConfig()
) -> GraderResult:
    """G3: flag long source segments whose length ratio is low for this chapter."""
    ratios = [
        (
            segment.id,
            len(segment.original),
            Fraction(len(segment.translated), len(segment.original)),
        )
        for segment in translations
        if segment.original
    ]
    chapter_median = median(ratio for _, _, ratio in ratios) if ratios else None
    # Keep the strict boundary exact even when the ratios do not have finite decimals.
    fraction = Fraction(str(config.omission_median_fraction))
    cutoff = chapter_median * fraction if chapter_median is not None else 0
    ids = [
        segment_id
        for segment_id, source_chars, ratio in ratios
        if source_chars > config.omission_source_chars and ratio < cutoff
    ]
    return _grade_segments(
        "content_check",
        {
            "chapter_median_ratio": float(chapter_median) if chapter_median is not None else None,
            "omission_count": len(ids),
        },
        ids,
    )


def _prose_words(source: str, target: str) -> int:
    """Count lowercase words in an English sentence; 0 for code, names and bare titles."""
    if _CODE.search(source) or not _FUNCTION_WORD.search(source):
        return 0
    if _COMMENT_LINE.match(source) and source.split() == target.split():
        return 0
    words = _LOWERCASE_WORD.findall(source)
    return 0 if _TITLE_WORDS.issuperset(words) else len(words)


def grade_untranslated_english(
    translations: Sequence[TranslatedSegment], config: GraderConfig = GraderConfig()
) -> GraderResult:
    """G4: flag English that was not translated.

    A segment fails for a long English run in a low-density target or copied from the
    source, or when an English sentence comes back with almost no Chinese. The second check
    does not depend on other segments, so it also catches a chapter that is bad throughout.
    """
    word = rf"[A-Za-z]{{{config.english_word_min_letters},}}"
    # Look ahead to find overlapping runs of the minimum length.
    english_run = re.compile(
        rf"(?=(?<![A-Za-z0-9_])({word}(?:\s+{word}){{{config.english_run_words - 1}}})"
        r"(?![A-Za-z0-9_]))"
    )
    ids: list[str] = []
    low_density_count = 0
    english_run_count = 0
    untranslated_prose_count = 0
    min_density: float | None = None
    for segment in translations:
        target = segment.translated.strip()
        if not target:
            continue
        cjk = count_cjk(target)
        ascii_letters = sum(char.isascii() and char.isalpha() for char in target)
        density = cjk / max(len(target) - ascii_letters, 1)
        min_density = density if min_density is None else min(min_density, density)
        low_density = density < config.min_cjk_density
        low_density_count += low_density
        prose_words = _prose_words(segment.original, target)
        if (
            prose_words >= config.min_prose_words
            and cjk < prose_words * config.min_cjk_per_prose_word
        ):
            untranslated_prose_count += 1
            ids.append(segment.id)
        target_runs = {" ".join(run.lower().split()) for run in english_run.findall(target)}
        if not target_runs:
            continue
        english_run_count += 1
        source_runs = (
            " ".join(match[1].lower().split()) for match in english_run.finditer(segment.original)
        )
        if low_density or not target_runs.isdisjoint(source_runs):
            ids.append(segment.id)
    return _grade_segments(
        "content_check",
        {
            "min_cjk_density": min_density,
            "low_cjk_density_count": low_density_count,
            "english_run_count": english_run_count,
            "untranslated_prose_count": untranslated_prose_count,
        },
        ids,
    )


def _artifact_references(text: str) -> set[str]:
    return {reference.rstrip(".,;:!?") for reference in _ARTIFACT_REFERENCE.findall(text)}


def grade_format_leakage(translations: Sequence[TranslatedSegment]) -> GraderResult:
    """G5: reject added fences and artifact references, and count added ASCII quotes."""
    ids: list[str] = []
    ascii_double_quote_count = 0
    for segment in translations:
        source = segment.original
        target = segment.translated
        ascii_double_quote_count += max(0, target.count('"') - source.count('"'))
        if target.count("```") > source.count("```") or (
            _artifact_references(target) - _artifact_references(source)
        ):
            ids.append(segment.id)
    return _grade_segments(
        "output_contract",
        {"format_leakage_count": len(ids), "ascii_double_quote_count": ascii_double_quote_count},
        ids,
    )


def grade_term_usage(
    translations: Sequence[TranslatedSegment],
    terms: Iterable[dict[str, object]],
    config: GraderConfig = GraderConfig(),
) -> GraderResult:
    """G6: score each source term once per segment using glossary entries.

    A fixed entry requires its exact suggested translation. Preferred entries
    also accept listed alternatives. An entry without a tier is fixed.
    """
    totals: Counter[str] = Counter()
    hits: Counter[str] = Counter()
    misses: set[str] = set()
    for entry in terms:
        term = str(entry.get("term") or "").strip()
        target = str(entry.get("suggested_translation") or "").strip()
        if not term or not target:
            continue
        words = r"\s+".join(re.escape(word) for word in term.split())
        source_pattern = re.compile(rf"(?<!\w){words}(?!\w)", re.IGNORECASE)
        preferred = entry.get("tier") == "preferred"
        tier = "preferred" if preferred else "fixed"
        options = [target]
        alternatives = entry.get("alternatives")
        if preferred and isinstance(alternatives, list):
            options.extend(
                item.strip() for item in alternatives if isinstance(item, str) and item.strip()
            )
        for segment in translations:
            if not source_pattern.search(segment.original):
                continue
            totals[tier] += 1
            if any(option in segment.translated for option in options):
                hits[tier] += 1
            elif not preferred:
                misses.add(segment.id)

    fixed_rate = hits["fixed"] / totals["fixed"] if totals["fixed"] else None
    preferred_rate = hits["preferred"] / totals["preferred"] if totals["preferred"] else None
    return GraderResult(
        fixed_rate is None or fixed_rate >= config.min_fixed_term_usage,
        "content_check",
        {
            "fixed_term_matches": totals["fixed"],
            "fixed_term_hits": hits["fixed"],
            "fixed_term_usage_rate": fixed_rate,
            "preferred_term_matches": totals["preferred"],
            "preferred_term_hits": hits["preferred"],
            "preferred_term_usage_rate": preferred_rate,
        },
        tuple(dict.fromkeys(segment.id for segment in translations if segment.id in misses)),
    )


def grade_epub_structure(package: EpubPackageModel) -> GraderResult:
    """G7: check package references and record only the error count."""
    errors = validate_package_structure(package).errors
    return GraderResult(not errors, "output_contract", {"structure_error_count": len(errors)})
