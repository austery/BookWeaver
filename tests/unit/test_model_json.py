"""One reader for the JSON in extraction and judge replies."""

import json

import pytest

from ai.core.glossary import validate_model_output
from ai.core.model_json import parse_json_reply
from ai.core.term_panel import parse_judge_reply

_VALUE = [{"id": 1, "note": "[a]"}, {"id": 2}]
_PRETTY = json.dumps(_VALUE, indent=1)


@pytest.mark.parametrize("reply", [_PRETTY, f"```json\n{_PRETTY}\n```", f"```\n{_PRETTY}```\n"])
def test_the_value_is_read_with_or_without_a_fence(reply: str) -> None:
    assert parse_json_reply(reply) == _VALUE


@pytest.mark.parametrize(
    "reply",
    [
        "No JSON here.",
        _PRETTY[:-1],  # cut off after the last item
        f"Here are the votes:\n{_PRETTY}",
        f"{_PRETTY}\nLet me know if more is needed.",
        f"Draft:\n{_PRETTY}\nFinal:\n{_PRETTY}",
        f'{{"critical_terminology": []}}\nCorrected: {{"critical_terminology": {_PRETTY}}}',
        f'{_PRETTY}, "note": "unfinished',
        f"null\n{_PRETTY}",
        '"votes":\n[],\n"notes": "incomp',
    ],
)
def test_a_reply_with_anything_else_in_it_is_refused(reply: str) -> None:
    with pytest.raises(json.JSONDecodeError):
        parse_json_reply(reply)


def test_nominations_and_votes_are_read_by_the_same_rule() -> None:
    terms = {"critical_terminology": []}
    vote = {"id": 1, "keep": True, "translation": "统一", "enforce": "fixed"}

    assert validate_model_output(f"```json\n{json.dumps(terms)}\n```") == terms
    assert parse_judge_reply(f"```json\n{json.dumps([vote])}\n```", [1])[1].translation == "统一"
    with pytest.raises(ValueError, match="not valid JSON"):
        validate_model_output(f"Sure: {json.dumps(terms)}")
    with pytest.raises(ValueError, match="not JSON"):
        parse_judge_reply(f"Sure: {json.dumps([vote])}", [1])
