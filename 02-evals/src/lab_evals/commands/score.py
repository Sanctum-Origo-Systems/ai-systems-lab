"""``score``: grade a run file's answers with the code scorers and save the scores into it.

Exit code 0 is scored and saved, 2 input that can't be scored, and 1 a scorer that raised or
returned a wrong score. Unless it is 0, the file is left exactly as it was.
"""

import argparse
import asyncio
import sys
from collections import Counter
from collections.abc import Iterable, Mapping
from pathlib import Path

from lab_evals.cases import CASES_ROOT, CATEGORIES, load_cases
from lab_evals.runfile import FileSink, load_run
from lab_evals.scorers import load_scorers
from lab_evals.scoring import ScorerError, score_run
from lab_evals.types import JUDGE, Case, Run, Scorer

INVALID = 2
SCORER_BUG = 1


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "score", help="grade a run file's answers with the code scorers and save the scores"
    )
    parser.add_argument("run_file", type=Path, metavar="RUN_FILE", help="<run_id>.json")
    parser.add_argument(
        "--cases",
        type=Path,
        default=CASES_ROOT,
        help="the questions the run asked (default: this workstream's cases/)",
    )
    parser.set_defaults(func=run)


def run(args: argparse.Namespace, scorers: Mapping[str, Scorer] | None = None) -> int:
    """``scorers`` replaces ``load_scorers()``, for tests."""
    scorers = load_scorers() if scorers is None else scorers
    path: Path = args.run_file
    try:
        unscored = load_run(path)
        if path.name != f"{unscored.info.run_id}.json":
            raise ValueError(f"must be named {unscored.info.run_id}.json, after its run id")
        cases = load_cases(args.cases, unscored.info.split, scorers)
        scored = asyncio.run(score_run(unscored, cases, scorers))
    except ScorerError as exc:
        print(f"score: {path}: {exc}. Nothing was saved", file=sys.stderr)
        return SCORER_BUG
    except OSError as exc:
        print(f"score: {path}: {exc.strerror or exc}. Nothing was saved", file=sys.stderr)
        return INVALID
    except ValueError as exc:
        print(f"score: {path}: {exc}. Nothing was saved", file=sys.stderr)
        return INVALID
    FileSink(path.parent).write(scored)
    print(render(scored, cases), end="")
    return 0


def render(run: Run, cases: Iterable[Case]) -> str:
    """Passed and total per code-graded category, the total, answers that never came, and open
    answers the judge hasn't graded yet. Judge scores are never added to code scores."""
    by_id = {case.id: case for case in cases}
    scores = {(score.case_id, score.sample): score for score in run.scores}
    passed: Counter[str] = Counter()
    total: Counter[str] = Counter()
    no_reply = waiting = 0
    for answer in run.answers:
        case = by_id[answer.case_id]
        score = scores.get((answer.case_id, answer.sample))
        if answer.status != "ok":
            no_reply += 1
        if case.scorer == JUDGE:
            if answer.status == "ok" and score is None:
                waiting += 1
            continue
        total[case.category] += 1
        passed[case.category] += score is not None and score.passed
    lines = ["| Category | Passed |", "|---|---|"]
    lines += [
        f"| {category} | {passed[category]}/{total[category]} |"
        for category in CATEGORIES
        if total[category]
    ]
    lines += [
        f"| total | {passed.total()}/{total.total()} |",
        "",
        f"Answers with no reply: {no_reply}",
        f"Open answers waiting for the judge: {waiting}",
    ]
    return "\n".join(lines) + "\n"
