"""Durable checkpoint behavior through the filesystem store interface."""

from pathlib import Path
from dataclasses import replace
from typing import get_args
import os
import json

import pytest

from ai.checkpoint_store import (
    _KNOWN_BACKENDS,
    _KNOWN_PROVIDERS,
    CheckpointError,
    CheckpointIdentity,
    CheckpointMismatchError,
    CheckpointStore,
    SegmentRecord,
)
from ai.ports.model import CliRuntime, ProviderName


def identity() -> CheckpointIdentity:
    return CheckpointIdentity(
        input_signature="sha256:book",
        input_format="epub",
        segmenter_signature="v3",
        output_lang="zh",
        profile="flash",
        effort="low",
        system_prompt_hash="sha256:prompt",
        protocol="segment_tags",
        max_batch_chars=60000,
        separator_overhead=6,
    )


def test_committed_segments_restore_with_their_provenance(tmp_path: Path) -> None:
    record = SegmentRecord(
        "译文",
        "flash",
        "cli",
        "antigravity",
        "gemini-4-hydrogen-low",
        "low",
        "2026-09-07T00:00:00Z",
    )
    with CheckpointStore(tmp_path) as store:
        assert store.load(identity(), segment_ids={"chapter::0"}) == {}
        store.save(identity(), {"chapter::0": record})
    with CheckpointStore(tmp_path) as store:
        assert store.load(identity(), segment_ids={"chapter::0"}) == {"chapter::0": record}


@pytest.mark.parametrize(
    "provider,backend,model",
    [
        ("anthropic", "any_llm", "claude-sonnet-5-5"),
        ("gemini", "any_llm", "gemini-2.5-flash"),
        ("api", "gemini_api", "gemini-2.5-flash"),
    ],
)
def test_metered_and_historical_api_provenance_reload(
    tmp_path: Path, provider: str, backend: str, model: str
) -> None:
    record = SegmentRecord("译文", "flash", provider, backend, model, None, "2026-11-07T00:00:00Z")
    selected = replace(identity(), effort=None)
    with CheckpointStore(tmp_path) as store:
        store.load(selected, segment_ids={"a"})
        store.save(selected, {"a": record})
    with CheckpointStore(tmp_path) as store:
        assert store.load(selected, segment_ids={"a"}) == {"a": record}


def test_unknown_provenance_is_still_rejected(tmp_path: Path) -> None:
    record = SegmentRecord("译文", "flash", "gemini", "any_llm", "m", None, None)
    with CheckpointStore(tmp_path) as store:
        store.load(identity(), segment_ids={"a"})
        store.save(identity(), {"a": record})
    path = tmp_path / "checkpoint.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["segments"]["a"]["provider"] = "mystery"
    path.write_text(json.dumps(data), encoding="utf-8")
    with CheckpointStore(tmp_path) as store:
        with pytest.raises(CheckpointError, match="provenance"):
            store.load(identity(), segment_ids={"a"})


@pytest.mark.parametrize(
    "field,value,reason",
    [
        ("backend", "new-runtime", "provenance"),
        ("provider", "mystery", "provenance"),
        ("profile", "turbo", "provenance"),
        ("translated", " ", "empty"),
    ],
)
def test_a_record_load_would_refuse_is_never_saved(
    tmp_path: Path, field: str, value: str, reason: str
) -> None:
    good = SegmentRecord("译文", "flash", "cli", "antigravity", "m", None, None)
    with CheckpointStore(tmp_path) as store:
        store.save(identity(), {"a": good})
        with pytest.raises(CheckpointError, match=reason):
            store.save(identity(), {"a": good, "b": replace(good, **{field: value})})
        # The checkpoint from before the refused save still resumes.
        assert store.load(identity(), segment_ids={"a", "b"}) == {"a": good}


def test_the_checkpoint_accepts_every_runtime_and_provider_the_ports_name() -> None:
    assert {*get_args(CliRuntime), "any_llm"} <= set(_KNOWN_BACKENDS)
    assert set(get_args(ProviderName)) <= set(_KNOWN_PROVIDERS)


def test_a_checkpoint_planned_with_other_framing_overhead_needs_force(tmp_path: Path) -> None:
    record = SegmentRecord("译文", "flash", "cli", "antigravity", "m", None, None)
    current = replace(identity(), separator_overhead=30)
    with CheckpointStore(tmp_path) as store:
        store.save(identity(), {"a": record})
        with pytest.raises(CheckpointMismatchError, match="separator_overhead"):
            store.load(current, segment_ids={"a"})
        assert store.load(current, segment_ids={"a"}, force=True) == {"a": record}


def test_second_writer_is_rejected(tmp_path: Path) -> None:
    with CheckpointStore(tmp_path):
        with pytest.raises(CheckpointError, match="Another run"):
            with CheckpointStore(tmp_path):
                pass


def test_failed_replacement_preserves_previous_committed_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = SegmentRecord("译文", "flash", "cli", "antigravity", "model", "low", None)
    with CheckpointStore(tmp_path) as store:
        store.save(identity(), {"a": record})

        def failed_replace(source: object, destination: object) -> None:
            raise OSError("simulated disk failure")

        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", failed_replace)
            with pytest.raises(CheckpointError):
                store.save(identity(), {"a": record, "b": record})
        assert store.load(identity(), segment_ids={"a", "b"}) == {"a": record}
    assert not list(tmp_path.glob(".checkpoint-*"))


def test_hard_mismatch_cannot_be_forced_but_effort_can(tmp_path: Path) -> None:
    with CheckpointStore(tmp_path) as store:
        store.save(identity(), {})
        with pytest.raises(CheckpointMismatchError):
            store.load(
                replace(identity(), input_signature="different"), segment_ids=set(), force=True
            )
        with pytest.raises(CheckpointMismatchError):
            store.load(replace(identity(), effort="high"), segment_ids=set())
        assert store.load(replace(identity(), effort="high"), segment_ids=set(), force=True) == {}


def test_corrupt_canonical_document_does_not_fall_back(tmp_path: Path) -> None:
    (tmp_path / "checkpoint.json").write_text("{broken")
    (tmp_path / "state.json").write_text("{}")
    with CheckpointStore(tmp_path) as store:
        with pytest.raises(CheckpointError, match="Cannot read"):
            store.load(identity(), segment_ids=set())


def test_legacy_import_preserves_files_until_new_batch(tmp_path: Path) -> None:
    state = {
        "schema_version": 1,
        "input_signature": "legacy-fingerprint",
        "input_format": "epub",
        "segmenter_signature": "epub-leaf-block-v3",
        "output_lang": "zh",
        "model": "gemini-2.5-flash",
        "provider": "cli",
        "max_batch_chars": 60000,
        "separator_overhead": 6,
        "system_prompt_hash": "sha256:prompt",
        "translated_segment_count": 1,
    }
    state_text = json.dumps(state)
    (tmp_path / "state.json").write_text(state_text)
    (tmp_path / "translations.json").write_text(
        json.dumps({"schema_version": 1, "segments": {"a": "译文"}})
    )
    selected = replace(identity(), segmenter_signature="epub-leaf-block-v3", effort=None)
    with CheckpointStore(tmp_path) as store:
        with pytest.raises(CheckpointMismatchError, match="metadata fingerprints"):
            store.load(selected, segment_ids={"a"}, legacy_input_signature="legacy-fingerprint")
        loaded = store.load(
            selected, segment_ids={"a"}, force=True, legacy_input_signature="legacy-fingerprint"
        )
        assert loaded["a"].source_verification == "legacy_metadata_only"
        assert loaded["a"].model == "gemini-2.5-flash"
        assert loaded["a"].backend == "gemini_cli"
        assert not (tmp_path / "checkpoint.json").exists()
        store.save(selected, loaded)
    assert (tmp_path / "state.json").read_text() == state_text


def test_force_does_not_accept_malformed_identity(tmp_path: Path) -> None:
    with CheckpointStore(tmp_path) as store:
        store.save(identity(), {})
        path = tmp_path / "checkpoint.json"
        data = json.loads(path.read_text())
        data["identity"]["max_batch_chars"] = "broken"
        path.write_text(json.dumps(data))
        with pytest.raises(CheckpointError, match="Invalid"):
            store.load(identity(), segment_ids=set(), force=True)


def test_blank_restored_translation_is_rejected(tmp_path: Path) -> None:
    with CheckpointStore(tmp_path) as store:
        store.save(
            identity(),
            {"a": SegmentRecord("译文", "flash", "cli", "antigravity", "model", "low", None)},
        )
        path = tmp_path / "checkpoint.json"
        path.write_text(path.read_text(encoding="utf-8").replace("译文", " "), encoding="utf-8")
        with pytest.raises(CheckpointError, match="empty"):
            store.load(identity(), segment_ids={"a"})


def test_directory_sync_failure_leaves_complete_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import stat

    record = SegmentRecord("译文", "flash", "cli", "antigravity", "model", "low", None)
    real_fsync = os.fsync

    def fail_directory_sync(descriptor: int) -> None:
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError("simulated post-replacement directory sync failure")
        real_fsync(descriptor)

    with CheckpointStore(tmp_path) as store:
        store.save(identity(), {"a": record})
        with monkeypatch.context() as patch:
            patch.setattr(os, "fsync", fail_directory_sync)
            with pytest.raises(CheckpointError, match="persistence failed"):
                store.save(identity(), {"a": record, "b": record})
    # Ordinary process recovery sees the entire new document; power-loss durability
    # cannot be claimed after the failed directory sync.
    with CheckpointStore(tmp_path) as store:
        assert store.load(identity(), segment_ids={"a", "b"}) == {"a": record, "b": record}
    assert not list(tmp_path.glob(".checkpoint-*"))


def test_old_v2_metadata_identity_is_not_relabelled_as_content(tmp_path: Path) -> None:
    with CheckpointStore(tmp_path) as store:
        store.save(replace(identity(), input_signature="old-metadata-fingerprint"), {})
        with pytest.raises(CheckpointMismatchError, match="input_signature"):
            store.load(
                identity(),
                segment_ids=set(),
                force=True,
                legacy_input_signature="old-metadata-fingerprint",
            )
