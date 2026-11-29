"""Checkpoint identity inputs: source signatures, the EPUB segmenter signature,
and default batch bounds. Changing a value here changes whether existing
checkpoints resume.
"""

from __future__ import annotations

import hashlib
from pathlib import Path


ACTIVE_EPUB_SEGMENTER_SIGNATURE = "epub-leaf-block-v4-source-only-bibliography"
DEFAULT_BATCH_CHARS_PRO_EPUB = 60_000
DEFAULT_BATCH_CHARS_STANDARD_EPUB = 60_000


def compute_content_signature(input_file: Path) -> str:
    with input_file.open("rb") as stream:
        return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()


def compute_input_signature(input_file: Path) -> str:
    """Legacy metadata fingerprint; never use as a content digest."""
    stat = input_file.stat()
    payload = f"{input_file.resolve()}|{stat.st_size}|{stat.st_mtime_ns}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def resolve_positive_int_config(
    scope: dict[str, object],
    *,
    key: str,
    default: int,
) -> int:
    raw = scope.get(key, default)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        raise ValueError(f"{key} must be a positive integer")
    return raw


def resolve_default_batch_chars(
    *,
    is_pro: bool,
    config: dict[str, object] | None,
) -> int:
    resilience = (config or {}).get("epub_resilience", {})
    if not isinstance(resilience, dict):
        resilience = {}
    if is_pro:
        return resolve_positive_int_config(
            resilience,
            key="pro_epub_max_batch_chars",
            default=DEFAULT_BATCH_CHARS_PRO_EPUB,
        )
    return resolve_positive_int_config(
        resilience,
        key="standard_epub_max_batch_chars",
        default=DEFAULT_BATCH_CHARS_STANDARD_EPUB,
    )
