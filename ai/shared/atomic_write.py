"""The one way to replace a small file so that a crash leaves the old or the new one."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path


def atomic_write(path: Path, data: str | bytes) -> None:
    """Replace ``path`` with ``data``, synced to disk together with its folder entry.

    The temporary file sits beside the target, named ``.<start of stem>-*``, and is
    removed on any failure. If only the final folder sync fails, the error is raised but the new
    content is already in place.
    """
    # The name is cut so that a target near the 255-byte limit can still be written.
    content = data.encode("utf-8") if isinstance(data, str) else data
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=f".{path.stem[:40]}-", delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException as exc:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as cleanup_error:
                # The write failure is the error to act on; the leftover is only a note.
                exc.add_note(f"temporary file not removed: {temporary} ({cleanup_error})")
        raise
    descriptor = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
