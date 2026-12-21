"""``grade-import``: add the grades in a filled-in worksheet to ``grades.jsonl``.

It reads ``DIR/grading-round-N.md`` from ``grade-file``, checks it against ``DIR/sheet.json``,
and adds a line for each grade that is new or changed since the last import. Empty grades are
left for later. It prints how many items are graded and which are still empty, never how many
passed.

Exit 0 when the file was read, even with grades left to fill in. Exit 2, naming every problem
and writing nothing, for a file it can't read in full or input it can't use.
"""

import argparse
import sys
from pathlib import Path

from lab_evals.commands.grade_file import Environment, add_arguments
from lab_evals.grading.grades import (
    GRADES_FILE,
    Grade,
    GradeError,
    append_grades,
    format_time,
    latest,
    load_grades,
)
from lab_evals.grading.sheet import SHEET_FILE, Sheet, SheetError, load_sheet
from lab_evals.grading.worksheet import Mark, WorksheetError, read_worksheet, worksheet_name

INVALID = 2


class _Refused(Exception):
    """The import is refused. ``problems`` are the lines to print."""

    def __init__(self, *problems: str) -> None:
        super().__init__(*problems)
        self.problems = problems


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "grade-import", help="add the grades in a filled-in grading file to grades.jsonl"
    )
    add_arguments(parser)
    parser.set_defaults(func=run)


def run(args: argparse.Namespace, env: Environment | None = None) -> int:
    env = env or Environment()
    try:
        added, marks = _import(args.directory, args.round, env)
    except _Refused as exc:
        for problem in exc.problems:
            print(f"grade-import: {problem}", file=sys.stderr)
        return INVALID
    except (SheetError, GradeError) as exc:
        print(f"grade-import: {exc}", file=sys.stderr)
        return INVALID
    except OSError as exc:
        print(f"grade-import: {exc.filename}: {exc.strerror or exc}", file=sys.stderr)
        return INVALID
    empty = sorted(item for item, mark in marks.items() if mark is None)
    print(f"added {added} grades")
    print(f"round {args.round}: {len(marks) - len(empty)} of {len(marks)} graded")
    if empty:
        print("still empty: " + ", ".join(empty))
    return 0


def _import(directory: Path, round_: int, env: Environment) -> tuple[int, dict[str, Mark | None]]:
    """Add the new and changed grades. Returns how many, and every item's grade in the file."""
    sheet = load_sheet(directory / SHEET_FILE)
    path = directory / worksheet_name(round_)
    if round_ == 1 and (directory / worksheet_name(2)).exists():
        raise _Refused(f"round 1 is closed: {worksheet_name(2)} exists")
    grades_path = directory / GRADES_FILE
    grades = load_grades(grades_path, sheet=sheet)
    try:
        text = path.read_bytes().decode("utf-8")
    except FileNotFoundError as exc:
        raise _Refused(f"{path} doesn't exist: write it with grade-file") from exc
    except UnicodeDecodeError as exc:
        raise _Refused(f"{path}: not UTF-8 text") from exc
    problems: list[str] = []
    try:
        marks = read_worksheet(text, sheet, round_)
    except WorksheetError as exc:
        if exc.marks is None:
            raise _Refused(
                f"{path}: {len(exc.problems)} problem(s), nothing imported", *exc.problems
            ) from exc
        marks, problems = exc.marks, list(exc.problems)
    new, emptied = _new_grades(sheet, round_, marks, latest(grades, round_), format_time(env.now()))
    problems = sorted(problems + emptied)
    if problems:
        raise _Refused(f"{path}: {len(problems)} problem(s), nothing imported", *problems)
    append_grades(grades_path, new)
    return len(new), marks


def _new_grades(
    sheet: Sheet,
    round_: int,
    marks: dict[str, Mark | None],
    counted: dict[str, Grade],
    at: str,
) -> tuple[list[Grade], list[str]]:
    """A grade for each mark that is new or changed, and a problem for each grade emptied."""
    new: list[Grade] = []
    emptied: list[str] = []
    for item, mark in marks.items():
        before = counted.get(item)
        if mark is None:
            if before is not None:
                emptied.append(f"item {item}: it was graded and imported, and is now empty")
        elif before is None or (before.passed, before.note) != (mark.passed, mark.note):
            new.append(
                Grade(
                    sheet_id=sheet.sheet_id,
                    item=item,
                    round=round_,
                    passed=mark.passed,
                    note=mark.note,
                    at=at,
                )
            )
    return new, emptied
