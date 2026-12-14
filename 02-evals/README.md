# 02: Evals

Repeatable tests of how good a model's answers are. The question this workstream answers:
did a change make the answers better or worse, or can't we tell?

Status: skeleton. The sections marked TODO are written once the parts they describe exist.
Measured numbers go in [RESULTS.md](RESULTS.md).

## Layout

All Python lives in `src/lab_evals/`. `python -m lab_evals <command>` is the only entry point.

| Package | Role |
|---|---|
| `commands` | The commands, one module each. A new file here is a new command |
| `scorers` | The scorers that grade answers in code, one module each |

Tests live in `tests/` and run offline, without a model.

## Test set

TODO: where the questions come from, how they are split, and what they don't cover.

## Asking and scoring

TODO: how the questions reach the model, what counts as a failed answer, and which answers code
can grade.

## The AI judge

TODO: which answers need one, and how it is checked against grades given by hand.

## Comparing two runs

TODO: how big a difference has to be before it counts, and how a change passes, fails or can't
be decided.

## Langfuse

TODO: what it adds for browsing runs, and how everything works without it.

## Experiments

TODO: what each experiment varies, and how to rerun it. Results are in [RESULTS.md](RESULTS.md).
