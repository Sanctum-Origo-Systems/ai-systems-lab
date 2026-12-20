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
| `cases` | Loads and checks the questions, and hashes a split so runs can prove they asked the same ones |
| `runfile` | Reads and writes a run as one JSON file |
| `client` | Asks stage 01's `/v1/generate` one question over HTTP, with retries. A request that fails still gives an answer, with a failed status |
| `runner` | Asks every question of a split, a few at a time, and returns every answer, sorted |
| `commands` | The commands, one module each. A new file here is a new command |
| `scorers` | The scorers that grade answers in code, one module each |

Tests live in `tests/` and run offline, without a model.

## Test set

The questions live in [cases/](cases/README.md), split by directory into `dev`, for tuning,
and `test`, for decisions only. Each line is checked when it is loaded, a prompt may not appear
in both splits, and `python -m lab_evals check-cases` lists every problem at once. The format,
the rules, the hash and the size of a complete set are in [cases/README.md](cases/README.md).

TODO: where the questions come from, and what they don't cover.

## Asking and scoring

`python -m lab_evals run` asks every question of one split through stage 01's admission
service and writes one run file to `results/`. It only asks. Scoring and judging are later
steps over the same file, because the judge and the model under test can't share one GPU.

```bash
uv run python -m lab_evals run --split dev --label small-model-16bit \
  --model example/tiny-model --model-revision rev-0001 --quantization 16bit \
  --engine vllm --engine-version 0.0.0 --sampling temperature=0
```

The service doesn't say which model or sampling it uses, so the person running it states
both, and `--sampling` is required. `--setting KEY=VALUE` records anything else, such as
`where=aws`. The command adds two settings itself: `backend`, the backend the service names
in `/metrics`, so runs from different backends are never compared, and `categories`, when
`--category` asks only some. `dataset_sha256` is always the hash of the whole split.

Everything that can be refused is checked before the first question, and then the command
exits 2 and writes nothing: a malformed or repeated `KEY=VALUE`, a label that breaks the run
id rule, a service that isn't ready or names no backend, and a URL that isn't this machine
without `--allow-remote`. A URL with a user name or password is always refused. The client
ignores proxy variables and the URL isn't recorded. An AWS run goes through the SSM tunnel,
which ends on `127.0.0.1`, so it needs no `--allow-remote`.

`--concurrency` questions (default 4) are in flight at once, and each is asked `--samples`
times. A failed answer, such as a 503 after every retry, is data: it is in the file with its
status, and the command still returns 0. If every answer failed it writes the file and returns
1. If any request raises, or on Ctrl-C, the others are cancelled and nothing is written. The
timeouts are 5 s to connect, 10 s to send and 300 s to read.

On success the command prints only the file's path to stdout, and to stderr how many answers
failed, by status.

TODO: which answers code can grade.

### Scorers in code

A scorer with a bug is worse than none, so the scorers are strict. An answer that is right but
badly formatted fails. They never raise on answer text, and an answer whose status isn't `ok`
fails. The reason names the first check that failed and what the answer had instead.

| Scorer | `expected` | Passes when |
|---|---|---|
| `json_match@1` | `{"value": <object>}` | The whole answer is one JSON object equal to `value`. One code fence around it is allowed |
| `number_match@1` | `{"value": "<decimal>", "tolerance": "<decimal>"}` | The number on the last `Answer:` line is within `tolerance` of `value` |
| `text_match@1` | `{"accept": ["Tuesday", "on Tuesday"]}` | The whole answer, normalized, equals one accepted text, normalized |
| `abstains@1` | `{}` | The whole answer, normalized, is `Not in the document` |
| `format_rules@1` | `{"rules": [...]}` | Every rule holds |

`json_match` compares by JSON type: `"12"` isn't `12`, `true` isn't `1`, and `null` isn't a
missing field. Numbers compare as `Decimal`, so `3` equals `3.0`. Strings compare after Unicode
NFC. Extra, missing and duplicate fields fail at any depth. Answers nested deeper than 100
levels fail before they are parsed.

`number_match` reads only the last line that starts with `Answer:`. Case, leading spaces and
Markdown `*`, `_` and backticks don't matter. A right number that appears only in the working
fails. After the colon there must be exactly one number. It may have a currency sign, a sign,
correct thousands commas, and one `%` or unit word after it. Exponents, fractions and a second
number all fail. The comparison runs in `Decimal` with enough digits that it never rounds.

Normalizing only removes what surrounds a short answer: whitespace, one final full stop,
Markdown `*`, `_` and backticks at the ends, and one pair of matching quotes, repeated until
nothing changes. Then it case-folds and collapses inner whitespace. So `**"Tuesday."**` matches
`Tuesday`, while `room_12` keeps its underscore. There is no substring search: `not Tuesday`
and `Tuesday or Wednesday` fail. `abstains` fails any extra words, because
`Not in the document, but probably Tuesday` still invents an answer.

`format_rules` checks `bullets` and `lines` (exact counts of non-blank lines), `max_words`,
`min_words`, `forbidden_characters`, `required_words`, `forbidden_words` and `letter_case`
(`lower` or `upper`). A word is a run of letters and digits, with apostrophes and hyphens
inside it, so `cat` isn't in `category`. A bullet's marker isn't a word. An empty answer fails
every rule set, even `max_words` alone. A listed word that isn't one word, such as `New York`,
is refused when the case is checked, because it could never match.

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

[Langfuse](https://langfuse.com) stores runs and shows them side by side. It does no scoring
here, and nothing else needs it. [compose.yaml](compose.yaml) runs it locally. Run this from the
repository root:

```bash
cp .env.example .env   # skip this if you already have one
make up WS=02          # http://127.0.0.1:3001
make down WS=02        # stops it; the volumes stay
```

Set your own `LANGFUSE_*` values in `.env` before the first start. If `.env` is older than this
stack, copy those lines from `.env.example`. The first start creates one account and one project
from them, and sign-up is off.

The stack has its own project name, network and volumes, so stopping or cleaning it never touches
stage 01. Only the web service publishes a port, on `127.0.0.1`, and usage reports are off. The
price is a second Postgres and memory limits that add up to about 10 GB.

TODO: what it adds for browsing runs, and how everything works without it.

## Experiments

TODO: what each experiment varies, and how to rerun it. Results are in [RESULTS.md](RESULTS.md).
