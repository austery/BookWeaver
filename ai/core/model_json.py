"""Reading JSON out of a model's reply."""

from __future__ import annotations

import json
import re

_OPENING_LINE = re.compile(r"^[ \t]*(?=[\[{])", re.MULTILINE)


def parse_json_reply(raw: str) -> object:
    """The one JSON value in a reply: bare, fenced, or with prose around it.

    Prose is tolerated only when the JSON starts on its own line and is the only such
    value. A cut-off value, or a second one, raises ``json.JSONDecodeError``: a guess could
    drop part of the answer unnoticed.
    """
    text = re.sub(r"^```(?:json)?\s*", "", raw.strip())
    text = re.sub(r"\s*```$", "", text).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError as whole_reply_error:
        opening = _OPENING_LINE.search(text)
        if opening is None:
            raise
        try:
            value, end = json.JSONDecoder().raw_decode(text, opening.end())
        except json.JSONDecodeError:
            raise whole_reply_error from None
        rest = text[end:].strip()
        if rest.startswith((",", "]", "}")) or _OPENING_LINE.search(rest):
            raise
        return value
