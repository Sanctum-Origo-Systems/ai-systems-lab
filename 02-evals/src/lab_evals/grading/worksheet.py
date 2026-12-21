"""The worksheet: one Markdown file with every answer of a round, and a grade line under each.

``render`` writes it from the sheet. The grader types ``p`` or ``f`` after each ``Grade NNN:``,
with a note if they like, and changes nothing else. ``read_worksheet`` builds the worksheet
again from the sheet and compares the two line by line, all but what follows ``Grade NNN:``.
Windows line endings, spaces and tabs at line ends, a byte order mark and a missing last
newline don't count as changes. Any other difference is refused, naming its item.

Every line of a question, rule or answer starts with ``> ``, so no answer text can look like a
grade line or a heading to the reader. Control characters other than newline and tab, and the
characters that reorder text, are removed before the text goes in.

Round 2 shows ``RETEST_COUNT`` items drawn with ``random.Random(sheet_id)``, in a new order,
with their own item numbers.
"""

import difflib
import random
import re
import unicodedata
from dataclasses import dataclass

from lab_evals.grading.sheet import Sheet, SheetItem

RETEST_COUNT = 30
PASS_WORDS = frozenset({"p", "pass"})
FAIL_WORDS = frozenset({"f", "fail"})

_REORDERING = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
"""The Unicode bidirectional marks, embeddings, overrides and isolates."""
_GRADE_LINE = re.compile(r"Grade (\d+):(.*)")
_TOP = "the top of the file"


@dataclass(frozen=True)
class Mark:
    """What the grader wrote after ``Grade NNN:``."""

    passed: bool
    note: str


class WorksheetError(ValueError):
    """A filled-in worksheet can't be read. ``problems`` names each, one line each."""

    def __init__(self, problems: list[str], marks: dict[str, Mark | None] | None = None) -> None:
        super().__init__("; ".join(problems))
        self.problems = tuple(problems)
        self.marks = marks
        """When only some grades are wrong: the grades of the other items. Else None."""


def worksheet_name(round_: int) -> str:
    return f"grading-round-{round_}.md"


def round_items(sheet: Sheet, round_: int) -> tuple[SheetItem, ...]:
    """The items of a round in their order: all in sheet order, or round 2's fixed draw."""
    if round_ == 1:
        return sheet.items
    rng = random.Random(sheet.sheet_id)
    return tuple(rng.sample(sheet.items, min(RETEST_COUNT, len(sheet.items))))


def clean(text: str) -> str:
    """``text`` without control characters, except newline and tab, or reordering ones."""
    return "".join(
        char
        for char in text
        if char in "\n\t" or (unicodedata.category(char) != "Cc" and char not in _REORDERING)
    )


@dataclass(frozen=True)
class _Line:
    text: str
    owner: str | None
    """The item whose part of the file this is, or None for the top of the file."""
    grade: bool = False


def _template(sheet: Sheet, round_: int) -> list[_Line]:
    items = round_items(sheet, round_)
    total = len(sheet.items)
    lines = [
        _Line(f"# Grading, round {round_}: {len(items)} answers", None),
        _Line("", None),
        _Line(
            'Type p (pass) or f (fail) after each "Grade". Add a note after it if you like.',
            None,
        ),
        _Line("Change nothing else. Save and import as often as you want.", None),
    ]
    for item in items:
        number = item.item
        lines += [_Line("", number), _Line(f"## {number} of {total}", number)]
        parts = (("Question", item.prompt), ("Rule", item.rubric), ("Answer", item.answer))
        for title, text in parts:
            lines += [_Line("", number), _Line(title, number)]
            lines += [_Line(f"> {part}", number) for part in clean(text).split("\n")]
        lines += [_Line("", number), _Line(f"Grade {number}:", number, grade=True)]
    return lines


def render(sheet: Sheet, round_: int) -> str:
    """The blank worksheet of a round."""
    return "".join(f"{line.text}\n" for line in _template(sheet, round_))


def _normal_lines(text: str) -> list[str]:
    text = text.removeprefix("\ufeff").replace("\r\n", "\n")
    lines = [line.rstrip(" \t") for line in text.split("\n")]
    while lines and lines[-1] == "":
        lines.pop()
    return lines


def _shape(line: str) -> str:
    """The line as compared: without spaces at its end, and a grade line without its grade."""
    line = line.rstrip(" \t")
    match = _GRADE_LINE.fullmatch(line)
    return f"Grade {match.group(1)}:" if match else line


def _differences(template: list[_Line], lines: list[str]) -> list[str]:
    """One problem per item whose part of the file differs from the template."""
    matcher = difflib.SequenceMatcher(
        None, [_shape(line.text) for line in template], [_shape(line) for line in lines], False
    )
    found: dict[str | None, int] = {}
    for tag, i1, i2, j1, _ in matcher.get_opcodes():
        if tag == "equal":
            continue
        if i1 < i2:
            # A blank line between two items can match on either side, so it names an item
            # only when nothing else in the change does.
            changed = template[i1:i2]
            owners = [line.owner for line in changed if line.text] or [
                line.owner for line in changed
            ]
        else:
            owners = [template[max(i1 - 1, 0)].owner]
        for owner in owners:
            found.setdefault(owner, j1 + 1)
    return [
        f"{'item ' + owner if owner else _TOP}: the text differs from the sheet at line {line}"
        for owner, line in found.items()
    ]


def _mark(item: str, text: str) -> Mark | None:
    words = text.split(None, 1)
    if not words:
        return None
    word = words[0].lower()
    note = words[1].strip() if len(words) > 1 else ""
    if word in PASS_WORDS:
        return Mark(True, note)
    if word in FAIL_WORDS:
        return Mark(False, note)
    raise ValueError(f"item {item}: {words[0]!r} is not a grade: write p, pass, f or fail")


def read_worksheet(text: str, sheet: Sheet, round_: int) -> dict[str, Mark | None]:
    """Each item's grade in a filled-in worksheet, None where it is empty, in file order.

    Raises WorksheetError naming every problem: text that differs from what ``render`` writes,
    or else grades that aren't ``p``, ``pass``, ``f`` or ``fail`` in any case. For the latter it
    carries the grades of the other items.
    """
    template = _template(sheet, round_)
    lines = _normal_lines(text)
    if [_shape(line.text) for line in template] != [_shape(line) for line in lines]:
        raise WorksheetError(_differences(template, lines))
    marks: dict[str, Mark | None] = {}
    problems: list[str] = []
    for expected, line in zip(template, lines, strict=True):
        if not expected.grade or expected.owner is None:
            continue
        rest = line[len(expected.text) :]
        try:
            marks[expected.owner] = _mark(expected.owner, rest)
        except ValueError as exc:
            problems.append(str(exc))
    if problems:
        raise WorksheetError(problems, marks)
    return marks
