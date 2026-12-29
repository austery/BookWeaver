"""Reading JSON out of a model's reply."""

from __future__ import annotations

import json
import re

_BRACKET = re.compile(r"[\[{\]}]")


def parse_json_reply(raw: str) -> object:
    """The one JSON value in a reply: bare, fenced, or with prose around it.

    Prose is tolerated only when it has no brackets of its own. Any other bracket may be a
    correction, a second answer or the rest of a cut-off one, and choosing between them
    would be a guess, so the reply raises ``json.JSONDecodeError``.
    """
    text = re.sub(r"^```(?:json)?\s*", "", raw.strip())
    text = re.sub(r"\s*```$", "", text).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError as whole_reply_error:
        opening = _BRACKET.search(text)
        if opening is None:
            raise
        try:
            value, end = json.JSONDecoder().raw_decode(text, opening.start())
        except json.JSONDecodeError:
            raise whole_reply_error from None
        if _BRACKET.search(text, end):
            raise
        return value
