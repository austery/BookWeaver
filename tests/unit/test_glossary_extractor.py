from __future__ import annotations

import json
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ai.adapters.sources.epub_adapter import EpubSourceAdapter
from ai.glossary_extractor import (
    _build_extraction_prompt,
    _collect_spine_blocks,
    _looks_like_index_content,
    _validate_and_parse_glossary,
    body_documents,
    extract_epub_index_and_toc,
    locate_index_and_toc,
    extract_glossary_from_epub,
)


_VALID_GLOSSARY_JSON = json.dumps(
    {
        "critical_terminology": [
            {
                "term": "TestTerm",
                "suggested_translation": "测试术语",
                "reason": "test term",
                "priority": "high",
            }
        ]
    }
)


def _wrap_xhtml(body: str) -> str:
    return (
        '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
        f"<body>{body}</body></html>"
    )


def _make_xhtml(body: str) -> str:
    return _wrap_xhtml(body)


def _make_opf(spine_items: list[str]) -> str:
    manifest_entries = "".join(
        f'<item id="item{i}" href="{item}" media-type="application/xhtml+xml"/>'
        for i, item in enumerate(spine_items)
    )
    spine_entries = "".join(f'<itemref idref="item{i}"/>' for i, _ in enumerate(spine_items))
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        "<dc:title>Test Book</dc:title></metadata>"
        "<manifest>" + manifest_entries + "</manifest>"
        "<spine>" + spine_entries + "</spine>"
        "</package>"
    )


def _make_test_epub(tmp_path: Path, files: dict[str, str]) -> Path:
    """Create an EPUB zip with specific file contents."""
    epub = tmp_path / "test.epub"
    container_xml = (
        '<?xml version="1.0"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" '
        'media-type="application/oebps-package+xml"/></rootfiles></container>'
    )
    with zipfile.ZipFile(epub, "w") as z:
        z.writestr("META-INF/container.xml", container_xml)
        for path, content in files.items():
            z.writestr(path, content)
    return epub


def _make_minimal_epub(tmp_path: Path, index_content: str = "", toc_content: str = "") -> Path:
    """Create a minimal valid EPUB zip for testing."""
    epub = tmp_path / "test.epub"
    container_xml = (
        '<?xml version="1.0"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" '
        'media-type="application/oebps-package+xml"/></rootfiles></container>'
    )
    opf_xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        "<dc:title>Test Book</dc:title></metadata>"
        "<manifest>"
        '<item id="toc" href="toc.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="idx" href="index.xhtml" media-type="application/xhtml+xml"/>'
        "</manifest>"
        '<spine toc="toc"><itemref idref="toc"/><itemref idref="idx"/></spine>'
        "</package>"
    )
    toc_xhtml = _wrap_xhtml(f"<nav><ol><li>{toc_content}</li></ol></nav>")
    idx_xhtml = _wrap_xhtml(f"<p>{index_content}</p>")
    with zipfile.ZipFile(epub, "w") as z:
        z.writestr("META-INF/container.xml", container_xml)
        z.writestr("OEBPS/content.opf", opf_xml)
        z.writestr("OEBPS/toc.xhtml", toc_xhtml)
        z.writestr("OEBPS/index.xhtml", idx_xhtml)
    return epub


def _make_spine_epub(
    tmp_path: Path,
    docs: list[tuple[str, str, str]],
    *,
    toc_content: str = "Chapter 1",
    include_named_index: bool = False,
    named_index_content: str = "",
) -> Path:
    """Create EPUB with arbitrary spine docs for index-detection heuristics."""
    epub = tmp_path / "spine-test.epub"
    manifest_entries = ['<item id="toc" href="toc.xhtml" media-type="application/xhtml+xml"/>']
    spine_entries = ['<itemref idref="toc"/>']

    for item_id, href, _ in docs:
        manifest_entries.append(
            f'<item id="{item_id}" href="{href}" media-type="application/xhtml+xml"/>'
        )
        spine_entries.append(f'<itemref idref="{item_id}"/>')

    if include_named_index:
        manifest_entries.append(
            '<item id="idx" href="index.xhtml" media-type="application/xhtml+xml"/>'
        )
        spine_entries.append('<itemref idref="idx"/>')

    opf_xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        "<dc:title>Test Book</dc:title></metadata>"
        "<manifest>" + "".join(manifest_entries) + "</manifest>"
        '<spine toc="toc">' + "".join(spine_entries) + "</spine>"
        "</package>"
    )

    with zipfile.ZipFile(epub, "w") as z:
        z.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?>'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        z.writestr("OEBPS/content.opf", opf_xml)
        z.writestr("OEBPS/toc.xhtml", _wrap_xhtml(f"<nav><ol><li>{toc_content}</li></ol></nav>"))

        for _, href, body in docs:
            z.writestr(f"OEBPS/{href}", _wrap_xhtml(body))

        if include_named_index:
            z.writestr("OEBPS/index.xhtml", _wrap_xhtml(f"<p>{named_index_content}</p>"))

    return epub


def test_extract_epub_index_and_toc_returns_text(tmp_path: Path) -> None:
    epub = _make_minimal_epub(tmp_path, index_content="Connascence, 42", toc_content="Chapter 1")
    index_text, toc_text = extract_epub_index_and_toc(epub)
    assert "Connascence" in index_text
    assert "Chapter 1" in toc_text


def test_extract_epub_index_and_toc_missing_index(tmp_path: Path) -> None:
    """If no index document found, index_text is empty string."""
    epub = _make_minimal_epub(tmp_path, toc_content="Chapter 1")
    index_text, toc_text = extract_epub_index_and_toc(epub)
    assert isinstance(index_text, str)
    assert isinstance(toc_text, str)


def test_extract_epub_index_and_toc_pass3_detects_film_club_like_tail_doc(tmp_path: Path) -> None:
    """Pass-3 should detect index-like content even without index filename/nav markers."""
    film_club_index = (
        "<h1>Index</h1>"
        "<p>Aguirre, Wrath of God, ♣</p>"
        "<p>All That Jazz, ♣</p>"
        "<p>Annie Hall, ♣</p>"
        "<p>Badlands, ♣</p>"
        "<p>Cries and Whispers, ♣</p>"
        "<p>Days of Heaven, ♣</p>"
        "<p>The Conformist, ♣</p>"
    )
    epub = _make_spine_epub(
        tmp_path,
        docs=[
            ("c24", "c24.xhtml", "<h1>Chapter 24</h1><p>Regular chapter prose.</p>"),
            ("c25", "c25.xhtml", "<h1>Chapter 25</h1><p>More regular chapter prose.</p>"),
            ("c27", "c27.xhtml", film_club_index),
        ],
        toc_content="Part 1",
    )
    index_text, _ = extract_epub_index_and_toc(epub)
    assert "Aguirre, Wrath of God, ♣" in index_text
    assert "Cries and Whispers, ♣" in index_text


def test_extract_epub_index_and_toc_pass3_detects_searchable_terms_heading(
    tmp_path: Path,
) -> None:
    searchable_terms = (
        "<h2>Searchable Terms</h2>"
        "<p>Abstract Factory, 33</p>"
        "<p>Builder Pattern, 49</p>"
        "<p>Dependency Injection, 77</p>"
        "<p>Hexagonal Architecture, 112</p>"
        "<p>Ports and Adapters, 145</p>"
    )
    epub = _make_spine_epub(
        tmp_path,
        docs=[
            ("c10", "chapter10.xhtml", "<h1>Chapter 10</h1><p>Narrative text only.</p>"),
            ("c11", "chapter11.xhtml", searchable_terms),
        ],
    )
    index_text, _ = extract_epub_index_and_toc(epub)
    assert "Abstract Factory, 33" in index_text
    assert "Ports and Adapters, 145" in index_text


def test_extract_epub_index_and_toc_pass3_avoids_false_positive_on_chapter_prose(
    tmp_path: Path,
) -> None:
    prose_tail = (
        "<h1>Index</h1>"
        "<p>In this chapter, we revisit the father-son dynamic and memory.</p>"
        "<p>The narrator reflects on the passing of time, grief, and identity.</p>"
        "<p>These paragraphs are prose, not an index.</p>"
    )
    epub = _make_spine_epub(
        tmp_path,
        docs=[
            ("c26", "c26.xhtml", "<h1>Chapter 26</h1><p>Regular chapter content.</p>"),
            ("c27", "c27.xhtml", prose_tail),
        ],
    )
    index_text, _ = extract_epub_index_and_toc(epub)
    assert index_text == ""


def test_extract_epub_index_and_toc_prefers_pass1_named_index_over_pass3(tmp_path: Path) -> None:
    epub = _make_spine_epub(
        tmp_path,
        docs=[
            ("c27", "c27.xhtml", "<h1>Index</h1><p>Aguirre, Wrath of God, ♣</p>"),
        ],
        include_named_index=True,
        named_index_content="Canonical Index, 101",
    )
    index_text, _ = extract_epub_index_and_toc(epub)
    assert "Canonical Index, 101" in index_text
    assert "Aguirre, Wrath of God, ♣" not in index_text


def test_extract_epub_index_and_toc_prefers_pass2_marker_over_pass3(tmp_path: Path) -> None:
    epub = _make_spine_epub(
        tmp_path,
        docs=[
            ("c26", "c26.xhtml", "<p>[ A ][ B ][ C ]</p><p>Adapter, 10</p>"),
            ("c27", "c27.xhtml", "<h1>Index</h1><p>Aguirre, Wrath of God, ♣</p>"),
        ],
    )
    index_text, _ = extract_epub_index_and_toc(epub)
    assert "Adapter, 10" in index_text
    assert "Aguirre, Wrath of God, ♣" not in index_text


def test_extract_epub_index_and_toc_skips_placeholder_named_index_and_finds_real_index(
    tmp_path: Path,
) -> None:
    """When many *index* files exist, placeholder pages must not lock index_text early."""
    real_index = (
        "<h1>Index</h1>"
        "<p>AbortError, 101</p>"
        "<p>Connascence, 202</p>"
        "<p>Hexagonal Architecture, 303</p>"
        "<p>Ports and Adapters, 404</p>"
    )
    epub = _make_spine_epub(
        tmp_path,
        docs=[
            ("i0", "index_split_000.xhtml", "<p>Converted Ebook</p>"),
            ("i1", "index_split_001.xhtml", "<p>Front matter only</p>"),
            ("i2", "index_split_079.xhtml", real_index),
        ],
    )
    index_text, _ = extract_epub_index_and_toc(epub)
    assert "Converted Ebook" not in index_text
    assert "AbortError, 101" in index_text
    assert "Ports and Adapters, 404" in index_text


def test_extract_epub_index_and_toc_uses_scorer_selected_glossary_doc(tmp_path: Path) -> None:
    """Integration test: scorer detects epub:type=glossary doc and extracts it."""
    epub = _make_spine_epub(
        tmp_path,
        docs=[
            ("c1", "chapter1.xhtml", "<h1>Chapter 1</h1><p>Regular chapter content.</p>"),
            (
                "back",
                "appendix.xhtml",
                '<section epub:type="glossary"><h2>Glossary</h2><p>Connascence, 42</p><p>Hexagonal Architecture, 112</p></section>',
            ),
        ],
        toc_content="Part 1",
    )
    index_text, _ = extract_epub_index_and_toc(epub)
    assert "Connascence, 42" in index_text
    assert "Hexagonal Architecture, 112" in index_text


def test_extract_epub_index_and_toc_prefers_strongest_candidate_not_first_strong(
    tmp_path: Path,
) -> None:
    """Regression: _select_scored_index_text must choose STRONGEST candidate, not first-strong.

    Scenario:
    - chapter01.xhtml has class="indexterm" + line_shape (borderline, weak score)
    - backmatter.xhtml has epub:type="index" (strong score)

    Expected: backmatter.xhtml wins (highest score)
    Actual (before fix): chapter01.xhtml wins (first strong candidate in spine order)
    """
    epub = _make_spine_epub(
        tmp_path,
        docs=[
            # Borderline chapter: class="indexterm" + line_shape (if css_class wrongly triggered = 40 score)
            (
                "c1",
                "chapter01.xhtml",
                '<div class="indexterm"><p>Adapter, 10-15, 42</p><p>Bridge, 22</p></div>',
            ),
            # Real backmatter index: epub:type="index" (score=40 from epub_type alone)
            (
                "idx",
                "backmatter.xhtml",
                '<section epub:type="index"><h2>Index</h2><p>Connascence, 99</p><p>Hexagonal Architecture, 202</p></section>',
            ),
        ],
        toc_content="Part 1",
    )
    index_text, _ = extract_epub_index_and_toc(epub)
    # Must prefer the stronger backmatter index, NOT the earlier borderline chapter
    assert "Connascence, 99" in index_text
    assert "Hexagonal Architecture, 202" in index_text
    # Borderline chapter content must NOT leak through
    assert "Adapter, 10-15, 42" not in index_text


def test_build_extraction_prompt_contains_index_and_toc() -> None:
    prompt = _build_extraction_prompt("Connascence, 42", "Chapter 1: Intro", max_terms=15)
    assert "Connascence" in prompt
    assert "Chapter 1" in prompt
    assert "15" in prompt


def test_validate_and_parse_glossary_valid() -> None:
    raw = json.dumps(
        {
            "critical_terminology": [
                {
                    "term": "Connascence",
                    "suggested_translation": "共生性",
                    "priority": "critical",
                }
            ]
        }
    )
    result = _validate_and_parse_glossary(raw)
    assert result["critical_terminology"][0]["term"] == "Connascence"


def test_validate_and_parse_glossary_strips_markdown_fence() -> None:
    raw = '```json\n{"critical_terminology": []}\n```'
    result = _validate_and_parse_glossary(raw)
    assert "critical_terminology" in result


def test_validate_and_parse_glossary_invalid_json_raises() -> None:
    with pytest.raises(ValueError, match="not valid JSON"):
        _validate_and_parse_glossary("not json at all")


def test_validate_and_parse_glossary_missing_key_raises() -> None:
    with pytest.raises(ValueError, match="missing 'critical_terminology'"):
        _validate_and_parse_glossary('{"wrong": []}')


def test_validate_and_parse_glossary_accepts_non_dict_entries_for_model_compatibility() -> None:
    raw = '{"critical_terminology": ["raw term string"]}'
    result = _validate_and_parse_glossary(raw)
    assert result["critical_terminology"] == ["raw term string"]


def test_validate_and_parse_glossary_rejects_non_object_root() -> None:
    with pytest.raises(ValueError, match="must be a JSON object"):
        _validate_and_parse_glossary("[]")


def test_extract_glossary_from_epub_writes_json(tmp_path: Path) -> None:
    """Integration: extract_glossary_from_epub calls translate_fn and writes JSON."""
    epub = _make_minimal_epub(tmp_path, index_content="Connascence, 42", toc_content="Chapter 1")
    output_path = tmp_path / "glossary.json"
    model_response = json.dumps(
        {
            "critical_terminology": [
                {
                    "term": "Connascence",
                    "suggested_translation": "共生性",
                    "negative_constraint": "NOT 并发性",
                    "reason": "author concept",
                    "priority": "critical",
                }
            ]
        }
    )

    mock_translate = MagicMock(return_value=model_response)

    extract_glossary_from_epub(
        epub_path=epub,
        output_path=output_path,
        translate_fn=mock_translate,
        max_terms=20,
    )

    assert output_path.exists()
    data = json.loads(output_path.read_text(encoding="utf-8"))
    assert data["critical_terminology"][0]["term"] == "Connascence"


def test_looks_like_index_content_kindle_nav_bar() -> None:
    """Kindle-style alpha nav bar is detected as index content."""
    assert _looks_like_index_content("[ a ][ b ][ c ][ d ] some terms here") is True


def test_looks_like_index_content_normal_chapter_text() -> None:
    """Normal chapter prose is not detected as index content."""
    assert (
        _looks_like_index_content("In this chapter we explore the concept of connascence") is False
    )


def test_build_extraction_prompt_full_index_uses_full_template() -> None:
    """full_index=True uses the full-index template (no max_terms placeholder)."""
    prompt = _build_extraction_prompt(
        "Connascence, 42", "Chapter 1: Intro", max_terms=15, full_index=True
    )
    assert "Connascence" in prompt
    assert "max_terms" not in prompt
    assert "{max_terms}" not in prompt


def test_build_extraction_prompt_selective_uses_max_terms() -> None:
    """full_index=False uses selective template containing the max_terms value."""
    prompt = _build_extraction_prompt(
        "Connascence, 42", "Chapter 1: Intro", max_terms=15, full_index=False
    )
    assert "Connascence" in prompt
    assert "15" in prompt


def test_collect_spine_blocks_skips_toc_and_boilerplate(tmp_path: Path) -> None:
    """_collect_spine_blocks should skip TOC/nav boilerplate and retain front/body content."""
    epub = _make_spine_epub(
        tmp_path,
        docs=[
            ("front", "preface.xhtml", "<h1>Preface</h1><p>This is the preface content.</p>"),
            ("c1", "chapter1.xhtml", "<h1>Chapter 1</h1><p>This is chapter 1 content.</p>"),
            ("c2", "chapter2.xhtml", "<h1>Chapter 2</h1><p>This is chapter 2 content.</p>"),
            ("back", "appendix.xhtml", "<h1>Appendix</h1><p>This is appendix content.</p>"),
        ],
        toc_content="Part 1",
    )

    blocks = _collect_spine_blocks(epub)

    # Verify we got blocks
    assert len(blocks) > 0

    # Verify TOC was skipped (toc.xhtml should not appear in text)
    texts = [block.text for block in blocks]
    combined_text = " ".join(texts)
    assert "Part 1" not in combined_text or len([t for t in texts if "Part 1" in t]) == 0

    # Verify actual content is present
    assert any("preface content" in text.lower() for text in texts)
    assert any("chapter 1 content" in text.lower() for text in texts)
    assert any("appendix content" in text.lower() for text in texts)

    # Verify labels exist (front, body, back)
    labels = [block.label for block in blocks]
    assert any(label == "front" for label in labels)
    assert any(label == "body" for label in labels)
    assert any(label == "back" for label in labels)


def test_collect_spine_blocks_skips_nav_via_toc_item_id(tmp_path: Path) -> None:
    """Regression: _collect_spine_blocks should skip nav/toc via toc_item_id even if href is not 'toc.xhtml'."""
    epub = tmp_path / "nav-test.epub"

    # Create EPUB with nav document declared via spine@toc but with non-standard filename
    opf_xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        "<dc:title>Test Book</dc:title></metadata>"
        "<manifest>"
        '<item id="nav" href="navigation.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="c1" href="chapter1.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="c2" href="chapter2.xhtml" media-type="application/xhtml+xml"/>'
        "</manifest>"
        '<spine toc="nav">'  # nav is declared as TOC via spine@toc
        '<itemref idref="nav"/>'
        '<itemref idref="c1"/>'
        '<itemref idref="c2"/>'
        "</spine>"
        "</package>"
    )

    with zipfile.ZipFile(epub, "w") as z:
        z.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?>'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        z.writestr("OEBPS/content.opf", opf_xml)
        z.writestr(
            "OEBPS/navigation.xhtml",
            _wrap_xhtml("<nav><ol><li>Table of Contents Marker</li></ol></nav>"),
        )
        z.writestr(
            "OEBPS/chapter1.xhtml", _wrap_xhtml("<h1>Chapter 1</h1><p>Chapter 1 content.</p>")
        )
        z.writestr(
            "OEBPS/chapter2.xhtml", _wrap_xhtml("<h1>Chapter 2</h1><p>Chapter 2 content.</p>")
        )

    blocks = _collect_spine_blocks(epub)

    # Verify we got blocks
    assert len(blocks) > 0

    # Verify nav was skipped even though it's not named "toc.xhtml" or "contents.xhtml"
    texts = [block.text for block in blocks]
    combined_text = " ".join(texts)
    assert "Table of Contents Marker" not in combined_text, (
        "Nav document should be skipped via toc_item_id"
    )

    # Verify actual chapters are present
    assert any("Chapter 1 content" in text for text in texts)
    assert any("Chapter 2 content" in text for text in texts)


def test_collect_spine_blocks_keeps_content_files_with_toc_substring(tmp_path: Path) -> None:
    """Regression: content files like protocols.xhtml must not be mistaken for TOC docs."""
    epub = _make_spine_epub(
        tmp_path,
        docs=[
            (
                "p1",
                "protocols.xhtml",
                "<h1>Protocols</h1><p>Protocol terminology should remain available.</p>",
            ),
            ("c2", "chapter2.xhtml", "<h1>Chapter 2</h1><p>Chapter 2 content.</p>"),
        ],
    )

    blocks = _collect_spine_blocks(epub)

    texts = [block.text for block in blocks]
    combined_text = " ".join(texts)

    assert "Protocol terminology should remain available." in combined_text
    assert any("Chapter 2 content." in text for text in texts)


def test_extract_glossary_auto_stops_without_an_index_and_calls_no_model(
    tmp_path: Path,
) -> None:
    """Auto mode must stop, not start a whole-book request, when the book has no index."""
    epub_path = _make_test_epub(
        tmp_path,
        files={
            "OEBPS/content.opf": _make_opf(spine_items=["chapter.xhtml"]),
            "OEBPS/chapter.xhtml": _make_xhtml(
                "<p>Some body content without any index structure.</p>"
            ),
        },
    )
    calls: list[str] = []

    def capture_fn(prompt: str) -> str:
        calls.append(prompt)
        return _VALID_GLOSSARY_JSON

    output_path = tmp_path / "out.json"
    with pytest.raises(ValueError, match="--glossary-mode deep-scan") as stopped:
        extract_glossary_from_epub(
            epub_path=epub_path,
            output_path=output_path,
            translate_fn=capture_fn,
        )
    assert "--glossary PATH" in str(stopped.value)
    assert calls == []
    assert not output_path.exists()


def test_extract_glossary_auto_uses_a_short_index_the_detector_confirms(tmp_path: Path) -> None:
    epub_path = _make_test_epub(
        tmp_path,
        files={
            "OEBPS/content.opf": _make_opf(spine_items=["chapter.xhtml", "back.xhtml"]),
            "OEBPS/chapter.xhtml": _make_xhtml("<p>Body text here.</p>"),
            "OEBPS/back.xhtml": _make_xhtml(
                '<section epub:type="index" xmlns:epub="http://www.idpf.org/2007/ops">'
                "<h1>Index</h1><p>Connascence, 42</p></section>"
            ),
        },
    )
    calls: list[str] = []

    def capture_fn(prompt: str) -> str:
        calls.append(prompt)
        return _VALID_GLOSSARY_JSON

    report = extract_glossary_from_epub(
        epub_path=epub_path,
        output_path=tmp_path / "out.json",
        translate_fn=capture_fn,
    )
    assert report["tier"] == "index"
    assert len(calls) == 1
    assert "Connascence" in calls[0]
    assert "Body text here" not in calls[0]


@pytest.mark.parametrize(("size", "stops"), [(100, True), (101, False)])
def test_extract_glossary_auto_length_boundary_for_an_unconfirmed_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: int, stops: bool
) -> None:
    # No detector signal: only the text length can qualify this index.
    monkeypatch.setattr("ai.glossary_extractor._select_scored_index_text", lambda _path: "")
    monkeypatch.setattr(
        "ai.glossary_extractor.extract_epub_index_and_toc", lambda _path: ("x" * size, "")
    )
    calls: list[str] = []

    def capture_fn(prompt: str) -> str:
        calls.append(prompt)
        return _VALID_GLOSSARY_JSON

    epub_path = _make_test_epub(
        tmp_path,
        files={
            "OEBPS/content.opf": _make_opf(spine_items=["chapter.xhtml"]),
            "OEBPS/chapter.xhtml": _make_xhtml("<p>Body text here.</p>"),
        },
    )
    if stops:
        with pytest.raises(ValueError, match="--glossary-mode deep-scan"):
            extract_glossary_from_epub(
                epub_path=epub_path,
                output_path=tmp_path / "out.json",
                translate_fn=capture_fn,
            )
        assert calls == []
    else:
        report = extract_glossary_from_epub(
            epub_path=epub_path,
            output_path=tmp_path / "out.json",
            translate_fn=capture_fn,
        )
        assert report["tier"] == "index"
        assert len(calls) == 1


@pytest.mark.parametrize("heading", ["Index", "INDEX:", "Searchable Terms", "索引"])
def test_extract_glossary_auto_stops_on_an_index_page_with_only_a_heading(
    tmp_path: Path, heading: str
) -> None:
    epub_path = _make_test_epub(
        tmp_path,
        files={
            "OEBPS/content.opf": _make_opf(spine_items=["chapter.xhtml", "index.xhtml"]),
            "OEBPS/chapter.xhtml": _make_xhtml("<p>Body text here.</p>"),
            "OEBPS/index.xhtml": f"<html><body><h1>{heading}</h1></body></html>",
        },
    )
    calls: list[str] = []

    def capture_fn(prompt: str) -> str:
        calls.append(prompt)
        return _VALID_GLOSSARY_JSON

    with pytest.raises(ValueError, match="--glossary-mode deep-scan"):
        extract_glossary_from_epub(
            epub_path=epub_path,
            output_path=tmp_path / "out.json",
            translate_fn=capture_fn,
        )
    assert calls == []


def test_extract_glossary_auto_stops_on_a_book_with_only_a_toc(
    tmp_path: Path,
) -> None:
    """A table of contents alone is not enough for auto mode."""
    epub_path = _make_test_epub(
        tmp_path,
        files={
            "OEBPS/content.opf": _make_opf(spine_items=["toc.xhtml", "chapter.xhtml"]),
            "OEBPS/toc.xhtml": _make_xhtml("<nav><ol><li>Chapter 1</li></ol></nav>"),
            "OEBPS/chapter.xhtml": _make_xhtml("<p>Body text here.</p>"),
        },
    )
    calls: list[str] = []

    def capture_fn(prompt: str) -> str:
        calls.append(prompt)
        return _VALID_GLOSSARY_JSON

    with pytest.raises(ValueError, match="--glossary-mode deep-scan"):
        extract_glossary_from_epub(
            epub_path=epub_path,
            output_path=tmp_path / "out.json",
            translate_fn=capture_fn,
        )
    assert calls == []


def test_extract_glossary_deep_scan_uses_dedicated_prompt(tmp_path: Path) -> None:
    """Deep-scan mode should use whole-book extraction prompt."""
    docs = [
        ("ch1", "chapter1.xhtml", "<p>Chapter 1: Advanced topics in Hexagonal Architecture.</p>"),
        ("ch2", "chapter2.xhtml", "<p>Chapter 2: Ports and Adapters pattern explained.</p>"),
    ]
    epub = _make_spine_epub(tmp_path, docs, include_named_index=False)
    output_path = tmp_path / "glossary.json"

    mock_translate = MagicMock(
        return_value=json.dumps(
            {
                "critical_terminology": [
                    {
                        "term": "Hexagonal Architecture",
                        "suggested_translation": "六边形架构",
                        "reason": "Core pattern",
                        "priority": "critical",
                    }
                ]
            }
        )
    )

    report = extract_glossary_from_epub(
        epub_path=epub,
        output_path=output_path,
        translate_fn=mock_translate,
        max_terms=20,
        mode="deep-scan",
    )

    # Assert deep-scan tier
    assert report["tier"] == "deep-scan"
    # Verify whole-book prompt was used (check prompt content includes whole-book markers)
    prompt_arg = mock_translate.call_args[0][0]
    assert (
        "整本书" in prompt_arg or "whole-book" in prompt_arg.lower() or "WHOLE_BOOK" in prompt_arg
    )


def test_extract_glossary_trims_final_terms_to_max_terms(tmp_path: Path) -> None:
    """Extractor should cap final critical_terminology list to max_terms after parsing."""
    docs = [
        (
            "ch1",
            "chapter1.xhtml",
            "<p>Advanced Hexagonal Architecture and Ports and Adapters pattern.</p>",
        ),
    ]
    epub = _make_spine_epub(tmp_path, docs, include_named_index=False)
    output_path = tmp_path / "glossary.json"

    # Model returns 5 terms but max_terms=2
    mock_translate = MagicMock(
        return_value=json.dumps(
            {
                "critical_terminology": [
                    {"term": f"Term{i}", "suggested_translation": f"术语{i}", "priority": "high"}
                    for i in range(5)
                ]
            }
        )
    )

    extract_glossary_from_epub(
        epub_path=epub,
        output_path=output_path,
        translate_fn=mock_translate,
        max_terms=2,
        mode="deep-scan",
    )

    # Read output and verify it has only 2 terms
    glossary = json.loads(output_path.read_text(encoding="utf-8"))
    assert len(glossary["critical_terminology"]) == 2


def test_extract_glossary_deep_scan_logs_payload_stats(tmp_path: Path) -> None:
    """Deep-scan should emit payload stats (docs, chars) in report."""
    docs = [
        ("ch1", "chapter1.xhtml", "<p>Chapter 1 content here.</p>"),
        ("ch2", "chapter2.xhtml", "<p>Chapter 2 content here.</p>"),
    ]
    epub = _make_spine_epub(tmp_path, docs, include_named_index=False)
    output_path = tmp_path / "glossary.json"

    mock_translate = MagicMock(return_value=json.dumps({"critical_terminology": []}))

    report = extract_glossary_from_epub(
        epub_path=epub,
        output_path=output_path,
        translate_fn=mock_translate,
        max_terms=20,
        mode="deep-scan",
    )

    # Assert stats are present
    assert "docs" in report
    assert "chars" in report
    assert report["docs"] > 0
    assert report["chars"] > 0


# ── Regression Matrix Tests ───────────────────────────────────────


def test_glossary_extraction_regression_matrix_representative_classes(tmp_path: Path) -> None:
    """Regression matrix: locks orchestration paths for representative EPUB classes.

    Classes tested:
    - standard-index: typical tech book with named index file
    - nonstandard-markup: non-standard content structure
    - fiction-no-index: narrative book without index
    - low-density-narrative: fiction with sparse terminology

    The test uses mocked model output; the goal is to verify orchestration
    paths (index detection, tier routing, fallback) remain stable.
    """
    # Create subdirs
    (tmp_path / "standard").mkdir()
    (tmp_path / "nonstandard").mkdir()
    (tmp_path / "fiction").mkdir()
    (tmp_path / "lowdensity").mkdir()

    # Standard index: tech book with named index file
    standard_index_epub = _make_spine_epub(
        tmp_path / "standard",
        docs=[
            ("ch1", "chapter1.xhtml", "<p>Chapter 1: Hexagonal Architecture concepts.</p>"),
        ],
        include_named_index=True,
        named_index_content=(
            "<ul>"
            "<li>Hexagonal Architecture, 12, 34</li>"
            "<li>Ports and Adapters, 56, 78</li>"
            "<li>Domain-Driven Design, 90</li>"
            "<li>Event Sourcing, 101</li>"
            "<li>Command Query Responsibility Segregation, 118</li>"
            "</ul>"
        ),
    )

    # Nonstandard markup: no named index, but high-signal last doc
    nonstandard_docs = [
        ("ch1", "chapter1.xhtml", "<p>Chapter content here.</p>"),
        (
            "appendix",
            "backmatter.xhtml",
            "<h1>Index</h1><p>API Design, Hexagonal Architecture, Domain-Driven Design</p>",
        ),
    ]
    nonstandard_epub = _make_spine_epub(tmp_path / "nonstandard", nonstandard_docs)

    # Fiction no index: narrative with no index-like structures
    fiction_docs = [
        ("ch1", "chapter1.xhtml", "<p>It was a dark and stormy night in the village.</p>"),
        ("ch2", "chapter2.xhtml", "<p>The protagonist walked slowly down the path.</p>"),
    ]
    fiction_epub = _make_spine_epub(tmp_path / "fiction", fiction_docs)

    # Low-density narrative: fiction with sparse terminology
    low_density_docs = [
        ("ch1", "chapter1.xhtml", "<p>Once upon a time in a faraway land.</p>"),
    ]
    low_density_epub = _make_spine_epub(tmp_path / "lowdensity", low_density_docs)

    mock_translate = MagicMock(
        return_value=json.dumps(
            {
                "critical_terminology": [
                    {
                        "term": "Hexagonal Architecture",
                        "suggested_translation": "六边形架构",
                        "priority": "critical",
                    }
                ]
            }
        )
    )

    # Test standard-index (should hit tier-1 named index)
    output1 = tmp_path / "standard" / "glossary.json"
    report1 = extract_glossary_from_epub(
        epub_path=standard_index_epub,
        output_path=output1,
        translate_fn=mock_translate,
        max_terms=20,
        mode="auto",
    )
    assert report1["tier"] == "index"
    assert output1.exists()

    # Nonstandard markup and books with no index stop instead of scanning the whole book.
    for name, epub in (
        ("nonstandard", nonstandard_epub),
        ("fiction", fiction_epub),
        ("lowdensity", low_density_epub),
    ):
        output = tmp_path / name / "glossary.json"
        with pytest.raises(ValueError, match="--glossary-mode deep-scan"):
            extract_glossary_from_epub(
                epub_path=epub,
                output_path=output,
                translate_fn=mock_translate,
                max_terms=20,
                mode="auto",
            )
        assert not output.exists()


def test_deep_scan_prompt_allows_names_and_places() -> None:
    """Tier 3 prompt must NOT exclude names/places — biographies need them."""
    from ai.glossary_extractor import _DEEP_SCAN_PROMPT_TEMPLATE

    assert "不要人名" not in _DEEP_SCAN_PROMPT_TEMPLATE
    assert "不要地名" not in _DEEP_SCAN_PROMPT_TEMPLATE


def test_new_glossary_keeps_a_slash_translation_and_logs_the_term(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    epub = _make_minimal_epub(tmp_path, index_content="Estrangement, 12")
    raw = json.dumps(
        {
            "critical_terminology": [
                {"term": "Estrangement", "suggested_translation": "疏离 / 隔阂", "priority": "high"}
            ]
        },
        ensure_ascii=False,
    )
    output = tmp_path / "glossary.json"

    extract_glossary_from_epub(epub, output, lambda _prompt: raw, mode="deep-scan")

    saved = json.loads(output.read_text(encoding="utf-8"))
    assert saved["critical_terminology"][0]["suggested_translation"] == "疏离 / 隔阂"
    assert "Estrangement" in capsys.readouterr().out


@pytest.mark.parametrize("full_index", [False, True])
def test_extraction_prompt_asks_for_exactly_one_translation(full_index: bool) -> None:
    prompt = _build_extraction_prompt("Estrangement, 12", "Chapter 1", 10, full_index=full_index)

    assert "只写一个译法" in prompt
    assert '"alternatives"' in prompt


def test_an_unknown_extraction_mode_fails_before_any_model_call(tmp_path: Path) -> None:
    """The old index-or-TOC branch is gone; only auto and deep-scan remain."""
    calls: list[str] = []

    with pytest.raises(ValueError, match="Unknown term extraction mode 'legacy'"):
        extract_glossary_from_epub(
            tmp_path / "missing.epub", tmp_path / "out.json", calls.append, mode="legacy"
        )
    assert calls == []


def test_extraction_cache_keeps_only_usable_terms(tmp_path: Path) -> None:
    """Bad model output must not become a cache that every resume reuses (audit A9)."""
    epub = _make_minimal_epub(tmp_path, index_content="Connascence, 42", toc_content="Chapter 1")
    output_path = tmp_path / "glossary.json"
    reply = json.dumps(
        {
            "critical_terminology": [
                {"term": "Connascence", "suggested_translation": "共生性"},
                {"term": "connascence", "suggested_translation": "关联性"},
                {"term": "Coupling", "suggested_translation": ""},
                {"term": "", "suggested_translation": "空"},
                "raw term string",
            ]
        }
    )
    extract_glossary_from_epub(
        epub_path=epub, output_path=output_path, translate_fn=lambda _: reply, max_terms=20
    )
    data = json.loads(output_path.read_text(encoding="utf-8"))
    assert data["critical_terminology"] == [
        {"term": "Connascence", "suggested_translation": "共生性"}
    ]
    assert sorted(tmp_path.iterdir()) == sorted([epub, output_path])


def test_extraction_rejects_non_list_terms_without_writing(tmp_path: Path) -> None:
    epub = _make_minimal_epub(tmp_path, index_content="Connascence, 42", toc_content="Chapter 1")
    output_path = tmp_path / "glossary.json"
    with pytest.raises(ValueError, match="must be a list"):
        extract_glossary_from_epub(
            epub_path=epub,
            output_path=output_path,
            translate_fn=lambda _: '{"critical_terminology": "abc"}',
            max_terms=20,
        )
    assert not output_path.exists()


def test_broken_glossary_cache_is_not_usable(tmp_path: Path) -> None:
    from ai.glossary_extractor import is_usable_glossary

    cache = tmp_path / "cache.json"
    cache.write_text('{"critical_terminology": [{"term": "A"', encoding="utf-8")
    assert not is_usable_glossary(cache)
    cache.write_text('{"critical_terminology": "abc"}', encoding="utf-8")
    assert not is_usable_glossary(cache)
    cache.write_text('{"critical_terminology": []}', encoding="utf-8")
    assert is_usable_glossary(cache)


def test_full_index_extraction_is_not_cut_to_max_terms(tmp_path: Path) -> None:
    """--full-index asks for every top-level entry (audit B14)."""
    epub = _make_minimal_epub(tmp_path, index_content="Connascence, 42", toc_content="Chapter 1")
    output_path = tmp_path / "glossary.json"
    reply = json.dumps(
        {
            "critical_terminology": [
                {"term": f"Term{i}", "suggested_translation": f"术语{i}"} for i in range(5)
            ]
        }
    )
    extract_glossary_from_epub(
        epub_path=epub,
        output_path=output_path,
        translate_fn=lambda _: reply,
        max_terms=2,
        full_index=True,
    )
    assert len(json.loads(output_path.read_text(encoding="utf-8"))["critical_terminology"]) == 5


def _rewrite(epub: Path, changes: dict[str, bytes], renames: dict[str, str] | None = None) -> None:
    with zipfile.ZipFile(epub) as archive:
        files = {name: archive.read(name) for name in archive.namelist()}
    files.update(changes)
    for old, new in (renames or {}).items():
        files[new] = files.pop(old)
    with zipfile.ZipFile(epub, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)


_INDEX_TEXT = " ".join(f"Term{number}, {number}" for number in range(40))


@pytest.mark.parametrize("problem", ["utf-16", "percent-encoded href"])
def test_an_index_translation_can_read_is_read_for_terms_too(tmp_path: Path, problem: str) -> None:
    href = "my%20index.xhtml" if problem == "percent-encoded href" else "index.xhtml"
    epub = _make_spine_epub(tmp_path, [("idx", href, f"<p>{_INDEX_TEXT}</p>")])
    if problem == "utf-16":
        document = _wrap_xhtml(f"<p>{_INDEX_TEXT}</p>").replace(
            'version="1.0"', 'version="1.0" encoding="utf-16"'
        )
        _rewrite(epub, {"OEBPS/index.xhtml": document.encode("utf-16")})
    else:
        _rewrite(epub, {}, {f"OEBPS/{href}": "OEBPS/my index.xhtml"})

    assert "Term39, 39" in extract_epub_index_and_toc(epub)[0]
    assert any("Term39" in segment.text for segment in EpubSourceAdapter(epub).get_segments())


def test_an_unreadable_document_is_skipped_and_named_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    epub = _make_spine_epub(
        tmp_path,
        [("bad", "bad.xhtml", "x"), ("idx", "index.xhtml", f"<p>{_INDEX_TEXT}</p>")],
    )
    _rewrite(epub, {"OEBPS/bad.xhtml": b"<html>\xff\xfe\xfa</html>"})

    extract_glossary_from_epub(epub, tmp_path / "g.json", lambda _prompt: _VALID_GLOSSARY_JSON)
    assert body_documents(epub, "index.xhtml") == []  # reads the same document again

    skipped = [line for line in capsys.readouterr().out.splitlines() if "Skipped" in line]
    assert len(skipped) == 1 and "OEBPS/bad.xhtml" in skipped[0]
    extract_epub_index_and_toc(epub)
    assert "OEBPS/bad.xhtml" in capsys.readouterr().out, "a second extraction names it again"


@pytest.mark.parametrize("problem", ["checksum", "encrypted", "compression"])
def test_a_damaged_document_does_not_stop_term_extraction(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], problem: str
) -> None:
    epub = _make_spine_epub(
        tmp_path, [("bad", "bad.xhtml", "DAMAGED"), ("ok", "ok.xhtml", "<p>Fine</p>")]
    )
    data = bytearray(epub.read_bytes())
    if problem == "checksum":
        data = data.replace(b"DAMAGED", b"damaged")
    else:  # change the document's central directory entry
        entry = data.rindex(b"PK\x01\x02", 0, data.rindex(b"OEBPS/bad.xhtml"))
        offset, value = (8, 1) if problem == "encrypted" else (10, 99)
        data[entry + offset] = value
    epub.write_bytes(data)

    assert body_documents(epub, None) == ["Fine"]
    assert "bad.xhtml cannot be read" in capsys.readouterr().out
    with pytest.raises(ValueError, match="bad.xhtml cannot be read"):
        EpubSourceAdapter(epub).get_segments()


def test_translation_and_terms_agree_on_which_files_are_a_table_of_contents(
    tmp_path: Path,
) -> None:
    contents = ["toc01.xhtml", "TableOfContents.xhtml", "part1_contents2.xhtml"]
    chapters = ["stockholm.xhtml", "discontents.xhtml"]
    epub = _make_spine_epub(
        tmp_path,
        [(f"d{n}", name, f"<p>Body of {name}</p>") for n, name in enumerate(contents + chapters)],
    )

    expected = [f"Body of {name}" for name in chapters]
    assert [segment.text for segment in EpubSourceAdapter(epub).get_segments()] == expected
    assert [block.text for block in _collect_spine_blocks(epub)] == expected
    assert body_documents(epub, None) == expected


def test_an_encoded_href_is_still_a_table_of_contents(tmp_path: Path) -> None:
    epub = _make_spine_epub(tmp_path, [("t", "%74oc01.xhtml", "<p>Chapter list</p>")])
    _rewrite(epub, {}, {"OEBPS/%74oc01.xhtml": "OEBPS/toc01.xhtml"})

    assert body_documents(epub, None) == []
    assert EpubSourceAdapter(epub).get_segments() == []


def test_a_name_that_is_encoded_twice_is_still_a_chapter(tmp_path: Path) -> None:
    epub = _make_spine_epub(tmp_path, [("c", "%2574oc01.xhtml", "<p>Chapter</p>")])
    _rewrite(epub, {}, {"OEBPS/%2574oc01.xhtml": "OEBPS/%74oc01.xhtml"})

    assert body_documents(epub, None) == ["Chapter"]
    assert [segment.text for segment in EpubSourceAdapter(epub).get_segments()] == ["Chapter"]


def test_a_file_whose_own_name_looks_encoded_is_a_chapter_for_terms_too(tmp_path: Path) -> None:
    epub = _make_spine_epub(tmp_path, [("c", "%74oc01.xhtml", "<p>Chapter</p>")])

    assert body_documents(epub, None) == ["Chapter"]
    assert [block.text for block in _collect_spine_blocks(epub)] == ["Chapter"]
    assert [segment.text for segment in EpubSourceAdapter(epub).get_segments()] == ["Chapter"]


def test_an_encoded_title_page_gives_no_sentences(tmp_path: Path) -> None:
    epub = _make_spine_epub(tmp_path, [("t", "front%20title.xhtml", "<p>By A. Author</p>")])
    _rewrite(epub, {}, {"OEBPS/front%20title.xhtml": "OEBPS/front title.xhtml"})

    assert body_documents(epub, None) == []


_FUNDS_CHAPTER = (
    "<h1>Index Funds</h1><p>The first of them was sold in Philadelphia, 1976, and few people "
    "wanted to buy it at the time.</p><p id='index-1'>It owns every share in the market, so it "
    "asks its owner for no opinion about any one company at all.</p>"
).replace("'", '"')
_COPYRIGHT_PAGE = (
    "<p>Copyright by A. Author</p><p>Example Press, New York, 2008</p><p>All rights reserved</p>"
    "<p>Printed in Canada</p><p>Cover design by B. Artist</p><p>First edition</p>"
)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
@pytest.mark.parametrize(
    ("href", "content"),
    [
        ("Index%20Funds.xhtml", _FUNDS_CHAPTER),
        ("why-indexing-works.xhtml", _FUNDS_CHAPTER),
        ("index/chapter1.xhtml", _FUNDS_CHAPTER.replace("<p", "<div").replace("</p>", "</div>")),
        ("index_split_000.html", _COPYRIGHT_PAGE),
        ("index_split_003.html", _FUNDS_CHAPTER),
    ],
)
def test_a_chapter_is_not_an_index_because_of_its_file_name(
    tmp_path: Path, href: str, content: str, encoding: str
) -> None:
    epub = _make_spine_epub(tmp_path, [("c", href, content)])
    name = f"OEBPS/{href}"
    _rewrite(epub, {name: _wrap_xhtml(content).encode(encoding)}, {name: name.replace("%20", " ")})

    located = locate_index_and_toc(epub)

    assert (located.index_text, located.index_href) == ("", None)
    assert len(body_documents(epub, located.index_href)) == 1
    with pytest.raises(ValueError, match="--glossary-mode deep-scan"):
        extract_glossary_from_epub(epub, tmp_path / "g.json", lambda _prompt: "not called")


_SENTENCE = "a thing that is described here at some length, as a glossary does for its readers."


@pytest.mark.parametrize(
    ("href", "content"),
    [
        ("index.xhtml", "<p>adapter</p><p>bridge</p><p>command</p>"),  # page numbers removed
        ("glossary.xhtml", f"<p>Adapter: {_SENTENCE}</p><p>Bridge: {_SENTENCE}</p>"),
        ("index_split_050.html", f"<h2>Glossary</h2><p>Adapter: {_SENTENCE}</p>"),
        (
            "index_split_051.html",
            "<p>adapter, 1</p><p>bridge, 2</p><p>command, 3</p><p>e, f, 4</p>",
        ),
    ],
)
def test_a_real_index_after_calibre_chapters_is_still_found(
    tmp_path: Path, href: str, content: str
) -> None:
    epub = _make_spine_epub(
        tmp_path, [("c", "index_split_003.html", _FUNDS_CHAPTER), ("i", href, content)]
    )
    assert locate_index_and_toc(epub).index_href == href


def test_an_index_with_a_calibre_name_is_found_before_the_last_pages(tmp_path: Path) -> None:
    lines = "<p>adapter, 1</p><p>bridge, 2</p><p>command, 3</p><p>decorator, 4</p>"
    after = [(f"a{n}", f"notes{n}.xhtml", "<p>Notes</p>") for n in range(10)]
    epub = _make_spine_epub(tmp_path, [("i", "index_split_020.html", lines), *after])
    assert locate_index_and_toc(epub).index_href == "index_split_020.html"


def test_a_style_sheet_named_index_is_not_the_index(tmp_path: Path) -> None:
    epub = _make_spine_epub(tmp_path, [("c", "one.xhtml", "<p>Body</p>")])
    with zipfile.ZipFile(epub) as archive:
        package = archive.read("OEBPS/content.opf").decode()
    style = '<item id="css" href="index.css" media-type="text/css"/></manifest>'
    _rewrite(
        epub,
        {
            "OEBPS/content.opf": package.replace("</manifest>", style).encode(),
            "OEBPS/index.css": b"p { margin: 0 } " * 20,
        },
    )
    assert locate_index_and_toc(epub).index_text == ""
