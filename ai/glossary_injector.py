"""Load extracted glossary JSON and format a prompt-injectable terminology block."""

from __future__ import annotations

from pathlib import Path

from ai.core.glossary import GlossaryManager, is_usable_term, usable_terms


class GlossaryInjector:
    """Loads an extracted glossary and formats it for prompt injection.

    Expected JSON schema:
        {
          "critical_terminology": [
            {
              "term": str,
              "suggested_translation": str,
              "alternatives": [str],              # optional; shown for preferred terms
              "negative_constraint": str | None,  # optional
              "reason": str | None,               # optional
              "priority": "critical" | "high" | "medium",
              "tier": "fixed" | "preferred"       # optional; absent means fixed (SPEC-028)
            }
          ]
        }
    """

    def __init__(self, glossary_path: Path) -> None:
        self._manager = GlossaryManager.from_json_file(glossary_path)
        self.terms: list[dict[str, object]] = list(self._manager.terms)
        self._warn_about_terms(glossary_path)

    def _warn_about_terms(self, glossary_path: Path) -> None:
        """Name entries that constrain nothing or repeat a term; the prompt keeps them all.

        Dropping them would change the prompt hash of a book that is already in progress.
        """
        kept = {id(entry) for entry in usable_terms(self.terms)}
        flagged = [entry for entry in self.terms if id(entry) not in kept]
        if not flagged:
            return
        names = ", ".join(
            f"{entry.get('term', '')!r} ({'repeated' if is_usable_term(entry) else 'incomplete'})"
            for entry in flagged
        )
        print(f"[glossary] Check these entries in {glossary_path.name}: {names}", flush=True)

    def format_block(self, min_priority: str | None = None) -> str:
        """Return a prompt block string, or empty string if no terms.

        Args:
            min_priority: If set, only include terms at this priority or higher.
                          Values: "critical" (strictest), "high", "medium" (all).
                          Default None means include all terms.
        """
        return self._manager.format_block(min_priority=min_priority)
