"""Glossary domain primitives shared by extraction and injection paths."""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, cast

from ai.core.model_json import parse_json_reply
from ai.ports.source import TranslatedSegment

_PRIORITY_ORDER = {"critical": 0, "high": 1, "medium": 2}
# SPEC-028 §3.5: a term without a tier is fixed. A glossary with no tier anywhere renders exactly
# as it did before tiers existed, because the block feeds every saved book's prompt hash.
TermTier = Literal["fixed", "preferred"]
_TIERS: tuple[TermTier, ...] = ("fixed", "preferred")
_FIXED_HEADING = "【关键术语约束】以下术语必须严格遵守标准译法："
_PREFERRED_HEADING = (
    "【建议术语】以下译法一般情况下采用；如果某句的语境需要，"
    "可以改用更贴切、更通顺的译法，但不得改变原意："
)
# A slash can mark alternatives (疏离 / 隔阂) or belong to one translation (客户端/服务器架构).
_SLASH = re.compile(r"\s*[/／]\s*")


@dataclass(frozen=True)
class GlossaryManager:
    """Validated glossary model with formatting behavior."""

    terms: list[dict[str, object]]

    @classmethod
    def from_json_file(cls, glossary_path: Path) -> "GlossaryManager":
        data = _load_glossary_json_file(glossary_path)
        return cls.from_dict(data, source=str(glossary_path))

    @classmethod
    def from_dict(cls, data: dict[str, object], *, source: str = "glossary") -> "GlossaryManager":
        terms = _validate_glossary_payload(data, source=source)
        sorted_terms = sorted(terms, key=lambda t: _priority_rank(t.get("priority")))
        return cls(terms=sorted_terms)

    def format_block(self, min_priority: str | None = None) -> str:
        terms = self.terms
        if min_priority is not None:
            cutoff = _priority_rank(min_priority)
            terms = [term for term in terms if _priority_rank(term.get("priority")) <= cutoff]
        if not terms:
            return ""

        fixed = [term for term in terms if term.get("tier") != "preferred"]
        preferred = [term for term in terms if term.get("tier") == "preferred"]
        blocks: list[str] = []
        if fixed:
            blocks.append("\n".join([_FIXED_HEADING, *(_term_line(term) for term in fixed)]))
        if preferred:
            lines = [_term_line(term, with_alternatives=True) for term in preferred]
            blocks.append("\n".join([_PREFERRED_HEADING, *lines]))
        return "\n\n".join(blocks)


def _term_line(entry: dict[str, object], *, with_alternatives: bool = False) -> str:
    line = f"  • {entry.get('term', '')} → {entry.get('suggested_translation', '')}"
    if with_alternatives:
        alternatives = _alternatives(entry)
        if alternatives:
            line += f"（也可：{'、'.join(alternatives)}）"
    negative = str(entry.get("negative_constraint", "") or "")
    if negative:
        line += f"（{negative}）"
    return line


def _alternatives(entry: dict[str, object]) -> list[str]:
    listed = entry.get("alternatives")
    if not isinstance(listed, list):
        return []
    return [item.strip() for item in listed if isinstance(item, str) and item.strip()]


_LEADING_ARTICLE = re.compile(r"^(?:the|a|an)\s+")


def is_usable_term(entry: object) -> bool:
    """Whether a glossary entry can constrain a translation: a term and its rendering.

    Every source of terms shares this test and keeps its own policy: extraction drops the
    entry, a Term Panel refuses the nomination, and a supplied file is only warned about.
    """
    return isinstance(entry, Mapping) and all(
        isinstance(value, str) and value.strip()
        for value in (entry.get("term"), entry.get("suggested_translation"))
    )


def _tells_terms_apart(char: str) -> bool:
    return (
        char.isalnum()
        or char.isspace()
        or char in "#^"
        or unicodedata.category(char) in {"Sm", "Mn", "Mc", "Me"}
    )


def term_identity(term: str) -> str:
    """The key under which two entries are the same term (SPEC-028 §3.3).

    Lower case, hyphens as spaces, punctuation and a leading article removed. ``#``, ``^``, math
    signs and combining marks stay, so C, C++ and C# differ, and so do O(n) and O(√n). A term
    of punctuation alone is its own key.
    """
    composed = unicodedata.normalize("NFC", term).lower().replace("-", " ")
    cleaned = "".join(char for char in composed if _tells_terms_apart(char))
    key = _LEADING_ARTICLE.sub("", " ".join(cleaned.split()))
    return key or term.strip().lower()


def usable_terms(entries: Iterable[object]) -> list[dict[str, object]]:
    """The usable entries, keeping the first of those that name the same term."""
    kept: dict[str, dict[str, object]] = {}
    for entry in entries:
        if isinstance(entry, dict) and is_usable_term(entry):
            kept.setdefault(term_identity(str(entry["term"])), entry)
    return list(kept.values())


def term_pattern(term: str) -> re.Pattern[str]:
    """Where a term occurs in source text, for sentence selection and the usage report alike.

    Case-insensitive, optional plural ending, so a very short term can match another word
    (US and "uses"). The term matches as it is written, and also
    without its parenthesised part and with its words joined by spaces or hyphens.
    """
    written = [r"\s+".join(re.escape(word) for word in term.split())]
    words = [word for word in re.split(r"[\s/-]+", re.sub(r"\(.*?\)", "", term)) if word]
    if words:
        written.append(r"[\s-]+".join(re.escape(word) for word in words))
    return re.compile(rf"(?<!\w)(?:{'|'.join(written)})(?:s|es)?(?!\w)", re.IGNORECASE)


@dataclass(frozen=True)
class TermUsage:
    """How one glossary term was translated across the segments that contain it."""

    term: str
    translation: str
    segments: int
    option_counts: dict[str, int]
    missing: int
    tier: TermTier | None = None
    # The segments behind the counts: per translation used, and those with none of them.
    option_segments: dict[str, list[str]] = field(default_factory=dict)
    missing_segments: list[str] = field(default_factory=list)

    @property
    def consistent(self) -> bool:
        used = sum(1 for count in self.option_counts.values() if count)
        return self.missing == 0 and used <= 1

    @property
    def segments_to_review(self) -> list[str]:
        """Segments without a listed translation, then those that leave the most used one."""
        if self.consistent:
            return []
        # A translation that is only a slash leaves no option to count.
        usual = max(self.option_counts, key=self.option_counts.__getitem__, default=None)
        varied = [
            segment_id
            for option, segment_ids in self.option_segments.items()
            if option != usual
            for segment_id in segment_ids
        ]
        return list(dict.fromkeys([*self.missing_segments, *varied]))


def terms_with_a_slash(data: dict[str, object]) -> list[str]:
    """Terms whose translation may offer a choice.

    Only a person or a judge can tell alternatives from one translation, and a wrong cut would
    constrain the whole book. So this names the terms and never changes them.
    """
    raw_terms = data.get("critical_terminology")
    if not isinstance(raw_terms, list):
        return []
    flagged: list[str] = []
    for entry in raw_terms:
        translation = entry.get("suggested_translation") if isinstance(entry, dict) else None
        if isinstance(translation, str) and _SLASH.search(translation):
            flagged.append(str(entry.get("term", "")))
    return flagged


def measure_term_usage(
    terms: Iterable[dict[str, object]],
    translated: Iterable[TranslatedSegment],
    rejoined: Mapping[str, str] | None = None,
) -> list[TermUsage]:
    """Count the translations used for each term across the translated segments.

    ``rejoined`` holds the text of segments whose split words were joined. A term counts when it
    stands in either text, because a wrong join must not hide a segment.

    This is a signal, not a verdict: a sound rewording counts as missing, and a
    part of a compound translation can count as another option.
    """
    segments = list(translated)
    joined = rejoined or {}
    entries = list(terms)
    # In a tiered glossary a term without a tier is fixed (SPEC-028 §3.5); an untiered glossary
    # keeps the old counting, where alternatives are acceptable choices.
    tiered = any("tier" in entry for entry in entries)
    usage: list[TermUsage] = []
    for entry in entries:
        if not is_usable_term(entry):
            continue
        term = str(entry["term"]).strip()
        translation = str(entry["suggested_translation"]).strip()
        pattern = term_pattern(term)
        matched = [
            segment
            for segment in segments
            if pattern.search(segment.original) or pattern.search(joined.get(segment.id, ""))
        ]
        tier = entry.get("tier")
        fixed = tier == "fixed" or (tiered and tier is None)
        # A fixed term must use its own translation; its alternatives then count as missing.
        alternatives = [] if fixed else _alternatives(entry)
        parts = [part for part in [*_SLASH.split(translation), *alternatives] if part]
        # The whole translation and the longest part first, so that a part found only inside
        # a longer one is not counted as a second translation.
        ordered = sorted({translation, *parts}, key=len, reverse=True)
        counts = dict.fromkeys(parts, 0)
        used: dict[str, list[str]] = {}
        missing: list[str] = []
        for segment in matched:
            remaining = segment.translated
            found = False
            for option in ordered:
                if option in remaining:
                    counts[option] = counts.get(option, 0) + 1
                    used.setdefault(option, []).append(segment.id)
                    remaining = remaining.replace(option, "")
                    found = True
            if not found:
                missing.append(segment.id)
        usage.append(
            TermUsage(
                term,
                translation,
                len(matched),
                counts,
                len(missing),
                cast(TermTier, tier) if tier in _TIERS else None,
                used,
                missing,
            )
        )
    return usage


def validate_model_output(raw_output: str) -> dict[str, object]:
    """Validate model extraction output as glossary JSON payload."""
    try:
        data = parse_json_reply(raw_output)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Model output is not valid JSON: {exc}\nRaw output:\n{raw_output[:200]}"
        ) from exc

    if not isinstance(data, dict):
        raise ValueError("Model output must be a JSON object")
    if "critical_terminology" not in data:
        raise ValueError(
            f"model output missing 'critical_terminology' key. Got keys: {list(data.keys())}"
        )
    return data


def _validate_glossary_payload(data: dict[str, object], *, source: str) -> list[dict[str, object]]:
    if "critical_terminology" not in data:
        raise ValueError(
            f"{source} missing 'critical_terminology' key. Got keys: {list(data.keys())}"
        )

    raw_terms = data["critical_terminology"]
    if not isinstance(raw_terms, list):
        raise ValueError(f"{source} 'critical_terminology' must be a list")

    terms: list[dict[str, object]] = []
    for index, entry in enumerate(raw_terms):
        if not isinstance(entry, dict):
            raise ValueError(
                f"{source} critical_terminology[{index}] must be an object, got {type(entry).__name__}"
            )
        if "tier" in entry and entry["tier"] not in _TIERS:
            raise ValueError(
                f"{source} critical_terminology[{index}] has tier {entry['tier']!r}; "
                f"use one of {', '.join(_TIERS)}"
            )
        terms.append(entry)
    return terms


def _priority_rank(value: object) -> int:
    if isinstance(value, str):
        return _PRIORITY_ORDER.get(value, 2)
    return 2


def _load_glossary_json_file(glossary_path: Path) -> dict[str, object]:
    if not glossary_path.exists():
        raise FileNotFoundError(f"Glossary file not found: {glossary_path}")

    raw = glossary_path.read_text(encoding="utf-8")
    try:
        loaded = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid glossary JSON at {glossary_path}: {exc}") from exc

    if not isinstance(loaded, dict):
        raise ValueError(f"Invalid glossary JSON at {glossary_path}: root must be an object")

    return loaded
