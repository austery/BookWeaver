"""Reading JSON out of a model's reply."""

from __future__ import annotations

import json
import re


def parse_json_reply(raw: str) -> object:
    """The JSON value a reply consists of, with or without one markdown fence around it.

    Anything else beside the value raises ``json.JSONDecodeError``. Text around it can be a
    correction, a second answer or the rest of a cut-off one, which cannot be told apart
    from a harmless remark, so the reply is asked for again instead.
    """
    text = re.sub(r"^```(?:json)?\s*", "", raw.strip())
    return json.loads(re.sub(r"\s*```$", "", text).strip())
