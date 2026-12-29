"""One reader for the JSON in extraction and judge replies."""

import json

import pytest

from ai.core.glossary import validate_model_output
from ai.core.model_json import parse_json_reply
from ai.core.term_panel import parse_judge_reply

_VALUE = [{"id": 1, "note": "[a]"}, {"id": 2}]
_PRETTY = json.dumps(_VALUE, indent=1)


@pytest.mark.parametrize(
    "reply",
    [
        _PRETTY,
        f"```json\n{_PRETTY}\n```",
        f"Here are the votes:\n\n{_PRETTY}\n\nLet me know if more is needed.",
        f"Votes: {json.dumps(_VALUE)}",
        f"Here are the votes:\n```json\n{_PRETTY}\n```\nDone.",
    ],
)
def test_the_value_is_read_with_or_without_fence_and_prose(reply: str) -> None:
    assert parse_json_reply(reply) == _VALUE


@pytest.mark.parametrize(
    "reply",
    [
        "No JSON here.",
        _PRETTY[:-1],  # cut off after the last item
        f"Votes:\n{_PRETTY[:-1]}",
        f"Draft:\n{_PRETTY}\nFinal:\n{_PRETTY}",
        f'{{"critical_terminology": []}}\nCorrected: {{"critical_terminology": {_PRETTY}}}',
        f'{_PRETTY}\nCorrection: [{{"id":',
        f'Votes: {{"votes":\n{_PRETTY}',
        'Terms:\n"critical_terminology": [\n{"term": "Unity"}\n]}',  # lost its opening brace
    ],
)
def test_a_cut_off_or_ambiguous_reply_is_refused(reply: str) -> None:
    with pytest.raises(json.JSONDecodeError):
        parse_json_reply(reply)


def test_nominations_and_votes_tolerate_the_same_preamble() -> None:
    terms = {"critical_terminology": []}
    vote = {"id": 1, "keep": True, "translation": "统一", "enforce": "fixed"}

    assert validate_model_output(f"Sure:\n{json.dumps(terms)}") == terms
    assert parse_judge_reply(f"Sure:\n{json.dumps([vote])}", [1])[1].translation == "统一"
