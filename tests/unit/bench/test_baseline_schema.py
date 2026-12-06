"""Enforce the metrics-only boundary of checked-in benchmark evidence."""

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from ai.bench.failures import BudgetExhaustedError, attribute_failures
from ai.bench.graders import (
    grade_alignment,
    grade_epub_structure,
    grade_format_leakage,
    grade_non_empty,
    grade_omission,
    grade_term_usage,
    grade_untranslated_english,
)
from ai.epub_package import EpubPackageModel, ManifestItem
from ai.ports.source import Segment, TranslatedSegment

_SCHEMA_PATH = Path(__file__).resolve().parents[3] / "config/schemas/bench-baseline.schema.json"


@pytest.fixture
def validator() -> Draft202012Validator:
    schema = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)


@pytest.fixture
def baseline() -> dict:
    source = Segment("a", "The book.")
    translation = TranslatedSegment("a", source.text, "這本書。")
    translations = [translation]
    chapter = ManifestItem("ch1", "chapter.xhtml", "application/xhtml+xml")
    package = EpubPackageModel(
        Path("unused.epub"), "package.opf", None, ["ch1"], {"ch1": chapter}, None
    )
    grades = [
        grade_alignment([source], translations),
        grade_non_empty(translations),
        grade_omission(translations),
        grade_untranslated_english(translations),
        grade_format_leakage(translations),
        grade_term_usage(translations, []),
        grade_epub_structure(package),
    ]
    failures = attribute_failures([TimeoutError()], terminal=BudgetExhaustedError())
    return {
        "date": "2026-12-06",
        "git_commit": "a" * 40,
        "plan_sha256": "b" * 64,
        "runtime": {"id": "claude-code", "version": "2.1.311"},
        "model": {"id": "claude-sonnet-5-5", "effort": "low"},
        "prompt_sha256": "c" * 64,
        "glossary_sha256": "d" * 64,
        "segmenter_version": "epub-leaf-block-v4",
        "profile": "production",
        "repeat": 3,
        "order": "alternate",
        "suite_id": "chapter-standard-v1",
        "chapters": [
            {
                "chapter_id": "chapter-1",
                "pass@1": True,
                "pass^k": False,
                "failure_classes": list(failures.contributing_classes),
                "metrics": {key: value for grade in grades for key, value in grade.metrics.items()},
                "private_evidence_path": f"runs/{'e' * 32}/chapter-1.json",
            }
        ],
    }


def test_baseline_accepts_grader_metrics_and_ordered_failures(
    validator: Draft202012Validator, baseline: dict
) -> None:
    validator.validate(baseline)
    chapter = baseline["chapters"][0]
    assert chapter["failure_classes"] == ["runtime", "budget_exhausted"]
    assert set(chapter["metrics"]) == set(validator.schema["$defs"]["metrics"]["properties"])
    chapter["metrics"] = {}
    validator.validate(baseline)


@pytest.mark.parametrize("prose", ["This is the source passage.", "這是要保留在私人檔案的譯文。"])
def test_rejects_text_at_every_value_and_object_scope(
    validator: Draft202012Validator, baseline: dict, prose: str
) -> None:
    def check(node: dict | list) -> None:
        if isinstance(node, dict):
            for key in ("source_text", "translated_text", prose):
                node[key] = prose
                assert not validator.is_valid(baseline), key
                del node[key]
        keys = list(node) if isinstance(node, dict) else range(len(node))
        for key in keys:
            value = node[key]
            node[key] = prose
            assert not validator.is_valid(baseline), key
            node[key] = value
            if isinstance(value, (dict, list)):
                check(value)

    check(baseline)


def test_schema_closes_objects_and_constrains_strings(validator: Draft202012Validator) -> None:
    def check(node: dict) -> None:
        if node.get("type") == "object":
            assert node["additionalProperties"] is False
            for keyword in ("patternProperties", "unevaluatedProperties"):
                assert keyword not in node
        if node.get("type") == "string":
            assert "pattern" in node
        assert node.get("type") or node.get("enum") or node.get("$ref"), node
        for child in node.get("properties", {}).values():
            check(child)
        if "items" in node:
            check(node["items"])

    check(validator.schema)
    for definition in validator.schema["$defs"].values():
        check(definition)


@pytest.mark.parametrize(
    "path", ["../chapter-1.json", "/tmp/chapter-1.json", "runs/book-title/chapter-1.json"]
)
def test_evidence_path_uses_opaque_private_reference(
    validator: Draft202012Validator, baseline: dict, path: str
) -> None:
    baseline["chapters"][0]["private_evidence_path"] = path
    assert not validator.is_valid(baseline)
