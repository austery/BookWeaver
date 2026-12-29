"""Replacing a file leaves the old content or the new, and nothing else."""

import os
import stat
from pathlib import Path

import pytest

from ai.shared.atomic_write import atomic_write


@pytest.mark.parametrize("failing", ["fsync", "replace"])
def test_a_failed_write_keeps_the_old_file_and_no_temporary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    target = tmp_path / "new-folder" / "run.json"
    atomic_write(target, "旧")

    def fail(*_: object) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(os, failing, fail)
        with pytest.raises(OSError, match="disk full"):
            atomic_write(target, "新")

    assert target.read_text(encoding="utf-8") == "旧"
    assert list(target.parent.iterdir()) == [target]
    atomic_write(target, "新".encode())
    assert target.read_text(encoding="utf-8") == "新"


def test_the_file_is_synced_before_and_its_folder_after_the_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    steps: list[str] = []
    real_sync, real_replace = os.fsync, os.replace

    def sync(descriptor: int) -> None:
        folder = stat.S_ISDIR(os.fstat(descriptor).st_mode)
        steps.append("sync folder" if folder else "sync file")
        real_sync(descriptor)

    def replace(source: Path, target: Path) -> None:
        steps.append("replace")
        real_replace(source, target)

    monkeypatch.setattr(os, "fsync", sync)
    monkeypatch.setattr(os, "replace", replace)
    atomic_write(tmp_path / "run.json", "{}")

    assert steps == ["sync file", "replace", "sync folder"]


def test_a_name_near_the_length_limit_can_be_written(tmp_path: Path) -> None:
    for target in (tmp_path / ("a" * 250 + ".json"), tmp_path / ("书" * 80 + ".json")):
        atomic_write(target, "{}")
        assert target.read_text() == "{}"
