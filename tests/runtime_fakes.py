"""Offline Adapters shared by application contract tests."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest


class NoAuditFactory:
    def usage_snapshot(self) -> tuple[str, dict[str, int | None]] | None:
        return None

    def persist_audit(self, runtime: dict[str, object] | None = None) -> None:
        pass


def install_fake_any_llm(
    monkeypatch: pytest.MonkeyPatch,
    respond: Callable[[str], str],
    *,
    calls: list[str],
    constructed: list[dict[str, object]],
    usage: tuple[int, int] = (10, 5),
) -> None:
    """Replace any-llm client construction with an offline streaming stand-in.

    ``respond`` maps the requested model ID to the reply text, or raises to simulate a
    transport failure. Each completion yields one text chunk, then a usage chunk.
    """
    from any_llm import AnyLLM

    class Client:
        def completion(self, **options: object) -> Iterator[SimpleNamespace]:
            model = str(options["model"])
            calls.append(model)
            text = respond(model)
            delta = SimpleNamespace(content=text)
            choice = SimpleNamespace(delta=delta, finish_reason="stop")
            yield SimpleNamespace(choices=[choice], usage=None)
            totals = SimpleNamespace(prompt_tokens=usage[0], completion_tokens=usage[1])
            yield SimpleNamespace(choices=[], usage=totals)

    def create(provider: str, **kwargs: object) -> Client:
        constructed.append({"provider": provider, **kwargs})
        return Client()

    monkeypatch.setattr(AnyLLM, "create", staticmethod(create))


def install_fake_subscription_cli(
    monkeypatch: pytest.MonkeyPatch,
    *,
    requests: list[tuple[str, str]],
    certification_path: Path,
    respond: Callable[[str], str] | None = None,
) -> None:
    """Let the real adapter run discovery, probes and framing against local fakes."""
    import re

    from ai.adapters.providers import subscription_cli_provider as adapter
    from ai.model_profiles import enabled_presets

    def process(
        args: list[str],
        *,
        cwd: Path | None,
        timeout: float,
        stdin: str | None,
        env: dict[str, str] | None,
    ) -> adapter.ProcessResult:
        if args[1:] == ["--version"]:
            return adapter.ProcessResult(0, "agy 8.0.0" if args[0] == "agy" else "agy 8.0.1", "")
        if args[1:] == ["models"]:
            roster = "\n".join(
                preset.model_id for preset in enabled_presets() if preset.runtime == "antigravity"
            )
            return adapter.ProcessResult(0, roster, "")
        assert cwd is not None
        prompt = (cwd / "prompt.txt").read_text(encoding="utf-8")
        requests.append((args[0], prompt))
        if respond is not None:
            output = respond(prompt)
        else:
            # Only use the tags on the actual input, which follow the output contract.
            source = prompt.split(
                "If any id is missing or duplicated, the task is considered failed.\n\n"
            )[-1]
            ids = re.findall(r'<segment id="(\d+)">', source)
            output = (
                "\n".join(f'<segment id="{index}">花园的大门敞开着。</segment>' for index in ids)
                if ids
                else "花园的大门敞开着。"
            )
        return adapter.ProcessResult(0, output, "")

    monkeypatch.setattr(adapter, "run_owned_process", process)
    monkeypatch.setattr(adapter, "default_certification_path", lambda: certification_path)
