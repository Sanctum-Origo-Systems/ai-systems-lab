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
[AWS-RUN.md](AWS-RUN.md) round 1 describes (#282). The run of record is
[`results/20261223T034810Z-aws-bedrock.json`](results/20261223T034810Z-aws-bedrock.json). It is
reported alone and never compared with a run from a GPU: it is another model, and stage 01's
Bedrock backend sends only `maxTokens`, so the provider's default sampling applies, not
temperature 0.

Two earlier runs on the same question set are kept as the evidence for the two fixes they led
to, in [The three runs](#the-three-runs) below. A first run, on the question set before #324
fixed the noisy twins' number words, scored 576/600 under `number_match@2` with no failed
answers. It was replaced so that every run is on one question set; main can no longer load the
old one.

| Setup | |
|---|---|
| model | `qwen.qwen3-32b-v1:0` |
| revision, quantization, engine version | `provider-managed` |
| engine, backend | `bedrock` |
| sampling | `temperature=provider-default` |
| split, questions | `test`, 400 and their 400 noisy twins, hash `fbaac85b…3777` |
| settings | `where=aws` |
| commit | `0d9733f`, clean: both connection fixes, #328 and #330, are in |
| scorers | `number_match@3`, the others `@1` |
| concurrency | 4, the runner's default |
| date | 2026-12-23 |

**Answering.** All 800 answers came back: no failed request, no `429`, `503` or `504`, and none
stopped at `max_tokens`. The answers held 130,654 output tokens in all. The run took about 4
minutes.

**The idle start, on purpose.** The stack served no generate request for 7 min 30 s before the
run, longer than the NAT gateway's 350 s idle timeout, so the first requests met dead pooled
connections. The admission log showed 3 `backend call retried` lines, all with `error_code`
`ConnectionClosedError` and all in the run's first second, and each of those requests answered.
This is the check the two fixes needed.

**Pass rate,** graded in code. The 200 open answers wait for the judge (#251) and aren't in it.

| Category | Passed | 95% range (Wilson) |
|---|---|---|
| extract | 160/160, 100% | 98% to 100% |
| math | 159/160, 99% | 97% to 100% |
| format | 104/120, 87% | 79% to 92% |
| grounded | 94/100, 94% | 88% to 97% |
| unanswerable | 56/60, 93% | 84% to 97% |
| all code-graded | 573/600, 96% | 94% to 97% |

All 20 `must_pass` questions passed.

**Clean and noisy,** each question paired with its noisy twin in the same run. Noisy minus
clean in points, with its 95% interval (Bonett-Price), and McNemar's exact p:

| Category | Clean | Noisy | Noisy minus clean | Clean only, noisy only | p |
|---|---|---|---|---|---|
| extract | 80/80 | 80/80 | +0.0 (-3.4 to +3.4) | 0, 0 | 1 |
| math | 80/80 | 79/80 | -1.2 (-5.4 to +2.9) | 1, 0 | 1 |
| format | 52/60 | 52/60 | +0.0 (-8.9 to +8.9) | 3, 3 | 1 |
| grounded | 47/50 | 47/50 | +0.0 (-9.2 to +9.2) | 2, 2 | 1 |
| unanswerable | 29/30 | 27/30 | -6.7 (-18.3 to +5.8) | 2, 0 | 0.5 |
| all code-graded | 288/300 | 285/300 | -1.0 (-3.5 to +1.5) | 8, 5 | 0.58 |

No difference is significant. With sampling that isn't temperature 0, part of every flip
between twins is the sampler, so a run can't separate sampler from typing. The interval still
bounds the cost: careless typing cost this setup at most about 3.5 points overall.

### What failed

27 code-graded answers failed. Read one by one:

- **Format, 16: real.** 6 went over a word limit, 6 had too few lines, 2 missed a required word
  (`format-test-015` and its twin wrote "stalls" or neither where "stall" was required), 1 had a
  lower-case letter where upper case was required, and 1 used a forbidden apostrophe.
  `format-test-059`, over its limit by one word, also has two Chinese characters in its English
  answer.
- **Math, 1: real.** `math-test-006-noisy` gives 25.56 where 25.92 is right. `math-test-012`
  passes only under `number_match@3`: its last line is `✅ **Answer: 17.29**`, and @2 didn't read
  past the emoji (#331).
- **Grounded, 6: 4 real reading errors and 2 sentence answers.** `7` and `$10` where `$11` was
  right, `30 minutes` for 45, and `07:49` for 07:39. Two noisy twins have the right answer inside
  a sentence (`Each cake will cost 50 cents.`, `Glass is collected on Wednesday.`), which the
  scorer refuses, as the question asks for the answer alone.
- **Unanswerable, 4: real.** The model answered from the document where it should have said
  `Not in the document.`: a name on one question and its twin, a time, and a price.

The six categories covered every failure.

### The three runs

All three on the same question set, under the same scorers, with the same setup. Only the code
on the path to Bedrock changed between them.

| Run | Commit | Idle before | Failed requests | Cut off | All code-graded | Run file |
|---|---|---|---|---|---|---|
| 1 | `558f236` | about 1 h 47 min | 4, `ConnectionClosedError` | 2 | 567/600 | [222939Z](results/20261222T222939Z-aws-bedrock.json) |
| 2 | `50ce905`, with #328 | 7 min 30 s | 1, `SSLError` | 2 | 567/600 | [235023Z](results/20261222T235023Z-aws-bedrock.json) |
| **3, of record** | **`0d9733f`, with #330** | **7 min 30 s** | **0** | **0** | **573/600** | [034810Z](results/20261223T034810Z-aws-bedrock.json) |

The failed requests count as failed answers, because a user would have got exactly that. The
totals move by 6, 1%, inside each other's 95% ranges: that is the spread at the provider's
default temperature, not a change in the model.

**Run 1, the first 4 requests failed** (`extract-test-001`, its twin, `extract-test-003` and
`extract-test-004`), each 20 to 90 ms after it arrived, with `BackendError` and no output.
Bedrock is reached through the NAT gateway, which drops a connection idle for 350 s and answers
its next packet with a reset. The Bedrock client keeps its connections open for reuse and, on
purpose, makes one attempt per call so that throttling reaches admission, so each request that
drew a dead pooled connection failed. This is a stage 01 bug, not a property of the model,
fixed by #327 (PR #328): the backend now makes such a call again on another connection, up to
the pool's size.

**Run 2, one request failed** (`extract-test-002`). After the idle start, 2 requests met a reset
and were retried and answered, as #328 intended. A third met a connection the peer closed during
the TLS handshake, which botocore raises as `SSLError`, a different branch of its exceptions
from `ConnectionClosedError`, so #328 didn't retry it. PR #330 retries both, and nothing else:
read timeouts, connect timeouts, an unreachable endpoint, throttling and anything after the
stream opened still fail at once.

Run 1's math also shows three right numbers in a form the scorer refuses: a unit after the
number in a LaTeX line (`\text{Answer: } 24.42 \text{ m}^2`), which a plain `Answer: 24.42 m^2`
line fails too, and `**Answer: 214**.`, where a full stop follows the closing bold. They still
fail under `number_match@3`: units stay a failure, and a full stop after the bold is text after
the answer, not decoration before the marker.

**Cost and teardown:** the stack was torn down with round 2's; see the end of the next section.
Cost is pending until Cost Explorer shows these days (#338). Each run's output tokens cost about
$0.08 to $0.10 at Bedrock's list price.

## Round 2 on AWS: vLLM on the L4

The 800 `test` questions asked through stage 01 on AWS with vLLM on a `g6.xlarge`, as
[AWS-RUN.md](AWS-RUN.md) round 2 describes (#282). The run file is
[`results/20261223T050109Z-aws-l4-qwen3.5-9b-16bit.json`](results/20261223T050109Z-aws-l4-qwen3.5-9b-16bit.json).
It is the baseline's setup on other hardware: the same model, revision, engine version and
temperature 0 as run A, with the GPU and the network path changed. So it is gated against
[baseline.json](baseline.json), run A, and the result reads against the noise floor above.

| Setup | |
|---|---|
| GPU | NVIDIA L4, 24 GB, on a `g6.xlarge`, pinned on for the run |
| Model | Qwen3.5-9B, revision `c202236235762e1c871ad0ccb60c8ee5ba337b9a`, 16-bit (`bf16`), text only, thinking off |
| Engine | vLLM 0.31.0, the same image as at home, with `--override-generation-config.temperature=0` |
| Serving | stage 01 on AWS: admission on Fargate behind the internal load balancer, the GPU server behind it |
| Code | asked from `main` at `0d9733f`, clean; scored under `number_match@3` at `11d18ef` |
| Questions | `test`, 800, of which 600 are graded in code; `dataset_sha256` `fbaac85b…3777` |
| Settings | `where=aws`, `gpu=g6.xlarge`, `backend=vllm` |
| Concurrency | 4, the runner's default |
| Date | 2026-12-23 |

Temperature 0 applied: E2.4's prompt, asked 10 times, gave one text 10 times.

**Answering.** All 800 answers came back: no failed request, no `429`, `503` or `504`. 4 open
answers stopped at `max_tokens` (`open-test-045` and its twin, and the twins of `open-test-048`
and `open-test-053`), as run A had 4. The answers held 171,411 output tokens. The run took 49
minutes, against run A's 14 on the 4090: the L4 has about 30% of its memory bandwidth.

**The gate,** from `gate`, beside #249's noise floor:

| Comparison | Gained | Lost | Changed texts | Difference, 95% interval | McNemar p, over 300 groups | Gate |
|---|---|---|---|---|---|---|
| A to C, the noise floor | 1 | 1 | 190 of 800 | +0.0 points, -0.7 to +0.7 | 1 | pass |
| **A to the L4** | **1** | **0** | **249 of 800** | **+0.2 points, -0.4 to +0.7** | **1** | **pass** |

The design effect is 1.00, and the candidate fails no `must_pass` question. The verdict: the
interval rules out a drop of 5 points or more, and the L4 is inside the noise floor.

The one question that moved is `format-test-058-noisy` (at least 20 words). Run A wrote one
sentence of 14 words; the L4 wrote two, 26 words. It is the question that passed only in run C
in #249: a known borderline answer, not a difference the L4 makes. Every other failure is the
same question as in run A.

The texts moved more than between two runs at home, 249 of 800 against 168 to 230, as
another GPU's kernels round differently. Changed texts by category, clean and noisy:

| Category | A to the L4 |
|---|---|
| extract | 0 and 0 of 80 |
| math | 28 and 33 of 80 |
| format | 18 and 13 of 60 |
| grounded | 1 and 1 of 50 |
| unanswerable | 2 and 0 of 30 |
| open | 72 and 81 of 100 |

**Pass rates,** code-graded, passed/total, with the 95% Wilson range for the L4:

| Category | A, the baseline | The L4 |
|---|---|---|
| extract | 160/160 | 160/160, 100% (98% to 100%) |
| math | 160/160 | 160/160, 100% (98% to 100%) |
| format | 111/120 | 112/120, 93% (87% to 97%) |
| grounded | 96/100 | 96/100, 96% (90% to 98%) |
| unanswerable | 60/60 | 60/60, 100% (94% to 100%) |
| all code-graded | 587/600 | 588/600, 98% (97% to 99%) |

**Clean and noisy:** 294 of 300 clean and 294 of 300 noisy passed, +0.0 points, 95% interval
-1.6 to +1.6, McNemar p = 1. Only format and grounded have failures, 4 clean and 4 noisy in
format, 2 and 2 in grounded.

**Time.** From R2.1, the weights to S3, to E2.6, closing the tunnel: about 1 h 58 min. The weights took
20 minutes and the vLLM image 9. The GPU server took 31 minutes to serve the first job, of which
about 18 were spent waiting for `g6.xlarge` capacity in the stack's two zones: 13 launches failed
before one succeeded. The questions took 49 minutes.

**Cost and teardown:** teardown is done. `make tf-destroy-all` ran from 06:25 to 06:46 UTC
on 2026-12-23 and exited 0, destroying 87 resources across `01-app`, `01-platform`, `01-data`
and `base`. Then 01's leftover checks printed 0 for NAT gateways, instances, volumes, VPC
endpoints, Elastic IPs, load balancers, active ECS clusters, log groups and the GPU group, and
no Prometheus workspace was left. What's left is kept on purpose: the Terraform state bucket and
the weights bucket, about $0.44 a month. The resource tagging API still listed deleted resources
for a while afterwards, as it does. The GPU server ran from 04:46 UTC until `01-platform` was
destroyed during that teardown, just under 2 hours: about $1.50 at the guide's rates, within
its estimate. The teardown started about 35 minutes after E2.6 instead of right after it,
which added about $0.50 of GPU time. Cost is pending until Cost Explorer shows these days
(#338).
