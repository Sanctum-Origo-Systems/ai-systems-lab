import json
import re
from datetime import UTC, datetime, timedelta
from types import MappingProxyType

import pytest
from lab_evals.__main__ import build_parser
from lab_evals.commands import grade_file, grade_import
from lab_evals.grading import Key, KeyEntry, Sheet, SheetItem, worksheet_name, write_sheet
from lab_evals.grading.sheet import sheet_id


@pytest.fixture
def anyio_backend():
    """Run anyio-marked async tests on asyncio only (anyio ships with httpx)."""
    return "asyncio"


def _make_sheet(count: int, answers: dict[str, str] | None = None) -> tuple[Sheet, Key]:
    """A fictitious sheet of ``count`` items, and its key. ``answers`` replaces some answers."""
    width = max(3, len(str(count)))
    items = []
    for index in range(1, count + 1):
        number = f"{index:0{width}d}"
        answer = f"Lamps from the fictitious Brightwick shop {index} go back within 30 days."
        items.append(
            SheetItem(
                item=number,
                prompt=f"Summarize the return rule of the fictitious Brightwick shop {index}.",
                rubric="It must mention the 30-day limit and invent nothing.",
                answer=(answers or {}).get(number, answer),
            )
        )
    identity = sheet_id(items)
    entries = {
        item.item: KeyEntry(run_id="20261201T090000Z-alpha-test", case_id=f"open-{n}", sample=0)
        for n, item in enumerate(items)
    }
    return (
        Sheet(sheet_id=identity, items=tuple(items)),
        Key(sheet_id=identity, items=MappingProxyType(entries)),
    )


class Clock:
    """A clock that moves only when told to."""

    def __init__(self) -> None:
        self.moment = datetime(2027, 1, 4, 19, 30, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.moment

    def advance(self, **delta: float) -> None:
        self.moment += timedelta(**delta)


class Grading:
    """A grading directory, the grade-file and grade-import commands over it, and a clock."""

    def __init__(self, directory, capsys) -> None:
        self.directory = directory
        self.clock = Clock()
        self._capsys = capsys

    def make(self, count: int = 5, answers: dict[str, str] | None = None) -> Sheet:
        sheet, key = _make_sheet(count, answers)
        write_sheet(self.directory, sheet, key)
        return sheet

    def run(self, command: str, *argv: str) -> tuple[int, str, str]:
        """Run ``grade-file`` or ``grade-import`` on the directory: (code, out, err)."""
        args = build_parser().parse_args([command, str(self.directory), *argv])
        module = grade_file if command == "grade-file" else grade_import
        code = module.run(args, module.Environment(now=self.clock))
        captured = self._capsys.readouterr()
        return code, captured.out, captured.err

    def worksheet(self, round_: int = 1):
        return self.directory / worksheet_name(round_)

    def fill(self, grades: dict[str, str], round_: int = 1) -> None:
        """Write ``grades[item]`` after ``Grade item:``, or empty it for ``""``."""
        path = self.worksheet(round_)
        text = path.read_bytes().decode("utf-8")
        for item, grade in grades.items():
            line = f"Grade {item}: {grade}" if grade else f"Grade {item}:"
            text, count = re.subn(rf"(?m)^Grade {item}:[^\n]*$", line, text)
            assert count == 1, item
        path.write_bytes(text.encode("utf-8"))

    def grades_path(self):
        return self.directory / "grades.jsonl"

    def grades(self) -> list[dict]:
        text = self.grades_path().read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines()]


@pytest.fixture
def make_sheet():
    """``make_sheet(count, answers=None)``: a fictitious sheet and its key."""
    return _make_sheet


@pytest.fixture
def grading(tmp_path, capsys) -> Grading:
    return Grading(tmp_path / "grading", capsys)
