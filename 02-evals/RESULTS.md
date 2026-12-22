# 02: Evals results

Measured runs, by hand from their run files. See the Experiments section of
[README.md](README.md).

## Round 1 on AWS: Bedrock

The 800 `test` questions asked through stage 01 on AWS with Bedrock answering, as
[AWS-RUN.md](AWS-RUN.md) round 1 describes (#282). The run file is
[`results/20261222T203814Z-aws-bedrock.json`](results/20261222T203814Z-aws-bedrock.json). It is
reported alone and never compared with a run from a GPU: it is another model, and stage 01's
Bedrock backend sends only `maxTokens`, so the provider's default sampling applies, not
temperature 0.

| Setup | |
|---|---|
| model | `qwen.qwen3-32b-v1:0` |
| revision, quantization, engine version | `provider-managed` |
| engine, backend | `bedrock` |
| sampling | `temperature=provider-default` |
| split, questions | `test`, 400 and their 400 noisy twins, hash `640e2f80…1575` |
| settings | `where=aws` |
| commit | `b5054e3`, clean |
| concurrency | 4, the runner's default |
| date | 2026-12-22 |

**Answering.** 800 of 800 answers came back, none failed: no `429`, `503`, `504` or error. 1
answer stopped at `max_tokens` (`format-test-019`). The run took about 5 minutes. The model
showed no `reasoningContent` block in 01's step R1.1, so no thinking tokens counted against
`max_tokens`. The answers held 127,593 output tokens in all.

**Pass rate,** graded in code. The 200 open answers wait for the judge (#251) and aren't in it.

| Category | Passed | 95% range (Wilson) |
|---|---|---|
| extract | 160/160, 100% | 98% to 100% |
| math | 120/160, 75% | 68% to 81% |
| format | 103/120, 86% | 78% to 91% |
| grounded | 94/100, 94% | 88% to 97% |
| unanswerable | 59/60, 98% | 91% to 100% |
| all code-graded | 536/600, 89% | 87% to 92% |

**Clean and noisy,** each question paired with its noisy twin in the same run. Noisy minus
clean in points, with its 95% interval (Bonett-Price), and McNemar's exact p:

| Category | Clean | Noisy | Noisy minus clean | Clean only, noisy only | p |
|---|---|---|---|---|---|
| extract | 80/80 | 80/80 | +0.0 (-3.4 to +3.4) | 0, 0 | 1 |
| math | 62/80 | 58/80 | -5.0 (-17.9 to +8.2) | 16, 12 | 0.57 |
| format | 52/60 | 51/60 | -1.7 (-12.1 to +8.9) | 5, 4 | 1 |
| grounded | 47/50 | 47/50 | +0.0 (-7.5 to +7.5) | 1, 1 | 1 |
| unanswerable | 30/30 | 29/30 | -3.3 (-13.7 to +7.4) | 1, 0 | 1 |
| all code-graded | 271/300 | 265/300 | -2.0 (-6.2 to +2.2) | 23, 17 | 0.43 |

No difference is significant. With sampling that isn't temperature 0, part of every flip
between twins is the sampler, not the typing, so this run can't separate the two. The
interval still bounds the cost: careless typing cost this setup at most about 6 points.

### What failed

64 code-graded answers failed. Read one by one:

- **Math, 40: every one has the right number, in the wrong form.** The prompt asks for a last
  line `Answer: <number>`. In 38 the model wrote that line as LaTeX display maths, so the last
  line is `$$`:

  ```text
  $$
  \text{Answer: } 52.08
  $$
  ```

  In the other 2 it wrote a heading, `### **Answer: 52.08**`. `number_match` looks for a line
  that starts with `Answer:`, finds none and fails the answer. Its number matches the expected
  value in all 40. The math category is meant to test arithmetic, and here it measured only
  the answer's form: on the number alone, math would be 160/160 and all code-graded 576/600.
  The failures split 18 clean and 22 noisy, and 85 of the 120 passing math answers used `$$`
  blocks in their working too, so whether the last line got wrapped looks like a coin flip of
  the sampler. Whether `number_match` should accept such a line is an open decision; the
  scorer is unchanged here.
- **Format, 17: real.** 8 went over a word limit, 2 under one, 3 had the wrong number of
  lines, 2 missed a required word, 1 used a forbidden character, and 1 was cut off at
  `max_tokens`.
- **Grounded, 6: 5 real reading errors and 1 form error.** Asked for only the value, the model
  gave 8 and `$10` where `$11` was right, 30 and 55 for 45 minutes, and `07:49` for 07:39.
  Once it answered with a sentence, `Glass is collected on Wednesday.`, where only the value
  was asked for.
- **Unanswerable, 1: real.** On a noisy twin the model gave a name from the document instead of
  `Not in the document.`

The six categories covered every failure. The one finding outside them is the math form, a
scorer question rather than a missing category.

**Cost and teardown:** pending, run by the maintainer.
