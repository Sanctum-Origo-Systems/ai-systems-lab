"""``grade-sheet``: draw a blind sheet of open answers for a person to grade by hand.

It writes ``sheet.json``, all the grader sees, and ``key.json``, which links each item back to
its run, case and sample. Exit 2, with one line and nothing written, for input it can't use or
a sheet it can't fill.
"""

import argparse
import random
import sys
from pathlib import Path

from lab_evals.cases import CASES_ROOT, SPLITS, CaseError, load_cases
from lab_evals.grading.sheet import SheetError, draw_sheet, parse_exclude, write_sheet
from lab_evals.runfile import load_run
from lab_evals.scorers import load_scorers
from lab_evals.types import Run

INVALID = 2


class _InputError(Exception):
    """Input the command can't use. str() is the one line to print."""


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, not {value}")
    return value


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "grade-sheet", help="draw a blind sheet of open answers to grade by hand"
    )
    parser.add_argument(
        "--run",
        dest="runs",
        action="append",
        required=True,
        type=Path,
        metavar="RUN_FILE",
        help="a run file to draw from. Give one per run, of at least two setups",
    )
    parser.add_argument(
        "--out", required=True, type=Path, metavar="DIR", help="where sheet.json and key.json go"
    )
    parser.add_argument("--count", type=_positive, default=100, help="items (default: 100)")
    parser.add_argument("--seed", type=int, default=0, help="the draw's seed (default: 0)")
    parser.add_argument(
        "--exclude",
        type=Path,
        default=None,
        metavar="FILE",
        help="case ids never to draw, one per line, such as cases/judge-tuning.txt",
    )
    parser.add_argument(
        "--cases",
        type=Path,
        default=CASES_ROOT,
        help="the questions the runs asked (default: this workstream's cases/)",
    )
    parser.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    try:
        runs = [_load_run(path) for path in args.runs]
        exclude = () if args.exclude is None else _read_exclude(args.exclude)
        cases_by_split = _load_cases(args.cases)
        sheet, key = draw_sheet(
            runs,
            cases_by_split,
            count=args.count,
            rng=random.Random(args.seed),
            exclude=exclude,
        )
        paths = write_sheet(args.out, sheet, key)
    except (_InputError, SheetError, FileExistsError) as exc:
        print(f"grade-sheet: {exc}", file=sys.stderr)
        return INVALID
    except OSError as exc:
        print(f"grade-sheet: {exc.filename}: {exc.strerror or exc}", file=sys.stderr)
        return INVALID
    for path in paths:
        print(path)
    return 0


def _load_run(path: Path) -> Run:
    try:
        return load_run(path)
    except OSError as exc:
        raise _InputError(f"{path}: {exc.strerror or exc}") from exc
    except ValueError as exc:
        raise _InputError(f"{path} is not a valid run file: {exc}") from exc


def _read_exclude(path: Path) -> tuple[str, ...]:
    try:
        return parse_exclude(path.read_bytes().decode("utf-8"))
    except OSError as exc:
        raise _InputError(f"{path}: {exc.strerror or exc}") from exc
    except UnicodeDecodeError as exc:
        raise _InputError(f"{path}: not UTF-8 text") from exc


def _load_cases(root: Path):
    scorers = load_scorers()
    try:
        return {split: load_cases(root, split, scorers) for split in SPLITS}
    except CaseError as exc:
        raise _InputError(
            f"{root}: {len(exc.problems)} problem(s) with the questions, see check-cases"
        ) from exc
    except OSError as exc:
        raise _InputError(f"{root}: {exc.strerror or exc}") from exc
