"""Positive, negative and boundary cases for offline graders."""

from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from ai.adapters.providers.subscription_cli_provider import PROBE_SAMPLES, probe_problems
from ai.bench.graders import (
    GraderResult,
    grade_alignment,
    grade_epub_structure,
    grade_format_leakage,
    grade_non_empty,
    grade_omission,
    grade_term_usage,
    grade_untranslated_english,
    GraderConfig,
)
from ai.epub_package import EpubPackageModel, ManifestItem
from ai.ports.source import Segment, TranslatedSegment


def test_alignment() -> None:
    source = [Segment("a", "First."), Segment("b", "Second.")]
    a = TranslatedSegment("a", "First.", "第一。")
    b = TranslatedSegment("b", "Second.", "第二。")
    assert grade_alignment(source, [b, a]).passed
    assert grade_alignment(source, [a]).offending_segment_ids == ("b",)
    duplicate = grade_alignment(source, [a, a])
    assert not duplicate.passed
    assert duplicate.metrics == {"source_count": 2, "translation_count": 2}
    assert duplicate.offending_segment_ids == ("a", "b")
    extra = grade_alignment(source, [a, replace(b, id="c")])
    assert extra.offending_segment_ids == ("b", "c")
    assert grade_alignment([], []).passed


def _check_non_empty_cases(grade: Callable[[Sequence[TranslatedSegment]], GraderResult]) -> None:
    assert grade([TranslatedSegment("a", "Yes.", "是。")]).passed
    empty = grade([TranslatedSegment("b", "No.", "\t\n\u3000")])
    assert not empty.passed
    assert empty.failure_class == "output_contract"
    assert empty.metrics == {"empty_count": 1}
    assert empty.offending_segment_ids == ("b",)
    assert grade([TranslatedSegment("c", "Go!", "走")]).passed


def test_non_empty() -> None:
    _check_non_empty_cases(grade_non_empty)


def test_non_empty_self_test_rejects_always_pass_mutant() -> None:
    def always_pass(segments: Sequence[TranslatedSegment]) -> GraderResult:
        return replace(grade_non_empty(segments), passed=True)

    with pytest.raises(AssertionError):
        _check_non_empty_cases(always_pass)


def test_omission() -> None:
    normal = [
        TranslatedSegment("a", "x" * 210, "中" * 210),
        TranslatedSegment("b", "x" * 210, "文" * 210),
    ]
    assert grade_omission(normal).passed
    omitted = TranslatedSegment("c", "x" * 210, "省" * 146)
    result = grade_omission([*normal, omitted])
    assert not result.passed
    assert result.failure_class == "content_check"
    assert result.metrics == {"chapter_median_ratio": 1.0, "omission_count": 1}
    assert result.offending_segment_ids == ("c",)
    assert grade_omission([*normal, replace(omitted, translated="省" * 147)]).passed
    assert grade_omission([*normal, replace(omitted, original="x" * 200)]).passed
    assert grade_omission([*normal, omitted], GraderConfig(omission_median_fraction=0.6)).passed
    assert grade_omission([]).metrics["chapter_median_ratio"] is None


def test_omission_cutoff_is_inclusive_for_repeating_ratios() -> None:
    normal = [TranslatedSegment(label, "x" * 600, "中" * 683) for label in ("a", "b")]
    at_cutoff = TranslatedSegment("c", "x" * 6000, "中" * 4781)
    assert grade_omission([*normal, at_cutoff]).passed
    assert not grade_omission([*normal, replace(at_cutoff, translated="中" * 4780)]).passed


@pytest.mark.parametrize(
    ("text", "passed"),
    [
        ("她把钥匙藏在花盆下面。", True),
        ("hide that brass key", True),  # The last word is too short.
        ("hide this brass key now", True),  # Short words interrupt the run.
        ("NASA uses TCP and UDP.", True),
        ("Go!", True),
        ("這是正常翻譯，附有 hide that brass lantern 作為引用。", True),
        ("甲乙丙 hide that brass lantern!!!", True),  # 3 ideographs / 10 effective chars.
        ("甲乙丙 hide that brass lantern!!!!", False),
        ("hide that brass lantern", False),  # Four words, including two exactly four letters.
    ],
)
def test_untranslated_english(text: str, passed: bool) -> None:
    result = grade_untranslated_english([TranslatedSegment("a", "Dialogue.", text)])
    assert result.passed is passed
    assert result.offending_segment_ids == (() if passed else ("a",))


_PROSE = "The state is a body of law that binds all of its members."


@pytest.mark.parametrize(
    ("source", "target", "passed"),
    [
        (_PROSE, "garbage", False),
        ("The state is a body.", "The state is a body.", False),  # No long English run.
        ("The state acts; its members obey (see https://example.org/a).", "garbage", False),
        (_PROSE, "国家", False),  # Cut off, but dense Chinese.
        (_PROSE, "国家是约束其全体成员的法律共同体。", True),
        ("He was a man of few words.", "他寡言少语。", True),
        ("Introduction", "Introduction", True),
        ("Rawls, A Theory of Justice", "Rawls, A Theory of Justice", True),
        ("import numpy as np", "import numpy as np", True),
        ("size = 1  # the size of a page", "size = 1  # the size of a page", True),
        ("Call close() to end the session.", "Call close() to end the session.", True),
        ("The garden gate is open.", "garbage", False),
        ("There is a gap.", "门", False),  # Four words, with "a".
        ("The Lion, the Witch and the Wardrobe", "The Lion, the Witch and the Wardrobe", True),
        ("for a in items:", "for a in items:", True),
        ("if value is not None:", "if value is not None:", True),
        ("if a is not None and b is not None:", "if a is not None and b is not None:", True),
        ("if a < limit:", "if a < limit:", True),
        ("if value is None: return", "if value is None: return", True),
        ("If the state is free:", "garbage", False),
        ("Go to the House of Commons.", "garbage", False),
        ("The law binds all of us\nif it is true.", "garbage", False),
        ("Call close() to end the session.", "garbage", False),
        ("size = 1  # the size of a page", "size = 1  # 一页的大小", True),
        ("size = 1  # the size of a page", "size = 1", False),  # Comment lost.
        ("* The size of this page.", "* The size of this page.", True),  # Block comment.
        ("* The size of this page.", "*", False),
    ],
)
def test_untranslated_prose(source: str, target: str, passed: bool) -> None:
    result = grade_untranslated_english([TranslatedSegment("a", source, target)])
    assert result.passed is passed
    assert result.metrics["untranslated_prose_count"] == (not passed)


def test_untranslated_prose_catches_a_chapter_that_is_cut_short_throughout() -> None:
    full = "国家是约束其全体成员的法律共同体。"
    segments = [TranslatedSegment(str(index), _PROSE, full[:3]) for index in range(3)]
    assert grade_omission(segments).passed  # Each segment is normal for this chapter.
    assert grade_untranslated_english(segments).offending_segment_ids == ("0", "1", "2")


def test_untranslated_english_rejects_half_translated_segment() -> None:
    copied = (
        "The second sentence was never translated because the model stopped early before finishing."
    )
    source = (
        "The core question of the history of political thought is how to understand the relation "
        f"between community and individual. {copied}"
    )
    result = grade_untranslated_english(
        [
            TranslatedSegment(
                "a", source, f"政治思想史的核心问题在于如何理解共同体与个人的关系。 {copied}"
            )
        ]
    )
    assert not result.passed
    assert result.metrics["low_cjk_density_count"] == 0
    assert result.offending_segment_ids == ("a",)


def test_untranslated_english_finds_copied_words_inside_a_longer_run() -> None:
    segment = TranslatedSegment(
        "a",
        "The model stopped early before.",
        "译文内容。 Maybe MODEL\tSTOPPED\nEARLY  BEFORE editing.",
    )
    result = grade_untranslated_english([segment])
    assert result.offending_segment_ids == ("a",)
    assert grade_untranslated_english([segment], GraderConfig(english_run_words=5)).passed
    assert grade_untranslated_english(
        [replace(segment, original="Premodel stopped early before.")]
    ).passed


def test_untranslated_english_allows_short_book_title() -> None:
    segment = TranslatedSegment(
        "a", "She read Silent Spring yesterday.", "她昨天读了《Silent Spring》。"
    )
    assert grade_untranslated_english([segment]).passed


@pytest.mark.parametrize(
    ("text", "leaks"),
    [
        ("這是普通譯文。", False),
        ("請執行 `print(x)`。", False),
        ("請看 https://example.org/a。", False),
        ("```python\nprint(x)\n```", True),
        ("檔案在 file:///tmp/output", True),
        ("請看 antigravity-cli/brain/output", True),
        ("FILE:///tmp/output", False),
    ],
)
def test_format_leakage_matches_probe(text: str, leaks: bool) -> None:
    result = grade_format_leakage([TranslatedSegment("a", "Example.", text)])
    assert result.passed is not leaks
    assert result.offending_segment_ids == (("a",) if leaks else ())
    assert probe_problems([text, *PROBE_SAMPLES[1:]], expect_chinese=False) == (
        ["segment 1 contains a fence or artifact link"] if leaks else []
    )


def test_format_leakage_allows_only_as_many_fences_as_the_source() -> None:
    code = "```python\nprint(x)\n```"
    segment = TranslatedSegment("a", f"Example:\n{code}", f"示例：\n{code}")
    assert grade_format_leakage([segment]).passed
    extra_fence = replace(segment, translated=f"{segment.translated}\n```")
    assert grade_format_leakage([extra_fence]).offending_segment_ids == ("a",)


@pytest.mark.parametrize("prefix", ["file:///tmp/", "antigravity-cli/brain/"])
def test_format_leakage_compares_artifact_references_with_source(prefix: str) -> None:
    segment = TranslatedSegment("a", f"See {prefix}output.", f"请看 {prefix}output。")
    assert grade_format_leakage([segment]).passed
    new_reference = replace(segment, translated=f"请看 {prefix}output2。")
    assert grade_format_leakage([new_reference]).offending_segment_ids == ("a",)


def test_format_leakage_records_extra_ascii_double_quotes_per_segment() -> None:
    result = grade_format_leakage(
        [
            TranslatedSegment("a", 'Use "names".', '使用 "名字" 和 "姓氏"。'),
            TranslatedSegment("b", 'Say "here".', "说“这里”。"),
            TranslatedSegment("c", "Say hello.", '说"你好"。'),
        ]
    )
    assert result.passed
    assert result.metrics == {"format_leakage_count": 0, "ascii_double_quote_count": 4}


def test_probe_preserves_language_and_format_diagnostics() -> None:
    assert probe_problems(["\t", "```English", "中文"], expect_chinese=True) == [
        "segment 1 empty",
        "segment 2 not translated into Chinese",
        "segment 2 contains a fence or artifact link",
    ]
    with pytest.raises(ValueError):
        probe_problems(["中文"], expect_chinese=True)


def test_term_usage() -> None:
    terms = [
        {"term": "steady state", "suggested_translation": "穩態"},
        {
            "term": "loop",
            "suggested_translation": "循環",
            "tier": "preferred",
            "alternatives": ["迴圈"],
        },
    ]
    a = TranslatedSegment("a", "STEADY\nSTATE loop.", "穩態迴圈。")
    b = TranslatedSegment("b", "The steady state loop.", "平衡運轉。")
    assert grade_term_usage([a], terms).passed
    result = grade_term_usage([a, b], terms)
    assert not result.passed
    assert result.offending_segment_ids == ("b",)
    assert result.metrics == {
        "fixed_term_matches": 2,
        "fixed_term_hits": 1,
        "fixed_term_usage_rate": 0.5,
        "preferred_term_matches": 2,
        "preferred_term_hits": 1,
        "preferred_term_usage_rate": 0.5,
    }
    assert grade_term_usage([a, b], terms, GraderConfig(min_fixed_term_usage=0.5)).passed
    preferred_only = grade_term_usage([replace(b, original="loop")], terms)
    assert preferred_only.passed
    assert preferred_only.offending_segment_ids == ()
    assert preferred_only.metrics["fixed_term_usage_rate"] is None
    assert preferred_only.metrics["preferred_term_usage_rate"] == 0
    no_matches = grade_term_usage([replace(a, original="unsteady states, loops")], terms)
    assert no_matches.metrics["preferred_term_usage_rate"] is None


def test_fixed_term_requires_full_suggested_translation() -> None:
    terms = [
        {
            "term": "client-server",
            "suggested_translation": "客戶端/伺服器",
            "tier": "fixed",
            "alternatives": ["主從式"],
        },
    ]
    partial = TranslatedSegment("a", "client-server", "客戶端（主從式）")
    assert not grade_term_usage([partial], terms).passed
    assert grade_term_usage([replace(partial, translated="客戶端/伺服器")], terms).passed


def test_epub_structure() -> None:
    chapter = ManifestItem("ch1", "chapter.xhtml", "application/xhtml+xml")
    package = EpubPackageModel(
        Path("unused.epub"), "package.opf", None, ["ch1"], {"ch1": chapter}, None
    )
    assert grade_epub_structure(package).passed
    bad = grade_epub_structure(replace(package, spine_itemrefs=["unknown"], toc_item_id="missing"))
    assert not bad.passed
    assert bad.failure_class == "output_contract"
    assert bad.metrics == {"structure_error_count": 2}
    assert bad.offending_segment_ids == ()
    assert grade_epub_structure(replace(package, cover_item_id=chapter.href)).passed
