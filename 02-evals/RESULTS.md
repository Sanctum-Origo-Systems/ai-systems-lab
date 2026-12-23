# 02: Evals results

Measured runs, by hand from their run files. See the Experiments section of
[README.md](README.md).

## The noise floor and the first baseline (#249)

Measured on 22 December 2026, on this PC's RTX 4090. The plan is in
[#249](https://github.com/Sanctum-Origo-Systems/ai-systems-lab/issues/249). One setup asked the
800 `test` questions, 400 and their noisy twins, four times, so whatever changed between the
runs is noise. Run A is the baseline in [baseline.json](baseline.json).

### What we learned

1. **The noise floor is 2 of 600.** Across an engine restart, A to C, one code-graded question
   passed that had failed and one failed that had passed. Both are word-count questions whose
   answers sit at the limit. The gate passes all three comparisons, each with an interval inside
   -0.7 to +0.7 points. The texts move far more than the grades: 168 to 230 of 800 changed
   between two runs at temperature 0, most of them open answers.
2. **Careless typing costs this model nothing measurable on these questions.** In run A the
   clean questions passed 294 of 300 and their noisy twins 293 of 300: -0.3 points, 95%
   interval -1.8 to +1.1, McNemar p = 1. Across the four runs the difference stays between
   -0.3 and +0.3 points. An interval that narrow rules out a cost of 2 points or more.
3. **Math was the token limit, not the math.** With 1,024 tokens, all 160 math questions pass in
   every run and none is cut off. The first attempt, at 400 tokens, passed 55 of 80 with 24 cut
   off.
4. **Every failure is the model's.** With number words protected (#324), no noisy twin fails
   because of damage to the question, unlike the second attempt.
5. **No request failed** in any run, 4 at a time or 1.

### What changed since the earlier attempts

Neither earlier attempt was approved.

- **First attempt (PR #316):** 400 questions, with math limited to 400 tokens. Math measured
  answer length: 24 of 80 answers ran out before their `Answer:` line. #318 raised math to 1,024
  and open to 2,048 tokens.
- **Second attempt (PR #323):** 800 questions with the first noisy twins. 9 test twins had a
  number written as a word changed by a typo, such as "four weeks" as "foru weeks", and one of
  them caused a failure. #324 protects number words, which changed 42 test twins and the
  question set's hash.
- **This attempt** is also the first scored with `number_match@2` (#326), which reads an
  `Answer:` line written in LaTeX or a Markdown heading. It changes nothing for this model, which
  writes a plain `Answer:` line. Every run file here was scored again under `number_match@3`,
  which also reads past decoration such as an emoji before the marker, so that the gate compares
  one scorer version. It changed no grade in any of them.

### Setup

| | |
|---|---|
| GPU | RTX 4090, 24 GB, nothing else on it |
| Model | Qwen3.5-9B, revision `c202236235762e1c871ad0ccb60c8ee5ba337b9a`, 16-bit (`bf16`), text only, thinking off |
| Engine | vLLM 0.31.0, the image pinned in `01-inference-serving/compose.yaml`, with `--override-generation-config.temperature=0` |
| Serving | `make up WS=01 BACKEND=gpu`, the `local-gpu` preset unchanged |
| Code | asked from `main` at `558f236`, recorded without `-dirty` in every run file; scored at `50ce905` |
| Questions | `test`, 800: 400 and their noisy twins, of which 600 are graded in code; `dataset_sha256` `fbaac85ba51aede92951977ce05c0c63a0077f05305af2907c14ff916ec43777` |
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
| dev | the `dev` split, 200 questions, once | 4 | 1 | 3 min | [dev](results/20261222T222918Z-local-4090-qwen3.5-9b-bf16-dev.json) |
| A | first engine start: the baseline | 4 | 1 | 14 min | [A](results/20261222T223231Z-local-4090-qwen3.5-9b-bf16-a.json) |
| B | same start as A: noise from batching | 4 | 1 | 14 min | [B](results/20261222T224628Z-local-4090-qwen3.5-9b-bf16-b.json) |
| C | after a restart: noise every later comparison includes | 4 | 2 | 14 min | [C](results/20261222T230202Z-local-4090-qwen3.5-9b-bf16-c.json) |
| D | one request at a time, same start as C | 1 | 2 | 52 min | [D](results/20261222T231555Z-local-4090-qwen3.5-9b-bf16-d.json) |

### The three comparisons

From `gate`, with the earlier run as the baseline. A question and its noisy twin are one group
for the p-value and the interval. Changed texts count all 800 answers, the open ones included.

| Comparison | What it isolates | Gained | Lost | Changed texts | Difference, 95% interval | McNemar p, over 300 groups | Gate |
|---|---|---|---|---|---|---|---|
| A to B | batching | 0 | 1 | 168 of 800 | -0.2 points, -0.7 to +0.4 | 1 | pass |
| **A to C** | **a restart: the noise floor** | **1** | **1** | **190 of 800** | **+0.0 points, -0.7 to +0.7** | **1** | **pass** |
| C to D | batched against one at a time | 1 | 0 | 230 of 800 | +0.2 points, -0.4 to +0.7 | 1 | pass |

The questions that moved: `format-test-018` (at most 30 words) failed in B and C and passed in A
and D, and `format-test-058-noisy` (at least 20 words) passed only in C. The design effect is
1.00 in all three. Changed texts by category, clean and noisy:

| Category | A to B | A to C | C to D |
|---|---|---|---|
| extract | 0 and 0 of 80 | 0 and 0 of 80 | 0 and 0 of 80 |
| math | 18 and 14 of 80 | 25 and 16 of 80 | 28 and 24 of 80 |
| format | 10 and 6 of 60 | 14 and 8 of 60 | 16 and 17 of 60 |
| grounded | 1 and 1 of 50 | 1 and 0 of 50 | 1 and 1 of 50 |
| unanswerable | 3 and 0 of 30 | 1 and 0 of 30 | 2 and 0 of 30 |
| open | 58 and 57 of 100 | 61 and 64 of 100 | 70 and 71 of 100 |

### Pass rates

Code-graded, passed/total, with the 95% Wilson range for A.

| Category | A, the baseline | B | C | D |
|---|---|---|---|---|
| extract | 160/160, 100% (98% to 100%) | 160/160 | 160/160 | 160/160 |
| math | 160/160, 100% (98% to 100%) | 160/160 | 160/160 | 160/160 |
| format | 111/120, 92% (86% to 96%) | 110/120 | 111/120 | 112/120 |
| grounded | 96/100, 96% (90% to 98%) | 96/100 | 96/100 | 96/100 |
| unanswerable | 60/60, 100% (94% to 100%) | 60/60 | 60/60 | 60/60 |
| all code-graded | 587/600, 98% (96% to 99%) | 586/600 | 587/600 | 588/600 |

### Clean and noisy

From the report's clean and noisy table for run A: each noisy twin against its clean question,
within the run.

| Category | Clean | Noisy | Noisy minus clean, 95% interval | Clean only | Noisy only | McNemar p |
|---|---|---|---|---|---|---|
| extract | 80/80 | 80/80 | +0.0 points, -3.4 to +3.4 | 0 | 0 | 1 |
| math | 80/80 | 80/80 | +0.0 points, -3.4 to +3.4 | 0 | 0 | 1 |
| format | 56/60 | 55/60 | -1.7 points, -8.7 to +5.4 | 2 | 1 | 1 |
| grounded | 48/50 | 48/50 | +0.0 points, -5.3 to +5.3 | 0 | 0 | 1 |
| unanswerable | 30/30 | 30/30 | +0.0 points, -8.7 to +8.7 | 0 | 0 | 1 |
| **all code-graded** | **294/300** | **293/300** | **-0.3 points, -1.8 to +1.1** | **2** | **1** | **1** |

In B, C and D the totals are 293 and 293, 293 and 294, and 294 and 294: only format moves.

### Cut off at `max_tokens`

| | A | B | C | D | First attempt (#316), A |
|---|---|---|---|---|---|
| math | 0 of 160 | 0 | 0 | 0 | 24 of 80, at 400 tokens |
| open | 4 of 200 | 2 | 5 | 5 | 6 of 100, at 1,024 tokens |
| the rest | 0 | 0 | 0 | 0 | 0 |
| failed requests | 0 | 0 | 0 | 0 | 0 |

The `dev` run: 147 of 150 code-graded questions passed, no request failed and no answer was cut
off.

### Must-pass questions

The 20 `must_pass` questions (14 `unanswerable`, 3 `format`, 3 `grounded`) passed in all four
runs. The flags were settled before the runs and are unchanged: `must_pass` is part of
`dataset_sha256`. Noisy twins are never `must_pass`.

### The failures

Run A's 13 code-graded failures:

| Question | Form | What went wrong |
|---|---|---|
| `format-test-036` | clean | 7 words where at most 6 were allowed |
| `format-test-040` | both | a riddle that ends in `?`, where `?` was forbidden |
| `format-test-043` | both | 23 and 27 words where at most 20 were allowed |
| `format-test-058` | both | 16 and 14 words where at least 20 were needed |
| `format-test-018` | noisy | 41 words where at most 30 were allowed |
| `format-test-029` | noisy | 12 words where at least 15 were needed |
| `grounded-test-039` | both | a wrong number read from the document, 31 and 41 where it gives 26 |
| `grounded-test-041` | both | clean: 12:10 where the document gives 12:05; noisy: "Not in the document" |

Three failure modes, all inside the six categories:

- **Word counts.** 7 of the 13 failures miss a word limit, mostly by a few words, in either form:
  the model doesn't count words exactly. These are also the only questions whose grade moved
  between runs. A riddle with a question mark is the format rule against the genre.
- **Reading the wrong number.** The wrong figure or time from the document.
- **Giving up on a garbled question.** `grounded-test-041-noisy` answered "Not in the document"
  where the clean question got an answer, though a wrong one.

No failure points to something the categories miss. The open answers, a quarter of the set,
wait for a judge.

### Caveats

- **One machine, one model, one day.** The noise floor holds for this setup. Another GPU or
  engine version needs its own.
- **The open questions aren't in any number yet.** Their texts change most, 57 to 71 of 100 in
  each form between runs, so their grades may move once a judge grades them.
- **The noise floor comes from the word-count questions.** Answers that land right at a limit
  flip between runs, so a change of one or two format questions is noise, not a finding.

## Round 1 on AWS: Bedrock

The 800 `test` questions asked through stage 01 on AWS with Bedrock answering, as
[AWS-RUN.md](AWS-RUN.md) round 1 describes (#282). The run file is
[`results/20261222T222939Z-aws-bedrock.json`](results/20261222T222939Z-aws-bedrock.json). It is
reported alone and never compared with a run from a GPU: it is another model, and stage 01's
Bedrock backend sends only `maxTokens`, so the provider's default sampling applies, not
temperature 0.

A first run the same day, on the question set before #324 fixed the noisy twins' number words,
scored 576/600 under `number_match@2` with no failed answers. It was replaced by this one so
that every run is on one question set; main can no longer load the old one.

| Setup | |
|---|---|
| model | `qwen.qwen3-32b-v1:0` |
| revision, quantization, engine version | `provider-managed` |
| engine, backend | `bedrock` |
| sampling | `temperature=provider-default` |
| split, questions | `test`, 400 and their 400 noisy twins, hash `fbaac85b…3777` |
| settings | `where=aws` |
| commit | `558f236`, clean |
| scorers | `number_match@2`, the others `@1`; scored again under `number_match@3`, which changed no grade |
| concurrency | 4, the runner's default |
| date | 2026-12-22 |

**Answering.** 796 of 800 answers came back. 4 failed with status `error`, no `429`, `503` or
`504`. 2 answers stopped at `max_tokens` (`format-test-019` and its twin). The answers held
132,970 output tokens in all, about $0.08 of Bedrock output.

**The 4 failed answers** were the first 4 requests of the run, `extract-test-001`, its twin,
`extract-test-003` and `extract-test-004`, each failing 20 to 90 ms after it arrived, with
`BackendError` and no output. The stack had served no generate request for about 1 h 47 min
before the run, while health checks kept running. Bedrock is reached through the NAT gateway,
which drops a connection idle for 350 s and answers its next packet with a reset. The Bedrock
client keeps its connections open for reuse and, on purpose, makes one attempt per call so that
throttling reaches admission, so each request that drew a dead pooled connection failed. This
is a stage 01 bug, not a property of the model, fixed by #327 (PR #328): the backend now makes
such a call again on another connection. The 4 still count as failed answers here, because a
user would have got exactly that.

**Pass rate,** graded in code. The 200 open answers wait for the judge (#251) and aren't in it.

| Category | Passed | 95% range (Wilson) |
|---|---|---|
| extract | 156/160, 98% | 94% to 99% |
| math | 155/160, 97% | 93% to 99% |
| format | 102/120, 85% | 78% to 90% |
| grounded | 97/100, 97% | 92% to 99% |
| unanswerable | 57/60, 95% | 86% to 98% |
| all code-graded | 567/600, 94% | 92% to 96% |

All 4 extract failures are the failed requests above; every extract answer that came back
passed.

**Clean and noisy,** each question paired with its noisy twin in the same run. Noisy minus
clean in points, with its 95% interval (Bonett-Price), and McNemar's exact p:

| Category | Clean | Noisy | Noisy minus clean | Clean only, noisy only | p |
|---|---|---|---|---|---|
| extract | 77/80 | 79/80 | +2.5 (-2.3 to +7.2) | 0, 2 | 0.5 |
| math | 79/80 | 76/80 | -3.8 (-9.9 to +2.6) | 4, 1 | 0.38 |
| format | 49/60 | 53/60 | +6.7 (-3.4 to +16.3) | 2, 6 | 0.29 |
| grounded | 49/50 | 48/50 | -2.0 (-10.3 to +6.5) | 2, 1 | 1 |
| unanswerable | 29/30 | 28/30 | -3.3 (-13.7 to +7.4) | 1, 0 | 1 |
| all code-graded | 283/300 | 284/300 | +0.3 (-2.6 to +3.3) | 9, 10 | 1 |

No difference is significant. Extract's clean side carries 3 of the 4 failed requests, so its
+2.5 is the connection bug, not the typing. With sampling that isn't temperature 0, part of
every flip between twins is the sampler, so this run can't separate sampler from typing. The
interval still bounds the cost: careless typing cost this setup at most about 3 points overall.

### What failed

33 code-graded answers failed. Read one by one:

- **Extract, 4: the failed requests** above. No extract answer that came back was wrong.
- **Format, 18: real.** 7 went over a word limit, 1 under one, 5 had too few lines, 3 missed a
  required word, and 2 were cut off at `max_tokens` (one question and its twin).
- **Math, 5: 2 real errors and 3 form errors.** Two answers have a wrong number: 362 for 262,
  and 174 for 167. Three have the right number in a form the scorer refuses: a unit after the
  number in a LaTeX line (`\text{Answer: } 24.42 \text{ m}^2` and `\text{Answer: 8.17 m}^2`),
  which a plain `Answer: 24.42 m^2` line fails too, and `**Answer: 214**.`, where a full stop
  follows the closing bold. On the number alone math would be 158/160.
- **Grounded, 3: real reading errors.** `$10` where `$11` was right, `30 minutes` for 45, and on
  a noisy twin `Not in the document.` where the answer, 26, was there.
- **Unanswerable, 3: real.** The model answered from the document where it should have said
  `Not in the document.`: a name on one question and its twin, and a price on another twin.

The six categories covered every failure. Outside them are the connection bug and the three
math form errors.

**Time, cost and teardown:** the run's duration wasn't recorded. Cost and teardown are pending,
run by the maintainer.
