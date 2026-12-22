# 02: Evals results

Measured runs, by hand from their run files. See the Experiments section of
[README.md](README.md).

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
| scorers | `number_match@2`, the others `@1` |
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
