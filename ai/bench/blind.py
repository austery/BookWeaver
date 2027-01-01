"""Build a blind reading page from saved translations and count the reader's choices.

Nothing here calls a model. The page and its key hold book text or version names, so they stay
outside every Git checkout.
"""

from __future__ import annotations

import json
import os
import random
import secrets
from collections import Counter
from collections.abc import Sequence
from importlib.resources import files
from itertools import combinations
from pathlib import Path
from typing import Any

from ai.adapters.sources.epub_adapter import EpubSourceAdapter

LABELS = "ABCD"
NEITHER = "neither"
SKIP = "skip"
_KEY = "blind-reading-key"
_RESULT = "blind-reading-result"
_DATA_MARK = "__BLIND_DATA__"


def _read_json(path: Path) -> Any:  # noqa: ANN401
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except UnicodeDecodeError as exc:
        raise ValueError(f"Not a UTF-8 JSON file: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"Not valid JSON: {path} ({exc})") from exc


def _load_version(path: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Read segment texts from a checkpoint, a bench evidence file or a plain ID-to-text map.

    Also return the source text of each segment where the file records it (bench evidence does).
    """
    data = _read_json(path)
    try:
        if isinstance(data, list):
            # Bench evidence lists trials; the first one is the trial that the metrics describe.
            items = data[0]["translations"]
            return (
                {item["id"]: item["translated"] for item in items},
                {item["id"]: item["original"] for item in items},
            )
        if "schema_version" in data:
            return {key: record["translated"] for key, record in data["segments"].items()}, {}
        if all(isinstance(text, str) for text in data.values()):
            return data, {}
    except (AttributeError, IndexError, KeyError, TypeError) as exc:
        raise ValueError(f"Cannot read translations from {path}") from exc
    raise ValueError(f"Cannot read translations from {path}")


def _strings(value: object, name: str) -> list[str]:
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(item, str) and item for item in value)
        or len(set(value)) != len(value)
    ):
        raise ValueError(f"{name} must be a list of distinct names")
    return value


def _paragraphs(texts: dict[str, str], segments: list[str], name: str) -> list[str]:
    paragraphs = [" ".join(texts.get(segment, "").split()) for segment in segments]
    for segment, paragraph in zip(segments, paragraphs, strict=True):
        if not paragraph:
            raise ValueError(f"{name} has no text for segment {segment}")
    return paragraphs


def _create(path: Path, text: str) -> None:
    """Write a new private file; fail if it exists, also when another run just made it."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with open(descriptor, "w", encoding="utf-8") as stream:
        stream.write(text)


def _refuse_checkout(path: Path) -> None:
    for parent in path.parents:
        if (parent / ".git").exists():
            raise ValueError(
                f"Blind reading files hold book text; write outside the checkout {parent}"
            )


def build_page(
    manifest_path: Path, output: Path, *, limit: int = 3, seed: int | None = None
) -> tuple[Path, int]:
    """Write the page and its key. Return the key path and the Chinese characters to read."""
    manifest = _read_json(manifest_path)
    if not isinstance(manifest, dict):
        raise ValueError("The manifest must be a JSON object")
    for field in ("book", "genre", "source"):
        if not isinstance(manifest.get(field), str) or not manifest[field]:
            raise ValueError(f"The manifest needs a {field}")
    versions = manifest.get("versions")
    if not isinstance(versions, dict) or not 2 <= len(versions) <= len(LABELS):
        raise ValueError(f"The manifest needs 2 to {len(LABELS)} versions")
    reference = manifest.get("reference")
    if reference is not None and reference not in versions:
        raise ValueError("The reference must be one of the versions")
    excerpts = manifest.get("excerpts")
    if not isinstance(excerpts, list) or not excerpts:
        raise ValueError("The manifest needs at least one excerpt")
    if len(excerpts) > limit:
        raise ValueError(f"The manifest has {len(excerpts)} excerpts; the limit is {limit}")

    output = output.expanduser().resolve()
    key_path = output.with_suffix(".key.json")
    _refuse_checkout(output)
    for path in (output, key_path):
        if path.exists():
            raise ValueError(
                f"{path} exists; choose a new name so that saved choices keep their key"
            )

    base = manifest_path.parent
    source = EpubSourceAdapter(base / Path(manifest["source"]).expanduser())
    english = {segment.id: segment.text for segment in source.get_segments()}
    loaded = {
        name: _load_version(base / Path(path).expanduser()) for name, path in versions.items()
    }

    seed = secrets.randbits(32) if seed is None else seed
    shuffle = random.Random(seed).shuffle
    seen: set[str] = set()
    page_excerpts = []
    key_excerpts = []
    for excerpt in excerpts:
        if not isinstance(excerpt, dict):
            raise ValueError("Each excerpt must be a JSON object")
        segments = _strings(excerpt.get("segments"), "Excerpt segments")
        if repeated := seen & set(segments):
            raise ValueError(f"Segment {min(repeated)} is in two excerpts")
        seen |= set(segments)
        source_text = _paragraphs(english, segments, "The source")
        columns = {}
        for name, (texts, originals) in loaded.items():
            columns[name] = _paragraphs(texts, segments, name)
            for segment, paragraph in zip(segments, source_text, strict=True):
                if segment in originals and " ".join(originals[segment].split()) != paragraph:
                    raise ValueError(f"{name} translated another source text for {segment}")
        for one, other in combinations(versions, 2):
            if columns[one] == columns[other]:
                raise ValueError(f"{one} and {other} are identical in excerpt {segments[0]}")
        order = list(versions)
        shuffle(order)
        page_excerpts.append(
            {
                "english": source_text,
                "options": [{"name": name, "text": columns[name]} for name in order],
                "segments": segments,
            }
        )
        key_excerpts.append({"segments": segments, "order": order})

    shared = {
        "book": manifest["book"],
        "genre": manifest["genre"],
        "reference": reference,
        "note": str(manifest.get("note", "")),
    }
    # Random even for a repeated seed: the browser stores the choices under this name.
    session = secrets.token_hex(6)
    data = json.dumps({"session": session, **shared, "excerpts": page_excerpts}, ensure_ascii=False)
    template = files("ai.bench").joinpath("blind.html").read_text(encoding="utf-8")
    # "<" never ends the script element early, whatever the book says.
    page = template.replace(_DATA_MARK, data.replace("<", "\\u003c"))
    key = {"kind": _KEY, "session": session, "seed": seed, **shared, "excerpts": key_excerpts}
    _create(key_path, json.dumps(key, ensure_ascii=False, indent=2) + "\n")
    _create(output, page)
    characters = sum(
        len(paragraph)
        for excerpt in page_excerpts
        for option in excerpt["options"]
        for paragraph in option["text"]
    )
    return key_path, characters


def _answers(key: dict[str, Any], result: dict[str, Any]) -> list[dict[str, Any] | None]:
    """Turn the letters the reader chose back into version names, one entry per excerpt."""
    answers = result["answers"]
    if not isinstance(answers, list) or len(answers) != len(key["excerpts"]):
        raise ValueError(f"The result for session {key['session']} does not fit its key")
    resolved: list[dict[str, Any] | None] = []
    for answer, excerpt in zip(answers, key["excerpts"], strict=True):
        if answer is None:
            resolved.append(None)
            continue
        names = dict(zip(LABELS, excerpt["order"], strict=False))
        choice = answer["choice"]
        best = [] if choice in (NEITHER, SKIP) else _strings(choice, "A choice")
        recognised = answer["recognised"]
        if not isinstance(recognised, list) or not {*best, *recognised} <= names.keys():
            raise ValueError(f"The result for session {key['session']} has an unknown option")
        resolved.append(
            {
                "outcome": choice if choice in (NEITHER, SKIP) else "best",
                "best": {names[label] for label in best},
                "recognised": {names[label] for label in recognised},
                "reasons": answer.get("reasons", []),
                "english": bool(answer.get("english")),
            }
        )
    return resolved


def report(paths: Sequence[Path]) -> str:
    """Count choices by book. Skipped and unread excerpts are never ties."""
    keys: dict[str, dict[str, Any]] = {}
    results: dict[str, dict[str, Any]] = {}
    for path in paths:
        data = _read_json(path)
        kind = data.get("kind") if isinstance(data, dict) else None
        if kind not in (_KEY, _RESULT):
            raise ValueError(f"Not a blind reading key or result: {path}")
        target = keys if kind == _KEY else results
        if data["session"] in target:
            raise ValueError(f"Session {data['session']} appears twice: {path}")
        target[data["session"]] = data
    if missing := results.keys() - keys.keys():
        raise ValueError(f"No key for session {', '.join(sorted(missing))}")

    books: dict[tuple[str, str], list[tuple[dict[str, Any], list[dict[str, Any] | None]]]] = {}
    try:
        for session, key in keys.items():
            answers = (
                _answers(key, results[session])
                if session in results
                else [None] * len(key["excerpts"])
            )
            books.setdefault((key["book"], key["genre"]), []).append((key, answers))
    except (KeyError, TypeError) as exc:
        raise ValueError(f"Cannot read session {session}") from exc
    return "\n".join(_book_report(*book, sessions) for book, sessions in books.items())


def _book_report(
    book: str, genre: str, sessions: list[tuple[dict[str, Any], list[dict[str, Any] | None]]]
) -> str:
    counts: Counter[str] = Counter()
    pairs: dict[tuple[str, str], Counter[str]] = {}
    reasons: Counter[str] = Counter()
    rows = []
    for key, answers in sessions:
        for excerpt, answer in zip(key["excerpts"], answers, strict=True):
            span = ", ".join(excerpt["segments"])
            if answer is None:
                counts["unread"] += 1
                rows.append(f"| {span} | unread | | |")
                continue
            counts[answer["outcome"]] += 1
            counts["english"] += answer["english"]
            reasons.update(answer["reasons"])
            rows.append(
                f"| {span} | {' = '.join(sorted(answer['best'])) or answer['outcome']} "
                f"| {', '.join(sorted(answer['recognised']))} | {', '.join(answer['reasons'])} |"
            )
            if answer["outcome"] == SKIP:
                continue
            for pair in combinations(sorted(excerpt["order"]), 2):
                tally = pairs.setdefault(pair, Counter())
                chosen = answer["best"] & set(pair)
                if answer["recognised"] & set(pair):
                    tally["recognised"] += 1
                elif len(chosen) == 1:
                    tally["first" if pair[0] in chosen else "second"] += 1
                else:
                    tally["tie" if chosen else "neither"] += 1
    total = sum(counts[name] for name in ("best", NEITHER, SKIP, "unread"))
    lines = [
        f"# {book} ({genre})",
        "",
        f"Excerpts: {total}. Chosen: {counts['best']}. All poor: {counts[NEITHER]}. "
        f"Skipped: {counts[SKIP]}. Unread: {counts['unread']}. "
        f"English opened before the choice: {counts['english']}.",
        "",
        "| Pair | First preferred | Second preferred | Tie | Neither chosen | Recognised, not counted |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    references = {key["reference"] for key, _ in sessions}
    for (one, other), tally in sorted(pairs.items()):
        named = " / ".join(
            f"{name} (reference)" if name in references else name for name in (one, other)
        )
        lines.append(
            f"| {named} | {tally['first']} | {tally['second']} | {tally['tie']} "
            f"| {tally['neither']} | {tally['recognised']} |"
        )
    if reasons:
        lines += ["", "Reasons: " + ", ".join(f"{name} {n}" for name, n in reasons.most_common())]
    lines += ["", "| Segments | Best | Recognised | Reasons |", "| --- | --- | --- | --- |", *rows]
    lines += [
        f"\nNote: {note}" for note in dict.fromkeys(key["note"] for key, _ in sessions) if note
    ]
    return "\n".join(lines) + "\n"
