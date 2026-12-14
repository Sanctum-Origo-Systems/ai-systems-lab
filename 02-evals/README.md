# 02: Evals

Repeatable tests of how good a model's answers are. The question this workstream answers:
did a change make the answers better or worse, or can't we tell?

Status: skeleton. The sections marked TODO are written once the parts they describe exist.
Measured numbers go in [RESULTS.md](RESULTS.md).

## Layout

All Python lives in `src/lab_evals/`. `python -m lab_evals <command>` is the only entry point.

| Module | Role |
|---|---|
| `types` | What every part shares: a question, an answer, a score, a run, and the scorer, judge and sink interfaces |
| `runfile` | Reads and writes a run as one JSON file |
| `commands` | The commands, one module each. A new file here is a new command |
| `scorers` | The scorers that grade answers in code, one module each |

Tests live in `tests/` and run offline, without a model.

## Test set

TODO: where the questions come from, how they are split, and what they don't cover.

## Asking and scoring

TODO: how the questions reach the model, what counts as a failed answer, and which answers code
can grade.

## The run file

One run is one JSON file, `<run_id>.json`, with the run's info, its answers and its scores.
Answering, scoring and judging are separate steps over that file, so scores can be added or
redone without asking the model again. The info and the answers never change once saved:
`FileSink` refuses to replace them.

Run files are committed. Equal runs give identical bytes, so a diff shows only real changes.
Reading is strict: a missing, unknown or mistyped field is an error that names the field. The
cost is that any change of the format needs a new `schema` number.

Nothing in `runfile` adds host names, paths or environment values. `settings` is free text from
the person running it, so they decide what becomes public.

## The AI judge

TODO: which answers need one, and how it is checked against grades given by hand.

## Comparing two runs

TODO: how big a difference has to be before it counts, and how a change passes, fails or can't
be decided.

## Langfuse

TODO: what it adds for browsing runs, and how everything works without it.

## Experiments

TODO: what each experiment varies, and how to rerun it. Results are in [RESULTS.md](RESULTS.md).
