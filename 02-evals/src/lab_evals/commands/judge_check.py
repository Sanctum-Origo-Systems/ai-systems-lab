"""``judge-check``: decide whether the AI judge agrees with the hand grades well enough to count.

It reads ``DIR/sheet.json``, ``DIR/key.json`` and ``DIR/grades.jsonl``, finds the judge's score
of each item in the runs, writes the result to ``--out`` as JSON and prints it as Markdown.

Exit 0 whether or not the judge is trusted: both are results. Exit 2, with one line and nothing
written, for input it can't use or an ``--out`` file that already exists.
"""

import argparse
import sys
from pathlib import Path

from lab_evals.grading.grades import GRADES_FILE, GradeError, load_grades
from lab_evals.grading.sheet import KEY_FILE, SHEET_FILE, SheetError, load_key, load_sheet
from lab_evals.judge_check import JudgeCheck, JudgeCheckError, check_judge, render, write_check
from lab_evals.runfile import load_run
from lab_evals.types import Run

INVALID = 2


class _InputError(Exception):
    """Input the command can't use. str() is the one line to print."""


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "judge-check", help="check the AI judge against the grades given by hand"
    )
    parser.add_argument(
        "directory",
        type=Path,
        metavar="DIR",
        help="the grading directory, with sheet.json, key.json and grades.jsonl",
    )
    parser.add_argument(
        "--run",
        dest="runs",
        action="append",
        required=True,
        type=Path,
        metavar="RUN_FILE",
        help="a judged run file the sheet was drawn from. Give one per run",
    )
    parser.add_argument(
        "--out", required=True, type=Path, metavar="FILE", help="where the result goes, as JSON"
    )
    parser.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    try:
        result = _check(args.directory, args.runs)
        write_check(args.out, result)
    except (_InputError, SheetError, GradeError, JudgeCheckError) as exc:
        print(f"judge-check: {exc}", file=sys.stderr)
        return INVALID
    except FileExistsError:
        print(f"judge-check: {args.out} already exists, and is never replaced", file=sys.stderr)
        return INVALID
    except OSError as exc:
        print(f"judge-check: {exc.filename}: {exc.strerror or exc}", file=sys.stderr)
        return INVALID
    print(render(result), end="")
    return 0


def _check(directory: Path, run_paths: list[Path]) -> JudgeCheck:
    sheet = load_sheet(directory / SHEET_FILE)
    key = load_key(directory / KEY_FILE, sheet=sheet)
    grades = load_grades(directory / GRADES_FILE, sheet=sheet)
    runs = [_load_run(path) for path in run_paths]
    return check_judge(sheet, key, grades, runs)


def _load_run(path: Path) -> Run:
    try:
        return load_run(path)
    except OSError as exc:
        raise _InputError(f"{path}: {exc.strerror or exc}") from exc
    except ValueError as exc:
        raise _InputError(f"{path} is not a valid run file: {exc}") from exc
