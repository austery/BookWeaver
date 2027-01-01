"""Find damage from scanning or conversion in the English source (issue 130).

It only reports. The text that the model and the checkpoint see stays as it is, because a repair
would change the source of saved segments. ``rejoined`` is for reading and for matching terms.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from functools import cached_property

# "[26 notes]" and "[page 26]". A bare "[26]" can be a citation, so it is left alone.
_PAGE_MARKER = re.compile(r"\[\s*(?:\d+\s+notes?|(?:page|pg\.?|p\.)\s*\d+)\s*\]", re.IGNORECASE)
_WORD = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)*")
_CUT = re.compile(r"-?\s+")
_MIN_JOINED = 6
_RARE = 2
# English writes these both ways with different meanings (every day, everyday).
_COMPOUND_FIRST = {"any", "every", "no", "some"}


@dataclass(frozen=True)
class SourceFault:
    segment_id: str
    found: str
    start: int
    end: int
    joined: str


@dataclass(frozen=True)
class SourceCheck:
    split_words: list[SourceFault]
    page_markers: list[SourceFault]

    @cached_property
    def segment_ids(self) -> set[str]:
        return {fault.segment_id for fault in (*self.split_words, *self.page_markers)}

    def rejoined(self, segment_id: str, text: str) -> str:
        """The segment with split words joined and page markers removed."""
        faults = [
            fault
            for fault in (*self.split_words, *self.page_markers)
            if fault.segment_id == segment_id
        ]
        kept: list[str] = []
        done = 0
        for fault in sorted(faults, key=lambda item: item.start):
            if fault.start < done:
                continue  # a marker inside a split word went with it
            kept += [text[done : fault.start], fault.joined]
            done = fault.end
        return "".join([*kept, text[done:]])


def _bare(word: str) -> str:
    """The form to look up: lower case, without a possessive ending."""
    return re.sub(r"['’]s$", "", word.lower())


def _neighbours(text: str) -> Iterator[tuple[re.Match[str], re.Match[str]]]:
    """Adjacent words with only a space, a hyphen and a space, or a page marker between them."""
    # Blanked, not removed, so that positions still fit the text.
    unmarked = _PAGE_MARKER.sub(lambda marker: " " * len(marker.group()), text)
    words = list(_WORD.finditer(unmarked))
    for first, second in zip(words, words[1:], strict=False):
        if _CUT.fullmatch(unmarked, first.end(), second.start()):
            yield first, second


def _could_join(first: str, second: str, whole: Counter[str]) -> bool:
    joined = first + second
    return (
        len(first) >= 2
        and len(joined) >= _MIN_JOINED
        and first.lower() not in _COMPOUND_FIRST
        # A capital starts a new name, except in a line of capitals.
        and (second.islower() or (first.isupper() and second.isupper()))
        and whole[_bare(joined)] > 0
    )


def check_source(segments: Iterable[tuple[str, str]]) -> SourceCheck:
    """Find split words and page markers in (segment ID, text) pairs.

    Two neighbours are one split word when the joined form stands elsewhere in the book and one
    of them is hardly a word of its own here: it is rare, or nearly always next to the other
    half of some word. The count is a lower bound: a word that is split everywhere it occurs is
    missed, and so is one cut after its first letter.
    """
    texts = list(segments)
    known = Counter(word.group().lower() for _, text in texts for word in _WORD.finditer(text))
    whole: Counter[str] = Counter()
    for word, count in known.items():
        whole[_bare(word)] += count
    pieces: Counter[str] = Counter()
    candidates: list[tuple[str, str, re.Match[str], re.Match[str]]] = []
    for segment_id, text in texts:
        for first, second in _neighbours(text):
            if _could_join(first.group(), second.group(), whole):
                pieces.update((first.group().lower(), second.group().lower()))
                candidates.append((segment_id, text, first, second))

    def is_fragment(word: str) -> bool:
        return known[word] <= _RARE or pieces[word] >= 0.8 * known[word]

    split_words: list[SourceFault] = []
    for segment_id, text, first, second in candidates:
        if not (is_fragment(first.group().lower()) or is_fragment(second.group().lower())):
            continue
        previous = split_words[-1] if split_words else None
        if previous and previous.segment_id == segment_id and previous.end > first.start():
            continue
        start, end = first.start(), second.end()
        split_words.append(
            SourceFault(segment_id, text[start:end], start, end, first.group() + second.group())
        )
    page_markers = [
        SourceFault(segment_id, marker.group(), marker.start(), marker.end(), "")
        for segment_id, text in texts
        for marker in _PAGE_MARKER.finditer(text)
    ]
    return SourceCheck(split_words, page_markers)


def source_report(check: SourceCheck) -> dict[str, object]:
    """The contents of ``source-check.json``."""
    return {
        "summary": {
            "split_words": len(check.split_words),
            "page_markers": len(check.page_markers),
            "segments": len(check.segment_ids),
        },
        "split_words": [
            {"segment_id": fault.segment_id, "found": fault.found, "joined": fault.joined}
            for fault in check.split_words
        ],
        "page_markers": [
            {"segment_id": fault.segment_id, "found": fault.found} for fault in check.page_markers
        ],
    }
