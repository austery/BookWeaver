from __future__ import annotations

import pytest

from ai.core.term_report import build_term_report
from ai.ports.source import TranslatedSegment


def _segments(document: str, *pairs: tuple[str, str]) -> list[TranslatedSegment]:
    return [TranslatedSegment(f"{document}::{i}", *pair) for i, pair in enumerate(pairs)]


def test_an_inconsistent_term_names_its_segments_beside_both_texts() -> None:
    terms: list[dict[str, object]] = [
        {"term": "alienation", "suggested_translation": "异化", "alternatives": ["疏离"]},
        {"term": "unity", "suggested_translation": "统一"},
    ]
    segments = _segments(
        "c1",
        ("Alienation grows.", "异化加深。"),
        ("More alienation.", "更多异化。"),
        ("First. His alienation ends. Last.", "他的疏离结束了。"),
        ("No alienation, but unity.", "没有隔膜，而是统一。"),
    )

    report = build_term_report(terms, segments)

    drifted, sound = report["terms"]
    assert drifted["option_segments"] == {"异化": ["c1::0", "c1::1"], "疏离": ["c1::2"]}
    assert drifted["missing_segments"] == ["c1::3"]
    assert drifted["review"] == [
        {
            "segment_id": "c1::3",
            "source": "No alienation, but unity.",
            "translation": "没有隔膜，而是统一。",
        },
        {
            "segment_id": "c1::2",
            "source": "His alienation ends.",
            "translation": "他的疏离结束了。",
        },
    ]
    assert sound["consistent"] and "review" not in sound and "missing_segments" not in sound


def test_a_recurring_doctrine_is_listed_with_its_related_forms() -> None:
    segments = _segments(
        "c1", ("Humanism rose.", "人道主义"), ("humanistic art", "人文"), ("a humanist", "人文")
    )

    concept = build_term_report([], segments)["unlisted_concepts"][0]

    assert (concept["term"], concept["segments"]) == ("humanism", 3)
    assert concept["forms"] == {"humanism": 1, "humanistic": 1, "humanist": 1}
    assert concept["segment_ids"] == ["c1::0", "c1::1", "c1::2"]
    assert concept["examples"][0]["translation"] == "人道主义"


def test_index_headings_count_only_where_they_recur_in_the_body() -> None:
    body = _segments(
        "c1", *[("The social contract binds Plato.", "契约")] * 3, ("a rare word", "x")
    )
    index = _segments(
        "ix",
        ("Social contract, 4, 9", ""),
        ("Plato, 7", ""),
        ("Rare word, 9", ""),
        ("of man, 3", ""),
    )

    report = build_term_report([], [*body, *index], index_document="ix")

    found = [(item["term"], item["segments"]) for item in report["unlisted_concepts"]]
    assert found == [("social contract", 3)]  # Plato is a name, and the index itself never counts


def test_a_concept_in_the_glossary_is_not_listed() -> None:
    body = _segments("c1", *[("humanism and the humanists", "人文主义")] * 3)
    terms: list[dict[str, object]] = [{"term": "Humanist", "suggested_translation": "人文主义者"}]

    assert build_term_report(terms, body)["unlisted_concepts"] == []


def test_subentries_are_skipped_when_the_index_capitalises_its_headings() -> None:
    body = _segments("c1", *[("Real justice is a mixed good; each dispatcher waits.", "正义")] * 3)
    capitalised = _segments("ix", ("Justice", ""), ("mixed, 9", ""))
    lower = _segments("ix", ("dispatcher, 9", ""), ("mixed, 9", ""))

    def listed(index: list[TranslatedSegment]) -> list[str]:
        report = build_term_report([], [*body, *index], index_document="ix")
        return [item["term"] for item in report["unlisted_concepts"]]

    assert listed(capitalised) == ["justice"]
    assert listed(lower) == ["dispatcher", "mixed"]


def test_an_everyday_word_in_ism_is_not_a_doctrine() -> None:
    body = _segments("c1", *[("The mechanism works.", "机制")] * 3)

    assert build_term_report([], body)["unlisted_concepts"] == []


def test_a_wrong_join_does_not_hide_a_missing_translation() -> None:
    terms: list[dict[str, object]] = [{"term": "white space", "suggested_translation": "空白"}]
    segments = _segments("c1", ("Use white space.", "留些地方。"), ("Hum an white space.", "空白"))

    report = build_term_report(
        terms, segments, rejoined={"c1::0": "Use whitespace.", "c1::1": "Human white space."}
    )

    assert report["terms"][0]["missing_segments"] == ["c1::0"]
    assert report["terms"][0]["review"][0]["source"] == "Use white space."


def test_a_term_that_only_the_joined_text_holds_is_measured() -> None:
    terms: list[dict[str, object]] = [{"term": "humanism", "suggested_translation": "人文主义"}]

    report = build_term_report(
        terms, _segments("c1", ("On human ism.", "论人道主义")), rejoined={"c1::0": "On humanism."}
    )

    assert report["terms"][0]["review"] == [
        {"segment_id": "c1::0", "source": "On humanism.", "translation": "论人道主义"}
    ]


@pytest.mark.parametrize(
    "listed,heading",
    [
        ("data structure", "Data structures"),
        ("women's rights", "Women's rights"),
        ("application programming interface (API)", "Application programming interfaces"),
        ("input/output", "Input-output"),
    ],
)
def test_a_listed_term_is_recognised_in_its_index_form(listed: str, heading: str) -> None:
    body = _segments("c1", *[(f"On {heading.lower()} now.", "译文")] * 3)
    index = _segments("ix", (f"{heading}, 9", ""), (" 123", ""), ("Index", ""))
    terms: list[dict[str, object]] = [{"term": listed, "suggested_translation": "译名"}]

    assert build_term_report(terms, [*body, *index], index_document="ix")["unlisted_concepts"] == []


def test_a_wrong_join_does_not_hide_a_concept() -> None:
    body = _segments("c1", *[("Good public health care.", "译文")] * 3)
    index = _segments("ix", ("Public health, 9", ""))
    joined = {"c1::0": "Good public healthcare."}

    report = build_term_report([], [*body, *index], index_document="ix", rejoined=joined)

    assert report["unlisted_concepts"][0]["forms"] == {"public health": 3}


def test_a_translation_that_is_only_a_slash_does_not_lose_the_report() -> None:
    terms: list[dict[str, object]] = [{"term": "unity", "suggested_translation": "/"}]

    report = build_term_report(terms, _segments("c1", ("Unity.", "统一")))

    assert report["terms"][0]["missing_segments"] == ["c1::0"]
