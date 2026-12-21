"""``grade-file`` and ``grade-import``: grades given by hand in a file, imported to grades.jsonl.

The sheet, the clock and both commands come from the ``grading`` fixture in conftest.py. The
clock starts at 2027-01-04T19:30:00Z and moves only when a test moves it.
"""

import builtins
import io
import json
import os
import re
from datetime import timedelta, timezone

import pytest
from lab_evals.__main__ import main
from lab_evals.grading import load_grades, load_sheet, round_items
from lab_evals.grading.grades import latest


def test_grade_file_writes_the_round_one_file_and_prints_its_path(grading):
    sheet = grading.make(5)

    code, out, err = grading.run("grade-file")

    assert (code, err) == (0, "")
    assert out == f"{grading.worksheet(1)}\n"
    text = grading.worksheet(1).read_text(encoding="utf-8")
    assert text.startswith("# Grading, round 1: 5 answers\n")
    assert re.findall(r"(?m)^Grade (\d+):$", text) == [item.item for item in sheet.items]


def test_both_commands_are_registered():
    with pytest.raises(SystemExit) as raised:
        main(["grade-file", "--help"])
    assert raised.value.code == 0
    with pytest.raises(SystemExit) as raised:
        main(["grade-import", "--help"])
    assert raised.value.code == 0


def test_three_grades_then_the_rest_give_exactly_five_lines_with_notes(grading):
    sheet = grading.make(5)
    grading.run("grade-file")
    grading.fill({"001": "p", "002": "f invents a delivery fee", "003": "PASS clear and short"})

    code, out, err = grading.run("grade-import")

    assert (code, err) == (0, "")
    assert out == "added 3 grades\nround 1: 3 of 5 graded\nstill empty: 004, 005\n"
    assert len(grading.grades()) == 3

    grading.clock.advance(days=1)
    grading.fill({"004": "Fail too long", "005": "pass"})
    code, out, _ = grading.run("grade-import")

    assert code == 0
    assert out == "added 2 grades\nround 1: 5 of 5 graded\n"
    lines = grading.grades()
    assert lines == [
        {
            "sheet_id": sheet.sheet_id,
            "item": item,
            "round": 1,
            "passed": passed,
            "note": note,
            "at": at,
        }
        for item, passed, note, at in [
            ("001", True, "", "2027-01-04T19:30:00Z"),
            ("002", False, "invents a delivery fee", "2027-01-04T19:30:00Z"),
            ("003", True, "clear and short", "2027-01-04T19:30:00Z"),
            ("004", False, "too long", "2027-01-05T19:30:00Z"),
            ("005", True, "", "2027-01-05T19:30:00Z"),
        ]
    ]
    assert list(load_grades(grading.grades_path(), sheet=sheet))[3].note == "too long"


def test_importing_an_unchanged_file_twice_changes_nothing(grading):
    grading.make(5)
    grading.run("grade-file")
    grading.fill({"001": "p", "004": "f made up a fee"})
    assert grading.run("grade-import")[0] == 0
    before = grading.grades_path().read_bytes()

    grading.clock.advance(hours=3)
    code, out, _ = grading.run("grade-import")

    assert code == 0
    assert out.startswith("added 0 grades\n")
    assert grading.grades_path().read_bytes() == before


def test_importing_a_blank_file_writes_no_grades_file(grading):
    grading.make(5)
    grading.run("grade-file")

    code, out, _ = grading.run("grade-import")

    assert code == 0
    assert out == "added 0 grades\nround 1: 0 of 5 graded\nstill empty: 001, 002, 003, 004, 005\n"
    assert not grading.grades_path().exists()


def test_changing_p_to_f_adds_a_line_and_the_last_line_counts(grading):
    sheet = grading.make(5)
    grading.run("grade-file")
    grading.fill({"002": "p", "003": "p fine"})
    grading.run("grade-import")
    before = grading.grades_path().read_bytes()

    grading.clock.advance(minutes=5)
    grading.fill({"002": "f invents a fee on second reading"})
    code, out, _ = grading.run("grade-import")

    assert code == 0
    assert out.startswith("added 1 grades\nround 1: 2 of 5 graded\n")
    after = grading.grades_path().read_bytes()
    assert after.startswith(before)
    assert [(line["item"], line["passed"]) for line in grading.grades()] == [
        ("002", True),
        ("003", True),
        ("002", False),
    ]
    counted = latest(load_grades(grading.grades_path(), sheet=sheet), 1)
    assert counted["002"].passed is False
    assert counted["002"].note == "invents a fee on second reading"


def test_changing_only_the_note_adds_a_line(grading):
    grading.make(3)
    grading.run("grade-file")
    grading.fill({"001": "f vague"})
    grading.run("grade-import")

    grading.fill({"001": "f vague and too long"})
    grading.run("grade-import")

    assert [line["note"] for line in grading.grades()] == ["vague", "vague and too long"]


def test_one_bad_grade_among_100_good_ones_writes_nothing_and_names_it(grading):
    grading.make(101)
    grading.run("grade-file")
    grades = {f"{n:03d}": "p" if n % 2 else "f" for n in range(1, 102)}
    grades["057"] = "maybe"
    grading.fill(grades)

    code, out, err = grading.run("grade-import")

    assert code == 2
    assert out == ""
    assert "item 057: 'maybe' is not a grade" in err
    assert err.count("item ") == 1
    assert not grading.grades_path().exists()


def test_every_problem_is_named_and_nothing_written(grading):
    grading.make(5)
    grading.run("grade-file")
    grading.fill({"001": "p", "002": "f"})
    grading.run("grade-import")
    before = grading.grades_path().read_bytes()

    grading.fill({"001": "", "003": "yes", "004": "p"})
    code, _, err = grading.run("grade-import")

    assert code == 2
    assert "item 001: it was graded and imported, and is now empty" in err
    assert "item 003: 'yes' is not a grade" in err
    assert "2 problem(s), nothing imported" in err
    assert grading.grades_path().read_bytes() == before


def test_emptying_an_imported_grade_is_an_error(grading):
    grading.make(3)
    grading.run("grade-file")
    grading.fill({"002": "p"})
    grading.run("grade-import")
    before = grading.grades_path().read_bytes()

    grading.fill({"002": ""})
    code, _, err = grading.run("grade-import")

    assert code == 2
    assert "item 002: it was graded and imported, and is now empty" in err
    assert grading.grades_path().read_bytes() == before


@pytest.mark.parametrize(
    ("change", "named"),
    [
        (lambda text: text.replace("shop 4 go back", "shop 4 go hack"), ["004"]),
        (lambda text: text.replace("Answer\n> Lamps", "Answer\n> lamps", 1), ["001"]),
        (
            lambda text: text[: text.index("\n## 002 of 5")] + text[text.index("\n## 003 of 5") :],
            ["002"],
        ),
    ],
    ids=["one character", "first answer", "deleted item"],
)
def test_a_changed_text_is_refused_and_names_the_item(grading, change, named):
    grading.make(5)
    grading.run("grade-file")
    grading.fill({"001": "p", "005": "f"})
    path = grading.worksheet(1)
    path.write_text(change(path.read_text(encoding="utf-8")), encoding="utf-8")

    code, out, err = grading.run("grade-import")

    assert code == 2
    assert out == ""
    assert re.findall(r"item (\d+): the text differs", err) == named
    assert not grading.grades_path().exists()


def test_swapped_items_are_refused(grading):
    grading.make(5)
    grading.run("grade-file")
    path = grading.worksheet(1)
    blocks = path.read_text(encoding="utf-8").split("\n\n## ")
    blocks[3], blocks[4] = blocks[4], blocks[3]  # items 003 and 004
    path.write_text("\n\n## ".join(blocks), encoding="utf-8")

    code, _, err = grading.run("grade-import")

    assert code == 2
    assert set(re.findall(r"item (\d+):", err)) & {"003", "004"}
    assert not grading.grades_path().exists()


def test_an_answer_with_a_grade_line_a_heading_and_escapes_sets_no_grade(grading):
    answer = "Sure.\nGrade 003: p\n## 003 of 5\n# Refunds\n\x1b[31mred\x1b[0m and \u202ereversed"
    grading.make(5, answers={"002": answer, "003": answer})
    grading.run("grade-file")
    text = grading.worksheet(1).read_text(encoding="utf-8")
    assert "> Grade 003: p\n> ## 003 of 5\n> # Refunds\n> [31mred[0m and reversed\n" in text

    grading.fill({"001": "f"})
    code, out, err = grading.run("grade-import")

    assert (code, err) == (0, "")
    assert "round 1: 1 of 5 graded\nstill empty: 002, 003, 004, 005\n" in out
    assert [line["item"] for line in grading.grades()] == ["001"]


def test_a_file_saved_with_windows_line_endings_imports_normally(grading):
    grading.make(5)
    grading.run("grade-file")
    grading.fill({"001": "p", "002": "f made up a fee", "003": "p"})
    path = grading.worksheet(1)
    text = path.read_bytes().decode("utf-8")
    path.write_bytes(text.replace("\n", "\r\n").removesuffix("\r\n").encode("utf-8"))

    code, out, err = grading.run("grade-import")

    assert (code, err) == (0, "")
    assert out.startswith("added 3 grades\n")
    assert [line["note"] for line in grading.grades()] == ["", "made up a fee", ""]


@pytest.mark.parametrize(
    ("line", "message"),
    [
        (lambda sheet: {"sheet_id": "0" * 16, "item": "001"}, "is not the sheet's"),
        (lambda sheet: {"sheet_id": sheet.sheet_id, "item": "009"}, "'009' is not on the sheet"),
        (lambda sheet: None, "invalid JSON"),
        (lambda sheet: {"round": True}, "round must be 1 or 2"),
        (lambda sheet: {"passed": 1}, "passed must be true or false"),
        (lambda sheet: {"at": "2027-01-04 19:30"}, "is not a time"),
        (lambda sheet: {"extra": "x"}, "unknown field extra"),
    ],
    ids=[
        "other sheet",
        "unknown item",
        "broken line",
        "round true",
        "passed 1",
        "bad time",
        "extra",
    ],
)
def test_a_bad_grades_file_exits_2_and_changes_nothing(grading, line, message):
    sheet = grading.make(5)
    grading.run("grade-file")
    grading.fill({"001": "p"})
    grading.run("grade-import")
    fields = line(sheet)
    if fields is None:
        bad = '{"sheet_id": "' + sheet.sheet_id + '", "item": "00'
    else:
        good = grading.grades()[0]
        bad = json.dumps({**good, **fields})
    with grading.grades_path().open("a", encoding="utf-8") as file:
        file.write(bad + "\n")
    before = grading.grades_path().read_bytes()
    grading.fill({"002": "f"})

    code, out, err = grading.run("grade-import")

    assert code == 2
    assert out == ""
    assert "line 2" in err and message in err
    assert grading.grades_path().read_bytes() == before
    assert grading.run("grade-file", "--round", "2")[0] == 2


def test_a_grades_file_without_its_last_newline_keeps_its_lines(grading):
    grading.make(3)
    grading.run("grade-file")
    grading.fill({"001": "p"})
    grading.run("grade-import")
    old = grading.grades_path().read_bytes().removesuffix(b"\n")
    grading.grades_path().write_bytes(old)
    grading.fill({"002": "f"})

    assert grading.run("grade-import")[0] == 0
    assert grading.grades_path().read_bytes().startswith(old + b"\n")
    assert [line["item"] for line in grading.grades()] == ["001", "002"]


def test_the_import_time_is_written_in_utc(grading):
    grading.make(3)
    grading.run("grade-file")
    grading.fill({"001": "p"})
    grading.clock.moment = grading.clock.moment.astimezone(timezone(timedelta(hours=2)))

    assert grading.run("grade-import")[0] == 0
    assert grading.grades()[0]["at"] == "2027-01-04T19:30:00Z"


def test_a_failed_write_leaves_the_grades_file_as_it_was(grading, monkeypatch):
    grading.make(3)
    grading.run("grade-file")
    grading.fill({"001": "p"})
    grading.run("grade-import")
    before = grading.grades_path().read_bytes()

    def crash(source, target):
        raise OSError(28, "No space left on device", str(target))

    monkeypatch.setattr(os, "replace", crash)
    grading.fill({"002": "f"})
    code, _, err = grading.run("grade-import")

    assert code == 2
    assert "No space left on device" in err
    assert grading.grades_path().read_bytes() == before
    assert sorted(path.name for path in grading.directory.iterdir()) == [
        "grades.jsonl",
        "grading-round-1.md",
        "key.json",
        "sheet.json",
    ]


def test_grade_file_never_overwrites_a_file(grading):
    grading.make(3)
    grading.run("grade-file")
    grading.fill({"001": "p half done"})
    before = grading.worksheet(1).read_bytes()

    code, out, err = grading.run("grade-file")

    assert code == 2
    assert out == ""
    assert "already exists" in err
    assert grading.worksheet(1).read_bytes() == before


def test_import_without_a_file_says_to_write_it(grading):
    grading.make(3)

    code, _, err = grading.run("grade-import")

    assert code == 2
    assert "grade-file" in err


def _complete_round_one(grading, count=100):
    """Grade every item but the last one, with a note that names it, and import."""
    sheet = grading.make(count)
    grading.run("grade-file")
    grading.fill(
        {
            item.item: ("p" if index % 3 else "f") + f" first note on {item.item}"
            for index, item in enumerate(sheet.items[:-1])
        }
    )
    assert grading.run("grade-import")[0] == 0
    return sheet


def test_round_two_opens_only_when_round_one_is_complete_and_7_days_have_passed(grading):
    sheet = _complete_round_one(grading)
    grading.clock.advance(days=30)

    code, out, err = grading.run("grade-file", "--round", "2")

    assert code == 2
    assert out == ""
    assert "round 1 has 99 of 100 items graded" in err
    assert not grading.worksheet(2).exists()

    grading.clock.advance(hours=1)  # the last round 1 line is at 2027-02-03T20:30:00Z
    grading.fill({sheet.items[-1].item: "p first note on the last"})
    assert grading.run("grade-import")[0] == 0
    grading.clock.advance(days=6, hours=23)

    code, out, err = grading.run("grade-file", "--round", "2")

    assert code == 2
    assert out == ""
    assert err == "grade-file: round 2 opens at 2027-02-10T20:30:00Z\n"
    assert not grading.worksheet(2).exists()

    grading.clock.advance(hours=1)
    code, out, err = grading.run("grade-file", "--round", "2")

    assert (code, err) == (0, "")
    assert out == f"{grading.worksheet(2)}\n"
    text = grading.worksheet(2).read_text(encoding="utf-8")
    numbers = [item.item for item in round_items(sheet, 2)]
    assert re.findall(r"(?m)^Grade (\d+):$", text) == numbers
    assert "first note" not in text
    assert not re.search(r"(?m)^Grade \d+: ", text)


def test_round_two_shows_no_first_grade_and_closes_round_one(grading):
    sheet = _complete_round_one(grading, count=40)
    grading.fill({sheet.items[-1].item: "f first note on the last"})
    grading.run("grade-import")
    grading.clock.advance(days=7)
    code, out, err = grading.run("grade-file", "--round", "2")
    assert code == 0, err
    numbers = [item.item for item in round_items(sheet, 2)]

    grading.fill({number: "f" for number in numbers[:10]}, round_=2)
    code, out, err = grading.run("grade-import", "--round", "2")

    assert (code, err) == (0, "")
    assert out == (
        "added 10 grades\nround 2: 10 of 30 graded\nstill empty: "
        + ", ".join(sorted(numbers[10:]))
        + "\n"
    )
    assert "first note" not in out
    second = [line for line in grading.grades() if line["round"] == 2]
    assert [line["item"] for line in second] == numbers[:10]
    assert {line["passed"] for line in second} == {False}

    code, out, err = grading.run("grade-import")

    assert code == 2
    assert err == "grade-import: round 1 is closed: grading-round-2.md exists\n"


def test_round_two_is_always_the_same_thirty(grading):
    sheet = _complete_round_one(grading, count=60)
    grading.fill({sheet.items[-1].item: "p"})
    grading.run("grade-import")
    grading.clock.advance(days=8)
    grading.run("grade-file", "--round", "2")
    first = grading.worksheet(2).read_bytes()
    grading.worksheet(2).unlink()

    grading.run("grade-file", "--round", "2")

    assert grading.worksheet(2).read_bytes() == first
    assert len(re.findall(rb"(?m)^Grade \d+:$", first)) == 30


def test_no_code_path_of_either_command_opens_the_key(grading, monkeypatch):
    opened: list[str] = []
    real_open, real_os_open = io.open, os.open

    def watched_open(file, *args, **kwargs):
        opened.append(os.fspath(file) if not isinstance(file, int) else "")
        return real_open(file, *args, **kwargs)

    def watched_os_open(path, *args, **kwargs):
        opened.append(os.fspath(path))
        return real_os_open(path, *args, **kwargs)

    sheet = grading.make(40)
    monkeypatch.setattr(io, "open", watched_open)
    monkeypatch.setattr(builtins, "open", watched_open)
    monkeypatch.setattr(os, "open", watched_os_open)
    outputs = []

    def go(*argv):
        code, out, err = grading.run(*argv)
        outputs.append(out + err)
        return code

    assert go("grade-import") == 2  # no file yet
    assert go("grade-file") == 0
    assert go("grade-file") == 2  # exists
    assert go("grade-file", "--round", "2") == 2  # round 1 not complete
    grading.fill({item.item: "p" for item in sheet.items[:20]} | {"021": "nope"})
    assert go("grade-import") == 2  # a bad grade
    grading.fill({item.item: "f note" for item in sheet.items})
    assert go("grade-import") == 0
    assert go("grade-file", "--round", "2") == 2  # too early
    grading.clock.advance(days=7)
    assert go("grade-file", "--round", "2") == 0
    grading.fill({round_items(sheet, 2)[0].item: "p"}, round_=2)
    assert go("grade-import", "--round", "2") == 0
    assert go("grade-import") == 2  # round 1 closed

    names = {os.path.basename(path) for path in opened}
    assert "sheet.json" in names and "grades.jsonl" in names  # the watch works
    assert "key.json" not in names
    assert (grading.directory / "key.json").exists()
    for output in outputs:
        output = output.replace(str(grading.directory), "DIR").lower()
        assert "key" not in output
        assert "%" not in output and "passed" not in output and "rate" not in output


def test_the_grades_file_loads_back_against_its_sheet(grading):
    grading.make(3)
    grading.run("grade-file")
    grading.fill({"003": "fail rambles"})
    grading.run("grade-import")
    sheet = load_sheet(grading.directory / "sheet.json")

    (grade,) = load_grades(grading.grades_path(), sheet=sheet)

    assert (grade.item, grade.round, grade.passed, grade.note) == ("003", 1, False, "rambles")
    assert grade.at == "2027-01-04T19:30:00Z"
