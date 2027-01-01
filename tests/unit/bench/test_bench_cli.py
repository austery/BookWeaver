"""Exercise the CLI, real chapter engine and schemas through an offline CLI adapter."""

import json
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from jsonschema import Draft202012Validator

from ai import cli
from ai.bench import runner
from ai.bench.plan import load_plan
from tests.runtime_fakes import install_fake_any_llm, install_fake_subscription_cli
from tests.unit.test_orchestration import make_epub

_ROOT = Path(__file__).resolve().parents[3]
_TRANSLATION = "花园的大门敞开着。"


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "checkout"
    (root / ".git").mkdir(parents=True)
    (root / "ai").mkdir()
    (root / "ai/cli.py").touch()
    shutil.copytree(_ROOT / "config/schemas", root / "config/schemas")
    shutil.copytree(_ROOT / "bench/suites", root / "bench/suites")
    (root / "bench/plans").mkdir()
    for suite in ("smoke", "standard"):
        (root / f"bench/suites/{suite}.json").write_text('{"political-thinking":[0]}')
    (root / "bench/books.local.json").write_text('{"political-thinking":"sample.epub"}')
    make_epub(root / "sample.epub")
    monkeypatch.chdir(root / "bench")
    monkeypatch.setenv("BOOKWEAVER_BENCH_EVIDENCE_ROOT", str(tmp_path / "private"))
    monkeypatch.delenv("BOOKWEAVER_BENCH_RUNTIME", raising=False)
    monkeypatch.delenv("BOOKWEAVER_BENCH_CANDIDATE_RUNTIME", raising=False)
    monkeypatch.setattr(runner, "load_runtime_config", lambda: {})
    monkeypatch.setattr(
        runner,
        "subprocess",
        SimpleNamespace(run=lambda *args, **kwargs: SimpleNamespace(stdout="a" * 40)),
    )
    return root


@pytest.fixture
def requests(checkout: Path, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    calls = []
    install_fake_subscription_cli(
        monkeypatch, requests=calls, certification_path=checkout.parent / "certs.json"
    )
    return calls


def _plan(
    checkout: Path, *, trigger: str = "model", max_calls: int | None = None
) -> tuple[Path, str]:
    cli.main(
        [
            "bench",
            "plan",
            "--trigger",
            trigger,
            "--suite",
            "smoke",
            "--candidate",
            "agy-flash-medium",
            "--repeat",
            "2",
        ]
    )
    (path,) = (checkout / "bench/plans").glob("local-*.json")
    if max_calls is not None:
        doc = json.loads(path.read_text())
        path.write_text(json.dumps({**doc, "max_calls": max_calls}))
    return path, load_plan(path).plan_sha256


def _run(checkout: Path, path: Path, approval: str, *options: str) -> None:
    cli.main(
        ["bench", "run", "--plan", str(path.relative_to(checkout)), "--approve", approval, *options]
    )


def test_wrong_hash_refuses_before_dispatch(
    checkout: Path, requests: list[tuple[str, str]], capsys: pytest.CaptureFixture[str]
) -> None:
    path, approval = _plan(checkout)
    assert not requests
    output = capsys.readouterr().out
    assert approval in output
    assert "Estimated model calls: 6" in output
    with pytest.raises(SystemExit) as exited:
        _run(checkout, path, "0" * 64)
    assert exited.value.code == 2
    assert "Approval hash does not match" in capsys.readouterr().err
    assert not requests
    assert not (checkout / "bench/results").exists()
    assert not (checkout.parent / "private").exists()


def test_changed_source_content_invalidates_approval(
    checkout: Path, requests: list[tuple[str, str]], capsys: pytest.CaptureFixture[str]
) -> None:
    path, approval = _plan(checkout)
    with (checkout / "sample.epub").open("ab") as stream:
        stream.write(b"changed")
    with pytest.raises(SystemExit) as exited:
        _run(checkout, path, approval)
    assert exited.value.code == 2
    assert "suite or EPUB content changed" in capsys.readouterr().err
    assert not requests


def _add_second_chapter(checkout: Path) -> None:
    book = checkout / "sample.epub"
    with ZipFile(book) as archive:
        contents = {name: archive.read(name) for name in archive.namelist()}
    contents["content.opf"] = (
        contents["content.opf"]
        .replace(
            b"</manifest>",
            b'<item id="next" href="next.xhtml" media-type="application/xhtml+xml"/></manifest>',
        )
        .replace(b"</spine>", b'<itemref idref="next"/></spine>')
    )
    contents["next.xhtml"] = contents["chapter.xhtml"].replace(
        b"The garden gate was open.", b"The river ran fast."
    )
    with ZipFile(book, "w") as archive:
        for name, body in contents.items():
            archive.writestr(name, body)
    (checkout / "bench/suites/smoke.json").write_text('{"political-thinking":[1,0]}')


def test_suite_indexes_select_individual_spine_items(
    checkout: Path, requests: list[tuple[str, str]]
) -> None:
    _add_second_chapter(checkout)
    path, approval = _plan(checkout)
    _run(checkout, path, approval)
    book_requests = [prompt for _, prompt in requests if "The moon rose" in prompt]
    assert len(book_requests) == 8
    assert all(
        ("The river ran fast." in prompt) == (index % 4 < 2)
        and ("The garden gate was open." in prompt) == (index % 4 >= 2)
        for index, prompt in enumerate(book_requests)
    )
    for path in (checkout / "bench/results").glob("*.json"):
        rows = json.loads(path.read_text())["chapters"]
        assert [row["chapter_id"] for row in rows] == [
            "political-thinking:1",
            "political-thinking:0",
        ]


@pytest.mark.parametrize("max_calls", [0, 1, 2])
def test_budget_caps_model_calls_including_probes(
    checkout: Path,
    requests: list[tuple[str, str]],
    max_calls: int,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path, approval = _plan(checkout, max_calls=max_calls)
    with pytest.raises(SystemExit) as exited:
        _run(checkout, path, approval)
    assert exited.value.code == 1
    assert "budget_exhausted" in capsys.readouterr().err
    assert len(requests) == max_calls
    rows = [
        row
        for path in (checkout / "bench/results").glob("*.json")
        for row in json.loads(path.read_text())["chapters"]
    ]
    assert any("budget_exhausted" in row["failure_classes"] for row in rows)
    assert all(not row["pass^k"] for row in rows)


def test_budget_charges_split_attempts_and_preserves_failure_classes(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests = []

    def respond(prompt: str) -> str:
        if len(requests) == 1:  # Compatibility probe.
            return "".join(f'<segment id="{index}">{_TRANSLATION}</segment>' for index in (1, 2, 3))
        if len(requests) == 2:  # Initial two-segment batch fails framing and splits.
            return "invalid response"
        return _TRANSLATION

    install_fake_subscription_cli(
        monkeypatch,
        requests=requests,
        certification_path=checkout.parent / "certs.json",
        respond=respond,
    )
    path, approval = _plan(checkout, max_calls=3)
    with pytest.raises(SystemExit) as exited:
        _run(checkout, path, approval)
    assert exited.value.code == 1
    assert len(requests) == 3
    (report,) = (checkout / "bench/results").glob("*.json")
    (row,) = json.loads(report.read_text())["chapters"]
    assert row["failure_classes"] == ["output_contract", "budget_exhausted"]


@pytest.mark.parametrize("trigger", ["model", "prompt", "runtime", "design"])
def test_each_axis_runs_and_keeps_translations_in_private_evidence(
    checkout: Path, requests: list[tuple[str, str]], trigger: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if trigger == "runtime":
        monkeypatch.setenv("BOOKWEAVER_BENCH_CANDIDATE_RUNTIME", "/fake/agy-other")
    path, approval = _plan(checkout, trigger=trigger)
    _run(checkout, path, approval)
    schema = json.loads((checkout / "config/schemas/bench-baseline.schema.json").read_text())
    result_paths = list((checkout / "bench/results").glob("*.json"))
    assert len(result_paths) == 2
    evidence_root = checkout.parent / "private"
    assert stat.S_IMODE(evidence_root.stat().st_mode) == 0o700
    reports = []
    for result in result_paths:
        payload = result.read_text(encoding="utf-8")
        metrics = json.loads(payload)
        Draft202012Validator(schema).validate(metrics)
        assert "The garden gate" not in payload
        assert _TRANSLATION not in payload
        assert str(checkout.parent) not in payload
        assert metrics["plan_sha256"] == approval
        (chapter,) = metrics["chapters"]
        assert chapter["pass@1"] and chapter["pass^k"]
        assert chapter["metrics"]["translation_count"] == 2
        assert chapter["metrics"]["structure_error_count"] == 0
        evidence = evidence_root / chapter["private_evidence_path"]
        trials = json.loads(evidence.read_text(encoding="utf-8"))
        assert stat.S_IMODE(evidence.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(evidence.stat().st_mode) == 0o600
        assert len(trials) == 2
        assert trials[0]["translations"][0]["translated"] == _TRANSLATION
        reports.append(metrics)
    field = {
        "model": "model",
        "prompt": "prompt_sha256",
        "runtime": "runtime",
        "design": "segmenter_version",
    }[trigger]
    assert reports[0][field] != reports[1][field]
    assert len(requests) == {"model": 6, "prompt": 5, "runtime": 6, "design": 7}[trigger]


def test_cli_imports_and_lists_presets_without_loading_bench_or_jsonschema() -> None:
    code = """
import sys
sys.modules['jsonschema'] = None
from ai import cli
assert not any(name == 'ai.bench' or name.startswith('ai.bench.') for name in sys.modules)
cli.main(['presets', '--json'])
cli.main(['bench', 'plan', '--trigger', 'model', '--suite', 'smoke', '--candidate', 'agy-flash-medium'])
"""
    result = subprocess.run([sys.executable, "-c", code], cwd=_ROOT, capture_output=True, text=True)
    assert result.returncode == 2, result.stderr
    assert json.loads(result.stdout)
    assert "Benchmark commands need jsonschema." in result.stderr
    assert "uv sync --extra bench" in result.stderr


def test_metered_requests_require_separate_consent_and_reserve_the_cost_ceiling(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    calls = []
    constructed = []
    install_fake_any_llm(
        monkeypatch,
        lambda _: "".join(f'<segment id="{index}">{_TRANSLATION}</segment>' for index in (1, 2)),
        calls=calls,
        constructed=constructed,
    )
    cli.main(
        [
            "bench",
            "plan",
            "--trigger",
            "model",
            "--suite",
            "smoke",
            "--candidate",
            "gemini-pro",
            "--repeat",
            "2",
            "--max-usd",
            "0.03",
            "--api-call-ceiling-usd",
            "0.01",
        ]
    )
    (path,) = (checkout / "bench/plans").glob("local-*.json")
    approval = load_plan(path, allow_paid_api=True).plan_sha256
    with pytest.raises(SystemExit) as exited:
        _run(checkout, path, approval)
    assert exited.value.code == 2
    assert not calls and not constructed
    with pytest.raises(SystemExit) as exited:
        _run(checkout, path, approval, "--allow-paid-api")
    assert exited.value.code == 1
    assert "budget_exhausted" in capsys.readouterr().err
    assert len(calls) == 3
    assert len(constructed) == 2


def test_bench_refuses_outside_a_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exited:
        cli.main(["bench", "run", "--plan", "any.json", "--approve", "invalid"])
    assert exited.value.code == 2
    assert "from a BookWeaver checkout" in capsys.readouterr().err


def test_used_up_quota_stops_the_run_instead_of_calling_again(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Audit B23: after a quota failure every later call fails too, so none is made."""
    from ai.ports.provider import ProviderQuotaError

    requests: list[tuple[str, str]] = []

    def respond(prompt: str) -> str:
        if len(requests) == 1:  # Compatibility probe of the first arm.
            return "".join(f'<segment id="{index}">{_TRANSLATION}</segment>' for index in (1, 2, 3))
        raise ProviderQuotaError("Antigravity quota is used up: synthetic")

    install_fake_subscription_cli(
        monkeypatch,
        requests=requests,
        certification_path=checkout.parent / "certs.json",
        respond=respond,
    )
    path, approval = _plan(checkout)
    _run(checkout, path, approval)
    assert len(requests) == 2
    assert "stopped early" in capsys.readouterr().err
    (report,) = (checkout / "bench/results").glob("*.json")
    (row,) = json.loads(report.read_text())["chapters"]
    assert row["pass@1"] is False


def test_untranslated_chapter_fails_every_trial(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Audit A11: a chapter that came back as one English word used to pass."""
    requests: list[tuple[str, str]] = []

    def respond(prompt: str) -> str:
        if "The garden gate" not in prompt:  # Compatibility probe.
            return "".join(f'<segment id="{index}">{_TRANSLATION}</segment>' for index in (1, 2, 3))
        return "".join(f'<segment id="{index}">garbage</segment>' for index in (1, 2))

    book = checkout / "sample.epub"
    with ZipFile(book) as archive:
        contents = {name: archive.read(name) for name in archive.namelist()}
    contents["chapter.xhtml"] = contents["chapter.xhtml"].replace(
        b"The garden gate was open.", b"The garden gate was open to all of the guests."
    )
    with ZipFile(book, "w") as archive:
        for name, body in contents.items():
            archive.writestr(name, body)
    install_fake_subscription_cli(
        monkeypatch,
        requests=requests,
        certification_path=checkout.parent / "certs.json",
        respond=respond,
    )
    path, approval = _plan(checkout)
    _run(checkout, path, approval)
    reports = list((checkout / "bench/results").glob("*.json"))
    assert len(reports) == 2
    for report in reports:
        (row,) = json.loads(report.read_text())["chapters"]
        assert row["pass@1"] is False and row["pass^k"] is False
        assert row["failure_classes"] == ["content_check"]


def test_interrupt_keeps_the_metrics_of_finished_trials(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Audit A11: metrics used to be written only after the last trial."""
    requests: list[tuple[str, str]] = []

    def respond(prompt: str) -> str:
        if sum("The garden gate" in sent for _, sent in requests) == 3:
            raise KeyboardInterrupt
        ids = (1, 2) if "The garden gate" in prompt else (1, 2, 3)  # Or the compatibility probe.
        return "".join(f'<segment id="{index}">{_TRANSLATION}</segment>' for index in ids)

    install_fake_subscription_cli(
        monkeypatch,
        requests=requests,
        certification_path=checkout.parent / "certs.json",
        respond=respond,
    )
    path, approval = _plan(checkout)
    with pytest.raises(SystemExit) as exited:
        _run(checkout, path, approval)
    assert exited.value.code == 130
    reports = list((checkout / "bench/results").glob("*.json"))
    assert len(reports) == 2
    error = capsys.readouterr().err
    for report in reports:
        assert str(report) in error
        (row,) = json.loads(report.read_text())["chapters"]
        assert row["pass@1"] is True
        assert row["pass^k"] is False
        assert row["completed_trials"] == 1


@pytest.mark.parametrize("interrupted_file", ["evidence", "metrics"])
def test_interrupt_during_a_write_keeps_the_trial_and_names_missing_chapters(
    checkout: Path,
    requests: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    interrupted_file: str,
) -> None:
    _add_second_chapter(checkout)
    path, approval = _plan(checkout)
    write_json = runner._write_json
    interrupted = []

    def interrupt_once(target: Path, data: object) -> None:
        is_metrics = target.parent.name == "results"
        if is_metrics == (interrupted_file == "metrics") and not interrupted:
            interrupted.append(target)
            raise KeyboardInterrupt
        write_json(target, data)

    monkeypatch.setattr(runner, "_write_json", interrupt_once)
    with pytest.raises(SystemExit) as exited:
        _run(checkout, path, approval)
    assert exited.value.code == 130
    (report,) = (checkout / "bench/results").glob("*.json")
    metrics = json.loads(report.read_text())
    (row,) = metrics["chapters"]
    assert row["completed_trials"] == 1
    assert len(metrics["chapters_not_run"]) == 1
    assert row["chapter_id"] not in metrics["chapters_not_run"]
    (evidence,) = (checkout.parent / "private").rglob("chapter-*.json")
    assert len(json.loads(evidence.read_text())) == 1
