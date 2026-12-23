"""``judge``: grade the open answers of a run file with a local chat model, and save the scores.

The judge runs after the model under test has stopped, because both don't fit on one GPU. It
grades one answer at a time, in case id order, and saves after every ``SAVE_EVERY`` verdicts
and at the end, so a stopped run continues where it was. Answers already scored under this
exact judge name are skipped, and scores from any other judge are replaced. Code scores are
never touched. An answer cut off at ``max_tokens`` fails without a request, and the summary
counts those apart.

Exit code 0 when every answer that needed it has a verdict, or ``--limit`` was reached; 1 when
some got none, after saving the others; 2, before any request, for input that is refused.
"""

import argparse
import asyncio
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import httpx

from lab_evals.cases import CASES_ROOT, CaseError, dataset_sha256, load_cases
from lab_evals.commands.run import UsageError, check_url
from lab_evals.judge import TIMEOUT, ChatJudge, JudgeError, check_name, judge_name
from lab_evals.runfile import FileSink, load_run
from lab_evals.scorers import load_scorers
from lab_evals.types import JUDGE, Answer, Case, Run, Score

DEFAULT_URL = "http://127.0.0.1:11434/v1"
SAVE_EVERY = 10
"""Verdicts between two saves."""


@dataclass(frozen=True)
class Environment:
    """What the command takes from the world. Tests replace each part."""

    transport: httpx.AsyncBaseTransport | None = None
    """None for a real network connection."""


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "judge", help="grade the open answers of a run file with a local chat model"
    )
    parser.add_argument("run_file", type=Path, metavar="RUN_FILE", help="the run to grade")
    parser.add_argument("--model", required=True, help="the judge model, such as example:7b")
    parser.add_argument("--revision", required=True, help="the judge model's pinned revision")
    parser.add_argument(
        "--url",
        default=DEFAULT_URL,
        help=f"an OpenAI-style chat API on this machine (default: {DEFAULT_URL})",
    )
    parser.add_argument(
        "--limit", type=int, default=None, help="grade at most N answers, for a quick try"
    )
    parser.add_argument(
        "--cases",
        type=Path,
        default=CASES_ROOT,
        help="the questions the run asked (default: this workstream's cases/)",
    )
    parser.add_argument(
        "--allow-remote", action="store_true", help="allow a URL that isn't this machine"
    )
    parser.set_defaults(func=run)


def run(args: argparse.Namespace, env: Environment | None = None) -> int:
    env = env or Environment()
    try:
        return _run(args, env)
    except UsageError as exc:
        print(f"judge: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("interrupted: the verdicts saved so far are in the file", file=sys.stderr)
        return 130


def _run(args: argparse.Namespace, env: Environment) -> int:
    if args.limit is not None and args.limit < 1:
        raise UsageError(f"--limit must be at least 1, not {args.limit}")
    try:
        check_name(args.model, "--model")
        check_name(args.revision, "--revision")
    except ValueError as exc:
        raise UsageError(str(exc)) from exc
    check_url(args.url, allow_remote=args.allow_remote)

    path: Path = args.run_file
    try:
        original = load_run(path)
    except OSError as exc:
        raise UsageError(f"{path}: {exc.strerror or exc}") from exc
    except ValueError as exc:
        raise UsageError(f"{path}: {exc}") from exc
    if path.name != f"{original.info.run_id}.json":
        raise UsageError(f"{path}: the file must be named {original.info.run_id}.json")
    try:
        everything = load_cases(args.cases, original.info.split, load_scorers())
    except CaseError as exc:
        raise UsageError(
            f"{args.cases}: {len(exc.problems)} problem(s) with the questions, see check-cases"
        ) from exc
    except OSError as exc:
        raise UsageError(f"{args.cases}: {exc.strerror or exc}") from exc
    if dataset_sha256(everything) != original.info.dataset_sha256:
        raise UsageError(
            f"the questions in {args.cases} are not the ones the run asked: "
            "their dataset_sha256 differs from the run's"
        )
    cases = {case.id: case for case in everything}
    for answer in original.answers:
        if answer.case_id not in cases:
            raise UsageError(f"the run answers {answer.case_id}, which isn't in {args.cases}")

    name = judge_name(args.model, args.revision)
    todo = needing_verdict(original, cases, name)
    chosen = todo if args.limit is None else todo[: args.limit]
    session = _Session(original, FileSink(path.parent))

    async def grade_all() -> list[str]:
        failed: list[str] = []
        # trust_env=False: no proxy variables and no .netrc, so the questions and answers go
        # only to the URL that was checked, and no credentials are sent.
        async with httpx.AsyncClient(
            transport=env.transport, timeout=TIMEOUT, trust_env=False
        ) as http:
            judge = ChatJudge(args.url, http, model=args.model, revision=args.revision)
            for answer in chosen:
                try:
                    score = await judge.grade(cases[answer.case_id], answer)
                except JudgeError as exc:
                    print(exc, file=sys.stderr)
                    failed.append(answer.case_id)
                    continue
                session.add(score)
        return failed

    failed = asyncio.run(grade_all())
    session.save()
    graded = len(chosen) - len(failed)
    print(f"{graded} of {len(chosen)} answers judged by {name}", file=sys.stderr)
    cut = sum(answer.cut_off for answer in chosen)
    if cut:
        print(f"{cut} cut off at max_tokens: failed without a request", file=sys.stderr)
    if failed:
        print("no verdict: " + ", ".join(sorted(set(failed))), file=sys.stderr)
        return 1
    left = len(todo) - len(chosen)
    if left:
        print(f"--limit reached: {left} answers left to judge", file=sys.stderr)
    return 0


def needing_verdict(run: Run, cases: Mapping[str, Case], name: str) -> list[Answer]:
    """The open answers without a score from the judge called name, by ``(case_id, sample)``."""
    scored = {(s.case_id, s.sample): s.scorer for s in run.scores}
    return sorted(
        (
            answer
            for answer in run.answers
            if cases[answer.case_id].scorer == JUDGE
            and scored.get((answer.case_id, answer.sample)) != name
        ),
        key=lambda answer: (answer.case_id, answer.sample),
    )


class _Session:
    """The run with the verdicts so far. Saves every SAVE_EVERY new verdicts."""

    def __init__(self, run: Run, sink: FileSink, *, every: int = SAVE_EVERY) -> None:
        self._run = run
        self._sink = sink
        self._every = every
        self._scores = {(s.case_id, s.sample): s for s in run.scores}
        self._unsaved = 0

    def add(self, score: Score) -> None:
        self._scores[(score.case_id, score.sample)] = score
        self._unsaved += 1
        if self._unsaved >= self._every:
            self.save()

    def save(self) -> None:
        """Write the run with every verdict so far, unless nothing changed since the last."""
        if not self._unsaved:
            return
        scores = tuple(score for _, score in sorted(self._scores.items()))
        self._sink.write(Run(info=self._run.info, answers=self._run.answers, scores=scores))
        self._unsaved = 0
