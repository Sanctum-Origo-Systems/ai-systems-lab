"""``report``: print a Markdown report of one or more run files, one column per run.

The runs must have asked the same questions of the same split on the same backend, and every
code-graded answer must be scored. Otherwise the command exits 2 and prints nothing to stdout.
"""

import argparse
import sys
from pathlib import Path

from lab_evals.cases import CASES_ROOT, CaseError, load_cases
from lab_evals.report import ReportError, check_comparable, render
from lab_evals.runfile import RunFileError, load_run
from lab_evals.scorers import load_scorers
from lab_evals.types import Run


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "report", help="print a Markdown report of one or more run files"
    )
    parser.add_argument("runs", nargs="+", type=Path, metavar="RUN_FILE", help="in column order")
    parser.add_argument(
        "--cases",
        type=Path,
        default=CASES_ROOT,
        help="the questions the runs asked (default: this workstream's cases/)",
    )
    parser.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    try:
        runs = [_load(path) for path in args.runs]
        check_comparable(runs)
        cases = load_cases(args.cases, runs[0].info.split, load_scorers())
        text = render(runs, cases)
    except (ReportError, CaseError, FileNotFoundError) as exc:
        print(exc, file=sys.stderr)
        return 2
    sys.stdout.write(text)
    return 0


def _load(path: Path) -> Run:
    try:
        return load_run(path)
    except RunFileError as exc:
        raise ReportError(f"{path} is not a valid run file: {exc}") from exc
    except OSError as exc:
        raise ReportError(f"can't read {path}: {exc.strerror or type(exc).__name__}") from exc
