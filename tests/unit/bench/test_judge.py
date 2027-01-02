"""Check the judge's bookkeeping with synthetic pairs and an offline model."""

import fcntl
import json
import re
from collections.abc import Callable
from pathlib import Path

import pytest

from ai import cli
from ai.bench import judge

_SOURCE = "The guard closed the gate because of the storm."


def _case(name: str, split: str = "dev", kind: str | None = None) -> dict:
    return {
        "id": name,
        "split": split,
        "source": f"{_SOURCE} {name}.",
        "translation": "大门关上了。" if kind else "因为暴风雨，守卫关上了大门。",
        "kind": kind,
        "spans": ["The guard", "because of the storm"] if kind else [],
    }


def _finding(number: int, quote: str = "The guard", **changes: object) -> dict:
    return {
        "case": number,
        "type": "omission",
        "source_quote": quote,
        "translation_quote": "",
        "explanation": "漏译",
    } | changes


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Path]:
    """Run the judge against `replies`, a function from the prompt to the reply."""

    def start(
        cases: list[dict], reply: Callable[[str], str], *, max_calls: int = 9, **options: str
    ) -> Path:
        class Provider:
            runtime_version = "1.0"

            def __init__(self, before: Callable[[], None]) -> None:
                self._before = before

            def translate_batch(self, segments: list[str], *, system_prompt: str) -> list[str]:
                self._before()
                return [reply(segments[0])]

        monkeypatch.setattr(judge, "load_runtime_config", lambda: {})
        monkeypatch.setattr(
            judge,
            "create_subscription_provider",
            lambda *args, before_model_call, **kwargs: Provider(before_model_call),
        )
        (tmp_path / "cases.json").write_text(json.dumps({"cases": cases}))
        (tmp_path / "find.txt").write_text(options.get("prompt", "FIND"))
        (tmp_path / "refute.txt").write_text("REFUTE")
        path, _ = judge.run_judge(
            tmp_path / "cases.json",
            tmp_path / "out",
            split=options.get("split", "dev"),
            prompt_path=tmp_path / "find.txt",
            refute_path=tmp_path / "refute.txt",
            preset="codex-gpt-6.1-sol-low",
            run=options.get("run", "one"),
            max_calls=max_calls,
        )
        return path

    return start


def _reader(prompt: str) -> str:
    """Report each pair without a guard in the Chinese, and uphold every finding."""
    if prompt.startswith("REFUTE"):
        count = len(re.findall(r'"finding": \d+', prompt))
        return json.dumps(
            {
                "verdicts": [
                    {"finding": n, "verdict": "upheld", "severity": 4, "reason": "对"}
                    for n in range(1, count + 1)
                ]
            }
        )
    numbers = [
        int(number)
        for number, body in re.findall(r"=== Case (\d+) ===(.*?)(?==== Case|\Z)", prompt, re.S)
        if "守卫" not in body
    ]
    return json.dumps({"findings": [_finding(number) for number in numbers]})


def _used(tmp_path: Path) -> int:
    return json.loads((tmp_path / "out/calls.json").read_text())["used"]


def test_findings_reach_the_case_behind_the_number(run: Callable[..., Path]) -> None:
    cases = [_case(f"c{n}", kind="omission" if n % 2 else None) for n in range(20)]
    text = judge.report([run(cases, _reader)])
    assert "| dev-one | find | 10 of 10 | 0 | 0 | 0 | 0 of 10 | 0 | 0 |" in text
    assert "| dev-one | omission | 10 of 10 |" in text
    assert "guard" not in text


def test_prompt_shows_neither_labels_nor_ids(run: Callable[..., Path]) -> None:
    prompts = []

    def reply(prompt: str) -> str:
        prompts.append(prompt)
        return _reader(prompt)

    case = _case("x", kind="softened") | {"id": "secret-id"}
    run([case], reply)
    assert len(prompts) == 2
    assert not any("secret-id" in prompt or "softened" in prompt for prompt in prompts)


@pytest.mark.parametrize(
    ("finding", "verdict", "cell"),
    [
        (_finding(1), {"verdict": "refuted"}, "0 of 1 | 0 | 0 | 1"),
        (_finding(1), {"verdict": "unsure"}, "0 of 1 | 0 | 0 | 1"),
        (_finding(1), {"verdict": "upheld", "severity": 3}, "0 of 1 | 1 | 0 | 0"),
        (_finding(1, "the gate"), {"verdict": "upheld", "severity": 4}, "0 of 1 | 0 | 1 | 0"),
        (
            _finding(1, "the  storm"),
            {"verdict": "upheld", "severity": 4},
            "1 of 1 | 0 | 0 | 0",
        ),
    ],
)
def test_only_an_upheld_serious_finding_in_place_counts(
    run: Callable[..., Path], finding: dict, verdict: dict, cell: str
) -> None:
    def reply(prompt: str) -> str:
        if prompt.startswith("REFUTE"):
            return json.dumps({"verdicts": [{"finding": 1, **verdict}]})
        return json.dumps({"findings": [finding]})

    assert cell in judge.report([run([_case("a", kind="omission")], reply)])


def test_the_report_sets_what_counts_as_serious(run: Callable[..., Path]) -> None:
    def reply(prompt: str) -> str:
        if prompt.startswith("REFUTE"):
            verdict = {"finding": 1, "verdict": "upheld", "severity": 3}
            return json.dumps({"verdicts": [verdict]})
        return json.dumps({"findings": [_finding(1)]})

    path = run([_case("a", kind="omission")], reply)
    assert "0 of 1 | 1 | 0 | 0" in judge.report([path])
    assert "1 of 1 | 0 | 0 | 0" in judge.report([path], 3)


def test_a_severity_is_a_whole_number(run: Callable[..., Path]) -> None:
    def reply(prompt: str) -> str:
        return _reader(prompt).replace('"severity": 4', '"severity": true')

    with pytest.raises(ValueError, match="unusable twice"):
        run([_case("a", kind="omission")], reply)


def test_report_refuses_the_old_severities(run: Callable[..., Path]) -> None:
    path = run([_case("a", kind="omission")], _reader)
    path.write_text(path.read_text().replace('"severity": 4', '"severity": "major"'))
    with pytest.raises(ValueError, match="severity from 1 to 5"):
        judge.report([path])


def test_an_invented_quote_is_void_and_needs_no_second_call(
    run: Callable[..., Path], tmp_path: Path
) -> None:
    invented = [_finding(1, "The soldier"), _finding(1, translation_quote="士兵")]
    path = run([_case("a")], lambda prompt: json.dumps({"findings": invented}))
    assert json.loads(path.read_text())["void_findings"] == 2
    assert _used(tmp_path) == 1


def test_limit_holds_across_runs_and_replies_are_reused(
    run: Callable[..., Path], tmp_path: Path
) -> None:
    cases = [_case("a", kind="omission")]
    run(cases, _reader, max_calls=3)
    with pytest.raises(ValueError, match="limit of 3"):
        run(cases, _reader, max_calls=3, run="two")
    assert _used(tmp_path) == 3
    run(cases, _reader, max_calls=4, run="two")
    assert _used(tmp_path) == 4


def test_a_broken_reply_is_asked_for_once_more(run: Callable[..., Path], tmp_path: Path) -> None:
    replies = iter(["sorry", '{"findings": []}'])
    run([_case("a")], lambda prompt: next(replies))
    assert _used(tmp_path) == 2
    with pytest.raises(ValueError, match="unusable twice"):
        run([_case("a")], lambda prompt: "sorry", run="two")


def test_an_addition_without_english_flags_a_faithful_pair(run: Callable[..., Path]) -> None:
    added = _finding(1, "", type="addition", translation_quote="暴风雨")

    def reply(prompt: str) -> str:
        return _reader(prompt) if prompt.startswith("REFUTE") else json.dumps({"findings": [added]})

    text = judge.report([run([_case("a")], reply)])
    assert "| 0 of 0 | 0 | 0 | 0 | 1 of 1 | 0 | 0 |" in text
    # On a known error it names no English, so it is not the marked place.
    text = judge.report(
        [run([_case("b", kind="omission") | {"translation": "暴风雨"}], reply, run="two")]
    )
    assert "| 0 of 1 | 0 | 1 | 0 |" in text


def test_one_run_at_a_time_per_folder(run: Callable[..., Path], tmp_path: Path) -> None:
    (tmp_path / "out").mkdir()
    with (tmp_path / "out/.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(ValueError, match="Another judge run"):
            run([_case("a")], _reader)
    run([_case("a")], _reader)


def test_report_refuses_two_results_with_one_name(run: Callable[..., Path]) -> None:
    path = run([_case("a")], _reader)
    with pytest.raises(ValueError, match="Two results"):
        judge.report([path, path])


def test_a_stopped_test_run_still_fixes_the_prompt(run: Callable[..., Path]) -> None:
    cases = [_case("a", split="test", kind="omission")]
    with pytest.raises(ValueError, match="limit of 1"):
        run(cases, _reader, split="test", max_calls=1)
    with pytest.raises(ValueError, match="accepts one prompt"):
        run(cases, _reader, split="test", prompt="BETTER")
    run(cases, _reader, split="test")


def test_test_split_accepts_one_prompt(run: Callable[..., Path]) -> None:
    cases = [_case("a", split="test")]
    run(cases, _reader, split="test")
    run(cases, _reader, split="test", run="two")
    with pytest.raises(ValueError, match="accepts one prompt"):
        run(cases, _reader, split="test", run="three", prompt="BETTER")


@pytest.mark.parametrize(
    "change",
    [
        {"spans": ["absent"]},
        {"spans": []},
        {"source": " "},
        {"context_source": "x"},
        {"translation": {}},
        {"split": "train"},
        {"kind": "style"},
    ],
)
def test_unusable_cases_are_refused(tmp_path: Path, change: dict) -> None:
    (tmp_path / "cases.json").write_text(
        json.dumps({"cases": [_case("a", kind="omission") | change]})
    )
    with pytest.raises(ValueError, match="ase a"):
        judge.load_cases(tmp_path / "cases.json")


def test_context_is_shown_but_cannot_be_quoted(run: Callable[..., Path]) -> None:
    prompts = []

    def reply(prompt: str) -> str:
        prompts.append(prompt)
        return json.dumps({"findings": [_finding(1, "The mayor slept")]})

    context = {"context_source": "The mayor slept.", "context_translation": "市长睡着了。"}
    path = run([_case("a") | context], reply)
    assert "English before (context only):\nThe mayor slept." in prompts[0]
    assert "Chinese before (context only):\n市长睡着了。" in prompts[0]
    assert json.loads(path.read_text())["void_findings"] == 1


def test_output_stays_outside_a_checkout(tmp_path: Path, run: Callable[..., Path]) -> None:
    (tmp_path / ".git").mkdir()
    with pytest.raises(ValueError, match="outside the checkout"):
        run([_case("a")], _reader)


def test_cli_reports_errors(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as stopped:
        cli.main(["bench", "judge-report", str(tmp_path / "absent.json")])
    assert stopped.value.code == 2
