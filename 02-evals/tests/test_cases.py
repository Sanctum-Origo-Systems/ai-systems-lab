"""The questions: a bad line is refused with where it is, and the hash proves the same set."""

import json
import re
import unicodedata
from dataclasses import fields, replace
from pathlib import Path
from types import MappingProxyType

import pytest
from lab_evals.__main__ import main
from lab_evals.cases import (
    CASES_ROOT,
    COMPOSITION,
    CaseError,
    dataset_sha256,
    load_cases,
    load_file,
    write_cases,
)
from lab_evals.noise import make_twin
from lab_evals.scorers import load_scorers
from lab_evals.types import Case


class ValueScorer:
    """Takes ``expected`` of the form ``{"value": ...}`` only."""

    name = "json_match@1"

    def check_expected(self, expected):
        return None if set(expected) == {"value"} else "needs exactly the key value"

    async def score(self, case, answer):  # pragma: no cover - loading never scores
        raise NotImplementedError


SCORERS = {"json_match": ValueScorer()}
WORDS = ["kite", "lantern", "harbour", "violin", "glacier", "orchard", "comet", "meadow"]


def prompt(number: int) -> str:
    """A prompt that appears nowhere else, so a test can tell whether a problem quotes it."""
    return f"Question {number}: what colour is the {WORDS[number % len(WORDS)]} in the story?"


DROP = object()


def line(number: int = 1, split: str = "dev", kind: str = "extract", **changes) -> dict:
    """A valid line of category ``kind``, then ``changes``. A change to DROP leaves a field out."""
    raw = {
        "id": f"{kind}-{split}-{number:03d}",
        "category": kind,
        "prompt": prompt(number + (500 if split == "test" else 0)),
        "max_tokens": 200,
        "scorer": "judge" if kind == "open" else "json_match",
        "expected": {"rubric": "Names one colour."} if kind == "open" else {"value": number},
        "must_pass": False,
    }
    raw.update(changes)
    return {key: value for key, value in raw.items() if value is not DROP}


def put(root: Path, name: str, *lines: dict | str) -> Path:
    """Write ``lines`` to ``root/name``. A dict becomes one JSON line, a str is written as is."""
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join((json.dumps(item) if isinstance(item, dict) else item) + "\n" for item in lines),
        encoding="utf-8",
    )
    return path


def problems(root: Path, split: str = "dev", scorers=SCORERS) -> list[str]:
    """The problems of ``split``. Checks on the way that none of them quotes a prompt."""
    with pytest.raises(CaseError) as caught:
        load_cases(root, split, scorers)
    text = str(caught.value)
    for path in root.rglob("*.jsonl"):
        for prompt_text in re.findall(r"Question \d+: [^\"]+", path.read_text("utf-8", "replace")):
            assert prompt_text not in text
    found = [str(problem) for problem in caught.value.problems]
    assert len(found) == len(caught.value.problems)
    return found


def only(root: Path, split: str = "dev") -> str:
    found = problems(root, split)
    assert len(found) == 1, found
    return found[0]


# --- a good set ---


def test_a_valid_set_loads_sorted_by_id_with_the_split_from_the_directory(tmp_path):
    put(tmp_path, "dev/b.jsonl", line(3), line(1, kind="open"))
    put(tmp_path, "dev/a.jsonl", line(2, must_pass=True))
    put(tmp_path, "test/a.jsonl", line(1, split="test"))

    dev = load_cases(tmp_path, "dev", SCORERS)

    assert [case.id for case in dev] == ["extract-dev-002", "extract-dev-003", "open-dev-001"]
    assert {case.split for case in dev} == {"dev"}
    assert dev[0] == Case(split="dev", **line(2, must_pass=True))
    assert dev[0].must_pass is True
    assert [case.id for case in load_cases(tmp_path, "test", SCORERS)] == ["extract-test-001"]


def test_must_pass_may_be_left_out_and_is_then_false(tmp_path):
    put(tmp_path, "dev/a.jsonl", line(1, must_pass=DROP))

    assert load_cases(tmp_path, "dev", SCORERS)[0].must_pass is False


def test_a_missing_split_directory_holds_no_cases(tmp_path):
    put(tmp_path, "dev/a.jsonl", line(1))

    assert load_cases(tmp_path, "test", SCORERS) == ()


def test_a_missing_root_is_refused(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_cases(tmp_path / "nowhere", "dev", SCORERS)


def test_only_jsonl_files_are_read(tmp_path):
    put(tmp_path, "dev/a.jsonl", line(1))
    put(tmp_path, "dev/notes.txt", "not a question")

    assert len(load_cases(tmp_path, "dev", SCORERS)) == 1


def test_a_last_line_without_a_newline_is_read(tmp_path):
    (tmp_path / "dev").mkdir()
    (tmp_path / "dev/a.jsonl").write_text(json.dumps(line(1)) + "\n" + json.dumps(line(2)))

    assert len(load_cases(tmp_path, "dev", SCORERS)) == 2


@pytest.mark.parametrize("max_tokens", [1, 4096])
def test_max_tokens_at_its_limits_is_accepted(tmp_path, max_tokens):
    put(tmp_path, "dev/a.jsonl", line(1, max_tokens=max_tokens))

    assert load_cases(tmp_path, "dev", SCORERS)[0].max_tokens == max_tokens


def test_expected_may_hold_any_json_for_a_scorer_that_accepts_it(tmp_path):
    expected = {"value": {"total": 12.5, "items": [1, None, True, "ä"]}}
    put(tmp_path, "dev/a.jsonl", line(1, expected=expected))

    assert load_cases(tmp_path, "dev", SCORERS)[0].expected == expected


# --- one rule broken at a time ---


def test_a_split_field_is_an_unknown_field(tmp_path):
    put(tmp_path, "dev/a.jsonl", line(1) | {"split": "dev"})

    assert only(tmp_path) == 'dev/a.jsonl line 1 (extract-dev-001): unknown field "split"'


def test_an_unknown_field_is_refused(tmp_path):
    put(tmp_path, "dev/a.jsonl", line(1) | {"notes": "x"})

    assert only(tmp_path).endswith('unknown field "notes"')


@pytest.mark.parametrize("name", ["id", "category", "prompt", "max_tokens", "scorer", "expected"])
def test_every_field_but_must_pass_is_required(tmp_path, name):
    put(tmp_path, "dev/a.jsonl", line(1, **{name: DROP}))

    assert only(tmp_path).endswith(f"missing field {name}")


@pytest.mark.parametrize(
    ("name", "value", "wanted"),
    [
        ("id", 1, "a string"),
        ("category", "poetry", "one of extract, math, format, grounded, unanswerable, open"),
        ("category", ["extract"], "one of"),
        ("prompt", ["a", "b"], "a string"),
        ("max_tokens", "200", "an integer"),
        ("max_tokens", 200.0, "an integer"),
        ("max_tokens", True, "an integer"),
        ("scorer", None, "a string"),
        ("expected", [1], "an object"),
        ("must_pass", 0, "true or false"),
        ("must_pass", "false", "true or false"),
    ],
)
def test_a_wrong_json_type_is_refused(tmp_path, name, value, wanted):
    put(tmp_path, "dev/a.jsonl", line(1, **{name: value}))

    assert f"{name} must be {wanted}" in only(tmp_path)


def test_a_wrong_type_is_reported_without_an_id_when_the_id_is_not_a_string(tmp_path):
    put(tmp_path, "dev/a.jsonl", line(1, id=7))

    assert only(tmp_path) == "dev/a.jsonl line 1: id must be a string"


@pytest.mark.parametrize(
    ("original", "doubled", "key"),
    [
        ('"max_tokens": 200', '"max_tokens": 200, "max_tokens": 200', "max_tokens"),
        ('"value": 1', '"value": 1, "value": 2', "value"),
    ],
    ids=["top level", "inside expected"],
)
def test_a_duplicate_key_in_one_object_is_refused(tmp_path, original, doubled, key):
    raw = json.dumps(line(1))
    assert original in raw
    put(tmp_path, "dev/a.jsonl", raw.replace(original, doubled))

    assert only(tmp_path) == f'dev/a.jsonl line 1: duplicate key "{key}" in one object'


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_nan_and_infinity_are_refused(tmp_path, constant):
    put(tmp_path, "dev/a.jsonl", json.dumps(line(1)).replace('"value": 1', f'"value": {constant}'))

    assert only(tmp_path).endswith(f"{constant} is not allowed")


@pytest.mark.parametrize("literal", ["1e400", "-1e400", "1.5e999"])
def test_a_number_too_large_for_a_float_is_refused(tmp_path, literal):
    put(tmp_path, "dev/a.jsonl", json.dumps(line(1)).replace('"value": 1', f'"value": {literal}'))

    assert only(tmp_path).endswith("a number too large for a float is not allowed")


@pytest.mark.parametrize("blank", ["", "   ", "\t"])
def test_an_empty_line_is_refused(tmp_path, blank):
    put(tmp_path, "dev/a.jsonl", line(1), blank, line(2))

    assert only(tmp_path) == "dev/a.jsonl line 2: empty line"


def test_a_line_that_is_not_json_is_refused_without_quoting_it(tmp_path):
    put(tmp_path, "dev/a.jsonl", '{"id": "extract-dev-001", "prompt": "Question 9: secret')

    found = only(tmp_path)
    assert found.startswith("dev/a.jsonl line 1: invalid JSON")
    assert "secret" not in found


def test_a_line_that_is_not_an_object_is_refused(tmp_path):
    put(tmp_path, "dev/a.jsonl", "[1, 2]")

    assert only(tmp_path) == "dev/a.jsonl line 1: must be a JSON object"


def test_a_file_that_is_not_utf8_is_refused_at_the_bad_line(tmp_path):
    (tmp_path / "dev").mkdir()
    (tmp_path / "dev/a.jsonl").write_bytes(json.dumps(line(1)).encode() + b"\n\xff\n")

    assert only(tmp_path) == "dev/a.jsonl line 2: not UTF-8"


@pytest.mark.parametrize(
    "case_id", ["extract-dev-01", "extract-dev-0001", "extract_dev_001", "Extract-dev-001"]
)
def test_an_id_of_the_wrong_shape_is_refused(tmp_path, case_id):
    put(tmp_path, "dev/a.jsonl", line(1, id=case_id))

    assert only(tmp_path).endswith(
        "id must be <category>-<split>-<three digits>, then -noisy for a twin"
    )


def test_an_id_must_agree_with_the_category(tmp_path):
    put(tmp_path, "dev/a.jsonl", line(1, id="math-dev-001"))

    assert only(tmp_path).endswith("id names category math, not extract")


def test_an_id_must_agree_with_the_directory(tmp_path):
    put(tmp_path, "dev/a.jsonl", line(1, id="extract-test-001"))

    assert only(tmp_path).endswith("id names split test, but the file is in dev")


def test_an_id_twice_in_one_split_is_refused(tmp_path):
    put(tmp_path, "dev/a.jsonl", line(1))
    put(tmp_path, "dev/b.jsonl", line(1, prompt=prompt(2)))

    assert only(tmp_path) == (
        "dev/b.jsonl line 1 (extract-dev-001): id also on extract-dev-001 (dev/a.jsonl line 1)"
    )


@pytest.mark.parametrize("blank", ["", "  \n\t "])
def test_a_blank_prompt_is_refused(tmp_path, blank):
    put(tmp_path, "dev/a.jsonl", line(1, prompt=blank))

    assert only(tmp_path).endswith("prompt is blank")


@pytest.mark.parametrize("max_tokens", [0, -1, 4097])
def test_max_tokens_outside_the_limits_of_generate_is_refused(tmp_path, max_tokens):
    put(tmp_path, "dev/a.jsonl", line(1, max_tokens=max_tokens))

    assert only(tmp_path).endswith(f"max_tokens must be 1 to 4096, not {max_tokens}")


def test_an_unknown_scorer_is_refused(tmp_path):
    put(tmp_path, "dev/a.jsonl", line(1, scorer="regex"))

    assert only(tmp_path).endswith('unknown scorer "regex"')


def test_expected_must_suit_the_scorer(tmp_path):
    put(tmp_path, "dev/a.jsonl", line(1, expected={"total": 12}))

    assert only(tmp_path).endswith(
        "expected doesn't suit scorer json_match: needs exactly the key value"
    )


@pytest.mark.parametrize(
    "expected",
    [{}, {"rubric": ""}, {"rubric": " \n"}, {"rubric": 3}, {"rubric": "Polite.", "points": 2}],
)
def test_the_judge_needs_exactly_a_rubric_that_is_not_blank(tmp_path, expected):
    put(tmp_path, "dev/a.jsonl", line(1, kind="open", expected=expected))

    assert only(tmp_path).endswith('scorer judge needs expected {"rubric": "<not blank>"}')


def test_the_judge_needs_no_entry_in_scorers(tmp_path):
    put(tmp_path, "dev/a.jsonl", line(1, kind="open"))

    assert len(load_cases(tmp_path, "dev", {})) == 1


def test_category_open_must_use_the_judge(tmp_path):
    put(tmp_path, "dev/a.jsonl", line(1, kind="open", scorer="json_match", expected={"value": 1}))

    assert only(tmp_path).endswith("category open must use scorer judge")


def test_no_other_category_uses_the_judge(tmp_path):
    put(tmp_path, "dev/a.jsonl", line(1, scorer="judge", expected={"rubric": "Names a colour."}))

    assert only(tmp_path).endswith("only category open uses scorer judge")


def test_a_prompt_repeated_in_one_split_with_other_case_and_spacing_is_refused(tmp_path):
    put(tmp_path, "dev/a.jsonl", line(1, prompt="Which colour is the KITE?"))
    put(tmp_path, "dev/b.jsonl", line(2, prompt="  which colour\tis the\n kite? "))

    assert only(tmp_path) == (
        "dev/b.jsonl line 1 (extract-dev-002): same prompt as extract-dev-001 (dev/a.jsonl line 1)"
    )


def test_prompts_are_compared_after_unicode_nfc(tmp_path):
    composed = "Is the café open?"
    decomposed = unicodedata.normalize("NFD", composed)
    assert composed != decomposed
    put(tmp_path, "dev/a.jsonl", line(1, prompt=composed), line(2, prompt=decomposed))

    assert only(tmp_path).endswith("same prompt as extract-dev-001 (dev/a.jsonl line 1)")


def test_a_prompt_in_both_splits_is_refused_by_either(tmp_path):
    put(tmp_path, "dev/a.jsonl", line(4, prompt="Which colour is the kite?"))
    put(tmp_path, "test/a.jsonl", line(9, split="test", prompt="WHICH  colour is\nthe kite?"))

    assert only(tmp_path, "test") == (
        "test/a.jsonl line 1 (extract-test-009): "
        "same prompt as dev case extract-dev-004 (dev/a.jsonl line 1)"
    )
    assert only(tmp_path, "dev") == (
        "dev/a.jsonl line 1 (extract-dev-004): "
        "same prompt as test case extract-test-009 (test/a.jsonl line 1)"
    )


def test_one_file_with_three_problems_reports_all_three(tmp_path):
    put(
        tmp_path,
        "dev/a.jsonl",
        line(1, max_tokens=0),
        line(2),
        "not json",
        line(3, scorer="regex"),
    )

    assert problems(tmp_path) == [
        "dev/a.jsonl line 1 (extract-dev-001): max_tokens must be 1 to 4096, not 0",
        "dev/a.jsonl line 3: invalid JSON: Expecting value at column 1",
        'dev/a.jsonl line 4 (extract-dev-003): unknown scorer "regex"',
    ]


def test_problems_carry_the_file_the_line_and_the_id(tmp_path):
    put(tmp_path, "dev/a.jsonl", line(1), line(2, max_tokens=0))

    with pytest.raises(CaseError) as caught:
        load_cases(tmp_path, "dev", SCORERS)

    (problem,) = caught.value.problems
    assert (problem.file, problem.line, problem.case_id) == ("dev/a.jsonl", 2, "extract-dev-002")
    assert isinstance(caught.value, ValueError)


def test_problems_in_the_other_split_do_not_block_this_one(tmp_path):
    put(tmp_path, "dev/a.jsonl", line(1, max_tokens=0))
    put(tmp_path, "test/a.jsonl", line(1, split="test"))

    assert len(load_cases(tmp_path, "test", SCORERS)) == 1


# --- the hash ---


def test_the_hash_ignores_files_line_order_and_key_order(tmp_path):
    one, two = tmp_path / "one", tmp_path / "two"
    lines = [line(1), line(2, kind="open"), line(3, must_pass=True)]
    put(one, "dev/all.jsonl", *lines)
    put(two, "dev/x.jsonl", dict(reversed(lines[2].items())))
    put(two, "dev/y.jsonl", dict(reversed(lines[1].items())), dict(sorted(lines[0].items())))

    assert dataset_sha256(load_cases(one, "dev", SCORERS)) == dataset_sha256(
        load_cases(two, "dev", SCORERS)
    )


def test_the_hash_ignores_the_order_of_its_argument_and_the_mapping_type(tmp_path):
    put(tmp_path, "dev/a.jsonl", line(1, expected={"value": {"b": 1, "a": 2}}), line(2))
    cases = load_cases(tmp_path, "dev", SCORERS)
    proxied = (replace(cases[0], expected=MappingProxyType(dict(cases[0].expected))), cases[1])

    assert dataset_sha256(cases) == dataset_sha256(reversed(proxied))
    assert re.fullmatch(r"[0-9a-f]{64}", dataset_sha256(cases))


def test_the_hash_ignores_the_key_order_inside_expected(tmp_path):
    one, two = tmp_path / "one", tmp_path / "two"
    put(one, "dev/a.jsonl", line(1, expected={"value": {"b": 1, "a": {"y": 2, "x": 3}}}))
    put(two, "dev/a.jsonl", line(1, expected={"value": {"a": {"x": 3, "y": 2}, "b": 1}}))

    assert dataset_sha256(load_cases(one, "dev", SCORERS)) == dataset_sha256(
        load_cases(two, "dev", SCORERS)
    )


def test_changing_one_number_inside_expected_changes_the_hash(tmp_path):
    put(tmp_path / "one", "dev/a.jsonl", line(1, expected={"value": {"total": 12}}))
    put(tmp_path / "two", "dev/a.jsonl", line(1, expected={"value": {"total": 13}}))

    assert dataset_sha256(load_cases(tmp_path / "one", "dev", SCORERS)) != dataset_sha256(
        load_cases(tmp_path / "two", "dev", SCORERS)
    )


@pytest.mark.parametrize("name", [field.name for field in fields(Case)])
def test_changing_any_field_changes_the_hash(name):
    case = Case(split="dev", **line(1))
    other = {
        "id": "extract-dev-002",
        "category": "math",
        "split": "test",
        "prompt": "Another question?",
        "max_tokens": 201,
        "scorer": "other",
        "expected": {"value": 2},
        "must_pass": True,
        "twin": "extract-dev-009",
    }[name]

    assert dataset_sha256([case]) != dataset_sha256([replace(case, **{name: other})])


# --- writing ---


def test_write_then_load_gives_equal_cases(tmp_path):
    put(tmp_path / "src", "dev/a.jsonl", line(2, must_pass=True), line(1, kind="open"))
    put(tmp_path / "src", "dev/b.jsonl", line(3, expected={"value": {"name": "Größe 🪁"}}))
    cases = load_cases(tmp_path / "src", "dev", SCORERS)

    write_cases(tmp_path / "out/dev/all.jsonl", reversed(cases))

    assert load_cases(tmp_path / "out", "dev", SCORERS) == cases


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\u0085", "\x0b", "\x0c", "\x1c"])
def test_only_a_newline_ends_a_line(tmp_path, separator):
    # str.splitlines() would also split at these. json.dumps writes the first three unescaped.
    cases = load_cases(put(tmp_path / "src", "dev/a.jsonl", line(1)).parents[1], "dev", SCORERS)
    odd = replace(cases[0], prompt=f"Question 1:{separator}what is the kite?")

    write_cases(
        tmp_path / "out/dev/a.jsonl", [odd, replace(odd, id="extract-dev-002", prompt="Q2?")]
    )

    assert load_cases(tmp_path / "out", "dev", SCORERS) == (
        odd,
        replace(odd, id="extract-dev-002", prompt="Q2?"),
    )


def test_a_problem_after_a_line_with_u2028_names_the_right_line(tmp_path):
    raw = json.dumps(line(1, prompt="Question 1:\u2028two parts"), ensure_ascii=False)
    assert "\u2028" in raw  # written as the character itself, as write_cases does
    put(tmp_path, "dev/a.jsonl", raw, line(2, max_tokens=0))

    assert only(tmp_path) == (
        "dev/a.jsonl line 2 (extract-dev-002): max_tokens must be 1 to 4096, not 0"
    )


def test_write_sorts_by_id_leaves_out_the_split_and_ends_in_one_newline(tmp_path):
    second = Case(split="test", **line(2, split="test"))
    first = replace(second, id="extract-test-001", prompt="P?", expected={"value": "ä"})
    path = tmp_path / "test/a.jsonl"

    write_cases(path, [second, first])

    text = path.read_text("utf-8")
    assert text.endswith("}\n") and not text.endswith("\n\n")
    lines = text.splitlines()
    assert [json.loads(item)["id"] for item in lines] == ["extract-test-001", "extract-test-002"]
    assert lines[0] == (
        '{"id": "extract-test-001", "category": "extract", "prompt": "P?", "max_tokens": 200, '
        '"scorer": "json_match", "expected": {"value": "ä"}, "must_pass": false}'
    )


def test_write_replaces_a_file_in_one_step_and_leaves_it_alone_on_failure(tmp_path):
    path = put(tmp_path, "dev/a.jsonl", line(1))
    before = path.read_bytes()
    bad = Case(split="dev", **line(2, expected={"value": float("nan")}))

    with pytest.raises(ValueError):
        write_cases(path, [bad])

    assert path.read_bytes() == before
    assert sorted(item.name for item in path.parent.iterdir()) == ["a.jsonl"]
    write_cases(path, [Case(split="dev", **line(2))])
    assert [case.id for case in load_cases(tmp_path, "dev", SCORERS)] == ["extract-dev-002"]


def test_write_refuses_mixed_splits_and_repeated_ids(tmp_path):
    case = Case(split="dev", **line(1))

    with pytest.raises(ValueError, match="one split"):
        write_cases(tmp_path / "a.jsonl", [case, replace(case, split="test")])
    with pytest.raises(ValueError, match="extract-dev-001"):
        write_cases(tmp_path / "a.jsonl", [case, case])
    assert not (tmp_path / "a.jsonl").exists()


# --- the composition and check-cases ---


def test_the_composition_is_the_agreed_one():
    assert COMPOSITION == {
        "test": {
            "extract": 80,
            "math": 80,
            "format": 60,
            "grounded": 50,
            "unanswerable": 30,
            "open": 100,
        },
        "dev": {
            "extract": 20,
            "math": 20,
            "format": 15,
            "grounded": 12,
            "unanswerable": 8,
            "open": 25,
        },
    }
    assert sum(COMPOSITION["test"].values()) == 400
    assert sum(COMPOSITION["dev"].values()) == 100


@pytest.fixture
def judged_set(tmp_path):
    """A valid but incomplete set that needs no scorer in code: open questions only."""
    put(tmp_path, "dev/open.jsonl", line(1, kind="open"), line(2, kind="open"))
    put(tmp_path, "test/open.jsonl", line(1, split="test", kind="open"))
    return tmp_path


def test_check_cases_returns_0_on_an_incomplete_valid_set(judged_set, capsys):
    assert main(["check-cases", "--root", str(judged_set)]) == 0

    out, err = capsys.readouterr()
    assert err == ""
    assert re.search(r"^dev\s+open\s+2\s+0\s+25$", out, re.MULTILINE)
    assert re.search(r"^test\s+open\s+1\s+0\s+100$", out, re.MULTILINE)
    assert re.search(r"^test\s+extract\s+0\s+0\s+80$", out, re.MULTILINE)
    for split in ("dev", "test"):
        cases = load_cases(judged_set, split, {})
        assert f"{split} dataset_sha256 {dataset_sha256(cases)}\n" in out


def test_check_cases_complete_returns_1_and_names_each_short_category(judged_set, capsys):
    assert main(["check-cases", "--root", str(judged_set), "--complete"]) == 1

    err = capsys.readouterr().err
    held = {("dev", "open"): 2, ("test", "open"): 1}
    for split, wanted in COMPOSITION.items():
        for category, count in wanted.items():
            has = held.get((split, category), 0)
            assert f"{split}: category {category} has {has} clean cases, not {count}" in err
    for (split, category), has in held.items():
        assert (
            f"{split}: category {category} has 0 noisy twins, not one per clean case ({has})" in err
        )
    assert "14 problem(s):" in err


@pytest.mark.parametrize(
    ("dev_open", "result"), [(2, 0), (3, 1), (1, 1)], ids=["exact", "one short", "one over"]
)
def test_check_cases_complete_wants_exactly_the_composition(
    judged_set, capsys, monkeypatch, dev_open, result
):
    with_twins(judged_set)
    composition = {split: dict.fromkeys(wanted, 0) for split, wanted in COMPOSITION.items()}
    composition["dev"]["open"] = dev_open
    composition["test"]["open"] = 1
    monkeypatch.setattr("lab_evals.commands.check_cases.COMPOSITION", composition)

    assert main(["check-cases", "--root", str(judged_set), "--complete"]) == result
    if result:
        assert f"dev: category open has 2 clean cases, not {dev_open}" in capsys.readouterr().err


def test_check_cases_complete_wants_a_twin_for_every_clean_question(
    judged_set, capsys, monkeypatch
):
    with_twins(judged_set)
    (judged_set / "dev/open-noisy.jsonl").write_text(
        (judged_set / "dev/open-noisy.jsonl").read_text().splitlines()[0] + "\n"
    )
    composition = {split: dict.fromkeys(wanted, 0) for split, wanted in COMPOSITION.items()}
    composition["dev"]["open"] = 2
    composition["test"]["open"] = 1
    monkeypatch.setattr("lab_evals.commands.check_cases.COMPOSITION", composition)

    assert main(["check-cases", "--root", str(judged_set), "--complete"]) == 1
    err = capsys.readouterr().err
    assert "dev: category open has 1 noisy twins, not one per clean case (2)" in err
    assert "1 problem(s):" in err


def with_twins(root: Path) -> None:
    """Add the noisy twin of every question under ``root``, as generate-cases would."""
    for split, seed in (("dev", 1), ("test", 2)):
        for path in sorted((root / split).glob("*.jsonl")):
            twins = [make_twin(case, seed) for case in load_file(path, split, {})]
            write_cases(root / split / f"{path.stem}-noisy.jsonl", twins)


def test_check_cases_returns_1_with_every_problem_listed(judged_set, capsys):
    put(
        judged_set,
        "dev/bad.jsonl",
        line(3, kind="open", max_tokens=0),
        "",
        line(4, kind="open") | {"x": 1},
    )

    assert main(["check-cases", "--root", str(judged_set)]) == 1

    err = capsys.readouterr().err
    assert "3 problem(s):" in err
    assert "dev/bad.jsonl line 1 (open-dev-003): max_tokens must be 1 to 4096, not 0" in err
    assert "dev/bad.jsonl line 2: empty line" in err
    assert 'dev/bad.jsonl line 3 (open-dev-004): unknown field "x"' in err


def test_check_cases_refuses_a_root_that_is_not_a_directory(tmp_path, capsys):
    assert main(["check-cases", "--root", str(tmp_path / "nowhere")]) == 1
    assert "is not a directory" in capsys.readouterr().err


def test_the_repositorys_own_cases_have_no_problem(capsys):
    assert CASES_ROOT == Path(__file__).resolve().parents[1] / "cases"
    scorers = load_scorers()
    for split in ("dev", "test"):
        load_cases(CASES_ROOT, split, scorers)

    assert main(["check-cases"]) == 0


def test_every_open_question_in_the_repository_has_1024_tokens():
    # At 512, half of a 9B model's open answers were cut off and failed on length alone.
    scorers = load_scorers()
    for split in ("dev", "test"):
        open_cases = [c for c in load_cases(CASES_ROOT, split, scorers) if c.category == "open"]
        assert open_cases
        assert {case.max_tokens for case in open_cases} == {2048}
