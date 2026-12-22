# 02: Evals results

## The noise floor and the first baseline (#249)

Measured on 22 December 2026, on this PC's RTX 4090. The plan is in
[#249](https://github.com/Sanctum-Origo-Systems/ai-systems-lab/issues/249). One setup asked the
400 `test` questions four times, so whatever changed between the runs is noise. Run A is the
approved baseline in [baseline.json](baseline.json).

### What we learned

1. **The grades barely move.** Across an engine restart, A to C, 2 of the 300 code-graded
   questions changed grade, both from fail to pass, while 77 of 400 texts changed. That is
   the noise floor. The gate passes all three comparisons by a wide margin: their intervals
   stay within about 2 points.
2. **Texts move much more than grades.** 77 to 84 of 400 texts changed between two runs at
   temperature 0, most of them open answers. Only the grade counts.
3. **Most math failures are answers cut off at `max_tokens`, not wrong math.** 24 of A's 25
   math failures stopped at the limit of 400 tokens before their `Answer:` line, all from two
   templates: every one of the 14 trip-time questions and 10 of the 13 tiled-floor ones. The model writes long step-by-step working.
   So the math rate, 69%, mostly measures answer length. Raising the limit changes the
   questions' hash, so it needs a new baseline.
4. **Batched and one-at-a-time answers differ more than two batched runs do.** C to D changed
   117 texts, against 77 to 84 between batched runs, yet only 5 grades. D isn't the noise
   left without batching: it is a different way of computing the same answers.
5. **No request failed.** 4 questions at once, under the admission cap of 20, never hit it.

### Setup

| | |
|---|---|
| GPU | RTX 4090, 24 GB, nothing else on it |
| Model | Qwen3.5-9B, revision `c202236235762e1c871ad0ccb60c8ee5ba337b9a`, 16-bit (`bf16`), text only, thinking off |
| Engine | vLLM 0.31.0, the image pinned in `01-inference-serving/compose.yaml`, with `--override-generation-config.temperature=0` |
| Serving | `make up WS=01 BACKEND=gpu`, the `local-gpu` preset unchanged |
| Questions | `test`, 400, of which 300 are graded in code; `dataset_sha256` `8db9c4db75b614bbfc5a8f92f1f284d42d4b775ecafa9584a9e3958c4444e4cf` |
| Open questions | 100, not judged yet: no judge has passed `judge-check` (#251), so every number here is over the 300 code-graded questions |

Temperature 0 applied: one prompt asked 10 times, one after another, gave one text 10 times.

To repeat a run, start the engine as the README's [Temperature 0](README.md#temperature-0)
section says, then:

```bash
make eval-run ARGS="--split test --label local-4090-qwen3.5-9b-bf16-a --model qwen3.5-9b \
  --model-revision c202236235762e1c871ad0ccb60c8ee5ba337b9a --quantization bf16 --engine vllm \
  --engine-version 0.31.0 --sampling temperature=0 --setting where=local --setting gpu=rtx-4090 \
  --concurrency 4 --setting concurrency=4 --setting engine-start=1"
```

| Run | How | Concurrency | Engine start | Run file |
|---|---|---|---|---|
| dev | the `dev` split, once | 4 | 1 | [dev](results/20261222T163101Z-local-4090-qwen3.5-9b-bf16-dev.json) |
| A | first engine start: the baseline | 4 | 1 | [A](results/20261222T163237Z-local-4090-qwen3.5-9b-bf16-a.json) |
| B | same start as A: noise from batching | 4 | 1 | [B](results/20261222T163916Z-local-4090-qwen3.5-9b-bf16-b.json) |
| C | after a restart: noise every later comparison includes | 4 | 2 | [C](results/20261222T164822Z-local-4090-qwen3.5-9b-bf16-c.json) |
| D | one request at a time, same start as C | 1 | 2 | [D](results/20261222T165508Z-local-4090-qwen3.5-9b-bf16-d.json) |

### The three comparisons

From `gate`, with the earlier run as the baseline. Changed texts count all 400 answers, the
open ones included.

| Comparison | What it isolates | Gained | Lost | Changed texts | Difference, 95% interval | McNemar p | Gate |
|---|---|---|---|---|---|---|---|
| A to B | batching | 2 | 1 | 84 of 400 | +0.3 points, -1.1 to +1.8 | 1 | pass |
| **A to C** | **a restart: the noise floor** | **2** | **0** | **77 of 400** | **+0.7 points, -0.6 to +2.0** | **0.5** | **pass** |
| C to D | batched against one at a time | 2 | 3 | 117 of 400 | -0.3 points, -2.0 to +1.4 | 1 | pass |

Changed texts by category:

| Category | A to B | A to C | C to D |
|---|---|---|---|
| extract | 0 of 80 | 0 of 80 | 0 of 80 |
| math | 17 of 80 | 9 of 80 | 27 of 80 |
| format | 12 of 60 | 12 of 60 | 16 of 60 |
| grounded | 1 of 50 | 1 of 50 | 1 of 50 |
| unanswerable | 0 of 30 | 0 of 30 | 2 of 30 |
| open | 54 of 100 | 55 of 100 | 71 of 100 |

The questions that changed grade: A to B gained `math-test-036` and `math-test-046` and lost
`math-test-012`. A to C gained `format-test-018` and `math-test-026`. C to D gained
`math-test-036` and `math-test-046` and lost `math-test-012`, `math-test-026` and `math-test-072`.
Four of the six end within 7 tokens of the 400-token limit in every run, so whether they pass
depends on where the answer happens to stop. `math-test-046` is an arithmetic slip, 298 instead
of 296, that comes and goes. `format-test-018` came out shorter after the restart.

### Pass rates

Code-graded, passed/total, with the 95% Wilson range.

| Category | A, the baseline | B | C | D |
|---|---|---|---|---|
| extract | 80/80, 100% (95% to 100%) | 80/80 | 80/80 | 80/80 |
| math | 55/80, 69% (58% to 78%) | 56/80 | 56/80 | 55/80 |
| format | 55/60, 92% (82% to 96%) | 55/60 | 56/60 | 56/60 |
| grounded | 48/50, 96% (87% to 99%) | 48/50 | 48/50 | 48/50 |
| unanswerable | 30/30, 100% (89% to 100%) | 30/30 | 30/30 | 30/30 |
| all code-graded | 268/300, 89% (85% to 92%) | 269/300 | 270/300 | 269/300 |

| | A | B | C | D |
|---|---|---|---|---|
| failed requests, any status | 0 | 0 | 0 | 0 |
| cut off at `max_tokens` | 30 (24 math, 6 open) | 29 (24, 5) | 28 (23, 5) | 33 (25, 8) |

The `dev` run: 70 of 75 code-graded questions passed, no request failed, 5 math answers were cut
off.

### Must-pass questions

The 20 `must_pass` questions (14 `unanswerable`, 3 `format`, 3 `grounded`) passed in all four
runs, so none had to be dropped. The flags are left as they were: `must_pass` is part of
`dataset_sha256`, so changing any flag after the runs would have made them a different question
set from the baseline.

### Caveats

- **One machine, one model, one day.** The noise floor holds for this setup. Another GPU or
  engine version needs its own.
- **The open questions aren't in any number yet.** Their texts change most, 54 to 55 of 100
  between runs, so their grades may move more once a judge grades them.
- **The run files record their commit as `…-dirty`,** except `dev`. The code was the merged
  `main` at `3655355`, unchanged. `run` counts untracked files as uncommitted, and the earlier
  run files were untracked while the later runs were asked.
