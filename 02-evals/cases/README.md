# The test questions

Questions live in `dev/*.jsonl` and `test/*.jsonl`, one JSON object per line. `dev` is for
tuning prompts and judge rules. `test` is only for decisions, so tuning never sees it.
`lab_evals.cases` loads and checks them. Check every change with:

```bash
uv run python -m lab_evals check-cases              # 0 if every question is valid
uv run python -m lab_evals check-cases --complete   # and the set is complete
```

It prints the count per split and category, and each split's `dataset_sha256`. On a problem it
returns 1 and lists every problem, each with its file, line and id. It never quotes a prompt.

`extract.jsonl` and `math.jsonl` in both splits are generated, so they are never edited by hand.
Change their templates
in `lab_evals.templates`, then run `uv run python -m lab_evals generate-cases`.

## One question

```json
{"id": "extract-test-001", "category": "extract", "prompt": "...", "max_tokens": 200, "scorer": "json_match", "expected": {"value": {"total": 12}}, "must_pass": false}
```

| Field | Rule |
|---|---|
| `id` | `<category>-<split>-<three digits>`, agreeing with `category` and with the directory. Unique in its split |
| `category` | `extract`, `math`, `format`, `grounded`, `unanswerable` or `open` |
| `prompt` | Not blank. Not equal to another prompt in either split after Unicode NFC, lower-casing and collapsing whitespace |
| `max_tokens` | An integer from 1 to 4096, the limits of stage 01's `/v1/generate` |
| `scorer` | A scorer in `lab_evals.scorers` whose `check_expected` accepts `expected`, or `judge` |
| `expected` | An object. For `judge` it is exactly `{"rubric": "<not blank>"}` |
| `must_pass` | `true` or `false`. The only field that may be left out, and then it is `false` |

Category `open` is graded by the judge, and no other category is. Unknown fields, `split`
included, wrong JSON types, a key twice in one object, `NaN`, `Infinity`, a number too large
for a float, such as `1e400`, and empty lines are problems. Only a newline ends a line, so a
prompt may hold any other character, such as U+2028. The split comes from the directory only, so a question can't claim to be in the
other split.

Loading one split also reads the other split's prompts. A question in both would let tuning on
`dev` leak into decisions on `test`, so either split refuses to load until it is removed.

## The hash

`dataset_sha256` is the SHA-256 of the cases' canonical JSON: sorted by id, keys sorted, no
spaces, and every field, `split`, `expected` and `must_pass` included. A run records it, so two
runs with equal hashes asked the same questions. It doesn't depend on how the questions are
spread over files, on line order or on key order. `12` and `12.0` are different JSON, so they
give different hashes.

`write_cases` writes one file that loads back to equal cases: sorted by id, one object per
line, one final newline, replaced in one step.

## A complete set

`COMPOSITION` in `lab_evals.cases`:

| Category | test | dev |
|---|---|---|
| extract | 80 | 20 |
| math | 80 | 20 |
| format | 60 | 15 |
| grounded | 50 | 12 |
| unanswerable | 30 | 8 |
| open | 100 | 25 |

Every open question has `max_tokens` 1024. At 512, a 9B model hit the limit on half of its open
answers, and a cut-off answer fails on its length, not its content. 1024 roughly doubles the time
per open answer, and the 125 open questions still take only a few minutes. The report's
`cut off at max_tokens` row counts, per run, the answers that stopped at the limit.

`--complete` requires exactly these counts. Without it, missing questions are not a problem,
so the set can grow one file at a time.
