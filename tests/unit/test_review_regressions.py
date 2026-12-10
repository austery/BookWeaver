"""Public-boundary regressions reproduced during PR 25 review; no live transports."""

import os
import zipfile
from pathlib import Path
from collections.abc import Sequence

import pytest

from tests.runtime_fakes import NoAuditFactory

from ai.adapters.providers.antigravity_provider import AntigravityProvider
from ai.checkpoint_store import CheckpointError, CheckpointMismatchError
from ai.model_profiles import CERTIFIED_AGY_MODELS, ResolvedModel
from ai.orchestration import (
    TranslationOrchestrator,
    EpubTranslationOptions,
    GlossarySpec,
    ResumePolicy,
    QualityPolicy,
)
from ai.ports.provider import ITranslationProvider, ProviderAuthenticationError
from tests.unit.test_orchestration import make_epub, make_indexed_epub


class OfflineFactory(NoAuditFactory):
    def __init__(self, executable: Path | None = None) -> None:
        self.calls: list[str] = []
        self.executable = executable

    def create(
        self,
        model: ResolvedModel,
        *,
        protocol: str,
        config: dict[str, object],
        allow_paid_api: bool,
        remaining_chars: int,
    ) -> ITranslationProvider:
        if self.executable:
            return AntigravityProvider(
                model,
                protocol=protocol,
                executable=str(self.executable),
                certified_models=CERTIFIED_AGY_MODELS,
            )
        calls = self.calls

        class Provider(ITranslationProvider):
            def translate_batch(self, segments: Sequence[str], *, system_prompt: str) -> list[str]:
                calls.append(protocol)
                if protocol == "delimiter":
                    return ['{"critical_terminology": []}']
                return ["花园大门敞开着。" for _ in segments]

        return Provider()


def revise_source(source: Path) -> None:
    stat = source.stat()
    with zipfile.ZipFile(source) as archive:
        entries = [(info, archive.read(info.filename)) for info in archive.infolist()]
    with zipfile.ZipFile(source, "w") as archive:
        for info, content in entries:
            archive.writestr(info, content.replace(b"was open.", b"was shut."))
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert source.stat().st_size == stat.st_size


@pytest.mark.parametrize("batch_chars", [30, 60000])
def test_authentication_status_stops_application_without_persisting(
    tmp_path: Path, batch_chars: int
) -> None:
    source, output = tmp_path / "book.epub", tmp_path / "out.epub"
    make_epub(source)
    executable, calls = tmp_path / "agy", tmp_path / "calls"
    executable.write_text(
        "#!/usr/bin/env python3\nimport sys\nfrom pathlib import Path\n"
        'if sys.argv[1:] == ["--version"]: print("1.1.27")\n'
        'elif sys.argv[1:] == ["models"]: print("gemini-4-hydrogen-low")\n'
        "else:\n"
        f'    with Path({str(calls)!r}).open("a") as f: f.write("call\\n")\n'
        '    print("not logged in")\n'
    )
    executable.chmod(0o700)
    with pytest.raises(ProviderAuthenticationError):
        TranslationOrchestrator(provider_factory=OfflineFactory(executable)).translate(
            source,
            output,
            EpubTranslationOptions(config={}, quality=QualityPolicy(max_batch_chars=batch_chars)),
            input_format="epub",
        )
    assert calls.read_text() == "call\n"
    assert not output.exists()
    assert not list(tmp_path.rglob("checkpoint.json"))


def test_content_change_with_same_metadata_cannot_restore(tmp_path: Path) -> None:
    source, output = tmp_path / "book.epub", tmp_path / "out.epub"
    make_epub(source)
    factory = OfflineFactory()
    app = TranslationOrchestrator(provider_factory=factory)
    options = EpubTranslationOptions(config={})
    app.translate(source, output, options, input_format="epub")
    before = output.read_bytes()
    revise_source(source)
    with pytest.raises(CheckpointMismatchError):
        app.translate(source, output, options, input_format="epub")
    assert output.read_bytes() == before
    assert factory.calls == ["segment_tags"]


def test_identical_content_moved_and_touched_can_restore(tmp_path: Path) -> None:
    source, moved, output = tmp_path / "book.epub", tmp_path / "moved.epub", tmp_path / "out.epub"
    make_epub(source)
    factory = OfflineFactory()
    app = TranslationOrchestrator(provider_factory=factory)
    options = EpubTranslationOptions(
        config={}, resume=ResumePolicy(checkpoint_dir=tmp_path / "checkpoint")
    )
    app.translate(source, output, options, input_format="epub")
    moved.write_bytes(source.read_bytes())
    os.utime(moved, ns=(1, 1))
    assert app.translate(moved, output, options, input_format="epub").resumed_segments == 2
    assert factory.calls == ["segment_tags"]


@pytest.mark.parametrize("corrupt", [False, True])
def test_checkpoint_preflight_precedes_glossary_requests(tmp_path: Path, corrupt: bool) -> None:
    source, output = tmp_path / "book.epub", tmp_path / "out.epub"
    make_epub(source)
    factory = OfflineFactory()
    app = TranslationOrchestrator(provider_factory=factory)
    app.translate(source, output, EpubTranslationOptions(config={}), input_format="epub")
    if corrupt:
        next(tmp_path.rglob("checkpoint.json")).write_text("{broken")
    else:
        revise_source(source)
    with pytest.raises(CheckpointError):
        app.translate(
            source,
            output,
            EpubTranslationOptions(config={}, glossary=GlossarySpec(extract=True)),
            input_format="epub",
        )
    assert factory.calls == ["segment_tags"]


@pytest.mark.parametrize(
    ("kind", "input_format"),
    [
        ("markdown-directory", "epub"),
        ("markdown-directory", "markdown"),
        ("markdown-file", "markdown"),
        ("pdf", "pdf"),
    ],
)
def test_non_epub_input_is_rejected_and_preserves_destination(
    tmp_path: Path, kind: str, input_format: str
) -> None:
    source = tmp_path / {"markdown-directory": "pages", "markdown-file": "notes.md"}.get(
        kind, "report.pdf"
    )
    if kind == "markdown-directory":
        source.mkdir()
        (source / "page0001.md").write_text("A page that must not be translated")
    else:
        source.write_text("Source content")
    output = tmp_path / "out.md"
    output.write_text("Existing destination")
    factory = OfflineFactory()
    with pytest.raises(ValueError, match="EPUB only"):
        TranslationOrchestrator(provider_factory=factory).translate(
            source, output, EpubTranslationOptions(config={}), input_format=input_format
        )
    assert output.read_text() == "Existing destination"
    assert not factory.calls


def test_output_that_is_the_source_under_another_name_is_refused(tmp_path: Path) -> None:
    """A hard link stands in for Book.epub vs book.epub on a case-insensitive volume (B6)."""
    import os

    source = tmp_path / "book.epub"
    source.write_bytes(b"not parsed: the check runs first")
    alias = tmp_path / "Alias.epub"
    os.link(source, alias)
    factory = OfflineFactory()
    with pytest.raises(ValueError, match="overwrite the source"):
        TranslationOrchestrator(provider_factory=factory).translate(
            source, alias, EpubTranslationOptions(config={}), input_format="epub"
        )
    assert source.read_bytes() == b"not parsed: the check runs first"
    assert not factory.calls


def test_cross_provider_resume_preserves_provenance_and_paid_noop(tmp_path: Path) -> None:
    import json
    from dataclasses import replace
    from ai.orchestration import ProviderSpec
    from ai.ports.provider import ProviderUnavailableError

    source, output = tmp_path / "book.epub", tmp_path / "out.epub"
    make_epub(source)
    options = EpubTranslationOptions(config={}, quality=QualityPolicy(max_batch_chars=30))

    class InterruptFactory(OfflineFactory):
        def create(
            self,
            model: ResolvedModel,
            *,
            protocol: str,
            config: dict[str, object],
            allow_paid_api: bool,
            remaining_chars: int,
        ) -> ITranslationProvider:
            calls = self.calls

            class Provider(ITranslationProvider):
                def translate_batch(
                    self, segments: Sequence[str], *, system_prompt: str
                ) -> list[str]:
                    calls.append(protocol)
                    if len(calls) == 2:
                        raise ProviderUnavailableError("interrupted")
                    return ["花园大门敞开着。"]

            return Provider()

    with pytest.raises(ProviderUnavailableError):
        TranslationOrchestrator(provider_factory=InterruptFactory()).translate(
            source, output, options, input_format="epub"
        )
    api = replace(
        options,
        provider=ProviderSpec(name="gemini", allow_paid_api=True),
        resume=ResumePolicy(force=True),
    )
    factory = OfflineFactory()
    result = TranslationOrchestrator(provider_factory=factory).translate(
        source, output, api, input_format="epub"
    )
    assert result.resumed_segments == 1
    checkpoint = next(tmp_path.rglob("checkpoint.json"))
    before = checkpoint.read_bytes()
    records = json.loads(before)["segments"].values()
    assert {record["provider"] for record in records} == {"cli", "gemini"}
    assert {record["model"] for record in records} == {"gemini-4-hydrogen-low", "gemini-2.5-flash"}
    # The production paid factory must not ask permission or construct a client on full restore.
    result = TranslationOrchestrator().translate(
        source, output, replace(api, provider=ProviderSpec(name="gemini")), input_format="epub"
    )
    assert result.resumed_segments == 2
    assert checkpoint.read_bytes() == before
    assert factory.calls == ["segment_tags"]


@pytest.mark.parametrize("standalone", [False, True])
@pytest.mark.parametrize("outcome", ["denied", "failed", "success"])
def test_paid_glossary_path_is_authorized_and_single_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, standalone: bool, outcome: str
) -> None:
    import sys
    import json
    import importlib.util
    from ai.orchestration import ProviderSpec
    from ai.runtime_factory import PaidAuthorizationError
    from ai.ports.provider import ProviderUnavailableError
    from tests.runtime_fakes import install_fake_any_llm

    source, output = (
        tmp_path / "book.epub",
        tmp_path / ("glossary.json" if standalone else "out.epub"),
    )
    make_indexed_epub(source)
    calls: list[str] = []
    constructed: list[dict[str, object]] = []

    def respond(model: str) -> str:
        if outcome == "failed":
            raise RuntimeError("synthetic transport failure")
        if model == "gemini-2.5-pro":
            return '{"critical_terminology": []}'
        return (
            '<segment id="1">花园大门敞开着。</segment><segment id="2">月亮从山丘上升起。</segment>'
        )

    install_fake_any_llm(monkeypatch, respond, calls=calls, constructed=constructed)
    monkeypatch.setenv("GEMINI_API_KEY", "test-only-not-a-secret")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)

    def run() -> None:
        if standalone:
            spec = importlib.util.spec_from_file_location(
                "standalone_glossary",
                Path(__file__).resolve().parents[2] / "00_extract_glossary.py",
            )
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            monkeypatch.setattr(module, "load_runtime_config", lambda: {})
            args = ["glossary", str(source), "--output", str(output), "--provider", "gemini"]
            if outcome != "denied":
                args.append("--allow-paid-api")
            monkeypatch.setattr(sys, "argv", args)
            module.main()
        else:
            TranslationOrchestrator().translate(
                source,
                output,
                EpubTranslationOptions(
                    config={},
                    provider=ProviderSpec(name="gemini", allow_paid_api=outcome != "denied"),
                    glossary=GlossarySpec(extract=True),
                ),
                input_format="epub",
            )

    if outcome == "denied":
        with pytest.raises(PaidAuthorizationError):
            run()
        assert not constructed and not calls
    elif outcome == "failed":
        with pytest.raises(ProviderUnavailableError):
            run()
        assert calls == ["gemini-2.5-pro"]
        assert not output.exists()
        audit = json.loads(next((tmp_path / ".bookweaver_runs").glob("*.json")).read_text())
        assert audit["requests"][0]["state"] == "failed"
    else:
        run()
        assert calls == (
            ["gemini-2.5-pro"] if standalone else ["gemini-2.5-pro", "gemini-2.5-flash"]
        )
        assert output.exists()
        audit = json.loads(next((tmp_path / ".bookweaver_runs").glob("*.json")).read_text())
        assert audit["summary"]["input_tokens"] == 10 * len(calls)
    if outcome != "denied":
        assert constructed
        assert {(item["max_retries"], item["unified_exceptions"]) for item in constructed} == {
            (0, True)
        }


class _BlankSecondBodyProvider(ITranslationProvider):
    """Returns what the segment_tags parser yields when one body in the reply is blank."""

    def __init__(self, *, blank_singles: bool) -> None:
        self.blank_singles = blank_singles
        self.calls = 0

    def translate_batch(self, segments: Sequence[str], *, system_prompt: str) -> list[str]:
        from ai.adapters.providers._delimiter import PROTOCOL_SEGMENT_TAGS, split_response

        self.calls += 1
        # The moon sentence comes back blank in a batch reply, and alone too when blank_singles.
        blank = ["moon" in text and (len(segments) > 1 or self.blank_singles) for text in segments]
        if len(segments) == 1:
            # A single segment gets a plain reply, not tagged bodies.
            reply = "  " if blank[0] else "译文。"
        else:
            reply = "".join(
                f'<segment id="{n}">{"  " if is_blank else "译文。"}</segment>'
                for n, is_blank in enumerate(blank, start=1)
            )
        return split_response(reply, len(segments), protocol=PROTOCOL_SEGMENT_TAGS)


class _OneProviderFactory(NoAuditFactory):
    def __init__(self, provider: ITranslationProvider) -> None:
        self.provider = provider

    def create(
        self,
        model: ResolvedModel,
        *,
        protocol: str,
        config: dict[str, object],
        allow_paid_api: bool,
        remaining_chars: int,
    ) -> ITranslationProvider:
        return self.provider


def test_a_blank_segment_in_a_reply_does_not_poison_the_checkpoint(tmp_path: Path) -> None:
    source, output = tmp_path / "book.epub", tmp_path / "out.epub"
    make_epub(source)
    options = EpubTranslationOptions(config={})
    first = TranslationOrchestrator(
        provider_factory=_OneProviderFactory(_BlankSecondBodyProvider(blank_singles=False))
    ).translate(source, output, options, input_format="epub")
    assert first.translated_segments == 2

    again = _BlankSecondBodyProvider(blank_singles=False)
    second = TranslationOrchestrator(provider_factory=_OneProviderFactory(again)).translate(
        source, output, options, input_format="epub"
    )
    assert second.resumed_segments == 2
    assert again.calls == 0


def test_a_segment_that_stays_blank_stops_after_the_saved_batches_and_resumes_later(
    tmp_path: Path,
) -> None:
    from ai.ports.provider import TranslationError

    source, output = tmp_path / "book.epub", tmp_path / "out.epub"
    make_epub(source)
    # One segment per batch: the first batch is saved before the blank one stops the run.
    options = EpubTranslationOptions(config={}, quality=QualityPolicy(max_batch_chars=30))
    with pytest.raises(TranslationError, match="empty translation"):
        TranslationOrchestrator(
            provider_factory=_OneProviderFactory(_BlankSecondBodyProvider(blank_singles=True))
        ).translate(source, output, options, input_format="epub")

    good = _BlankSecondBodyProvider(blank_singles=False)
    result = TranslationOrchestrator(provider_factory=_OneProviderFactory(good)).translate(
        source, output, options, input_format="epub"
    )
    assert result.resumed_segments == 1
    assert good.calls == 1
