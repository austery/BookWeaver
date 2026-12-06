"""Text checks shared by runtime probes and offline graders."""

import re

_CJK = re.compile(r"[一-鿿]")
_FORMAT_LEAKAGE = re.compile(r"```|file://|antigravity-cli/brain/")


def has_cjk(text: str) -> bool:
    """Return whether text contains a CJK Unified Ideograph."""
    return _CJK.search(text) is not None


def count_cjk(text: str) -> int:
    """Count characters in the CJK Unified Ideographs block."""
    return len(_CJK.findall(text))


def has_format_leakage(text: str) -> bool:
    """Detect a Markdown fence or runtime artifact reference."""
    return _FORMAT_LEAKAGE.search(text) is not None
