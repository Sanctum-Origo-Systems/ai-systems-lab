"""The grades a person gave by hand: ``grades.jsonl``, one JSON object per line, only ever added to.

Each line is one grade of one item in one round::

    {"sheet_id": "...", "item": "012", "round": 1, "passed": false, "note": "...", "at": "..."}

``at`` is the UTC time of the import that added it. A grade is never edited or removed: a
changed grade is a new line, and the last line for an item and round counts. The file is
replaced in one step (written beside it, flushed, renamed), so a crash can't leave half an
import.

Round 2 grades again a fixed draw of items, without showing the first grade. It opens once
every item has a round 1 grade and ``RETEST_WAIT`` has passed since the last round 1 line.
"""

import json
import os
import re
import reprlib
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from lab_evals.grading.sheet import Sheet

GRADES_FILE = "grades.jsonl"
ROUNDS = (1, 2)
RETEST_WAIT = timedelta(days=7)
"""Between the last round 1 line and the opening of round 2."""

_FIELDS = ("sheet_id", "item", "round", "passed", "note", "at")
_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


class GradeError(ValueError):
    """A grades file is invalid, or a round can't be opened yet. str() is one line."""


@dataclass(frozen=True, kw_only=True)
class Grade:
    sheet_id: str
    item: str
    round: int
    passed: bool
    note: str
    """What the grader wrote after the grade, or empty."""
    at: str
    """When it was imported, such as ``2027-01-04T19:30:00Z``."""


def format_time(moment: datetime) -> str:
    """``moment`` in UTC, to the second, such as ``2027-01-04T19:30:00Z``."""
    return moment.astimezone(UTC).strftime(_TIME_FORMAT)


def parse_time(text: str) -> datetime:
    """The UTC time in ``text``, written as ``format_time`` writes it. Raises ValueError."""
    if not _TIME.fullmatch(text):
        raise ValueError(f"{reprlib.repr(text)} is not a time such as 2027-01-04T19:30:00Z")
    return datetime.strptime(text, _TIME_FORMAT).replace(tzinfo=UTC)


def grade_to_json(grade: Grade) -> str:
    """One line of ``grades.jsonl``, with its newline."""
    raw = {name: getattr(grade, name) for name in _FIELDS}
    return json.dumps(raw, ensure_ascii=False) + "\n"


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not allowed")


def _grade_from_line(line: str, sheet: Sheet, items: Iterable[str]) -> Grade:
    try:
        raw = json.loads(line, parse_constant=_no_constant)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"invalid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError("not a JSON object")
    missing = [name for name in _FIELDS if name not in raw]
    if missing:
        raise ValueError(f"missing field {missing[0]}")
    unknown = sorted(str(name) for name in raw if name not in _FIELDS)
    if unknown:
        raise ValueError(f"unknown field {unknown[0]}")
    if raw["sheet_id"] != sheet.sheet_id:
        raise ValueError(
            f"sheet_id {reprlib.repr(raw['sheet_id'])} is not the sheet's {sheet.sheet_id}"
        )
    if not isinstance(raw["item"], str) or raw["item"] not in items:
        raise ValueError(f"item {reprlib.repr(raw['item'])} is not on the sheet")
    if type(raw["round"]) is not int or raw["round"] not in ROUNDS:
        raise ValueError(f"round must be 1 or 2, not {reprlib.repr(raw['round'])}")
    if type(raw["passed"]) is not bool:
        raise ValueError("passed must be true or false")
    if not isinstance(raw["note"], str):
        raise ValueError("note must be a string")
    if not isinstance(raw["at"], str):
        raise ValueError("at must be a string")
    parse_time(raw["at"])
    return Grade(**raw)


def grades_from_jsonl(text: str, *, sheet: Sheet, where: str = GRADES_FILE) -> tuple[Grade, ...]:
    """Every grade in ``text``, in file order. Raises GradeError for any line that is wrong."""
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    items = frozenset(item.item for item in sheet.items)
    grades = []
    for number, line in enumerate(lines, start=1):
        try:
            grades.append(_grade_from_line(line, sheet, items))
        except ValueError as exc:
            raise GradeError(f"{where}: line {number}: {exc}") from exc
    return tuple(grades)


def load_grades(path: Path, *, sheet: Sheet) -> tuple[Grade, ...]:
    """The grades in ``path``, or none if there is no such file. Raises GradeError."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return ()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GradeError(f"{path}: not UTF-8 text") from exc
    return grades_from_jsonl(text, sheet=sheet, where=str(path))


def latest(grades: Iterable[Grade], round_: int) -> dict[str, Grade]:
    """The grade that counts for each item graded in ``round_``: its last line."""
    return {grade.item: grade for grade in grades if grade.round == round_}


def append_grades(path: Path, new: Iterable[Grade]) -> None:
    """Add ``new`` to the end of ``path`` in one step. Does nothing when ``new`` is empty.

    The lines already there are kept byte for byte, with a newline added after the last one if
    it had none. The whole file is written beside ``path``, flushed and renamed over it.
    """
    added = "".join(grade_to_json(grade) for grade in new)
    if not added:
        return
    try:
        old = path.read_bytes()
    except FileNotFoundError:
        old = b""
    if old and not old.endswith(b"\n"):
        old += b"\n"
    partial = path.with_name(f"{path.name}.tmp")
    try:
        with partial.open("wb") as file:
            file.write(old + added.encode("utf-8"))
            file.flush()
            os.fsync(file.fileno())
        os.replace(partial, path)
    finally:
        partial.unlink(missing_ok=True)


def round_two_opens(sheet: Sheet, grades: Iterable[Grade]) -> datetime:
    """When round 2 opens: ``RETEST_WAIT`` after the last round 1 line.

    Raises GradeError while some item has no round 1 grade.
    """
    grades = tuple(grades)
    done = latest(grades, 1)
    if len(done) < len(sheet.items):
        raise GradeError(
            f"round 2 opens {RETEST_WAIT.days} days after round 1 is complete, and round 1 "
            f"has {len(done)} of {len(sheet.items)} items graded"
        )
    last = max(parse_time(grade.at) for grade in grades if grade.round == 1)
    return last + RETEST_WAIT
