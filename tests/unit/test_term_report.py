from __future__ import annotations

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
