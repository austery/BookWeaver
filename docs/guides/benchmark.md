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

## Blind reading

`bench blind` turns saved translations into one local HTML page. It never calls a model.
Each excerpt shows the same passage from two to four versions in random order, without
names. The reader marks the best one (or several, as a tie), "all poor", or "skip", and can
mark a version whose source they recognise. The English stays hidden until asked for. The
names and a side-by-side table with the English appear only after every excerpt has an
answer, and the answers are then locked.

```sh
uv run bookweaver bench blind --manifest MANIFEST.json --output PAGE.html
uv run bookweaver bench blind-report PAGE.key.json blind-SESSION.result.json
```

The manifest is a local file. Relative paths start at its folder:

```json
{
  "book": "garden",
  "genre": "essay",
  "source": "book.epub",
  "versions": {"old": "old/checkpoint.json", "new": "runs/ID/chapter-0.json", "published": "published.json"},
  "reference": "published",
  "note": "Shown after the reveal, for example which settings differ.",
  "excerpts": [{"segments": ["chapter.xhtml::4", "chapter.xhtml::5"]}]
}
```

A version is a translation checkpoint, a benchmark evidence file (its first trial is used)
or a plain map from segment ID to text. The plain map suits a published translation that
was aligned by hand. Only an evidence file records its source text, and the command checks
it against the book; for the other two, make sure that the segment IDs belong to this EPUB.
`reference` marks such a version; it is a comparison point, not an
answer key. Record known differences other than the one under test in `note`.

One page holds at most three excerpts unless `--limit` says otherwise. The command prints
how many Chinese characters there are to read. `--seed` repeats an earlier order.

The page and its `.key.json` contain book text or version names, so the command refuses to
write inside a Git checkout. The browser keeps the progress, so open the page again in the
same browser to continue. The result file holds only the letters; the key links them to versions and segments.

The report counts each pair of versions by book. Ties, "all poor", skipped and unread
excerpts are counted apart. An excerpt with a recognised version does not count for the
pairs of that version. Use the segment IDs to look up fidelity findings for the same
passage; a preference says nothing about fidelity.

## Testing a fidelity-check prompt

`bench judge` measures whether a prompt that looks for translation errors can be trusted. It
runs on pairs whose errors are already known, mixed with faithful pairs. One call looks for
errors in a batch of up to 11 pairs, and a second call tries to refute what the first found.
Each call uses a subscription preset.

```sh
uv run bookweaver bench judge --cases CASES.json --split dev --run direct-1 \
  --prompt bench/judge/direct.txt --refute bench/judge/refute.txt \
  --preset codex-gpt-6.2-sol-low --output FOLDER --max-calls 36
uv run bookweaver bench judge-report FOLDER/dev-direct-1.json
```

`CASES.json` is a local file:

```json
{"cases": [{"id": "garden-4", "split": "dev", "source": "...", "translation": "...",
  "kind": "omission", "spans": ["the English words that were lost"]}]}
```

A case may also have `context_source` and `context_translation`, the paragraph before in both
languages. The prompts show it, but it is not checked.

`kind` is `omission`, `rewrite`, `softened` or `mistranslation`, or `null` with no spans for a
faithful pair. Choose the prompt on the `dev` split. The first `test` run fixes the prompts, cases and
model for that folder, even if it stops early, so that the split cannot help to choose the prompt.

- `--max-calls` covers every command that writes to the same folder, and each retry and
  compatibility probe counts. Pass the approved number.
- One command at a time can use a folder.
- A finding is void unless its quotes are in the texts. Only an addition may quote no English, and
  only an omission no Chinese.
- The second call upholds or refutes a finding, or answers unsure. Only an upheld finding counts.
- A known error counts as caught only if an upheld major finding quotes English that overlaps
  the marked words. A faithful pair counts as flagged if it has an upheld major finding.
- The report names the cases to read. Read them before trusting the counts: a marked span can
  be too narrow, and a label can be wrong.

The check has not reached its pass mark. Use the findings as a list of places to read, not as a
score. The labels come from AI readers. Results of 2027-01-02, one line per pair of runs:

| Prompt | Model | Pairs | Known errors caught | Faithful pairs flagged |
| --- | --- | --- | --- | --- |
| First version | `gpt-6.1-sol` low | 44 held out | 20 and 20 of 22 (at least 18) | 4 and 7 of 22 (at most 3) |
| First version, one run | `gpt-6.2-sol` low | 64 for choosing | 33 of 33 | 14 of 31 |
| Second version, in `bench/judge/` | `gpt-6.2-sol` low | 64 for choosing | 29 and 30 of 33 (at least 27) | 7 and 7 of 31 (at most 3) |
| Severity from 1 to 5, one run | `gpt-6.2-sol` low | 64 for choosing | 23 of 33 from level 4, 32 from level 3 | 7 of 31 from level 4, 16 from level 3 |

Most flags on faithful pairs name a real but slight shift. The check finds
the known errors, but does not separate serious from slight. Grading from 1 to 5 did not help and
was not kept (commit 92ce336). No version after the first reached the held-out pairs, so 44 new
ones are still unused.

The folder holds book text and must be outside a Git checkout. A stopped run reuses its saved
replies when it is started again with the same name.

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

The indexes count content spine items from zero and hold only for these
editions. Check them again if the local book map points to another file.

| Suite | Book | Selection | Indexes |
| --- | --- | --- | --- |
| Smoke | Political Thinking, 5th ed. | Preface and introduction | 5, 6 |
| Standard | Political Thinking, 5th ed. | Chapters 1 and 2 | 7, 8 |
| Standard | A Philosophy of Software Design, 2nd ed. | Chapters 1 and 2 | 5, 6 |
| Standard | Building Evolutionary Architectures, 2nd ed. | Chapters 1 and 2 | 7, 8 |
