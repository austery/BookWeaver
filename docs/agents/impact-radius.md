# Impact radius map

**North Star:** `/Users/leipeng/Documents/research-notes/05-archive/2026-11-08_bookweaver_north-star-and-product-lineage.md`.
Agents read only its `## Current core` section (confirmed by the owner on
2026-11-08).

The impact map follows from the mission and intended form: turn a book the owner
wants to read into a faithful, complete, terminology-accurate, alternating
bilingual EPUB. Terminology is the core difficulty: the model reads the whole
book, fixes a glossary, and then translates under it. The form is a local CLI
plus a thin local API for the owner's own use (choosing a preset and starting a
run), with resumable runs, an adjustable prompt and glossary, and subscription
CLIs by default (paid API only with explicit consent). Use the recoverability
test below for changes to those paths. The non-goals
feed `north_star_conflict`: a general translation platform, web or document
translation plugins, opening the local API to other products, silently
switching models or truncating or rewriting source text, and unbounded paid
retries.

The owner's global `PERSONAL-REPO-AUTOMATION.md` defines Door (Two-way /
One-way), Radius (Leaf / Branch / Trunk), Structure, the controlled-Branch
evidence, and the execution gates. This file maps those terms onto BookWeaver
and sets the review depth for each class.

Classify each change on three separate axes:

1. **Door:** can the change and its effects be undone?
2. **Radius:** if the change is wrong, how far does the failure spread?
3. **Structure:** does the change touch a structure path (below)? The changed
   file paths decide this, not judgment.

Keep Radius and Structure apart. BookWeaver's most expensive failures are
_wrong but green_: a change passes every test but silently invalidates saved
work. Examples: a new prompt sentence stops every unfinished book from
resuming, or a segmenter change maps saved translations to the wrong
paragraphs. The Structure gate exists to make those changes visible, whatever
their radius.

## Structure paths

The current application path uses no database (the legacy SQLite table
`quota_usage` below has no code reader or writer now). Its persistent structures are files that outlive
one run and that later runs, other books, or the owner's machine read back. A
change that adds, modifies or deletes anything under these paths has
**Structure = touched**:

- **Checkpoint schema and compatibility identity:** `ai/checkpoint_store.py`
  (`CheckpointIdentity`, `SegmentRecord`, schema version 2, the legacy v1 import
  and its provenance values).
- **Inputs to the checkpoint identity.** A change to the values these produce
  changes whether existing checkpoints resume:
  - The source signatures in `ai/identity.py`:
    `compute_content_signature` (the hard identity field `input_signature`,
    also the glossary cache `source`) and `compute_input_signature` (matched by
    the v1 import). The checkpoint location: `checkpoint_directory` and
    `_CHECKPOINT_ROOT` in `ai/resume.py`. A renamed checkpoint directory silently
    starts every book fresh.
  - The resume session, `ai/resume.py` (SPEC-029): it builds the identity, runs
    the hard-only load, the trial-model stop and the early soft check in
    `verify`, the full load under the prompt hash in `restore`, and writes each
    `SegmentRecord` in `commit`. Its ordering is the resume contract;
    `tests/unit/test_resume_contract.py` and `tests/unit/test_resume_session.py`
    pin it.
  - The EPUB system prompt: `ai/prompt_preparation.py` (`_SYSTEM_PROMPT_TEMPLATE`,
    `build_system_prompt`, `render`). Its SHA-256 becomes
    `CheckpointIdentity.system_prompt_hash` (`ResumeSession.restore` in `ai/resume.py`). The
    field is a soft identity field (not in the hard tuple at
    `ai/checkpoint_store.py:223`), so after a change, existing checkpoints resume
    only with `--force-resume`.
  - The glossary block that `render` puts into that prompt:
    `GlossaryManager.format_block` and `_priority_rank` in `ai/core/glossary.py`,
    and `GlossaryInjector.format_block` in `ai/glossary_injector.py`.
  - Segmenter output and its signature: `ai/epub_package.py`,
    `ai/adapters/sources/epub_adapter.py`, and `ACTIVE_EPUB_SEGMENTER_SIGNATURE`
    in `ai/identity.py`. Checkpoints are keyed by segment ID, and
    `CheckpointStore.load` rejects unknown IDs.
  - The batch bounds and protocol name written into the identity: `BatchBounds`
    built in `TranslationOrchestrator.translate` and the identity built in
    `ResumeSession.__init__` (`ai/resume.py`): `batch_chars` (from
    `resolve_default_batch_chars`, `resolve_positive_int_config` and
    `DEFAULT_BATCH_CHARS_*_EPUB` in `ai/identity.py`),
    `segment_overhead` (derived from the framing strings in
    `ai/adapters/providers/_delimiter.py`), `max_batch_segments`, and
    `"segment_tags"`. Also `ai/core/batcher.py`.
  - The `profile` and `effort` values that `ai/model_profiles.py` resolves.
  - CLI defaults that become identity values: `--output-lang` (`output_lang` and
    the prompt language) and `--model` (`profile`) in `ai/cli.py`.
- **Glossary cache identity and format:** `glossary_cache_path` in
  `ai/term_extraction.py` (`.bookweaver_glossaries/<sha256>.json`, keyed on
  source signature, `mode`, `max_terms`, `model_id`, `effort` and
  `EXTRACTOR_VERSION` in `ai/glossary_extractor.py`). Its inputs include the
  mode precedence in `plan_glossary` (`ai/term_extraction.py`) and every `model_id`
  in `_CLI_PRESETS` and `_API_MODELS`: a model-ID-only change makes every cache
  miss, and the next run re-extracts. The file format is written by
  `ai/glossary_extractor.py` and read by `_validate_glossary_payload` and
  `_load_glossary_json_file` in `ai/core/glossary.py`. The cached glossary
  feeds the rendered prompt, so it also feeds `system_prompt_hash`.
- **Term Panel cache identity and files** (SPEC-028 §3.7): `panel_identity` and
  `plan_panel` in `ai/term_panel.py` (`plan_panel` builds
  `.bookweaver_glossaries/panel/<sha256>/` under the book folder, beside the EPUB for `--term-panel`, holding `glossary.json`, `term-panel-report.json` and
  `replies/`), and `panel_term_limits` in `ai/term_extraction.py`, which
  `bookweaver terms` and `--term-panel` share so both find one cache. The
  glossary it writes feeds `system_prompt_hash` like any supplied glossary.
- **Runtime configuration schema:** `ai/config_schema.json`,
  `ai/runtime_config.py`, `ai/core/config.py` (`_deep_merge`, which decides how
  the configuration files merge), and `config/config.json.example`. It
  includes `terminology_panels` and `runtimes.disabled` (SPEC-028 §3.10, §3.12). The owner's
  ignored `config/config.json` and `~/.config/bookweaver/config.json` must still
  validate. `AGENTS.md` forbids rewriting them automatically.
- **Runtime-certification store:** `$XDG_STATE_HOME/bookweaver/runtime-certifications.json`
  (`default_certification_path` and its entry format `_ENTRY_KEYS` in
  `ai/adapters/providers/subscription_cli_provider.py`), plus the seeded `CERTIFIED_AGY_MODELS` in
  `ai/model_profiles.py`.
- **Run artifacts:** the invocation audit (`.bookweaver_runs/<run_id>.json`,
  `persist_audit` in `ai/runtime_factory.py`; its fields, including `term_panel`,
  are written in `TranslationOrchestrator.translate`), the checkpoint `paid_usage_by_run`
  field, `warnings.json` / `<output>.warnings.json` (the `_SanityWarningLog` path in `TranslationOrchestrator.translate`), `term-consistency.json` / `<output>.term-consistency.json` (`_report_term_usage` in `ai/orchestration.py`, built in `ai/core/term_report.py`), and `source-check.json` / `<output>.source-check.json` (`_report_source_check` there, built in `ai/core/source_checks.py`). No code reads the last two back.
- **Local API run record and child log** (SPEC-026 §7.3): `$XDG_STATE_HOME/bookweaver/current-run.json`
  (`RunRecord` in `ai/local_api.py`, schema version 2), its lock file
  `current-run.lock`, and
  `<output directory>/.bookweaver_runs/<run_id>.log`.
- **Local API book library** (SPEC-026 §7.5): `~/Documents/BookWeaver/<book name>/`
  (`default_library_dir` in `ai/local_api.py`), which holds uploaded books. A resume
  depends on the stored copy. A Term Panel upload works in
  `panel-<name>-<id>/<preset>/` there (SPEC-028 §3.10): `panel_upload_plan` in
  `ai/orchestration.py` takes `<id>` from the panel cache identity, so a change to
  `panel_identity`, `plan_panel` or `panel_term_limits` moves every panel upload to a
  new folder that starts fresh.
- **Architecture decision records:** `docs/architecture/decisions/`. A new ADR records
  a significant decision reason and needs the owner's approval
  (`~/Documents/global-skills/agents/DOC-LIFECYCLE.md`, "Task closeout").
- **EPUB output format:** the bilingual EPUB that `ai/epub_package.py` writes is
  the product the owner keeps and reads in other apps.
- **Legacy stores:** the model probe cache `~/.cache/bookweaver/model_probe_cache.json`
  and the SQLite table `quota_usage`. No code reads or writes them since the legacy
  retirement (issue 21); files on disk are left alone.

Structure = touched means:

- The change must match a design the owner approved before implementation. The
  design names each structure it adds or alters: each new or changed identity
  field, each record field, each file format, and how existing files are
  handled (resume, hard mismatch, soft mismatch, or import). Anything not named
  there stops and waits for the owner's decision.
- The PR attaches evidence that existing files still behave as the design says.
  Example: an existing schema-v2 checkpoint fixture loads, or fails with the
  expected mismatch error.
- A change that makes existing checkpoints, glossary caches or certifications
  unusable without a recovery path is also One-way for the owner's unfinished
  books (see One-way effects).

Add a path here when the project gains another persistent structure.

## Radius in this repository

Radius answers only how far a failure spreads. Module boundaries come from
`tach.toml`. The current application path is `ai/cli.py` and `ai/local_api.py`,
then `ai/orchestration.py` (`TranslationOrchestrator`), then the runtime,
checkpoint, prompt and source modules it depends on.

### Recoverability

The per-file rows below take precedence over this test. For anything they do
not classify, a change is Trunk if a plausible mistake can cause a
hard-to-recover effect:

1. Spend money or subscription quota.
2. Make unfinished checkpoints, glossary or panel caches, or runtime
   certifications unusable or silently bind them to the wrong data.
3. Rewrite or delete an owner's configuration or finished EPUB.
4. Leak secrets or owner context, such as `CLAUDE.md` or memory, to a child CLI
   or a log.
5. Let a browser page reach the local API across the Host or origin boundary.
6. Produce plausible but wrong translation, terminology, alignment or book
   content while checks still pass.

Unless a row below names it Trunk, a loud failure that a revert and rerun can
fix is Branch or Leaf. If a failure
appears after the run spends quota or overwrites a file, classify the change
by that effect. Apply the Structure and Always-stop gates separately.

A symbol or behavior in a listed file that neither column below names is
Unknown until the map names it. A new or changed local API endpoint, CLI
command or flag that starts a run, spends quota or accepts paid consent is
Trunk.

| Radius | In this repository |
| --- | --- |
| **Trunk** | The behaviors in the Trunk column below. |
| **Branch** | Behavior limited to a named runtime, caller or tool, with a visible failure or a result that can be rebuilt locally. Provide containment evidence before automatic merge. |
| **Leaf** | Isolated helpers, fixtures and display text as listed below. Test additions under `tests/` that leave existing assertions, fixtures and thresholds unchanged. Documentation that states no rule and backs no decision, including `README.md`, [Current product state](../guides/current-state.md), and design and implementation plans under `docs/plans/`. Typo or link fixes outside specs, `AGENTS.md`, `GLOSSARY.md` and `docs/agents/`. A PR that changes only status or progress in an approved spec, such as a status field, checkboxes or links to delivered PRs, is Leaf if it leaves requirement text intact. A status value that records owner acceptance (such as `Accepted`) is not Leaf: it stays Always stop. Any change to the requirement text is Always stop. Evidence records are Always stop. A sentence in `current-state.md` that also appears under "Standing rules" in `AGENTS.md` is policy: change it in `AGENTS.md` first; an edit to the copy alone is not Leaf. |

### Application entry points and model registry

| Path | Trunk | Branch and Leaf |
| --- | --- | --- |
| `ai/orchestration.py` | The default store in `TranslationOrchestrator.__init__`. In `translate`, source and destination separation, model selection and runtime gates, book and segment identity, batch bounds, checkpoint location and verification order, glossary and panel work, prompt-hash restore, deferred provider creation, `persist` and the execution values passed to `EngineConfig`. The production binding in `translate_epub`, panel folder identity in `panel_upload_plan`, `NO_TERM_PANEL`, and cache, member and call selection in `run_term_panel`. Execution defaults in `TranslationSpec`, `ModelSpec`, `ProviderSpec`, `QualityPolicy`, `ResumePolicy`, `GlossarySpec` and `EpubTranslationOptions`. The data admitted to `finalize_audit`, warning excerpts and `_emit_batch_sample`. | **Branch:** Fail-loud imports and re-exports, `TranslationSummary`, `configured_term_panels`, `configured_disabled_runtimes`, `PanelUploadPlan.lines`, `count_epub_segments`, `default_epub_checkpoint_dir`, the `checkpoint_progress` re-export and `ModelSpec.explicit`. Audit lifecycle and public metadata, load and summary counts, sanity checks and thresholds, warning reports, `_report_source_check` and `_report_term_usage` within the existing content and destination boundaries. **Leaf:** `EPUB_ONLY_MESSAGE`, `_format_progress_value` and `_log_progress` formatting with the same fields, and message wording. |
| `ai/identity.py` | `ACTIVE_EPUB_SEGMENTER_SIGNATURE`, `compute_content_signature`, `compute_input_signature`, `DEFAULT_BATCH_CHARS_*_EPUB`, `resolve_default_batch_chars` and the effective values from `resolve_positive_int_config`. | |
| `ai/local_api.py` | `HOST`, `_LOCAL_HOSTNAMES`, `_hostname`, `allowed_origins`, `local_requests_only` and `serve` enforce the loopback, Host and origin boundaries. `RunRequest` operative fields, `PresetName`, `DEFAULT_PRESET`, `_check_consent`, `_refuse_old_row_field`, `_with_form_choices`, `refuse_disabled`, `launch`, `start_run` and `upload_run` set defaults, consent, child arguments, stdin, environment and logs. `default_library_dir`, `_checked_file_name`, `_is_plain_folder_name`, `_is_epub_name` on upload paths, `_same_file_name`, `_output_file_name`, `_store_upload`, `_remove_if_empty`, `refuse_links` and upload cleanup govern file ownership and destination. `RunRecord`, `_now` (it writes `started_at`, which identifies the child after a restart), `default_state_dir`, `_RunStore`, `_locate`, `_state`, `ensure_idle` and `stop_run` govern run ownership, process identity and signaling. | **Branch:** `current_run`, `RunStatus`, `_status`, `_done_segments` and `_log_tail` when they project the same data behind the same protection. `list_presets` and registry-only filtering, limits that refuse an upload before launch, and ordinary response schemas. **Leaf:** `/docs` descriptions and the `root` redirect. |
| `ai/cli.py` | Operative arguments and defaults in `build_parser`, preset precedence in `_apply_preset`, execution and output wiring in `main`, and panel, cache and extraction selection in `terms_main`. The app and server binding in `serve_main` where it changes local API protection. | **Branch:** `presets_main`, `_format_presets`, `_is_model_flag_explicit`, routing that preserves execution, and optional-extra and port validation. **Leaf:** Help and EPUB-only error wording. |
| `ai/model_profiles.py` | `_CLI_PRESETS`, `_API_MODELS`, `cli_model_id`, `_RUNTIME_PREFIX`, `_preset_name`, `_resolved_cli`, `resolve_preset`, `resolve_profile`, and executable lookup and ordering in `find_preset` and `enabled_presets`, including `status` and `tier_default` when they choose defaults. `METERED_PROVIDERS`, `is_metered`, `disabled_runtimes`, `model_runtime`, `refuse_disabled_runtime`, `TRIAL_CLI_RUNTIMES`, `CERTIFIED_AGY_MODELS`, `_VENDOR_PREFIXES`, `vendor_of` and executable name and default checks in `_validate_presets`. | **Branch:** Record layout with the same meanings, unsupported-selection diagnostics, fail-loud checks for unused seeds in `_validate_seeds`, and `layer` or other display metadata outside default selection. **Leaf:** Evidence prose such as `_CODEX_*_EVIDENCE`, `_CLAUDE_CODE_*_EVIDENCE`, and `_METERED_EVIDENCE`. Changes to evidence that backs a seed or default still meet the evidence gate. |

### Providers and ports

| Path | Trunk | Branch and Leaf |
| --- | --- | --- |
| `ai/adapters/providers/_delimiter.py` | Protocol names, separators, `SEPARATOR_OVERHEAD`, `segment_overhead`, tag patterns, `join_segments`, `_strip_fenced_wrapper`, `split_response` and `augment_prompt_for_batch`. | **Branch:** Fail-fast checks in `_validate_protocol` and wording that preserves the failure. |
| `ai/adapters/providers/antigravity_provider.py` | `_failure` and `_interpret` set the response and diagnostic boundary. `_AntigravitySpec.child_environment`, `is_seeded`, `invocation` and provider setup set the inherited environment, certification, model, prompt delivery and deadlines. | **Branch:** Roster parsing that can only fail before work, model-list display, wrapper plumbing and the version and roster reads in `_execute` with the same diagnostic boundary. |
| `ai/adapters/providers/claude_code_provider.py` | `_DROPPED_VARIABLES`, `_DROPPED_PREFIXES`, `_KEPT_VARIABLES`, `_SYSTEM_PROMPT`, `_ClaudeCodeSpec.child_environment`, `check_login`, `interpret`, `is_seeded`, `invocation` and provider setup. These govern environment filtering, subscription login, child isolation, request and reply handling, and certification. | **Branch:** No-op roster support and sign-in or truncation wording with the same error type and source fields. |
| `ai/adapters/providers/codex_provider.py` | `_DROPPED_VARIABLES`, `_INSTRUCTIONS`, `default_codex_home`, `_turn_failure`, `_CodexSpec.child_environment`, `check_login`, `interpret`, `is_seeded`, `invocation` and provider setup. These govern environment filtering, subscription login, private `CODEX_HOME`, request and reply handling, and certification. | **Branch:** `parse_roster` where it can only refuse a model before work, and `_sign_in` wording. |
| `ai/adapters/providers/subscription_cli_provider.py` | `run_owned_process`, `default_certification_path`, `_ENTRY_KEYS`, `_Certifications`, `PROBE_SAMPLES`, `PROBE_SYSTEM_PROMPT` and `probe_problems`. `SubscriptionCliProvider` setup and `_process`, `_run`, `check_ready`, `_ready_version`, `_discover`, `_probe`, `_invoke` and `translate_batch` govern process lifetime, login, certification, prompt files and responses. | **Branch:** `CliRuntimeSpec`, `ProcessResult` and `CliCall` layout and display changes with the same args, environment, working directory, stdin, timeout and result meanings. Diagnostic wording with the same sanitized fields. |
| `ai/ports/model.py` | The runtime values of `MeteredProvider` and the execution and identity fields of `ResolvedModel`. | **Branch:** Type-only aliases, record organization and display metadata with the same meanings. |
| `ai/ports/provider.py` | `TranslationError.split_eligible`, `RateLimitError`, `ProviderUnavailableError` and error inheritance that controls retry. The ordered `translate_batch` contract, readiness, and `backend` and `runtime_version` defaults. | **Branch:** Exception wording, abstract interface layout and annotations that preserve retry, order and provenance. |
| `ai/ports/source.py` | IDs in `Segment` and `TranslatedSegment`, and ID, application and save semantics in `IBookSource`. | **Branch:** Type layout, abstract method plumbing and documentation that preserve those semantics. |

### Checkpoint, translation and terminology

| Path | Trunk | Branch and Leaf |
| --- | --- | --- |
| `ai/checkpoint_store.py` | `CheckpointIdentity`, `SegmentRecord`, provider and backend vocabulary, store and path selection, `CheckpointStore` lock lifecycle, `_read`, `_import_legacy`, `load` and `save`. | **Branch:** Error wording, `last_save_bytes` and `last_save_seconds`, and protocol changes that preserve locking, fields and persistence. |
| `ai/resume.py` | `_CHECKPOINT_ROOT`, `checkpoint_directory`, `BatchBounds`, `BookFingerprint`, `Verified.may_reuse`, `_segment_backend`, `_refuse_trial_model_change`, and `ResumeSession` setup, lock lifetime, `verify`, `restore` and `commit`. | **Branch:** `last_save_bytes`, `last_save_seconds`, `saved_segments` and the read-only `checkpoint_progress`. |
| `ai/core/engine.py` | `EngineConfig` execution values, provider and batcher binding in `TranslationEngine.__init__`, `_plan_pending_segment_batches`, `translate` and `_translate_with_resilience`. | **Branch:** `TranslationResult`, progress counts and callback presentation that preserve checkpoint and save callbacks, and error wording. |
| `ai/core/batcher.py` | Effective bounds in `TextBatcher.__init__` and realized grouping in `plan_batches`. | **Branch:** Unused accessors `max_batch_chars` and `separator_overhead`, and equivalent fail-fast diagnostics. |
| `ai/adapters/sources/epub_adapter.py` | Source identity, `EpubSourceAdapter.get_segments`, `apply_translations`, `save`, `_ensure_loaded` and `_resolve_spine_xhtml_paths`. | |
| `ai/epub_package.py` | OPF, manifest and spine selection in `load_epub_package` and `resolve_opf_href`. Eligibility and anchors in `_collect_translatable_block_segments`, `_is_bibliography_body` and `extract_translatable_segments`. Insertion and rendering in `patch_xhtml_alternating`. Reading a document in `read_document`, and TOC file names in `is_toc_filename`. Archive preservation and replacement in `repack_epub_with_overrides`, `_preserve_failure_on_close` on the write path, `_clone_zip_info` and `repack_epub`. Package and segment types where they define paths or anchors. | **Branch:** `validate_package_structure`, `validate_fragment_links`, `validate_manifest_assets` and their report types and diagnostics. |
| `ai/prompt_preparation.py` | `_LANG_NAMES`, `_SYSTEM_PROMPT_TEMPLATE`, `_get_language_name`, `build_system_prompt`, `load_glossary_block`, `PromptPreparation.from_config` and `render`, and `EffectivePrompt.text` and `.sha256`. | **Branch:** Diagnostics and record layout that preserve template checks, rendered bytes and hash. |
| `ai/core/glossary.py` | `GlossaryManager.from_json_file`, `from_dict`, `format_block`, `_term_line`, `_alternatives`, `_priority_rank`, `_validate_glossary_payload`, `_load_glossary_json_file`, `validate_model_output` including its malformed-output excerpt, `is_usable_term`, `term_identity`, `usable_terms`, and `term_pattern` where it selects judge sentences. | **Branch:** `TermUsage`, `measure_term_usage`, `terms_with_a_slash` and report-only count rules. |
| `ai/core/source_checks.py`, `ai/core/term_report.py` | | **Branch:** Report-only rules. Their text goes to local files beside the checkpoint and never to a prompt, a checkpoint or the EPUB. |
| `ai/glossary_injector.py` | Glossary selection and prompt rendering in `GlossaryInjector.__init__` and `format_block`. | **Leaf:** Docstrings. |
| `ai/glossary_extractor.py` | `locate_index_and_toc`, `_select_scored_index`, `has_usable_index`, `body_documents`, `_collect_spine_blocks` for text and order, and `book_title`. Extraction templates and prompt and reply builders, including the output fields exposed by `_validate_and_parse_glossary`, and `EXTRACTOR_VERSION`. `extract_glossary_from_epub` and `_write_glossary` control calls and can replace a cache or a caller-selected file. | **Branch:** Progress notices, returned statistics, and spine-block labels and weights that preserve text and order. |
| `ai/core/index_signal_scorer.py` | Scoring patterns and weights, `_STRONG_CANDIDATE_THRESHOLD`, `score_document` and `is_strong_candidate`. | **Branch:** Diagnostic presentation that preserves scores and ranking. |
| `ai/core/local_glossary_candidates.py` | | **Branch:** `TextBlock`, which `ai/glossary_extractor.py` uses for Deep Scan, and the module-level `LocalGlossaryCandidate`, `_is_valid_term`, `_STOPWORDS` and ranking regexes (they load when `TextBlock` is imported). **Leaf:** `build_local_glossary_candidates`, which has no production caller. |
| `ai/term_extraction.py` | `DEFAULT_TERM_LIMIT`, `_glossary_mode`, `configured_term_limit`, `panel_term_limits`, `glossary_cache_path`, `GlossaryPlan.needs_extraction`, `plan_glossary`, `_plan_panel_glossary` and `extract_glossary`. | **Branch:** `report_reuse`, `announce_extraction` and plan layout that preserves model, limits, path and reuse. |
| `ai/term_panel.py` | `resolve_panel`, `panel_identity`, `PanelPlan.glossary_path` and `.reused`, `plan_panel`, `_refuse_disabled_members`, and `run_panel`, which writes cached replies and the glossary. Reply content and destination are Trunk. | **Branch:** `PanelPlan.describe`, `.audit` and `.report_path`, `_describe`, `_plan_text` and report-only fields in `PanelOutcome` within the same cache, destination and disclosure boundaries. |
| `ai/core/model_json.py` | `parse_json_reply`: which model replies are accepted, and that an ambiguous or cut-off one is refused. | |
| `ai/shared/atomic_write.py` | `atomic_write`: replacement, file and folder sync, and cleanup for the checkpoint, caches, certifications, audits and run record. | |
| `ai/core/term_panel.py` | `RULE_VERSION`, `SENTENCE_SELECTION_VERSION`, candidate merge in `merge_nominations`, `select_sentences`, `JUDGE_INSTRUCTIONS`, `build_judge_prompt`, `chunk_candidates`, `parse_judge_reply`, `aggregate` and vote and tie-break helpers. | **Branch:** Report-only labels and metrics, and record layout with the same vote and selection values. |

### Configuration, build and standalone tools

| Path | Trunk | Branch and Leaf |
| --- | --- | --- |
| `ai/runtime_factory.py` | `DefaultProviderFactory.create`, `_MeteredProvider.__init__` and `translate_batch`, `_translate_metered_error`, effective deadlines in `_cli_timeout` and `_api_timeout`, and which sensitive fields `persist_audit` and its callers admit. | **Branch:** `RequestUsage`, `usage_snapshot`, remaining-character estimates, report-only fields and timeout validation wording within the same call, credential and checkpoint boundaries. |
| `ai/runtime_config.py` | Source selection and precedence in `_checkout_config_path` and `load_runtime_config`. | **Branch:** `_mapping`, `_validate` and `validate_config` when they fail before work and preserve accepted meanings. |
| `ai/core/config.py` | `ConfigRegistry.from_json_files`, `_deep_merge`, and payload transfer in `__init__` and `to_dict`. | **Branch:** Parsing and errors in `_load_json_object` with the same successful result. **Leaf:** Dotted-key getters `get`, `get_str`, `get_bool` and `get_int`, their constants and `_dotted_lookup`, `_parse_bool_string` and `_coerce_int`. |
| `ai/config_schema.json` | Accepted meanings of `prompt_profile`, `prompt_templates`, `gemini_api.api_key`, operative `epub_resilience` and `terminology_extraction` limits, `runtimes.disabled`, `terminology_panels` and timeout ranges that can waste requests. | **Branch:** `sanity_probe` and shape checks that preserve meanings or refuse a value before work. **Leaf:** Descriptions. The Structure gate still applies. |
| `config/config.json.example` | | **Branch:** The shipped example guides manual setup. The Structure gate still applies. |
| `config/schemas/glossary_schema.json` | | **Leaf:** This standalone schema has no runtime reader. |
| Package markers | | **Leaf:** The empty marker or docstrings in `ai/__init__.py` and the `__init__.py` files in `ai/adapters/`, `ai/adapters/providers/`, `ai/adapters/sources/`, `ai/core/`, `ai/ports/` and `ai/shared/`. |
| `pyproject.toml`, `uv.lock`, `tach.toml` | `pyproject.toml` dependency bounds and the Python baseline, major upgrades in `uv.lock`, and `tach.toml` boundaries. The CLI wheel and `scripts/verify_installed_runtime.py` depend on them. | Minor-version upgrades in `uv.lock` are Unknown (below). Verifier changes still stop. |
| `00_extract_glossary.py` | Consent, provider, source and caller-selected destination, extraction mode and size, and the live `translate` callback in `main`. | **Branch:** Status and audit wording and parser presentation with the same selection and disclosure. |
| `08_epub_roundtrip_baseline.py` | The caller-selected destination and publication through `repack_epub` in `main`. | **Branch:** `_collect_manifest_paths`, `_collect_xhtml_docs`, `_validate_baseline_integrity` and parsing that preserves paths. This evaluation asset still stops. |
| `generate_test_epub.py` | Caller-selected destination and write in `build_epub` and its CLI. | **Leaf:** Synthetic content, fixture ZIP layout and summary output. |
| `scripts/check_doc_links.py` | | **Branch:** Link verification. This verifier still stops. |
| `scripts/probe_antigravity_version.py` | `PROFILES`, `probe` and the call loop in `main` control live calls and the evidence verdict. The choice of which child diagnostics or response text to print is Trunk. | **Branch:** Timing and routine presentation within the same disclosure boundary. This verifier still stops. |
| `scripts/verify_installed_runtime.py` | Execution isolation in `verify`, temporary-root ownership in `main` and child error output from `run`. | **Branch:** Installed-artifact assertions and smoke-result handling. **Leaf:** `make_source` fixture content under the same temporary root. This verifier still stops. |

Not yet mapped, so treat these as **Unknown** and name the missing evidence in
the PR:

- Minor-version upgrades in `uv.lock`.
- Any path this table does not name.

## One-way effects in this repository

- **Real paid API calls** through a metered provider (`gemini`, `openai`,
  `anthropic`). Money spent does not come back. This includes the extraction
  call that a run may make on another preset.
- **Subscription quota spent** on Antigravity, Codex or Claude Code runs. A
  whole-book run cannot be undone. Live probes need separate authorization
  (`AGENTS.md`).
- **Invalidating the owner's unfinished checkpoints or glossary caches** without
  a recovery path. Retranslation costs quota, money or time, and the new text can
  differ in voice and terminology. A soft identity change (such as
  `system_prompt_hash`) can be recovered with `--force-resume`, at the cost of
  mixed prompts in one book. A hard identity change (`input_signature`,
  `input_format`, `segmenter_signature`) cannot.
- **Rewriting or deleting files outside the repository:** the owner's
  `~/.config/bookweaver/config.json`, the runtime-certification store,
  checkpoints under an output directory, and finished EPUBs.
- **Upgrading a persisted format in place** (checkpoint, certification store)
  so that an older BookWeaver can no longer read it.

## Always stop, whatever the class

- **Verifier changes:**
  - `.github/workflows/`;
  - `scripts/verify_installed_runtime.py`, `scripts/check_doc_links.py` and
    `scripts/probe_antigravity_version.py`
    (the documented tool to run before seeding a version);
  - the verification commands in `AGENTS.md`;
  - the `[tool.ruff]` rules in `pyproject.toml`, and `tach.toml` rules or exclusions;
  - existing test assertions, fixtures (`tests/fixtures/`, `tests/runtime_fakes.py`,
    `tests/conftest.py`), thresholds, skips and golden values;
  - the sanity-probe thresholds when a change only makes a failing book pass.

  Adding coverage for an approved behavior change is not a verifier change.
  Weakening or removing a check is.
- **Evaluation, baseline and evidence records:** `08_epub_roundtrip_baseline.py`,
  the evaluation specs (SPEC-004, SPEC-005) and their plans, and the evidence
  records that back a default, a seed or a quality claim. These include the A/B
  and batch-size reports (`docs/_archive/2026-04-03-*`), the book-validation and
  protocol-probe records (`docs/plans/2026-09-07-*`), and the compatibility probe
  (`docs/plans/2026-11-07-antigravity-1.5.3-compatibility-probe.md`, cited by
  `ai/model_profiles.py`). Editorial provenance must stay separate (`AGENTS.md`).
- **Paid-API and subscription account gating.** `ai/runtime_factory.py`
  authorization, `--allow-paid-api` and the `USE_API` prompt, `is_metered` /
  `METERED_PROVIDERS`, and any API field that grants paid consent.
  This item also covers child environment
  filtering and login checks in `ai/adapters/providers/claude_code_provider.py`
  and `ai/adapters/providers/codex_provider.py`, including the private
  `CODEX_HOME` in the Codex provider. These boundaries decide which account
  pays and what owner context reaches the child. These changes are also Trunk.
- **The Antigravity version gate:** `CERTIFIED_AGY_MODELS` and the probe pass
  criteria (`probe_problems` and `PROBE_SAMPLES` in `ai/adapters/providers/subscription_cli_provider.py`). Seeding a new
  pair needs probe evidence.
- **Policy text.** `AGENTS.md`, `GLOSSARY.md`, `docs/agents/` and ADRs under
  `docs/architecture/decisions/`. Any change to requirement text in an approved
  spec under `docs/architecture/specs/` is Always stop. A PR that changes only
  the status or progress of an approved spec, such as a status field, checkboxes
  or links to delivered PRs, is Leaf if it leaves requirement text intact. A
  status value that records owner acceptance stays Always stop.

## Verification notes

- CI runs a single `pytest -q` lane. It has no test-inventory check for a drop in
  the number of collected tests. Add that check when the test lanes split.
- Keep the `fsync` calls in `ai/shared/atomic_write.py`, which saves the checkpoint. This is
  an accepted untested guard for power loss only. Tests cannot simulate power
  loss. Exclude this guard from coverage gaps.
- Record each unrelated CI failure as a comment on the pinned GitHub issue
  "Flake ledger: unrelated CI failures". Open a separate issue on the second
  occurrence of the same test failure. This rule has no percentage threshold.

## Review depth

| Classification | Delivery and review | Owner involvement |
| --- | --- | --- |
| Leaf, Two-way, Structure untouched | One implementation; L1 review: same-vendor Standards and Spec, plus Risk on the vendor that did not author the change (policy "Review tiers"); then merge | None, once automatic merge prerequisites hold |
| Controlled Branch, Two-way, Structure untouched | The author records consumers and failure propagation; the L1 review (as above) verifies that evidence. A Branch without that evidence is not controlled and stops (`risk_not_low`) | Only when author and reviewer disagree |
| Structure touched, within the approved design | Independent review, plus evidence that existing checkpoints, caches or configuration behave as the design says | Design approval before work; at merge, only when the review finds a difference from the design |
| Trunk, One-way, Unknown, Structure outside the design, or an "Always stop" item | Owner design approval before implementation; independent review plus L2 cross-vendor review (Codex for Claude Code's work). For runtime changes, evidence from a real run when the owner authorizes one; mocked tests alone are not proof of book quality (`AGENTS.md`) | Design approval before work, decision before merge |

The coordinator runs the independent reviewer itself and gives it only the
requirement text, the pinned base and head, and the code. A Risk request also
gets the PR's Merge Danger section and the task's link and full text
(`RISK-REVIEW.md`); a missing Merge Danger counts as `risk_disagreement`. The coordinator
verifies each finding and brings the owner only the decisions in the last two
rows or a disagreement.

## Slicing example: SPEC-026 Phase 3, starting runs from the local API

Phase 3 adds `POST /runs`, `GET /runs/current` and `POST /runs/current/stop`.
The run happens in a child process (`bookweaver <source> --output <output> --preset <name>`).
It splits like this:

1. **Design gate (the owner approves).** The design names:
   - where the child-process log lives;
   - whether a run record file lets `serve` find the current run after a
     restart, and its exact fields;
   - how status reads the checkpoint (planned versus done counts);
   - the Host-header and cross-site POST protection;
   - the non-terminal stdin, so the paid gate rejects instead of prompting.

   The log and the run record are new persistent structures, so the design
   names their formats, and this map adds their paths.
2. **Trunk ticket.** Host-header and cross-origin protection for the whole
   API, then `POST /runs`, which starts a child process that can reach the paid
   gate. The tests prove that a metered preset without `allow_paid_api` is
   rejected, and that a cross-origin or foreign-Host request is refused. Owner
   decision before merge.
3. **Structure ticket, within the design.** The run record and log writer, at
   the paths and formats the design named. Review plus fixture evidence.
4. **Branch ticket, Structure untouched, after tickets 2 and 3.**
   `GET /runs/current` reads the run record and the existing checkpoint document
   without changing `ai/checkpoint_store.py`. It reads book-derived state, so it
   relies on the protection from ticket 2. Review, then merge.
5. **Trunk ticket.** `POST /runs/current/stop` signals the child process.
   Stopping the wrong run can lose work already paid for. The owner decides
   before merge.
6. **Stops.** Adding a progress field to `checkpoint.json` changes the checkpoint
   schema: it needs its own design approval. Any live run to demonstrate Phase 3
   spends quota (One-way) and needs separate authorization.

## Prerequisites before automatic merge

- **Required checks and review.** The `main` ruleset requires the `lint` and
  `test` checks from `.github/workflows/lint.yml` and code-owner review.
- **Separate GitHub identities.** Agents act through the
  `austery-code-agent` GitHub App. The owner uses a separate identity.
- **Unmet prerequisite.** A rule the PR cannot change must check the Structure
  and Always-stop paths. The current test workflow runs from the PR.
  Example: a required check, defined outside the PR's own workflow, that fails
  when a listed path changes without an owner label. Automatic merge stays off
  until this prerequisite holds.
