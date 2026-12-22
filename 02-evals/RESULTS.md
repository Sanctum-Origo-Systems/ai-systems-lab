# 02: Evals results

## The noise floor and the first baseline (#249)

Measured on 22 December 2026, on this PC's RTX 4090. The plan is in
[#249](https://github.com/Sanctum-Origo-Systems/ai-systems-lab/issues/249). One setup asked the
800 `test` questions, 400 and their noisy twins, four times, so whatever changed between the
runs is noise. Run A is the baseline in [baseline.json](baseline.json).

A first attempt on the 400-question set, before the token limits were raised (#318) and before
the noisy twins (#320), is in PR #316 and was never approved. Its numbers are compared below.

### What we learned

1. **The grades don't move at all.** Across an engine restart, A to C, none of the 600
   code-graded questions changed grade, and none did between any two runs: 0 gained and 0
   lost in all three comparisons. The noise floor is 0 of 600, and the gate passes all three
   with an interval of -0.5 to +0.5 points. The texts still move: 178 to 232 of 800 changed
   between two runs at temperature 0, about two thirds of them open answers.
2. **Math was the token limit, not the math.** With 1,024 tokens instead of 400, all 160 math
   questions pass in every run, against 55 of 80 in the first attempt, and no math answer is
   cut off, against 23 to 25 of 80. The first attempt's math rate measured answer length.
3. **Careless typing costs this model nothing measurable on these questions.** Within each
   run, the clean questions passed 294 of 300 and their noisy twins 293 of 300: -0.3 points,
   95% interval -2.0 to +1.4, McNemar p = 1. Three pairs passed only clean and two only noisy.
   An interval that narrow rules out a cost of more than 2 points.
4. **One of the three clean-only failures is a fault in the twins, not the model.** In
   `grounded-test-004-noisy` the typo hit a number written as a word, "four weeks" became
   "foru weeks", and the model said the document doesn't say. Numbers in digits are protected
   from noise, but numbers in words aren't: 9 test twins and 1 dev twin have one changed, such
   as "three bullet points" as "tree bullet points". See [Caveats](#caveats).
5. **Batched and one-at-a-time answers grade the same.** C to D changed 223 of 800 texts and no
   grade.
6. **No request failed** in any run, 4 at a time or 1.

### Setup

| | |
|---|---|
| GPU | RTX 4090, 24 GB, nothing else on it |
| Model | Qwen3.5-9B, revision `c202236235762e1c871ad0ccb60c8ee5ba337b9a`, 16-bit (`bf16`), text only, thinking off |
| Engine | vLLM 0.31.0, the image pinned in `01-inference-serving/compose.yaml`, with `--override-generation-config.temperature=0` |
| Serving | `make up WS=01 BACKEND=gpu`, the `local-gpu` preset unchanged |
| Code | `main` at `b5054e3`, recorded without `-dirty` in every run file |
| Questions | `test`, 800: 400 and their noisy twins, of which 600 are graded in code; `dataset_sha256` `640e2f80144f978a81dee73d792617a006926e029950877b240c110257421575` |
| Open questions | 200, not judged yet: no judge has passed `judge-check` (#251), so every number here is over the 600 code-graded questions |

Temperature 0 applied: one prompt asked 10 times, one after another, gave one text 10 times.

To repeat a run, start the engine as the README's [Temperature 0](README.md#temperature-0)
section says, then:

```bash
make eval-run ARGS="--split test --label local-4090-qwen3.5-9b-bf16-a --model qwen3.5-9b \
  --model-revision c202236235762e1c871ad0ccb60c8ee5ba337b9a --quantization bf16 --engine vllm \
  --engine-version 0.31.0 --sampling temperature=0 --setting where=local --setting gpu=rtx-4090 \
  --concurrency 4 --setting concurrency=4 --setting engine-start=1"
```

| Run | How | Concurrency | Engine start | Took | Run file |
|---|---|---|---|---|---|
| dev | the `dev` split, 200 questions, once | 4 | 1 | 3 min | [dev](results/20261222T200756Z-local-4090-qwen3.5-9b-bf16-dev.json) |
| A | first engine start: the baseline | 4 | 1 | 14 min | [A](results/20261222T201109Z-local-4090-qwen3.5-9b-bf16-a.json) |
| B | same start as A: noise from batching | 4 | 1 | 14 min | [B](results/20261222T202502Z-local-4090-qwen3.5-9b-bf16-b.json) |
| C | after a restart: noise every later comparison includes | 4 | 2 | 14 min | [C](results/20261222T204038Z-local-4090-qwen3.5-9b-bf16-c.json) |
| D | one request at a time, same start as C | 1 | 2 | 51 min | [D](results/20261222T205444Z-local-4090-qwen3.5-9b-bf16-d.json) |

### The three comparisons

From `gate`, with the earlier run as the baseline. A question and its noisy twin are one group
for the p-value and the interval. Changed texts count all 800 answers, the open ones included.

| Comparison | What it isolates | Gained | Lost | Changed texts | Difference, 95% interval | McNemar p, over 300 groups | Gate |
|---|---|---|---|---|---|---|---|
| A to B | batching | 0 | 0 | 178 of 800 | +0.0 points, -0.5 to +0.5 | 1 | pass |
| **A to C** | **a restart: the noise floor** | **0** | **0** | **232 of 800** | **+0.0 points, -0.5 to +0.5** | **1** | **pass** |
| C to D | batched against one at a time | 0 | 0 | 223 of 800 | +0.0 points, -0.5 to +0.5 | 1 | pass |

With nothing changed, the design effect is 1. Changed texts by category, clean and noisy:

| Category | A to B | A to C | C to D |
|---|---|---|---|
| extract | 0 and 0 of 80 | 0 and 0 of 80 | 0 and 0 of 80 |
| math | 20 and 12 of 80 | 26 and 26 of 80 | 24 and 24 of 80 |
| format | 12 and 9 of 60 | 12 and 16 of 60 | 11 and 18 of 60 |
| grounded | 0 and 0 of 50 | 1 and 0 of 50 | 1 and 0 of 50 |
| unanswerable | 1 and 0 of 30 | 1 and 0 of 30 | 1 and 0 of 30 |
| open | 62 and 62 of 100 | 75 and 75 of 100 | 72 and 72 of 100 |

### Pass rates

Code-graded, passed/total, with the 95% Wilson range. B, C and D are identical to A, question
by question.

| Category | A, the baseline | B, C and D |
|---|---|---|
| extract | 160/160, 100% (98% to 100%) | 160/160 |
| math | 160/160, 100% (98% to 100%) | 160/160 |
| format | 112/120, 93% (87% to 97%) | 112/120 |
| grounded | 95/100, 95% (89% to 98%) | 95/100 |
| unanswerable | 60/60, 100% (94% to 100%) | 60/60 |
| all code-graded | 587/600, 98% (96% to 99%) | 587/600 |

### Clean and noisy

From the report's clean and noisy table, the same in all four runs: each noisy twin against its
clean question, within the run.

| Category | Clean | Noisy | Noisy minus clean, 95% interval | Clean only | Noisy only | McNemar p |
|---|---|---|---|---|---|---|
| extract | 80/80 | 80/80 | +0.0 points, -3.4 to +3.4 | 0 | 0 | 1 |
| math | 80/80 | 80/80 | +0.0 points, -3.4 to +3.4 | 0 | 0 | 1 |
| format | 56/60 | 56/60 | +0.0 points, -7.7 to +7.7 | 2 | 2 | 1 |
| grounded | 48/50 | 47/50 | -2.0 points, -8.4 to +4.6 | 1 | 0 | 1 |
| unanswerable | 30/30 | 30/30 | +0.0 points, -8.7 to +8.7 | 0 | 0 | 1 |
| **all code-graded** | **294/300** | **293/300** | **-0.3 points, -2.0 to +1.4** | **3** | **2** | **1** |

### Cut off at `max_tokens`

| | A | B | C | D | First attempt (#316), A |
|---|---|---|---|---|---|
| math | 0 of 160 | 0 | 0 | 0 | 24 of 80, at 400 tokens |
| open | 4 of 200 | 5 | 6 | 4 | 6 of 100, at 1,024 tokens |
| the rest | 0 | 0 | 0 | 0 | 0 |
| failed requests | 0 | 0 | 0 | 0 | 0 |

The `dev` run: 147 of 150 code-graded questions passed, no request failed and no answer was cut
off.

### Must-pass questions

The 20 `must_pass` questions (14 `unanswerable`, 3 `format`, 3 `grounded`) passed in all four
runs. The flags were settled before the runs and are unchanged: `must_pass` is part of
`dataset_sha256`. Noisy twins are never `must_pass`.

### The failures

Run A's 13 code-graded failures, the same in every run:

| Question | Form | What went wrong |
|---|---|---|
| `format-test-036` | clean | 7 words where at most 6 were allowed |
| `format-test-040` | both | a riddle that ends in `?`, where `?` was forbidden |
| `format-test-043` | both | 23 and 24 words where at most 20 were allowed |
| `format-test-058` | clean | 16 words where at least 20 were needed |
| `format-test-018` | noisy | 41 words where at most 30 were allowed |
| `format-test-029` | noisy | 13 words where at least 15 were needed |
| `grounded-test-039` | both | a wrong number read from the document, 31 and 37 |
| `grounded-test-041` | both | clean: the old time from the question, 12:10, not the new one in the document; noisy: "not in the document" |
| `grounded-test-004` | noisy | "not in the document", after noise changed "four" to "foru" |

Three failure modes, all inside the six categories:

- **Word counts.** 6 of the 13 failures miss a word limit by a few words, in either form, and
  which form misses varies by question: the model doesn't count words exactly. A riddle with a
  question mark is the format rule against the genre.
- **Reading the wrong number.** A value from the question instead of the document, or the
  wrong figure from the document.
- **Giving up on a garbled question.** Both noisy-only grounded failures answered "not in the
  document" where the clean question was answered. One is a real careless question ("At wjat
  timme will that bus lave"), the other the fault in the twins above.

No failure points to something the categories miss. The open answers, a third of the set, wait
for a judge.

### Caveats

- **Spelled-out numbers aren't protected from noise yet.** 9 test twins and 1 dev twin change
  a number word (`three`, `four`, `second`, `quarter`), and one of them caused a failure.
  Protecting them changes those twins, so the question set's hash and this baseline. The fix
  is a separate PR, and this baseline should be measured again after it.
- **One machine, one model, one day.** The noise floor holds for this setup. Another GPU or
  engine version needs its own.
- **The open questions aren't in any number yet.** Their texts change most, 62 to 75 of 100
  in each form between runs, so their grades may move once a judge grades them.
- **A noise floor of 0 is for these code-graded questions on this setup.** It doesn't mean
  another setup is free of noise: the gate's interval still counts every question.
