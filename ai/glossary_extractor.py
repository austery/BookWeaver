# ai/glossary_extractor.py
"""Extract critical terminology from an EPUB's Index and TOC documents.

Uses a model call (via translate_fn) to identify error-prone technical terms
and output them as a structured JSON glossary (Strategy A — minimal intervention).
"""

from __future__ import annotations

import html
import json
import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from collections.abc import Callable

from ai.core.glossary import (
    GlossaryManager,
    terms_with_a_slash,
    usable_terms,
    validate_model_output,
)
from ai.core.index_signal_scorer import IndexSignalScore, IndexSignalScorer
from ai.core.local_glossary_candidates import TextBlock
from ai.epub_package import (
    find_member,
    is_toc_filename,
    load_epub_package,
    parse_xhtml,
    read_document,
    resolve_opf_href,
)
from ai.shared.atomic_write import atomic_write


_INDEX_DOC_HINTS = ("index", "idx", "glossary")
_PAGE_MEDIA_TYPES = {"application/xhtml+xml", "text/html"}  # as translation

# Content-based heuristics for Kindle/generic EPUBs where the index file
# isn't named "index.xhtml" but starts with alphabetical navigation markers.
_INDEX_CONTENT_MARKERS = (
    "[ a ][ b ][ c ]",  # Kindle-style alpha nav bar
    "[ a ][ b ]",
)

_INDEX_HEADING_HINTS = ("index", "glossary", "searchable terms", "terminology")
_INDEX_LINE_TAGS = {"h1", "h2", "h3", "p", "li", "dd", "dt"}
_INDEX_PAGE_TOKEN_RE = re.compile(r"(?:\d{1,4}(?:[-–]\d{1,4})?|[♣♦•·*†‡§¶])$")
_INDEX_LIKE_LINE_RE = re.compile(
    r"^[A-Za-z0-9].{1,160},\s*(?:\d{1,4}(?:[-–]\d{1,4})?|[♣♦•·*†‡§¶])(?:\s*,\s*(?:\d{1,4}(?:[-–]\d{1,4})?|[♣♦•·*†‡§¶]))*$"
)


def _looks_like_index_content(text: str) -> bool:
    """Return True if the plain-text content looks like a book index."""
    sample = text[:500].lower()
    return any(marker in sample for marker in _INDEX_CONTENT_MARKERS)


_INDEX_HEADING_WORDS = {"index", "glossary", "searchable", "terms", "索引", "术语表"}


def _is_placeholder_index_text(text: str) -> bool:
    """Return True for known placeholder/conversion boilerplate index pages."""
    normalized = " ".join(text.split()).strip().lower()
    if not normalized:
        return True
    if normalized in {"converted ebook", "converted ebook dead simple python"}:
        return True
    # A page with only a heading has no entries to extract terms from.
    return set(re.findall(r"\w+", normalized)) <= _INDEX_HEADING_WORDS


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _extract_candidate_lines(xhtml: str) -> list[str]:
    """Extract candidate text lines from common index-like block tags."""
    try:
        root = parse_xhtml(xhtml)
    except ET.ParseError:
        stripped = re.sub(r"<[^>]+>", "\n", xhtml)
        return [line.strip() for line in stripped.splitlines() if line.strip()]

    lines: list[str] = []
    for node in root.iter():
        tag = _local_name(node.tag).lower()
        if tag not in _INDEX_LINE_TAGS:
            continue
        line = " ".join("".join(node.itertext()).split()).strip()
        if line:
            lines.append(line)

    return lines


def _is_index_like_line(line: str) -> bool:
    """Return True when line resembles an index entry with page markers."""
    normalized = " ".join(line.split()).strip()
    if len(normalized) < 4 or len(normalized) > 180:
        return False
    if len(normalized.split()) > 16:
        return False
    if not _INDEX_LIKE_LINE_RE.match(normalized):
        return False

    tail = normalized.rsplit(",", 1)[-1].strip()
    return _INDEX_PAGE_TOKEN_RE.match(tail) is not None


def _looks_like_index_by_line_pattern(xhtml: str) -> bool:
    """Pass-3 heuristic for non-standard index documents."""
    lines = _extract_candidate_lines(xhtml)
    if len(lines) < 3:
        return False

    normalized_lines = [" ".join(line.split()).strip() for line in lines if line.strip()]
    if len(normalized_lines) < 3:
        return False

    heading_hint = any(
        any(hint in line.lower() for hint in _INDEX_HEADING_HINTS) for line in normalized_lines[:3]
    )
    index_like_lines = sum(1 for line in normalized_lines if _is_index_like_line(line))
    ratio = index_like_lines / len(normalized_lines)

    min_ratio = 0.45 if heading_hint else 0.6
    min_lines = 3 if heading_hint else 4
    return index_like_lines >= min_lines and ratio >= min_ratio


_BLOCK_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "dd", "dt", "td", "div", "blockquote"}
_SENTENCE_END_RE = re.compile(r"[.!?。！？][\"'”’)\]\s\d*†]*$")
_MIN_SENTENCE_BLOCK = 80
# calibre cuts one file into index_split_000, index_split_001, ...: every chapter has the name.
_SPLIT_FILE_RE = re.compile(r"_split_\d+", re.IGNORECASE)
# Signals by which the page itself, not its file name, says that it is an index.
_INDEX_MARKUP_REASONS = {"epub_type", "css_class", "heading"}


def _is_running_prose(xhtml: str) -> bool:
    """Whether most of the text sits in long blocks that end as sentences do."""
    try:
        nodes = list(parse_xhtml(xhtml).iter())
    except ET.ParseError:
        blocks = [" ".join(part.split()) for part in re.sub(r"<[^>]+>", "\n", xhtml).split("\n")]
    else:
        blocks = [
            " ".join("".join(node.itertext()).split())
            for node in nodes
            if _local_name(node.tag).lower() in _BLOCK_TAGS
            and not any(
                _local_name(child.tag).lower() in _BLOCK_TAGS
                for child in node.iter()
                if child is not node
            )
        ]
    total = sum(len(block) for block in blocks)
    prose = sum(
        len(block)
        for block in blocks
        if len(block) >= _MIN_SENTENCE_BLOCK and _SENTENCE_END_RE.search(block)
    )
    return prose * 2 > total


def _only_named_like_an_index(href: str, xhtml: str) -> bool:
    """Whether a page has "index" in its file name but reads like a chapter (Index Funds).

    A page that shows itself to be an index, by markup or by its lines, is never one of these.
    A glossary holds sentences, so its name is trusted.
    """
    if "glossary" in href.lower():
        return False
    if _INDEX_MARKUP_REASONS & set(
        IndexSignalScorer().score_document(href="", xhtml=xhtml).reasons
    ):
        return False
    if _looks_like_index_content(_xhtml_to_text(xhtml)) or _looks_like_index_by_line_pattern(xhtml):
        return False
    return bool(_SPLIT_FILE_RE.search(href)) or _is_running_prose(xhtml)


# Part of every glossary cache key. Raise it when a prompt below, the text it is given, or the
# handling of the reply changes, so that glossaries made the old way are extracted again.
EXTRACTOR_VERSION = 2

_EXTRACTION_PROMPT_TEMPLATE = """\
你是技术书籍翻译专家。从以下EPUB的Index和目录中提取**容易翻译错误**的关键术语。

<INDEX>
{index_content}
</INDEX>

<TOC>
{toc_content}
</TOC>

提取要求：
1. 优先选择专业术语、科学概念、作者原创新词
2. 包含重要人名、机构名、地名（如对翻译一致性有影响）
3. 优先识别"易混淆"的术语对（拼写相似但含义不同）
4. 标注作者原创的新概念（本书首次提出的术语）
5. 最多{max_terms}条术语（聚焦最关键的术语）

严格输出以下JSON格式，不要包含任何其他文字：
{{
  "critical_terminology": [
    {{
      "term": "原文术语",
      "suggested_translation": "建议的中文翻译（只写一个译法，不要用斜杠列出备选）",
      "alternatives": ["其他可接受的译法（可选）"],
      "negative_constraint": "NOT 容易混淆的错误翻译（可选，仅在有易混淆对时填写）",
      "reason": "为什么这个术语容易翻译错误或需要统一翻译",
      "priority": "critical"
    }}
  ]
}}

priority分级：critical（作者原创/核心概念）, high（高频技术术语）, medium（重要但非核心）
"""

_DEEP_SCAN_PROMPT_TEMPLATE = """\
你是技术书籍翻译专家。以下是一本书的完整正文内容（整本书 / whole-book）。

<BOOK_CONTEXT>
标题: {book_title}
总文档数: {doc_count}
总字符数: {char_count}
</BOOK_CONTEXT>

<WHOLE_BOOK>
{full_text}
</WHOLE_BOOK>

任务：通读整本书，提取**所有容易翻译错误**的关键术语（最多{max_terms}条）。

提取要求：
1. 优先选择专业术语、科学概念、作者原创新词
2. 包含重要人名、机构名、地名（如对翻译一致性有影响）
3. 优先识别"易混淆"的术语对（拼写相似但含义不同）
4. 标注作者原创的新概念（本书首次提出的术语）
5. 按重要性分级：critical（核心概念）, high（高频术语）, medium（次要）

严格输出以下JSON格式，不要包含任何其他文字：
{{
  "critical_terminology": [
    {{
      "term": "原文术语",
      "suggested_translation": "建议的中文翻译（只写一个译法，不要用斜杠列出备选）",
      "alternatives": ["其他可接受的译法（可选）"],
      "negative_constraint": "NOT 容易混淆的错误翻译（可选）",
      "reason": "为什么这个术语容易翻译错误或需要统一翻译",
      "priority": "critical|high|medium"
    }}
  ]
}}
"""

_FULL_INDEX_PROMPT_TEMPLATE = """\
你是技术书籍翻译专家。下面是一本书的Index（书后索引）和目录。

<INDEX>
{index_content}
</INDEX>

<TOC>
{toc_content}
</TOC>

任务：将Index中**所有顶级术语**翻译为中文，输出完整术语对照表。

规则：
1. 顶级条目（Index中非缩进的条目）= 必须全部翻译，一条不漏
2. 子条目（缩进的子项，如"  avoiding if statements"）= 跳过
3. 字母导航栏（如"[ A ][ B ][ C ]"）= 跳过
4. 页码引用（"2nd", "3rd" 等）= 忽略
5. 缩写/专有名词（如"AAA", "API", "SUT"）= term保留英文，suggested_translation填展开式译名
6. negative_constraint 仅在有易混淆错译时填写，否则省略此字段
7. priority: critical=本书核心概念, high=高频重要术语, medium=其他术语

严格输出以下JSON格式，不要包含任何其他文字：
{{
  "critical_terminology": [
    {{
      "term": "原文术语",
      "suggested_translation": "建议的中文翻译（只写一个译法，不要用斜杠列出备选）",
      "alternatives": ["其他可接受的译法（可选）"],
      "negative_constraint": "NOT 错误译法（可选）",
      "reason": "简短说明",
      "priority": "critical|high|medium"
    }}
  ]
}}
"""


def _is_index_document(document_path: str | None) -> bool:
    if not document_path:
        return False
    lowered = document_path.lower()
    return any(hint in lowered for hint in _INDEX_DOC_HINTS)


class _UnreadableDocument(Exception):
    """Term extraction works from whatever it can read, so callers skip the document."""


def _read(archive: zipfile.ZipFile, epub_path: Path, path: str) -> str:
    try:
        return read_document(archive, path)[1]
    except ValueError as exc:
        _report_skipped(epub_path, str(exc))
        raise _UnreadableDocument from exc


@lru_cache(maxsize=None)
def _report_skipped(epub_path: Path, reason: str) -> None:
    """Printed once per extraction: the detection passes read the same documents again."""
    print(f"[glossary] Skipped a document in {epub_path.name}: {reason}", flush=True)


def _xhtml_to_text(xhtml: str) -> str:
    """Extract plain text from XHTML, stripping all tags."""
    try:
        root = parse_xhtml(xhtml)
        return " ".join(root.itertext()).strip()
    except ET.ParseError:
        return re.sub(r"<[^>]+>", " ", xhtml).strip()


def _file_name(archive: zipfile.ZipFile, path: str) -> str:
    """The name of the file itself, by which translation judges it; the manifest may spell it
    percent-encoded. A missing file keeps its manifest name: the read that follows reports it."""
    try:
        return find_member(archive, path)
    except ValueError:
        return path


def _separate_mixed_index(text: str) -> tuple[str, str]:
    """Separate mixed English+Chinese index content into two parts.

    Detects lines that appear to be English terms followed by Chinese translations
    and returns (english_lines, chinese_lines) as separate texts.

    Example input:
        AAA (arrange, act, and assert) pattern
        arrange, act, and assert pattern.
        AAA（安排、执行和断言）模式
        安排、执行和断言模式。

    Returns:
        (english_text, chinese_text) — each is a block of lines
    """
    lines = text.split("\n")
    english_lines = []
    chinese_lines = []

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue

        # Simple heuristic: if line has mostly CJK characters (>50% Chinese/Japanese/Korean)
        # it's likely Chinese translation
        cjk_count = sum(1 for c in stripped if ord(c) > 0x4E00)
        cjk_ratio = cjk_count / len(stripped) if stripped else 0

        if cjk_ratio > 0.3:  # >30% CJK chars → likely Chinese
            chinese_lines.append(line)
        else:
            english_lines.append(line)

    return "\n".join(english_lines), "\n".join(chinese_lines)


def _select_scored_index_text(epub_path: Path) -> str:
    """Text of the strongest index candidate; see ``_select_scored_index``."""
    return _select_scored_index(epub_path)[0]


def _select_scored_index(epub_path: Path) -> tuple[str, str | None]:
    """Select index/glossary text using signal-based scoring.

    Scans all spine documents and scores them for index/glossary signals
    (epub:type, CSS classes, filename hints, heading markers, line patterns).
    Returns text from the strongest candidate (highest score), not the first strong.

    This is the Tier 1 detector that handles non-standard EPUB structures
    (e.g., epub:type="glossary", ix01.xhtml, class="index").

    Returns:
        Extracted index text from the highest-scoring document, or empty string.
    """
    scorer = IndexSignalScorer()
    model = load_epub_package(epub_path)

    best_score: IndexSignalScore | None = None
    best_text = ""
    best_href: str | None = None

    with zipfile.ZipFile(epub_path, "r") as zf:
        for idref in model.spine_itemrefs:
            item = model.manifest_items.get(idref)
            if item is None:
                continue

            resolved_path = resolve_opf_href(model.opf_path, item.href)
            try:
                raw = _read(zf, epub_path, resolved_path)
            except _UnreadableDocument:
                continue

            score = scorer.score_document(href=item.href, xhtml=raw)
            if not scorer.is_strong_candidate(score) or _only_named_like_an_index(item.href, raw):
                continue

            extracted = _xhtml_to_text(raw)
            if _is_placeholder_index_text(extracted):
                continue

            # Keep the candidate with the highest score
            if best_score is None or score.total > best_score.total:
                best_score = score
                # Separate mixed English+Chinese if needed
                english_part, _ = _separate_mixed_index(extracted)
                best_text = english_part if english_part.strip() else extracted
                best_href = item.href

    return best_text, best_href


@dataclass(frozen=True)
class IndexAndToc:
    """The index and TOC text that term extraction reads, and the index document it came from."""

    index_text: str
    toc_text: str
    index_href: str | None


def extract_epub_index_and_toc(epub_path: Path) -> tuple[str, str]:
    """(index_text, toc_text); see ``locate_index_and_toc``."""
    located = locate_index_and_toc(epub_path)
    return located.index_text, located.toc_text


def locate_index_and_toc(epub_path: Path) -> IndexAndToc:
    """Extract plain text from Index and TOC documents inside the EPUB.

    Detection is four-stage (Tier 1):
    0. Signal-scored detection — scans all spine docs for strong index/glossary
       signals (epub:type, CSS classes, filename hints, heading markers).
       Handles non-standard structures (ix01.xhtml, class="glossary", etc.).
    1. Filename hints ("index", "idx") — fast, works for standard EPUB naming. A chapter
       that only has such a name (Index Funds, index_split_003) does not count, here or in 0.
    2. Content heuristics — scans the last 10 spine docs in reverse for
       alphabetical nav markers (e.g. Kindle format uses "[ A ][ B ][ C ]").
    3. Line-pattern heuristics — scans tail spine docs for index-like entry lines
       with page-marker tokens and heading hints ("Index", "Searchable Terms").

    Also handles mixed English+Chinese index content by separating them
    and preferring English for terminology extraction.

    Returns:
        The index and TOC text (either may be empty) and the index document's href.
    """
    _report_skipped.cache_clear()  # a new extraction names its skipped documents again
    model = load_epub_package(epub_path)
    toc_text = ""

    # Pass 0: Signal-scored detection (Tier 1 enhancement)
    # Checks ALL spine docs for strong index/glossary signals before fallback passes
    index_text, index_href = _select_scored_index(epub_path)

    with zipfile.ZipFile(epub_path, "r") as zf:
        # Pass 1: filename-based detection + TOC
        weak_index_candidate = ""
        weak_index_href: str | None = None
        for item_id, item in model.manifest_items.items():
            resolved_path = resolve_opf_href(model.opf_path, item.href)

            is_page = item.media_type in _PAGE_MEDIA_TYPES  # not index.css
            if is_page and _is_index_document(item.href) and not index_text:
                try:
                    raw = _read(zf, epub_path, resolved_path)
                    extracted = _xhtml_to_text(raw)
                    if _is_placeholder_index_text(extracted) or _only_named_like_an_index(
                        item.href, raw
                    ):
                        continue
                    if _looks_like_index_content(extracted) or _looks_like_index_by_line_pattern(
                        raw
                    ):
                        english_part, chinese_part = _separate_mixed_index(extracted)
                        index_text = english_part if english_part.strip() else extracted
                        index_href = item.href
                        continue
                    if not weak_index_candidate:
                        weak_index_candidate = extracted
                        weak_index_href = item.href
                        continue
                    # Separate mixed English+Chinese if needed
                    english_part, chinese_part = _separate_mixed_index(extracted)
                    # Use English part if available (more valuable for terminology)
                    index_text = english_part if english_part.strip() else extracted
                    index_href = item.href
                except _UnreadableDocument:
                    pass

            if model.toc_item_id and item_id == model.toc_item_id and not toc_text:
                try:
                    raw = _read(zf, epub_path, resolved_path)
                    extracted = _xhtml_to_text(raw)
                    # Same separation for TOC
                    english_part, chinese_part = _separate_mixed_index(extracted)
                    toc_text = english_part if english_part.strip() else extracted
                except _UnreadableDocument:
                    pass
        if not index_text and weak_index_candidate:
            english_part, chinese_part = _separate_mixed_index(weak_index_candidate)
            index_text = english_part if english_part.strip() else weak_index_candidate
            index_href = weak_index_href

        # Pass 2: content-based fallback for Kindle/non-standard EPUBs
        if not index_text and model.spine_itemrefs:
            spine_tail = list(model.spine_itemrefs)[-10:]
            for idref in reversed(spine_tail):
                item = model.manifest_items.get(idref)
                if not item:
                    continue
                resolved_path = resolve_opf_href(model.opf_path, item.href)
                try:
                    raw = _read(zf, epub_path, resolved_path)
                    candidate = _xhtml_to_text(raw)
                    if _looks_like_index_content(candidate):
                        # Separate mixed content here too
                        english_part, chinese_part = _separate_mixed_index(candidate)
                        index_text = english_part if english_part.strip() else candidate
                        index_href = item.href
                        break
                except _UnreadableDocument:
                    pass

        # Pass 3: content-pattern fallback for non-standard index docs
        if not index_text and model.spine_itemrefs:
            spine_tail = list(model.spine_itemrefs)[-10:]
            for idref in reversed(spine_tail):
                item = model.manifest_items.get(idref)
                if not item:
                    continue
                resolved_path = resolve_opf_href(model.opf_path, item.href)
                try:
                    raw = _read(zf, epub_path, resolved_path)
                    if _looks_like_index_by_line_pattern(raw):
                        extracted = _xhtml_to_text(raw)
                        english_part, chinese_part = _separate_mixed_index(extracted)
                        index_text = english_part if english_part.strip() else extracted
                        index_href = item.href
                        break
                except _UnreadableDocument:
                    pass

    return IndexAndToc(index_text, toc_text, index_href if index_text else None)


def index_document(epub_path: Path) -> str | None:
    """The archive member that holds the book's index, as segment IDs name it."""
    href = locate_index_and_toc(epub_path).index_href
    if href is None:
        return None
    opf_path = load_epub_package(epub_path).opf_path
    with zipfile.ZipFile(epub_path, "r") as zf:
        return find_member(zf, resolve_opf_href(opf_path, href))


def has_usable_index(epub_path: Path, index_text: str) -> bool:
    """Whether automatic extraction may read this index; short text needs the signal detector."""
    return len(index_text) > 100 or bool(_select_scored_index_text(epub_path))


def build_index_extraction_prompt(index_text: str, toc_text: str, max_terms: int) -> str:
    """The Tier 1 extraction prompt, as the single-model path sends it."""
    return _build_extraction_prompt(index_text, toc_text, max_terms)


def parse_glossary_reply(raw_output: str) -> dict[str, object]:
    """Parse one extraction reply, as the single-model path does."""
    return _validate_and_parse_glossary(raw_output)


_EPUB3_TOC_NAV_RE = re.compile(r"<nav\b[^>]*\bepub:type\s*=\s*[\"'][^\"']*\btoc\b", re.IGNORECASE)
_TITLE_PAGE_TYPE_RE = re.compile(
    r"\bepub:type\s*=\s*[\"'][^\"']*\b(?:titlepage|halftitlepage|cover)\b", re.IGNORECASE
)
_TITLE_PAGE_HINT_RE = re.compile(r"(?<![a-z0-9])(?:title|cover)", re.IGNORECASE)


def body_documents(epub_path: Path, index_href: str | None) -> list[str]:
    """Plain text of the spine documents that hold the book's body (SPEC-028 §3.3).

    Excluded: the index document the extraction read, the navigation and TOC documents, and
    title or cover pages.
    """
    model = load_epub_package(epub_path)
    texts: list[str] = []
    with zipfile.ZipFile(epub_path, "r") as zf:
        for idref in model.spine_itemrefs:
            item = model.manifest_items.get(idref)
            if item is None or idref == model.toc_item_id:
                continue
            name = _file_name(zf, resolve_opf_href(model.opf_path, item.href))
            if (
                item.href == index_href
                or "nav" in item.properties.split()
                or is_toc_filename(name)
                or _TITLE_PAGE_HINT_RE.search(Path(name).stem)
            ):
                continue
            try:
                raw = _read(zf, epub_path, resolve_opf_href(model.opf_path, item.href))
            except _UnreadableDocument:
                continue
            if _EPUB3_TOC_NAV_RE.search(raw) or _TITLE_PAGE_TYPE_RE.search(raw):
                continue  # an undeclared table of contents, or a semantically marked title page
            text = _xhtml_to_text(raw)
            if text.strip():
                texts.append(text)
    return texts


def book_title(epub_path: Path) -> str:
    """The package's dc:title, or the file name without its extension."""
    model = load_epub_package(epub_path)
    with zipfile.ZipFile(epub_path, "r") as zf:
        try:
            opf = _read(zf, epub_path, model.opf_path)
        except _UnreadableDocument:
            return epub_path.stem
    found = re.search(r"<dc:title[^>]*>(.*?)</dc:title>", opf, re.DOTALL)
    title = html.unescape(" ".join(found.group(1).split())) if found else ""
    return title or epub_path.stem


def _build_extraction_prompt(
    index_text: str, toc_text: str, max_terms: int, full_index: bool = False
) -> str:
    """Format the extraction prompt with index and TOC content."""
    if full_index:
        return _FULL_INDEX_PROMPT_TEMPLATE.format(
            index_content=index_text or "(no index found)",
            toc_content=toc_text or "(no TOC found)",
        )
    return _EXTRACTION_PROMPT_TEMPLATE.format(
        index_content=index_text or "(no index found)",
        toc_content=toc_text or "(no TOC found)",
        max_terms=max_terms,
    )


def _validate_and_parse_glossary(raw_output: str) -> dict[str, object]:
    """Parse and validate model output as glossary JSON.

    Strips markdown code fences if present, then validates schema.

    Raises:
        ValueError: If JSON is invalid or missing 'critical_terminology' key.
    """
    glossary = validate_model_output(raw_output)
    flagged = terms_with_a_slash(glossary)
    if flagged:
        print(
            "[glossary] These translations contain a slash and may offer a choice; "
            f"check them in the term report: {', '.join(flagged)}",
            flush=True,
        )
    return glossary


def extract_glossary_from_epub(
    epub_path: Path,
    output_path: Path,
    translate_fn: Callable[[str], str],
    max_terms: int = 50,
    full_index: bool = False,
    mode: str = "auto",
) -> dict[str, object]:
    """Extract terminology from EPUB and write glossary JSON to output_path.

    Args:
        epub_path: Source EPUB file.
        output_path: Where to write the extracted glossary JSON.
        translate_fn: Callable(prompt: str) -> str. Takes the extraction prompt
                      and returns the model's raw text response.
        max_terms: Maximum number of terms to extract (ignored when full_index=True).
        full_index: When True, translate ALL top-level index entries instead of
                    selecting the most critical ones. More comprehensive but produces
                    a larger glossary.
        mode: "auto" (reads the index and stops without one) or "deep-scan" (the whole book).

    Returns:
        A report dict with keys: tier, docs, chars, candidate_count, term_count, skip_reason (optional).

    Raises:
        ValueError: When "auto" finds no usable index, or for another mode. No model is called.
    """
    if mode not in ("auto", "deep-scan"):
        raise ValueError(f"Unknown term extraction mode {mode!r}; use auto or deep-scan")
    print(f"[glossary] Extracting from: {epub_path.name}", flush=True)
    display_mode = "full-index" if full_index else mode
    print(f"[glossary] Mode: {display_mode} (max {max_terms} terms)", flush=True)

    # Tier 1: Try index/TOC extraction for auto mode
    if mode == "auto":
        index_text, toc_text = extract_epub_index_and_toc(epub_path)
        print(
            f"[glossary] Index: {len(index_text)} chars, TOC: {len(toc_text)} chars",
            flush=True,
        )

        has_strong_index = has_usable_index(epub_path, index_text)

        if has_strong_index:
            # Tier 1: Use index-based extraction
            print("[glossary] Using Tier 1 (index-based extraction)", flush=True)
            prompt = _build_extraction_prompt(
                index_text, toc_text, max_terms, full_index=full_index
            )
            # --full-index asks for every top-level entry, so max_terms does not cut it.
            terms_count = _write_glossary(
                translate_fn(prompt),
                max_terms=None if full_index else max_terms,
                output_path=output_path,
                tier="Tier 1",
            )
            return {
                "tier": "index",
                "docs": 0,
                "chars": len(index_text) + len(toc_text),
                "candidate_count": 0,
                "term_count": terms_count,
            }

        # A whole-book request can use a large share of quota, so only the owner starts one.
        raise ValueError(
            "Cannot extract terms automatically: this EPUB has no usable back-of-book index "
            f"(found {len(index_text)} characters of index text). Automatic extraction never "
            "scans a whole book. To continue, ask for the whole-book scan with "
            "--glossary-mode deep-scan (glossary_mode=deep-scan on the upload), or supply the "
            "terms with --glossary PATH."
        )

    # Tier 3: Deep-scan (whole-book extraction)
    print("[glossary] Using Tier 3 (deep-scan whole-book extraction)", flush=True)
    blocks = _collect_spine_blocks(epub_path)
    if not blocks:
        raise ValueError("Cannot extract glossary: EPUB has no readable content blocks.")

    # Collect full text
    full_text_parts = [block.text for block in blocks]
    full_text = "\n\n".join(full_text_parts)
    total_chars = len(full_text)
    doc_count = len(blocks)

    print(f"[glossary] Payload: docs={doc_count}, chars={total_chars}", flush=True)

    # Build deep-scan prompt
    book_title = "Unknown"

    prompt = _DEEP_SCAN_PROMPT_TEMPLATE.format(
        book_title=book_title,
        doc_count=doc_count,
        char_count=total_chars,
        full_text=full_text,
        max_terms=max_terms,
    )

    terms_count = _write_glossary(
        translate_fn(prompt), max_terms=max_terms, output_path=output_path, tier="Tier 3"
    )
    return {
        "tier": "deep-scan",
        "docs": doc_count,
        "chars": total_chars,
        "candidate_count": 0,
        "term_count": terms_count,
    }


def _write_glossary(raw_output: str, *, max_terms: int | None, output_path: Path, tier: str) -> int:
    """Parse one extraction reply, keep at most max_terms, write it, and return the count.

    The file is a reusable cache, so only a glossary that loads is written, entries
    without a term or translation are dropped, a term repeated with other casing keeps
    its first entry, and the write is atomic.
    """
    glossary = _validate_and_parse_glossary(raw_output)
    entries = glossary["critical_terminology"]
    if not isinstance(entries, list):
        raise ValueError("Model glossary output 'critical_terminology' must be a list")
    kept = usable_terms(entries)
    if len(kept) < len(entries):
        print(
            f"[glossary] Dropped {len(entries) - len(kept)} malformed, empty or repeated entries",
            flush=True,
        )
    glossary["critical_terminology"] = kept[:max_terms]
    GlossaryManager.from_dict(glossary, source="Model glossary output")
    terms_count = len(glossary["critical_terminology"])  # type: ignore[arg-type]
    print(f"[glossary] Extracted {terms_count} terms ({tier})", flush=True)
    atomic_write(output_path, json.dumps(glossary, ensure_ascii=False, indent=2))
    print(f"[glossary] Written to: {output_path}", flush=True)
    return terms_count


def is_usable_glossary(path: Path) -> bool:
    """True when ``path`` holds a glossary that loads; a broken cache counts as absent."""
    try:
        GlossaryManager.from_json_file(path)
    except (OSError, ValueError):
        return False
    return True


def _collect_spine_blocks(epub_path: Path) -> list[TextBlock]:
    """Collect text blocks from EPUB spine with labels and weights for local candidate ranking.

    Skips TOC/navigation boilerplate and retains front/body/back matter with appropriate
    weight bias for tie-breaking in candidate ranking.

    Args:
        epub_path: Path to the EPUB file

    Returns:
        List of TextBlock instances with text, label, and weight metadata

    Block labeling strategy:
        - "front": First ~10% of spine (preface, foreword, etc.) — weight 1.5
        - "back": Last ~10% of spine (appendix, index, etc.) — weight 1.2
        - "body": Middle ~80% of spine (main chapters) — weight 1.0

    Filtering:
        - Skips TOC documents (identified by filename hints: "toc", "contents")
        - Skips nav document declared via spine@toc (model.toc_item_id)
        - Skips empty or whitespace-only blocks
    """
    model = load_epub_package(epub_path)
    blocks: list[TextBlock] = []

    # Filter out TOC (both by filename hints and by spine@toc declaration)
    with zipfile.ZipFile(epub_path, "r") as zf:
        content_items = [
            (idx, idref)
            for idx, idref in enumerate(model.spine_itemrefs)
            if idref in model.manifest_items
            and idref != model.toc_item_id  # Skip nav/toc declared via spine@toc
            and not is_toc_filename(
                _file_name(zf, resolve_opf_href(model.opf_path, model.manifest_items[idref].href))
            )
        ]

    if not content_items:
        return blocks

    total_content_items = len(content_items)

    # Define front/back matter thresholds (10% on each end, min 1 item)
    # For small EPUBs (< 10 items), only mark first and last items
    front_threshold = max(1, total_content_items // 10)
    back_start = total_content_items - max(1, total_content_items // 10)

    with zipfile.ZipFile(epub_path, "r") as zf:
        for content_idx, (_, idref) in enumerate(content_items):
            item = model.manifest_items[idref]

            # Determine label and weight based on position in content spine
            if content_idx < front_threshold:
                label = "front"
                weight = 1.5
            elif content_idx >= back_start:
                label = "back"
                weight = 1.2
            else:
                label = "body"
                weight = 1.0

            # Extract text from document
            resolved_path = resolve_opf_href(model.opf_path, item.href)
            try:
                raw = _read(zf, epub_path, resolved_path)
                text = _xhtml_to_text(raw)

                # Skip empty or whitespace-only blocks
                if not text or not text.strip():
                    continue

                blocks.append(TextBlock(text=text, label=label, weight=weight))

            except _UnreadableDocument:
                continue

    return blocks
