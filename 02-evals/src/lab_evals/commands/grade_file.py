"""``grade-file``: write the worksheet a person fills in with grades, for round 1 or round 2.

It reads ``DIR/sheet.json`` from ``grade-sheet`` and writes ``DIR/grading-round-N.md``. It never
replaces a file. Round 2 opens once every item has a round 1 grade and 7 days have passed since
the last one; before that it says when, exits 2 and writes nothing. Exit 2, with one line and
nothing written, for any input it can't use.
"""

import argparse
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from lab_evals.grading.grades import (
    GRADES_FILE,
    ROUNDS,
    GradeError,
    format_time,
    load_grades,
    round_two_opens,
)
from lab_evals.grading.sheet import SHEET_FILE, SheetError, load_sheet
from lab_evals.grading.worksheet import render, worksheet_name

INVALID = 2


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Environment:
    """What the command takes from the world. Tests replace each part."""

    now: Callable[[], datetime] = _utc_now


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "grade-file", help="write the file a person fills in with grades by hand"
    )
    add_arguments(parser)
    parser.set_defaults(func=run)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """``DIR`` and ``--round``, shared with ``grade-import``."""
    parser.add_argument(
        "directory", type=Path, metavar="DIR", help="the directory with sheet.json from grade-sheet"
    )
    parser.add_argument(
        "--round",
        dest="round",
        type=int,
        choices=ROUNDS,
        default=1,
        help="1 for the first grading, 2 for the second, a week later (default: 1)",
    )


def run(args: argparse.Namespace, env: Environment | None = None) -> int:
    env = env or Environment()
    directory: Path = args.directory
    path = directory / worksheet_name(args.round)
    try:
        sheet = load_sheet(directory / SHEET_FILE)
        if path.exists():
            raise FileExistsError(f"{path} already exists")
        if args.round == 2:
            opens = round_two_opens(sheet, load_grades(directory / GRADES_FILE, sheet=sheet))
            if env.now() < opens:
                raise GradeError(f"round 2 opens at {format_time(opens)}")
        _write_new(path, render(sheet, args.round))
    except (SheetError, GradeError, FileExistsError) as exc:
        print(f"grade-file: {exc}", file=sys.stderr)
        return INVALID
    except OSError as exc:
        print(f"grade-file: {exc.filename}: {exc.strerror or exc}", file=sys.stderr)
        return INVALID
    print(path)
    return 0


def _write_new(path: Path, text: str) -> None:
    """Create ``path`` with ``text``. Raises FileExistsError if it exists; leaves no half file."""
    file = path.open("xb")
    try:
        with file:
            file.write(text.encode("utf-8"))
    except BaseException:
        path.unlink(missing_ok=True)
        raise
