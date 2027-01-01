"""The term report after a run: drift on listed terms, and concepts the glossary lacks (issue 126).

Local text rules only. The report never changes the glossary, the prompt or a checkpoint.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from typing import Literal

from ai.core.glossary import TermUsage, measure_term_usage, term_identity, term_pattern
from ai.ports.source import TranslatedSegment

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_MIN_SEGMENTS = 3
_EXAMPLES = 3
_MAX_WORDS = 4
# An index entry up to its first comma, bracket or page: "Humanism, 37", "city-state, Greek, 9".
# A heading with only subentries has no page of its own: "Justice".
_INDEX_HEADING = re.compile(r"\s*([^\s,;:()\d][^,;:()\d]*?)\s*(?:$|[,;:(\d])")
# An index that starts this share of its entries with a capital keeps lower case for subentries.
_CAPITALISED_INDEX = 0.2
# A doctrine and its relatives are one concept: humanism, humanist, humanistic.
_DOCTRINE = re.compile(r"\b([^\W\d_]{3,}is)ms?\b", re.IGNORECASE)
_NOT_DOCTRINES = frozenset(
    "antagonism criticism journalism mechanism metabolism optimism organism pessimism tourism".split()
)
_EDGE_WORDS = frozenset(
    "a among an and as at by for from in index into its of on or see the their to versus vs with".split()
)


@dataclass(frozen=True)
class Concept:
    """A recurring English concept that no glossary entry names."""

    term: str
    found_by: Literal["index", "ending"]
    forms: dict[str, int]
    segment_ids: list[str]


def _concept_pattern(term: str) -> re.Pattern[str]:
    doctrine = _DOCTRINE.fullmatch(term)
    if doctrine is None:
        return term_pattern(term)
    return re.compile(rf"(?<!\w){doctrine[1]}(?:ms?|ts?|tic|tically)(?!\w)", re.IGNORECASE)


def _index_headings(index: Iterable[TranslatedSegment]) -> list[str]:
    entries = [
        entry[1]
        for segment in index
        if (entry := _INDEX_HEADING.match(segment.original)) is not None
    ]
    capitalised = [entry for entry in entries if entry[0].isupper()]
    if len(capitalised) >= _CAPITALISED_INDEX * len(entries):
        entries = capitalised
    headings: list[str] = []
    for entry in entries:
        words = entry.split()
        edges = {words[0].lower(), words[-1].lower()}
        if len(words) <= _MAX_WORDS and len(entry) > 2 and not edges & _EDGE_WORDS:
            headings.append(" ".join(words))
    return headings


def unlisted_concepts(
    terms: Iterable[dict[str, object]],
    body: Sequence[TranslatedSegment],
    index: Sequence[TranslatedSegment],
    rejoined: Mapping[str, str],
) -> list[Concept]:
    """Index headings and -ism words that recur in the body and are in no glossary entry."""
    names = [str(entry.get("term", "")) for entry in terms]
    listed = [(term_identity(name), term_pattern(name)) for name in names if name.strip()]
    # A count comes from the text that shows more, because a wrong join can hide a use.
    texts = {
        segment.id: (segment.original, rejoined.get(segment.id, segment.original))
        for segment in body
    }
    doctrines = {
        word.group().lower()
        for versions in texts.values()
        for text in versions
        for word in _DOCTRINE.finditer(text)
    }
    proposed: list[tuple[str, Literal["index", "ending"]]] = [
        *((heading, "index") for heading in _index_headings(index)),
        *(
            (word, "ending")
            for word in sorted(doctrines)
            if word.removesuffix("s") not in _NOT_DOCTRINES
        ),
    ]
    concepts: dict[tuple[str, ...], Concept] = {}
    for term, found_by in proposed:
        pattern = _concept_pattern(term)
        if any(
            term_identity(term) == known or pattern.fullmatch(known) or written.fullmatch(term)
            for known, written in listed
        ):
            continue
        forms: Counter[str] = Counter()
        segment_ids: list[str] = []
        lower_case = False
        for segment in body:
            found = max(
                ([match.group() for match in pattern.finditer(text)] for text in texts[segment.id]),
                key=len,
            )
            if found:
                segment_ids.append(segment.id)
                forms.update(form.lower() for form in found)
                lower_case = lower_case or any(form[0].islower() for form in found)
        # A heading that is always capitalised is a name, not a concept.
        if len(segment_ids) >= _MIN_SEGMENTS and (lower_case or found_by == "ending"):
            concepts.setdefault(
                tuple(sorted(forms)),
                Concept(term.lower() if lower_case else term, found_by, dict(forms), segment_ids),
            )
    return sorted(concepts.values(), key=lambda item: (-len(item.segment_ids), item.term))


def _passage(
    segment: TranslatedSegment, pattern: re.Pattern[str], rejoined: Mapping[str, str]
) -> dict[str, str]:
    """The source sentences that hold the term, beside the whole translated segment.

    The book's own text is shown, unless only the text with split words joined holds the term.
    """
    for text in (segment.original, rejoined.get(segment.id, "")):
        holding = [part for part in _SENTENCE_END.split(text) if pattern.search(part)]
        if holding:
            break
    return {
        "segment_id": segment.id,
        "source": " … ".join(holding) or segment.original,
        "translation": segment.translated,
    }


def build_term_report(
    terms: Sequence[dict[str, object]],
    translated: Sequence[TranslatedSegment],
    *,
    index_document: str | None = None,
    rejoined: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """The contents of ``term-consistency.json``."""
    rejoined = rejoined or {}
    usage = measure_term_usage(terms, translated, rejoined)
    by_id = {segment.id: segment for segment in translated}
    # SPEC-028 §3.5: only fixed drift is a problem. Without tiers the summary keeps its shape.
    tiered = any(item.tier is not None for item in usage)
    summary: dict[str, int] = {
        "terms": len(usage),
        "inconsistent": sum(not item.consistent for item in usage if item.tier != "preferred"),
    }
    if tiered:
        summary["preferred_varied"] = sum(
            not item.consistent for item in usage if item.tier == "preferred"
        )

    def entry(item: TermUsage) -> dict[str, object]:
        fields = {**asdict(item), "consistent": item.consistent}
        if not tiered:
            fields.pop("tier")
        elif item.tier is None:
            fields["tier"] = "fixed"
        if item.consistent:
            del fields["option_segments"], fields["missing_segments"]
        else:
            pattern = term_pattern(item.term)
            fields["review"] = [
                _passage(by_id[segment_id], pattern, rejoined)
                for segment_id in item.segments_to_review
            ]
        return fields

    body: list[TranslatedSegment] = []
    index: list[TranslatedSegment] = []
    for segment in translated:
        in_index = segment.id.rsplit("::", 1)[0] == index_document
        if in_index:
            index.append(replace(segment, original=rejoined.get(segment.id, segment.original)))
        else:
            body.append(segment)
    return {
        "summary": summary,
        "terms": [entry(item) for item in sorted(usage, key=lambda item: item.consistent)],
        "unlisted_concepts": [
            {
                "term": concept.term,
                "found_by": concept.found_by,
                "segments": len(concept.segment_ids),
                "forms": concept.forms,
                "segment_ids": concept.segment_ids,
                "examples": [
                    _passage(by_id[segment_id], _concept_pattern(concept.term), rejoined)
                    for segment_id in concept.segment_ids[:_EXAMPLES]
                ],
            }
            for concept in unlisted_concepts(terms, body, index, rejoined)
        ],
    }
