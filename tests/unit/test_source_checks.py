from __future__ import annotations

import pytest

from ai.core.source_checks import check_source, source_report


def _found(*texts: str) -> list[tuple[str, str]]:
    check = check_source((f"s{i}", text) for i, text in enumerate(texts))
    return [(fault.found, fault.joined) for fault in check.split_words]


def test_a_split_word_is_found_when_its_whole_form_stands_elsewhere() -> None:
    assert _found("Renaissance human ism grew.", "On humanism.") == [("human ism", "humanism")]


@pytest.mark.parametrize(
    "text",
    [
        "They went in to dinner, and some times were hard.",  # two words of their own
        "It happens every day.",
        "The van Gogh show.",
        "A human, ism or not.",  # punctuation between them
    ],
)
def test_words_that_belong_apart_are_left_alone(text: str) -> None:
    others = ["into", "sometimes", "everyday", "vangogh", "humanism"]
    usual = ["in to some times in to some times every day"]
    assert _found(text, *others, *usual) == []


def test_a_frequent_piece_is_a_fragment_only_when_it_rarely_stands_alone() -> None:
    cuts = ["tradi tion and tradi tion", "posi tion and posi tion"]
    assert len(_found(*cuts, "tradition position")) == 4
    alone = "tion, tradi, posi, " * 30
    assert _found(*cuts, "tradition position", alone) == []


def test_a_word_cut_by_a_hyphen_or_around_a_page_marker_is_found() -> None:
    assert _found("He was engulf- ing it.", "He repu [41 notes] diated it.", "engulfing repudiated")
    check = check_source([("a", "He repu [41 notes] diated it."), ("b", "repudiated")])
    assert check.rejoined("a", "He repu [41 notes] diated it.") == "He repudiated it."


def test_a_possessive_matches_the_plain_word() -> None:
    assert _found("His moth er's house.", "A mother.") == [("moth er's", "mother's")]
    assert _found("Under Len in's rule.", "Lenin spoke in it, in all.") == [("Len in's", "Lenin's")]


def test_page_markers_are_found_and_citations_are_not() -> None:
    texts = ["[26 notes] Men are", "as shown [26] and word1", "see [page 9]", "items[0] is"]
    check = check_source((f"s{i}", text) for i, text in enumerate(texts))

    assert [(fault.segment_id, fault.found) for fault in check.page_markers] == [
        ("s0", "[26 notes]"),
        ("s2", "[page 9]"),
    ]


def test_the_report_names_the_segments_and_counts_each_once() -> None:
    check = check_source([("a", "[1 notes] human ism"), ("b", "humanism")])

    assert source_report(check) == {
        "summary": {"split_words": 1, "page_markers": 1, "segments": 1},
        "split_words": [{"segment_id": "a", "found": "human ism", "joined": "humanism"}],
        "page_markers": [{"segment_id": "a", "found": "[1 notes]"}],
    }
