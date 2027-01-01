# Chapter benchmarks

Run `uv sync --extra bench` in the BookWeaver checkout if you installed without
the dev dependencies. Run the benchmark with `uv run`. Copy
`bench/books.local.example.json` to `bench/books.local.json` and point each book
ID at a local EPUB. Relative paths start at the checkout root.

## Plan, approve, run

```sh
uv run bookweaver bench plan --trigger model --suite standard --candidate agy-flash-medium --repeat 3
uv run bookweaver bench run --plan PLAN_FILE --approve SHA256
```

Use the path and hash printed by `plan`. Review the two configurations,
`repeat`, and the call limits before running. The plan pins the EPUB contents,
chapter indexes, glossary, effective prompts, and runtime versions. Planning
checks the installed CLI version. Model calls start in `run`, after approval.

The templates in `bench/plans/` use Antigravity 1.5.25 with Gemini 4 Hydrogen
at low effort as the reference. The model template compares low and medium
effort. The runtime template uses 1.5.26 as an example alternate version. The
template hashes are placeholders. `bench plan` regenerates the prompt and
glossary hashes from the effective inputs and records the installed runtime
versions.

The estimate covers the planned batches and up to one compatibility probe per
CLI configuration. Splits can add calls. The default shared limit is 30
subscription calls for smoke and 120 for standard. It counts each probe and
split request. If the next call would exceed a limit, the command saves the
available metrics with `budget_exhausted` and exits with status 1.

For a metered preset, pass `--max-usd` and `--api-call-ceiling-usd` to `plan`.
Verify that the per-call ceiling covers the largest possible request for both
models, including the prompt, framing overhead, and maximum output. The runner
reserves this amount before every request and requires `--allow-paid-api` when
you approve the run.

## What changes in each comparison

- `model` uses the first other enabled preset on the same runtime as the reference.
- `prompt` adds one instruction to preserve each claim and qualification in its
  original paragraph. Put your own instruction in `bench/prompt.local.txt` to
  compare a different prompt.
- `runtime` compares two versions of the same subscription CLI and preset. Set
  `BOOKWEAVER_BENCH_CANDIDATE_RUNTIME` to the alternate executable. Set
  `BOOKWEAVER_BENCH_RUNTIME` if the reference executable is outside `PATH`. Use
  the same settings for planning and running.
- `design` compares normal batches with one segment per batch. Both use the
  same EPUB text extraction.

The default is three trials per chapter and configuration. Each trial
alternates which configuration goes first. The benchmark uses the built-in
Chinese EPUB prompt. To include terminology, put a glossary in
`bench/glossary.local.json` before planning.

## Outputs and suite indexes

The runner writes one baseline-schema metrics JSON file per attempted
configuration to `bench/results/`. The metrics describe the first trial.
`pass@1` records whether that trial passed, and `pass^k` requires all planned
trials to pass. Failure classes include contributing failures from later trials
and from requests that recovered after splitting.

The runner updates the metrics file after every chapter trial, so Ctrl-C or a
crash keeps the trials that ended. A run is incomplete if
`completed_trials` is below `repeat` for a chapter, or if `chapters_not_run`
lists a chapter. An incomplete run cannot be resumed.

The checks find missing, untranslated and badly formatted text. They do not
find a fluent translation that says something else, so a pass is not evidence
of fidelity.

Read the private translations under `~/Documents/BookWeaver/_benchmarks/`.
Set `BOOKWEAVER_BENCH_EVIDENCE_ROOT` to use another directory outside the
checkout. The evidence directory must have mode `0700`. The metrics file
refers to each evidence file by a relative path.

**TODO (owner)** Confirm all zero-based indexes into the EPUB content spine.
An EPUB can use several spine items for one chapter. Confirm or replace the
indexes for the exact editions in the local book map.

| Suite | Book | Intended selection | Placeholder indexes |
| --- | --- | --- | --- |
| Smoke | Political Thinking | Introduction and one short chapter | 2, 3 |
| Standard | Political Thinking | Chapters 1 and 2 | 3, 4 |
| Standard | A Philosophy of Software Design | Two chapters | 2, 3 |
| Standard | Building Evolutionary Architectures, 2nd ed. | Two chapters | 2, 3 |
