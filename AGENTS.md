# BookWeaver contributor notes

Read [Current product state](docs/guides/current-state.md) for what BookWeaver does now.

## Standing rules

- Runtime adapters depend only on `ai/ports` (`ResolvedModel` is in `ai/ports/model.py`).
- A glossary without any tier must render byte-identically (`tests/unit/test_core_glossary.py`).
- Repeat the [Claude Code request capture](docs/plans/2026-11-09-claude-code-request-capture.md) after a Claude Code upgrade (nothing enforces this yet: issue 91).
- Paid API construction is authorization-gated by `ai/runtime_factory.py`.
- To compare models on one book, use separate output folders.
- To re-probe an Antigravity version and model pair, delete only the matching entry in the runtime-certification store.
- No automatic paid fallback.
- No live API tests without separate authorization.
- Never automatically overwrite ignored user configuration.
- Do not resurrect the deleted legacy code or route the new application through it.
- Keep `00_extract_glossary.py`, `08_epub_roundtrip_baseline.py`, `generate_test_epub.py`, EPUB package handling, and evaluation assets.

## Documents

Before publishing a PR that closes a task, follow the task closeout in `~/Documents/global-skills/agents/DOC-LIFECYCLE.md`. Archive: `docs/_archive/`. Link check: `uv run python scripts/check_doc_links.py`. ADRs live in `docs/architecture/decisions/`, a Structure path.

## Verification

```bash
uv run ruff check .
uv run ruff format --check .
uv run pytest -q
uv run tach check
uv run python scripts/check_doc_links.py
```

Test behavior through the application, provider, and checkpoint boundaries. Record live probes separately from mocked tests. A tiny EPUB or a passing registry test is not proof of whole-book translation quality. Real-book regression checks use real books, never synthetic ones: one humanities book and one technical book from the owner's library, chosen per change (owner, 2026-11-10). Do not commit book content or depend on one fixed book path; record the books used in the PR. See `docs/architecture/specs/SPEC-021-runtime-convergence-and-book-validation.md` and `docs/plans/2026-09-07-antigravity-protocol-probe.md`.

Current book evidence: `docs/plans/2026-09-07-stoic-joy-book-validation.md` and `docs/plans/2026-09-07-book-quality-polish.md`. Preserve original checkpoints when rebuilding editorial revisions; record reused, retranslated, and manually edited provenance separately.
