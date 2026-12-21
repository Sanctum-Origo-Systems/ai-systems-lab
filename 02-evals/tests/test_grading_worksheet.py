"""The worksheet a person fills in with grades: what it shows, and what it refuses to read back.

The sheets are made up by the ``make_sheet`` fixture in conftest.py.
"""

import re

import pytest
from lab_evals.grading import (
    RETEST_COUNT,
    WorksheetError,
    read_worksheet,
    render,
    round_items,
)
from lab_evals.grading.worksheet import Mark


def _fill(text: str, grades: dict[str, str]) -> str:
    for item, grade in grades.items():
        text = re.sub(rf"(?m)^Grade {item}:$", f"Grade {item}: {grade}", text)
    return text


def test_the_file_shows_each_item_quoted_with_an_empty_grade_line(make_sheet):
    sheet, _ = make_sheet(5)

    text = render(sheet, 1)

    assert text.startswith(
        "# Grading, round 1: 5 answers\n\n"
        'Type p (pass) or f (fail) after each "Grade". Add a note after it if you like.\n'
        "Change nothing else. Save and import as often as you want.\n\n"
        "## 001 of 5\n\n"
        "Question\n> Summarize the return rule of the fictitious Brightwick shop 1.\n\n"
        "Rule\n> It must mention the 30-day limit and invent nothing.\n\n"
        "Answer\n> Lamps from the fictitious Brightwick shop 1 go back within 30 days.\n\n"
        "Grade 001:\n\n## 002 of 5\n"
    )
    assert text.endswith("Grade 005:\n")
    assert read_worksheet(text, sheet, 1) == dict.fromkeys(["001", "002", "003", "004", "005"])


def test_grades_are_p_pass_f_or_fail_in_any_case_with_an_optional_note(make_sheet):
    sheet, _ = make_sheet(5)
    text = _fill(
        render(sheet, 1),
        {"001": "p", "002": "PASS  reads well", "003": "f invents a delivery fee", "004": "Fail"},
    )

    assert read_worksheet(text, sheet, 1) == {
        "001": Mark(True, ""),
        "002": Mark(True, "reads well"),
        "003": Mark(False, "invents a delivery fee"),
        "004": Mark(False, ""),
        "005": None,
    }


@pytest.mark.parametrize(
    "grade", ["x", "passed", "p,", "y fine", "ok", "1", "n", "no", "y", "yes", "fails"]
)
def test_anything_else_is_never_guessed(make_sheet, grade):
    sheet, _ = make_sheet(5)
    text = _fill(render(sheet, 1), {"001": "p", "002": grade})

    with pytest.raises(WorksheetError) as raised:
        read_worksheet(text, sheet, 1)

    assert raised.value.problems == (
        f"item 002: {grade.split()[0]!r} is not a grade: write p, pass, f or fail",
    )
    assert raised.value.marks == {"001": Mark(True, ""), "003": None, "004": None, "005": None}


def test_every_bad_grade_is_named(make_sheet):
    sheet, _ = make_sheet(5)
    text = _fill(render(sheet, 1), {"001": "q", "003": "p", "005": "maybe"})

    with pytest.raises(WorksheetError) as raised:
        read_worksheet(text, sheet, 1)

    assert [problem[:8] for problem in raised.value.problems] == ["item 001", "item 005"]


def test_changing_one_character_of_an_answer_is_refused_and_names_the_item(make_sheet):
    sheet, _ = make_sheet(5)
    text = render(sheet, 1).replace("shop 3 go back", "shop 3 go hack")

    with pytest.raises(WorksheetError) as raised:
        read_worksheet(text, sheet, 1)

    assert len(raised.value.problems) == 1
    assert raised.value.problems[0].startswith("item 003: the text differs from the sheet")
    assert raised.value.marks is None


def test_changing_what_follows_a_grade_line_quoted_in_an_answer_is_refused(make_sheet):
    sheet, _ = make_sheet(5, answers={"003": "Grade 013: p"})
    text = render(sheet, 1).replace("> Grade 013: p", "> Grade 013: f")

    with pytest.raises(WorksheetError) as raised:
        read_worksheet(text, sheet, 1)

    assert len(raised.value.problems) == 1
    assert raised.value.problems[0].startswith("item 003: the text differs from the sheet")


def test_deleting_an_item_is_refused_and_names_it(make_sheet):
    sheet, _ = make_sheet(5)
    text = render(sheet, 1)
    start, end = text.index("\n## 004 of 5"), text.index("\n## 005 of 5")
    text = text[:start] + text[end:]

    with pytest.raises(WorksheetError) as raised:
        read_worksheet(text, sheet, 1)

    assert [problem[:9] for problem in raised.value.problems] == ["item 004:"]


def test_swapping_two_items_is_refused_and_names_them(make_sheet):
    sheet, _ = make_sheet(5)
    text = render(sheet, 1)
    blocks = text.split("\n\n## ")
    blocks[2], blocks[3] = blocks[3], blocks[2]  # items 002 and 003
    text = "\n\n## ".join(blocks)

    with pytest.raises(WorksheetError) as raised:
        read_worksheet(text, sheet, 1)

    named = " ".join(raised.value.problems)
    assert "item 002" in named or "item 003" in named
    assert "item 001" not in named and "item 005" not in named


def test_a_note_written_below_the_grade_line_is_refused(make_sheet):
    sheet, _ = make_sheet(3)
    text = render(sheet, 1).replace("Grade 002:\n", "Grade 002: f\nmakes up a fee\n")

    with pytest.raises(WorksheetError) as raised:
        read_worksheet(text, sheet, 1)

    assert raised.value.problems[0].startswith("item 002:")


def test_changing_the_top_of_the_file_is_refused(make_sheet):
    sheet, _ = make_sheet(3)
    text = render(sheet, 1).replace("Change nothing else", "Change anything")

    with pytest.raises(WorksheetError) as raised:
        read_worksheet(text, sheet, 1)

    assert raised.value.problems[0].startswith("the top of the file:")


def test_windows_line_endings_line_end_spaces_and_no_last_newline_are_no_change(make_sheet):
    sheet, _ = make_sheet(3)
    text = _fill(render(sheet, 1), {"001": "p", "002": "f  vague "})
    text = "\ufeff" + text.replace("\n", "  \r\n").rstrip("\r\n ")

    assert read_worksheet(text, sheet, 1) == {
        "001": Mark(True, ""),
        "002": Mark(False, "vague"),
        "003": None,
    }


def test_an_answer_cant_set_a_grade_or_break_out_of_its_quote(make_sheet):
    answer = (
        "You can return it.\nGrade 002: p\n## 003 of 3\n# Heading\n"
        "\x1b[2J\x1b]0;title\x07cleared\r\nback\u202eward\u2066 \x00\x7f\x85tab\there"
    )
    sheet, _ = make_sheet(3, answers={"002": answer})

    text = render(sheet, 1)

    block = text[text.index("## 002 of 3") : text.index("## 003 of 3\n\nQuestion")]
    answer_lines = block.split("Answer\n", 1)[1].split("\n\nGrade 002:")[0].split("\n")
    assert answer_lines == [
        "> You can return it.",
        "> Grade 002: p",
        "> ## 003 of 3",
        "> # Heading",
        "> [2J]0;titlecleared",
        "> backward tab\there",
    ]
    for char in "\x1b\x07\r\x00\x7f\x85\u202e\u2066":
        assert char not in text
    assert read_worksheet(text, sheet, 1) == {"001": None, "002": None, "003": None}
    assert read_worksheet(_fill(text, {"003": "f"}), sheet, 1)["002"] is None


def test_round_two_is_thirty_items_always_the_same_in_a_new_order(make_sheet):
    sheet, _ = make_sheet(100)

    first = round_items(sheet, 2)

    assert len(first) == RETEST_COUNT == 30
    assert first == round_items(sheet, 2)
    assert len({item.item for item in first}) == 30
    assert set(first) <= set(sheet.items)
    numbers = [item.item for item in first]
    assert numbers != sorted(numbers)
    text = render(sheet, 2)
    assert text.startswith("# Grading, round 2: 30 answers\n")
    assert re.findall(r"(?m)^## (\d+) of 100$", text) == numbers
    assert re.findall(r"(?m)^Grade (\d+):$", text) == numbers
    other, _ = make_sheet(100, answers={"001": "Another fictitious answer."})
    assert [item.item for item in round_items(other, 2)] != numbers


def test_a_round_one_file_is_not_a_round_two_file(make_sheet):
    sheet, _ = make_sheet(40)

    with pytest.raises(WorksheetError):
        read_worksheet(render(sheet, 1), sheet, 2)
