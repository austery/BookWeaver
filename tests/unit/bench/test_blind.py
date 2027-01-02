"""Check blind pages and vote counting with synthetic text only."""

import json
import re
import stat
from pathlib import Path

import pytest

from ai import cli
from ai.adapters.sources.epub_adapter import EpubSourceAdapter
from ai.bench.blind import build_page, report
from tests.unit.test_orchestration import make_epub


@pytest.fixture
def manifest(tmp_path: Path) -> Path:
    make_epub(tmp_path / "book.epub")
    first = EpubSourceAdapter(tmp_path / "book.epub").get_segments()[0]
    segment = first.id
    (tmp_path / "plain.json").write_text(json.dumps({segment: "甲</script>文"}))
    (tmp_path / "checkpoint.json").write_text(
        json.dumps({"schema_version": 2, "segments": {segment: {"translated": "乙文"}}})
    )
    trials = [
        {"translations": [{"id": segment, "original": first.text, "translated": text}]}
        for text in ("丙文", "另一次")
    ]
    (tmp_path / "evidence.json").write_text(json.dumps(trials))
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps(
            {
                "book": "garden",
                "genre": "essay",
                "source": "book.epub",
                "versions": {
                    "old": "plain.json",
                    "new": "checkpoint.json",
                    "published": "evidence.json",
                },
                "reference": "published",
                "excerpts": [{"segments": [segment]}],
            }
        )
    )
    return path


def _edit(path: Path, **changes: object) -> None:
    path.write_text(json.dumps(json.loads(path.read_text()) | changes))


def _page_data(page: Path) -> dict:
    found = re.findall(
        r'<script type="application/json" id="data">(.*?)</script>', page.read_text(), re.S
    )
    return json.loads(found[0])


def _key(session: str, orders: list[list[str]], book: str = "garden") -> dict:
    return {
        "kind": "blind-reading-key",
        "session": session,
        "book": book,
        "genre": "essay",
        "reference": "published",
        "note": "",
        "excerpts": [
            {"segments": [f"s{index}"], "order": order} for index, order in enumerate(orders)
        ],
    }


def _result(session: str, answers: list[dict | None]) -> dict:
    return {"kind": "blind-reading-result", "session": session, "answers": answers}


def _answer(choice: object, recognised: str = "") -> dict:
    return {"choice": choice, "recognised": list(recognised), "reasons": [], "english": False}


def _report(tmp_path: Path, *documents: dict) -> str:
    paths = []
    for index, document in enumerate(documents):
        paths.append(tmp_path / f"{index}.json")
        paths[-1].write_text(json.dumps(document))
    return report(paths)


def test_page_and_key_agree_on_the_order_and_stay_private(manifest: Path) -> None:
    page = manifest.parent / "page.html"
    key_path, characters = build_page(manifest, page, seed=3)
    data, key = _page_data(page), json.loads(key_path.read_text())

    options = data["excerpts"][0]["options"]
    assert data["session"] == key["session"]
    assert [option["name"] for option in options] == key["excerpts"][0]["order"]
    assert {option["name"]: option["text"] for option in options} == {
        "old": ["甲</script>文"],
        "new": ["乙文"],
        "published": ["丙文"],
    }
    assert characters == sum(len(option["text"][0]) for option in options)
    assert "文" not in key_path.read_text()
    assert {stat.S_IMODE(path.stat().st_mode) for path in (page, key_path)} == {0o600}


def test_order_depends_on_the_seed_and_can_be_repeated(manifest: Path) -> None:
    def order(name: str, seed: int) -> tuple[str, ...]:
        key_path, _ = build_page(manifest, manifest.parent / name, seed=seed)
        return tuple(json.loads(key_path.read_text())["excerpts"][0]["order"])

    orders = [order(f"{seed}.html", seed) for seed in range(30)]
    assert len(set(orders)) == 6
    assert order("again.html", 7) == orders[7]
    sessions = {
        json.loads((manifest.parent / f"{name}.key.json").read_text())["session"]
        for name in ("7", "again")
    }
    assert len(sessions) == 2


def test_build_refuses_unusable_input(manifest: Path) -> None:
    root = manifest.parent
    page = root / "page.html"
    original = json.loads(manifest.read_text())
    segment, versions = original["excerpts"][0], original["versions"]

    _edit(manifest, excerpts=[segment] * 4)
    with pytest.raises(ValueError, match="the limit is 3"):
        build_page(manifest, page)
    _edit(manifest, excerpts=[{"segments": ["absent"]}])
    with pytest.raises(ValueError, match="no text for segment absent"):
        build_page(manifest, page)
    _edit(manifest, excerpts=[segment], versions={"a": "plain.json", "published": "plain.json"})
    with pytest.raises(ValueError, match="identical"):
        build_page(manifest, page)
    _edit(manifest, excerpts=[segment, segment], versions=versions)
    with pytest.raises(ValueError, match="in two excerpts"):
        build_page(manifest, page)
    evidence = root / "evidence.json"
    trials = json.loads(evidence.read_text())
    trials[0]["translations"][0]["original"] = "Another sentence."
    evidence.write_text(json.dumps(trials))
    _edit(manifest, excerpts=[segment])
    with pytest.raises(ValueError, match="another source text"):
        build_page(manifest, page)
    assert not page.exists()

    (root / ".git").mkdir()
    with pytest.raises(ValueError, match="outside the checkout"):
        build_page(manifest, page)


def test_build_never_replaces_a_page_with_saved_choices(manifest: Path) -> None:
    page = manifest.parent / "page.html"
    build_page(manifest, page)
    with pytest.raises(ValueError, match="exists"):
        build_page(manifest, page)


def test_votes_go_to_the_version_behind_the_letter(tmp_path: Path) -> None:
    text = _report(
        tmp_path,
        _key("one", [["new", "old", "published"], ["old", "published", "new"]]),
        _result("one", [_answer(["A"]), _answer(["C"])]),
    )
    assert "| new / old | 2 | 0 | 0 | 0 | 0 |" in text
    assert "| new / published (reference) | 2 | 0 | 0 | 0 | 0 |" in text
    assert "| old / published (reference) | 0 | 0 | 0 | 2 | 0 |" in text


def test_ties_poor_skipped_and_unread_are_counted_apart(tmp_path: Path) -> None:
    order = ["new", "old", "published"]
    text = _report(
        tmp_path,
        _key("one", [order] * 4),
        _result("one", [_answer(["A", "B"]), _answer("neither"), _answer("skip"), None]),
        _key("two", [order]),
    )
    assert "Excerpts: 5. Chosen: 1. All poor: 1. Skipped: 1. Unread: 2." in text
    assert "| new / old | 0 | 0 | 1 | 1 | 0 |" in text
    assert "| new / published (reference) | 1 | 0 | 0 | 1 | 0 |" in text


def test_a_recognised_version_leaves_only_its_own_pairs(tmp_path: Path) -> None:
    text = _report(
        tmp_path,
        _key("one", [["new", "old", "published"]]),
        _result("one", [_answer(["A"], recognised="C")]),
    )
    assert "| new / old | 1 | 0 | 0 | 0 | 0 |" in text
    assert "| new / published (reference) | 0 | 0 | 0 | 0 | 1 |" in text


def test_version_names_cannot_collide_with_the_tally(tmp_path: Path) -> None:
    text = _report(
        tmp_path,
        _key("one", [["neither", "tie"]]),
        _result("one", [_answer(["B"])]),
    )
    assert "| neither / tie | 0 | 1 | 0 | 0 | 0 |" in text


@pytest.mark.parametrize(
    ("documents", "message"),
    [
        ([_result("one", [])], "No key"),
        ([_key("one", [["a", "b"]])] * 2, "appears twice"),
        ([_key("one", [["a", "b"]]), _result("one", [])], "does not fit"),
        ([_key("one", [["a", "b"]]), _result("one", [_answer(["C"])])], "unknown option"),
        ([{"kind": "other"}], "Not a blind reading"),
    ],
)
def test_report_refuses_files_that_do_not_match(
    tmp_path: Path, documents: list[dict], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        _report(tmp_path, *documents)


def test_cli_builds_and_reports(manifest: Path, capsys: pytest.CaptureFixture[str]) -> None:
    page = manifest.parent / "page.html"
    cli.main(["bench", "blind", "--manifest", str(manifest), "--output", str(page)])
    assert "Chinese characters to read:" in capsys.readouterr().out
    cli.main(["bench", "blind-report", str(page.with_suffix(".key.json"))])
    assert "Unread: 1" in capsys.readouterr().out
    with pytest.raises(SystemExit) as stopped:
        cli.main(["bench", "blind-report", str(page)])
    assert stopped.value.code == 2
