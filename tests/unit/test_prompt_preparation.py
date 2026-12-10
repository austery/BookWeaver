"""Prompt compatibility and local preflight through current application requests."""

from collections.abc import Sequence
from pathlib import Path
from dataclasses import replace
import hashlib
import json

import pytest

from ai.adapters.providers._delimiter import (
    PROTOCOL_DELIMITER,
    PROTOCOL_SEGMENT_TAGS,
    augment_prompt_for_batch,
)
from ai.checkpoint_store import CheckpointMismatchError
from ai.model_profiles import ResolvedModel
from ai.orchestration import EpubTranslationOptions, GlossarySpec, TranslationOrchestrator
from ai.ports.provider import ITranslationProvider
from ai.prompt_preparation import PromptPreparation
from tests.unit.test_application_contract import RecordingFactory
from tests.unit.test_orchestration import make_epub, make_indexed_epub


@pytest.mark.parametrize(
    "immersive,expected",
    [
        (False, "4b45b82710fd41716516e028ee98e345e2f76c053df30aa7d29364eb2b90cb57"),
        # Intentionally changed from 07b111c5... when the contradictory %% output
        # rules were dropped from the EPUB prompt; older EPUB checkpoints now hit a
        # soft system_prompt_hash mismatch that only --force-resume accepts.
        (True, "37306032291d6d152932d399a862bc2d912804a908996aecaa784f684374b0b0"),
    ],
)
def test_default_prompt_matches_golden_bytes(immersive: bool, expected: str) -> None:
    # Non-EPUB golden hash captured from ee2e8d7's build_system_prompt, not the new renderer.
    prompt = PromptPreparation.from_config(
        {}, output_lang="zh", custom_prompt="Keep numerical ranges exact.", immersive=immersive
    ).render(None)
    assert prompt.sha256 == expected
    assert hashlib.sha256(prompt.text.encode()).hexdigest() == expected


def test_a_tierless_glossary_keeps_the_prompt_hash_from_before_tiers(tmp_path: Path) -> None:
    """SPEC-028 §3.5: saved books resume only if this hash is unchanged.

    The hash was taken from b179b4a, the commit before term tiers existed.
    """
    glossary = tmp_path / "glossary.json"
    glossary.write_text(
        json.dumps(
            {
                "critical_terminology": [
                    {
                        "term": "Estrangement",
                        "suggested_translation": "疏离",
                        "alternatives": ["隔阂"],
                        "negative_constraint": "NOT 异化",
                        "priority": "critical",
                    },
                    {
                        "term": "Uniformity",
                        "suggested_translation": "整齐划一",
                        "alternatives": ["一律化"],
                        "priority": "medium",
                    },
                    {
                        "term": "Thrasymachus",
                        "suggested_translation": "色拉叙马霍斯",
                        "priority": "high",
                    },
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    prompt = PromptPreparation.from_config(
        {}, output_lang="zh", custom_prompt=None, immersive=True
    ).render(glossary)

    assert prompt.sha256 == "7925a7953da3cfabfe43b4b89805b86f27071ddc8e48eea3bdf42a3f7dac5c87"


def test_epub_prompt_states_only_the_segment_tag_output_contract() -> None:
    prompt = PromptPreparation.from_config(
        {}, output_lang="zh", custom_prompt=None, immersive=True
    ).render(None)
    assert prompt.text == (
        "You are a professional Chinese native translator who needs to fluently translate"
        " text into Chinese.\n\n## Translation Rules\n"
        "1. Output only the translated content, without explanations or additional content"
        ' (such as "Here\'s the translation:")\n'
        "2. The returned translation must maintain exactly the same number of paragraphs"
        " and format as the original text\n"
        "3. If the text contains HTML tags, consider where the tags should be placed in the"
        " translation while maintaining fluency\n"
        "4. For content that should not be translated (such as proper nouns, code, URLs),"
        " keep the original text\n\nTranslate to Chinese:"
    )
    batch = augment_prompt_for_batch(prompt.text, 2, protocol=PROTOCOL_SEGMENT_TAGS)
    assert "%%" not in batch
    assert batch.count("[STRICT OUTPUT CONTRACT]") == 1
    assert "Output only <segment> blocks" in batch
    assert "OUTPUT FORMAT" not in batch


def test_delimiter_protocol_alone_supplies_percent_contract_for_isolated_formats() -> None:
    prompt = PromptPreparation.from_config(
        {}, output_lang="zh", custom_prompt=None, immersive=False
    ).render(None)
    assert "%%" not in prompt.text
    batch = augment_prompt_for_batch(prompt.text, 2, protocol=PROTOCOL_DELIMITER)
    assert "preserve the %% separators" in batch
    assert "<segment" not in batch


def test_application_sends_epub_prompt_without_percent_rules(tmp_path: Path) -> None:
    source = tmp_path / "book.epub"
    make_epub(source)
    factory = RecordingFactory()
    TranslationOrchestrator(provider_factory=factory).translate(
        source, tmp_path / "out.epub", EpubTranslationOptions(config={}), input_format="epub"
    )
    translation_requests = [r for r in factory.requests if r.protocol == "segment_tags"]
    assert translation_requests
    for request in translation_requests:
        assert "%%" not in request.prompt
        assert "<segment" not in request.prompt  # the provider protocol appends it per batch
        assert request.prompt.endswith("Translate to Chinese:")
    data = json.loads(next(tmp_path.rglob("checkpoint.json")).read_text())
    assert (
        data["identity"]["system_prompt_hash"]
        == hashlib.sha256(translation_requests[0].prompt.encode()).hexdigest()
    )


@pytest.mark.parametrize(
    "invalid", ["missing-profile", "missing-file", "legacy-wrapper", "no-glossary-placeholder"]
)
def test_bad_template_prevents_even_glossary_provider_creation(
    tmp_path: Path, invalid: str
) -> None:
    source = tmp_path / "book.epub"
    make_epub(source)
    template = tmp_path / "prompt.txt"
    if invalid == "legacy-wrapper":
        template.write_text("<!-- START --> {TARGET_LANGUAGE}")
    elif invalid == "no-glossary-placeholder":
        # Audit B5: terms would be extracted (calls spent) and then silently not sent.
        template.write_text("Translate into {TARGET_LANGUAGE}.")
    config: dict[str, object] = {"prompt_profile": "custom"}
    if invalid != "missing-profile":
        config["prompt_templates"] = {"custom": str(template)}
    factory = RecordingFactory()
    with pytest.raises((ValueError, FileNotFoundError)):
        TranslationOrchestrator(provider_factory=factory).translate(
            source,
            tmp_path / "out.epub",
            EpubTranslationOptions(config=config, glossary=GlossarySpec(extract=True)),
            input_format="epub",
        )
    assert not factory.created
    assert not list(tmp_path.rglob("checkpoint.json"))


def test_template_is_frozen_before_extraction_and_hash_matches_request(tmp_path: Path) -> None:
    source, template = tmp_path / "book.epub", tmp_path / "prompt.txt"
    make_indexed_epub(source)
    original = "Translate into {TARGET_LANGUAGE}.\n{GLOSSARY_BLOCK}\n{CUSTOM_INSTRUCTIONS_BLOCK}"
    template.write_text(original)

    class MutatingFactory(RecordingFactory):
        def create(
            self,
            model: ResolvedModel,
            *,
            protocol: str,
            config: dict[str, object],
            allow_paid_api: bool,
            remaining_chars: int,
        ) -> ITranslationProvider:
            delegate = super().create(
                model,
                protocol=protocol,
                config=config,
                allow_paid_api=allow_paid_api,
                remaining_chars=remaining_chars,
            )

            class Provider(ITranslationProvider):
                def translate_batch(
                    self, segments: Sequence[str], *, system_prompt: str
                ) -> list[str]:
                    if protocol == "delimiter":
                        template.write_text(
                            "Changed while extraction was running. {GLOSSARY_BLOCK}"
                        )
                    return delegate.translate_batch(segments, system_prompt=system_prompt)

            return Provider()

    factory = MutatingFactory()
    options = EpubTranslationOptions(
        config={"prompt_profile": "custom", "prompt_templates": {"custom": str(template)}},
        glossary=GlossarySpec(extract=True),
    )
    app = TranslationOrchestrator(provider_factory=factory)
    app.translate(source, tmp_path / "out.epub", options, input_format="epub")
    sent = factory.requests[-1].prompt
    assert sent.startswith("Translate into Chinese.") and "花园" in sent
    data = json.loads(next(tmp_path.rglob("checkpoint.json")).read_text())
    assert data["identity"]["system_prompt_hash"] == hashlib.sha256(sent.encode()).hexdigest()
    # The v1 cache-key recipe is an independent compatibility oracle.
    signature = "sha256:" + hashlib.sha256(source.read_bytes()).hexdigest()
    cache_identity = json.dumps(
        {
            "source": signature,
            "mode": "auto",
            "max_terms": 20,
            "model": "gemini-4-neon-low",
            "effort": "low",
            "extractor_version": 1,
        },
        sort_keys=True,
    )
    cache = (
        tmp_path
        / ".bookweaver_glossaries"
        / (hashlib.sha256(cache_identity.encode()).hexdigest() + ".json")
    )
    assert cache.exists()
    before = len(factory.created)
    with pytest.raises(CheckpointMismatchError):
        app.translate(source, tmp_path / "out.epub", options, input_format="epub")
    assert len(factory.created) == before
    template.write_text(original)
    result = app.translate(source, tmp_path / "out.epub", replace(options), input_format="epub")
    assert result.resumed_segments == 2 and len(factory.created) == before
