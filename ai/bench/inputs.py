"""Resolve and pin the local inputs for a chapter benchmark."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from ai.adapters.providers._delimiter import PROTOCOL_SEGMENT_TAGS, segment_overhead
from ai.adapters.sources.epub_adapter import EpubSourceAdapter
from ai.core.batcher import TextBatcher
from ai.core.engine import EngineConfig
from ai.core.glossary import GlossaryManager
from ai.identity import ACTIVE_EPUB_SEGMENTER_SIGNATURE, compute_content_signature
from ai.model_profiles import ResolvedModel, enabled_presets, resolve_preset
from ai.ports.source import Segment
from ai.prompt_preparation import PromptPreparation, build_system_prompt

PRODUCTION_DESIGN = ACTIVE_EPUB_SEGMENTER_SIGNATURE
SINGLE_SEGMENT_DESIGN = f"{PRODUCTION_DESIGN}:one-segment-batches"


def checkout_root() -> Path:
    """Find a BookWeaver checkout from the current working directory."""
    cwd = Path.cwd()
    for root in (cwd, *cwd.parents):
        if (root / ".git").exists():
            if all(
                (root / name).is_file()
                for name in (
                    "ai/cli.py",
                    "config/schemas/bench-plan.schema.json",
                    "config/schemas/bench-baseline.schema.json",
                    "bench/suites/smoke.json",
                    "bench/suites/standard.json",
                )
            ):
                return root
            break
    raise ValueError("Run this command from a BookWeaver checkout with uv run bookweaver bench")


@dataclass(frozen=True)
class Chapter:
    id: str
    source: EpubSourceAdapter
    segments: list[Segment]


def load_suite(root: Path, suite: str) -> tuple[str, list[Chapter]]:
    suite_data = json.loads((root / f"bench/suites/{suite}.json").read_text(encoding="utf-8"))
    books_path = root / "bench/books.local.json"
    if not books_path.is_file():
        raise ValueError(
            "Copy bench/books.local.example.json to bench/books.local.json and set EPUB paths"
        )
    books = json.loads(books_path.read_text(encoding="utf-8"))
    if not isinstance(suite_data, dict) or not suite_data or not isinstance(books, dict):
        raise ValueError("Benchmark suite and book map must be JSON objects")
    chapters = []
    bindings = []
    for book_id, indexes in suite_data.items():
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,75}", book_id):
            raise ValueError("Benchmark book IDs must be lowercase slugs")
        if (
            not isinstance(indexes, list)
            or not indexes
            or any(type(index) is not int or index < 0 for index in indexes)
            or len(set(indexes)) != len(indexes)
        ):
            raise ValueError(f"Expected distinct nonnegative chapter indexes for {book_id}")
        raw_path = books.get(book_id)
        if not isinstance(raw_path, str) or not raw_path:
            raise ValueError(f"Set the EPUB path for {book_id} in bench/books.local.json")
        path = root / Path(raw_path).expanduser()
        if path.suffix.lower() != ".epub" or not path.is_file():
            raise ValueError(f"Set a valid EPUB path for {book_id} in bench/books.local.json")
        signature = compute_content_signature(path)
        for index in indexes:
            chapter_id = f"{book_id}:{index}"
            source = EpubSourceAdapter(path, chapter_index=index)
            try:
                segments = source.get_segments()
            except (BadZipFile, KeyError, ParseError, ValueError) as exc:
                raise ValueError(f"Cannot read suite chapter {chapter_id}") from exc
            if not segments:
                raise ValueError(f"No translatable segments in suite chapter {chapter_id}")
            bindings.append((chapter_id, signature))
            chapters.append(Chapter(chapter_id, source, segments))
    suite_digest = hashlib.sha256(json.dumps(bindings).encode()).hexdigest()
    return f"chapter-{suite}-{suite_digest}", chapters


@dataclass(frozen=True)
class Prompts:
    glossary_sha256: str
    terms: list[dict[str, object]]
    # Look up the approved effective prompt by its digest.
    by_hash: dict[str, str]


def load_prompts(root: Path) -> Prompts:
    path = root / "bench/glossary.local.json"
    glossary_bytes = path.read_bytes() if path.exists() else b'{"critical_terminology":[]}'
    payload = json.loads(glossary_bytes)
    if not isinstance(payload, dict):
        raise ValueError("Benchmark glossary must be a JSON object")
    glossary = GlossaryManager.from_dict(payload)
    preparation = PromptPreparation.from_config(
        {}, output_lang="zh", custom_prompt=None, immersive=True
    )
    alternate_path = root / "bench/prompt.local.txt"
    instruction = (
        alternate_path.read_text(encoding="utf-8")
        if alternate_path.exists()
        else "Preserve every claim and qualification in its original paragraph."
    )
    prompts = (
        build_system_prompt(
            preparation.language,
            glossary_block=glossary.format_block(),
            custom_prompt=custom,
            immersive=True,
        )
        for custom in (None, instruction)
    )
    return Prompts(
        hashlib.sha256(glossary_bytes).hexdigest(),
        glossary.terms,
        {hashlib.sha256(prompt.encode()).hexdigest(): prompt for prompt in prompts},
    )


def model_pin(model: ResolvedModel) -> dict[str, str | None]:
    return {"id": model.model_id, "effort": model.effort}


def resolve_arm_model(model: dict[str, Any], runtime_id: str) -> ResolvedModel:
    for preset in enabled_presets():
        if (preset.runtime, preset.model_id, preset.effort) == (
            runtime_id,
            model["id"],
            model["effort"],
        ):
            return resolve_preset(preset.name)
    raise ValueError("The plan's model and runtime do not match an enabled preset")


def engine_config(prompt: str, design: str) -> EngineConfig:
    limits = {PRODUCTION_DESIGN: 200, SINGLE_SEGMENT_DESIGN: 1}
    if design not in limits:
        raise ValueError("The plan's design is unavailable in this checkout")
    return EngineConfig(
        system_prompt=prompt,
        separator_overhead=segment_overhead(PROTOCOL_SEGMENT_TAGS),
        max_batch_segments=limits[design],
    )


def estimate_batches(chapters: list[Chapter], design: str) -> int:
    config = engine_config("", design)
    batcher = TextBatcher(
        config.max_batch_chars,
        config.separator_overhead,
        max_batch_segments=config.max_batch_segments,
    )
    return sum(
        len(batcher.plan_batches([segment.text for segment in chapter.segments]))
        for chapter in chapters
    )
