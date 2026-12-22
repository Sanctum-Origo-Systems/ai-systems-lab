# The test questions

Questions live in `dev/*.jsonl` and `test/*.jsonl`, one JSON object per line. `dev` is for
tuning prompts and judge rules. `test` is only for decisions, so tuning never sees it.
`lab_evals.cases` loads and checks them. Check every change with:

```bash
uv run python -m lab_evals check-cases              # 0 if every question is valid
uv run python -m lab_evals check-cases --complete   # and the set is complete
```

It prints the count of clean questions and of noisy twins per split and category, and each
split's `dataset_sha256`. On a problem it
returns 1 and lists every problem, each with its file, line and id. It never quotes a prompt.

`extract.jsonl` and `math.jsonl` in both splits are generated, and so is every
`<category>-noisy.jsonl`, so they are never edited by hand. Change the templates in
`lab_evals.templates`, or a typed question in its own file, then run
`uv run python -m lab_evals generate-cases`. It writes the generated questions and then every
noisy twin again.

## One question

```json
{"id": "extract-test-001", "category": "extract", "prompt": "...", "max_tokens": 200, "scorer": "json_match", "expected": {"value": {"total": 12}}, "must_pass": false}
```

| Field | Rule |
|---|---|
| `id` | `<category>-<split>-<three digits>`, agreeing with `category` and with the directory, then `-noisy` for a noisy twin. Unique in its split |
| `category` | `extract`, `math`, `format`, `grounded`, `unanswerable` or `open` |
| `prompt` | Not blank. Not equal to another prompt in either split after Unicode NFC, lower-casing and collapsing whitespace |
| `max_tokens` | An integer from 1 to 4096, the limits of stage 01's `/v1/generate` |
| `scorer` | A scorer in `lab_evals.scorers` whose `check_expected` accepts `expected`, or `judge` |
| `expected` | An object. For `judge` it is exactly `{"rubric": "<not blank>"}` |
| `must_pass` | `true` or `false`. It may be left out, and then it is `false`. Never `true` on a noisy twin |
| `twin` | Only on a noisy twin, and required there: the id of its clean question, which is its own id without `-noisy` |

A noisy twin must have a clean question of that id in the same split, and the same
`category`, `max_tokens`, `scorer` and `expected`. Its prompt must differ, and must keep every
part of the clean prompt that an answer depends on byte for byte: see
[Noisy twins](../README.md#noisy-twins). Category `open` is graded by the judge, and no other
category is. Unknown fields, `split`
included, wrong JSON types, a key twice in one object, `NaN`, `Infinity`, a number too large
for a float, such as `1e400`, and empty lines are problems. Only a newline ends a line, so a
prompt may hold any other character, such as U+2028. The split comes from the directory only, so a question can't claim to be in the
other split.

Loading one split also reads the other split's prompts. A question in both would let tuning on
`dev` leak into decisions on `test`, so either split refuses to load until it is removed.

## The hash

`dataset_sha256` is the SHA-256 of the cases' canonical JSON: sorted by id, keys sorted, no
spaces, and every field, `split`, `expected` and `must_pass` included. `twin` is in it only for a
noisy twin, so a clean question hashes as it did before twins existed. A run records it, so two
runs with equal hashes asked the same questions. It doesn't depend on how the questions are
spread over files, on line order or on key order. `12` and `12.0` are different JSON, so they
give different hashes.

`write_cases` writes one file that loads back to equal cases: sorted by id, one object per
line, one final newline, replaced in one step.

## A complete set

`COMPOSITION` in `lab_evals.cases` counts the clean questions. A complete set has as many
noisy twins again, one for each:

| Category | test | dev |
|---|---|---|
| extract | 80 | 20 |
| math | 80 | 20 |
| format | 60 | 15 |
| grounded | 50 | 12 |
| unanswerable | 30 | 8 |
| open | 100 | 25 |

The limits leave room for the longest answers the lab's model writes, because a cut-off answer
is unfinished: the score step fails a code-graded one without calling its scorer, and the judge
would grade an open one that stops mid-sentence.

| Category | `max_tokens` | Longest finished answer in the first noise-floor runs (#249) |
|---|---|---|
| extract | 200 | 83 |
| format | 300 | 276 |
| grounded | 64 | 8 |
| unanswerable | 64 | 6 |
| math | 1024 | 400, the old limit: 23 to 25 of 80 answers stopped there |
| open | 2048 | 1018, under the old 1024: 5 to 8 of 100 answers stopped there |

Math was 400 and open 1024. With them, the lab's 9B model ran out of tokens in its step-by-step
working, before its `Answer:` line, on 24 of the 25 math questions it failed, and on 5 to 8
open answers per run. Open started at 512, where it hit the limit on half of its answers. Each
doubling costs time only on the answers that need it, so a run takes a few minutes longer. The
report's `cut off at max_tokens` row counts, per run, the answers that stopped at the limit.

`--complete` requires exactly these counts of clean questions, and a twin for each. Without it, missing questions are not a problem,
so the set can grow one file at a time.
