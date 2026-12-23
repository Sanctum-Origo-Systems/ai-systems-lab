"""``grade-sheet``: a fair, blind draw of open answers for a person to grade by hand.

The questions and the runs are made up here and written to a temporary directory, so no test
needs a model or the workstream's own questions.
"""

import json
import random
from collections import Counter
from dataclasses import replace

import pytest
from lab_evals.__main__ import main
from lab_evals.cases import dataset_sha256, write_cases
from lab_evals.grading import (
    SheetError,
    draw_sheet,
    load_key,
    load_sheet,
    parse_exclude,
)
from lab_evals.runfile import run_to_json
from lab_evals.types import JUDGE, Answer, Case, Run, RunInfo

SETUPS = {
    "alpha": {"model": "example/alpha-model", "model_revision": "rev-a1", "quantization": "q8"},
    "beta": {"model": "example/beta-model", "model_revision": "rev-b2", "quantization": "q4"},
    "gamma": {"model": "example/alpha-model", "model_revision": "rev-a1", "quantization": "q8"},
}
"""gamma differs from alpha only in its sampling, which makes it another setup."""

SAMPLING = {"alpha": {"temperature": "0"}, "beta": {"temperature": "0"}, "gamma": {"top_p": "9"}}
DAY = {"alpha": 1, "beta": 2, "gamma": 3}


def open_case(split: str, number: int) -> Case:
    offset = 0 if split == "dev" else 500
    return Case(
        id=f"open-{split}-{number:03d}",
        category="open",
        split=split,
        prompt=f"Fictitious harbour {number + offset}: describe its lantern walk.",
        max_tokens=200,
        scorer=JUDGE,
        expected={"rubric": f"Mentions the lanterns of harbour {number + offset}."},
    )


def closed_case(split: str, number: int) -> Case:
    offset = 0 if split == "dev" else 500
    return Case(
        id=f"extract-{split}-{number:03d}",
        category="extract",
        split=split,
        prompt=f"Fictitious ferry note {number + offset}: on which day does it sail?",
        max_tokens=20,
        scorer="text_match",
        expected={"accept": ["Tuesday"]},
    )


def make_cases(dev_open: int = 25, test_open: int = 100, closed: int = 5):
    return {
        split: tuple(
            [open_case(split, n) for n in range(1, opened + 1)]
            + [closed_case(split, n) for n in range(1, closed + 1)]
        )
        for split, opened in (("dev", dev_open), ("test", test_open))
    }


def run_id(label: str, split: str) -> str:
    return f"2026120{DAY[label]}T090000Z-{label}-{split}"


def make_run(label: str, split: str, cases, *, failed=frozenset(), samples: int = 1) -> Run:
    """A run of setup ``label`` that answered every case; ids in ``failed`` got a 503."""
    answers = tuple(
        Answer(case_id=case.id, sample=sample, status="503", text="", output_tokens=0)
        if case.id in failed
        else Answer(
            case_id=case.id,
            sample=sample,
            status="ok",
            text=f"Reply {DAY[label]}.{sample} about {case.prompt[:30]}",
            output_tokens=9,
        )
        for case in cases
        for sample in range(samples)
    )
    info = RunInfo(
        run_id=run_id(label, split),
        started_at="2026-12-01T09:00:00Z",
        split=split,
        dataset_sha256=dataset_sha256(cases),
        sampling=SAMPLING[label],
        engine="vllm",
        engine_version="1.0",
        samples=samples,
        commit="abc1234",
        settings={"backend": "vllm"},
        **SETUPS[label],
    )
    return Run(info=info, answers=answers, scores=())


def make_runs(labels, cases, *, failed=frozenset(), splits=("dev", "test")):
    return [
        make_run(label, split, cases[split], failed=failed) for label in labels for split in splits
    ]


def label_of(entry_run_id: str) -> str:
    return entry_run_id.split("-")[1]


def split_of(entry_run_id: str) -> str:
    return entry_run_id.rsplit("-", 1)[1]


@pytest.fixture
def cli(tmp_path, capsys):
    """``cli(runs, cases, *args)``: write them, run grade-sheet into out/, return (code, err)."""

    def go(runs, cases, *args, out=None):
        root = tmp_path / "cases"
        if not root.exists():
            for split, split_cases in cases.items():
                write_cases(root / split / "cases.jsonl", split_cases)
        argv = ["grade-sheet"]
        for run in runs:
            path = tmp_path / "runs" / f"{run.info.run_id}.json"
            path.parent.mkdir(exist_ok=True)
            path.write_text(run_to_json(run), encoding="utf-8")
            argv += ["--run", str(path)]
        argv += ["--out", str(out or tmp_path / "out"), "--cases", str(root), *args]
        code = main(argv)
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    return go


def test_two_setups_give_fifty_each_on_one_hundred_questions_from_both_splits():
    cases = make_cases()
    sheet, key = draw_sheet(
        make_runs(["alpha", "beta"], cases), cases, count=100, rng=random.Random(0)
    )

    assert len(sheet.items) == len(key.items) == 100
    assert Counter(label_of(entry.run_id) for entry in key.items.values()) == {
        "alpha": 50,
        "beta": 50,
    }
    assert len({entry.case_id for entry in key.items.values()}) == 100
    for label in ("alpha", "beta"):
        splits = Counter(
            split_of(entry.run_id)
            for entry in key.items.values()
            if label_of(entry.run_id) == label
        )
        # In proportion to what is left: 25 of 125 open questions are in dev.
        assert splits["dev"] > 0 and splits["test"] > 0
    assert {entry.case_id.split("-")[1] for entry in key.items.values()} == {"dev", "test"}


def test_a_split_whose_proportional_share_rounds_to_zero_still_gives_one():
    # 2 dev and 98 test open questions, 10 items: by proportion dev would get 0.2 per setup.
    cases = make_cases(dev_open=2, test_open=98)
    _, key = draw_sheet(make_runs(["alpha", "beta"], cases), cases, count=10, rng=random.Random(0))

    for label in ("alpha", "beta"):
        splits = Counter(
            split_of(entry.run_id)
            for entry in key.items.values()
            if label_of(entry.run_id) == label
        )
        assert splits == {"dev": 1, "test": 4}


def test_three_setups_share_34_33_33():
    cases = make_cases()
    _, key = draw_sheet(
        make_runs(["alpha", "beta", "gamma"], cases), cases, count=100, rng=random.Random(3)
    )

    assert Counter(label_of(entry.run_id) for entry in key.items.values()) == {
        "alpha": 34,
        "beta": 33,
        "gamma": 33,
    }
    assert len({entry.case_id for entry in key.items.values()}) == 100


def test_each_item_is_the_answer_prompt_and_rubric_the_key_points_to():
    cases = make_cases()
    runs = make_runs(["alpha", "beta"], cases)
    sheet, key = draw_sheet(runs, cases, count=20, rng=random.Random(5))
    by_id = {case.id: case for split in cases.values() for case in split}
    answers = {
        (run.info.run_id, answer.case_id, answer.sample): answer.text
        for run in runs
        for answer in run.answers
    }

    assert [item.item for item in sheet.items] == [f"{n:03d}" for n in range(1, 21)]
    for item in sheet.items:
        entry = key.items[item.item]
        assert item.prompt == by_id[entry.case_id].prompt
        assert item.rubric == by_id[entry.case_id].expected["rubric"]
        assert item.answer == answers[(entry.run_id, entry.case_id, entry.sample)]


def test_the_order_says_nothing_about_the_setup():
    cases = make_cases()
    _, key = draw_sheet(make_runs(["alpha", "beta"], cases), cases, count=100, rng=random.Random(0))
    labels = [label_of(entry.run_id) for entry in key.items.values()]

    assert labels != sorted(labels) and labels != sorted(labels, reverse=True)
    assert Counter(labels[:50])["alpha"] < 50


def test_the_sheet_names_no_model_run_case_split_or_setup(cli, tmp_path):
    cases = make_cases()
    runs = make_runs(["alpha", "beta", "gamma"], cases)

    code, _, err = cli(runs, cases)

    assert code == 0, err
    text = (tmp_path / "out" / "sheet.json").read_text(encoding="utf-8")
    forbidden = {"dev", "test", "vllm"}
    for run in runs:
        forbidden |= {run.info.run_id, run.info.model, run.info.model_revision}
        forbidden |= {run.info.quantization, run.info.commit, run.info.started_at}
    forbidden |= {case.id for split in cases.values() for case in split}
    for word in sorted(forbidden):
        assert word not in text, word
    raw = json.loads(text)
    assert set(raw) == {"schema", "sheet_id", "items"}
    assert all(set(item) == {"item", "prompt", "rubric", "answer"} for item in raw["items"])


def test_an_answer_that_names_a_model_stays_as_it_is():
    cases = make_cases(dev_open=2, test_open=2, closed=0)
    runs = make_runs(["alpha", "beta"], cases)
    runs = [
        replace(
            run,
            answers=tuple(
                replace(answer, text="I am example/alpha-model.") for answer in run.answers
            ),
        )
        for run in runs
    ]
    sheet, _ = draw_sheet(runs, cases, count=4, rng=random.Random(0))

    assert {item.answer for item in sheet.items} == {"I am example/alpha-model."}


def test_failed_code_graded_and_excluded_never_drawn_over_200_seeds():
    cases = make_cases(dev_open=25, test_open=40, closed=10)
    failed_alpha = {f"open-test-{n:03d}" for n in range(1, 11)}
    failed_beta = {f"open-dev-{n:03d}" for n in range(1, 6)} | {"open-test-040"}
    runs = [
        *make_runs(["alpha"], cases, failed=failed_alpha),
        *make_runs(["beta"], cases, failed=failed_beta),
    ]
    excluded = {f"open-dev-{n:03d}" for n in range(10, 20)} | {"open-test-020"}
    ok = {
        (run.info.run_id, answer.case_id, answer.sample)
        for run in runs
        for answer in run.answers
        if answer.status == "ok"
    }

    for seed in range(200):
        _, key = draw_sheet(runs, cases, count=30, rng=random.Random(seed), exclude=excluded)
        drawn = [entry.case_id for entry in key.items.values()]
        assert len(set(drawn)) == 30
        assert all(case_id.startswith("open-") for case_id in drawn)
        assert not set(drawn) & excluded
        for entry in key.items.values():
            assert (entry.run_id, entry.case_id, entry.sample) in ok


def _cut_off(run: Run, case_ids) -> Run:
    """run with the answers to case_ids cut off at their limit, mid-sentence."""
    answers = tuple(
        replace(answer, text=answer.text + ", and then the", finish_reason="length")
        if answer.case_id in case_ids
        else answer
        for answer in run.answers
    )
    return replace(run, answers=answers)


def test_cut_off_answers_are_never_drawn_over_200_seeds():
    cases = make_cases(dev_open=25, test_open=40, closed=10)
    cut_alpha = {f"open-test-{n:03d}" for n in range(1, 11)} | {"open-dev-001"}
    cut_beta = {f"open-dev-{n:03d}" for n in range(2, 7)} | {"open-test-040"}
    runs = [
        *(_cut_off(run, cut_alpha) for run in make_runs(["alpha"], cases)),
        *(_cut_off(run, cut_beta) for run in make_runs(["beta"], cases)),
    ]
    cut = {
        (run.info.run_id, answer.case_id, answer.sample)
        for run in runs
        for answer in run.answers
        if answer.cut_off
    }
    assert len(cut) == len(cut_alpha) + len(cut_beta)

    for seed in range(200):
        _, key = draw_sheet(runs, cases, count=30, rng=random.Random(seed))
        for entry in key.items.values():
            assert (entry.run_id, entry.case_id, entry.sample) not in cut


def test_a_setup_whose_open_answers_were_all_cut_off_can_give_none():
    cases = make_cases(dev_open=3, test_open=3, closed=1)
    every_open = {case.id for split in cases.values() for case in split if case.scorer == JUDGE}
    runs = [
        *(_cut_off(run, every_open) for run in make_runs(["alpha"], cases)),
        *make_runs(["beta"], cases),
    ]
    with pytest.raises(SheetError, match="alpha.* could give 0"):
        draw_sheet(runs, cases, count=4, rng=random.Random(0))


def test_several_samples_are_drawn_from_but_a_question_still_once():
    cases = make_cases(dev_open=5, test_open=5, closed=0)
    runs = [
        make_run(label, split, cases[split], samples=3)
        for label in ("alpha", "beta")
        for split in ("dev", "test")
    ]
    _, key = draw_sheet(runs, cases, count=10, rng=random.Random(1))

    assert len({entry.case_id for entry in key.items.values()}) == 10
    assert {entry.sample for entry in key.items.values()} <= {0, 1, 2}


def test_same_seed_gives_the_same_bytes_and_another_seed_another_sheet(cli, tmp_path):
    cases = make_cases()
    runs = make_runs(["alpha", "beta"], cases)

    assert cli(runs, cases, "--seed", "7", out=tmp_path / "a")[0] == 0
    assert cli(runs, cases, "--seed", "7", out=tmp_path / "b")[0] == 0
    assert cli(runs, cases, "--seed", "8", out=tmp_path / "c")[0] == 0

    for name in ("sheet.json", "key.json"):
        assert (tmp_path / "a" / name).read_bytes() == (tmp_path / "b" / name).read_bytes()
        assert (tmp_path / "a" / name).read_bytes() != (tmp_path / "c" / name).read_bytes()


def test_the_command_writes_a_sheet_and_key_that_load_back(cli, tmp_path):
    cases = make_cases()
    code, out, _ = cli(make_runs(["alpha", "beta"], cases), cases, "--count", "12")

    assert code == 0
    sheet_path, key_path = tmp_path / "out" / "sheet.json", tmp_path / "out" / "key.json"
    assert out == f"{sheet_path}\n{key_path}\n"
    sheet = load_sheet(sheet_path)
    key = load_key(key_path, sheet=sheet)
    assert len(sheet.items) == 12
    assert key.sheet_id == sheet.sheet_id
    assert list(key.items) == [item.item for item in sheet.items]
    raw = json.loads(key_path.read_text(encoding="utf-8"))
    assert raw["schema"] == 1
    assert set(raw["items"]["001"]) == {"run_id", "case_id", "sample"}


def test_exclude_file_skips_blank_and_comment_lines():
    text = "# used for the judge's instructions\n\nopen-dev-001\n  open-dev-002  \n#open-dev-003\n"

    assert parse_exclude(text) == ("open-dev-001", "open-dev-002")


def test_the_exclude_file_is_used_by_the_command(cli, tmp_path):
    cases = make_cases(dev_open=3, test_open=3, closed=0)
    exclude = tmp_path / "exclude.txt"
    exclude.write_text("# tuning\nopen-dev-001\n\nopen-test-003\n", encoding="utf-8")

    code, _, err = cli(
        make_runs(["alpha", "beta"], cases), cases, "--count", "4", "--exclude", str(exclude)
    )

    assert code == 0, err
    key = load_key(tmp_path / "out" / "key.json")
    assert {entry.case_id for entry in key.items.values()} == {
        "open-dev-002",
        "open-dev-003",
        "open-test-001",
        "open-test-002",
    }


def _one_setup(tmp_path, cases):
    return make_runs(["alpha"], cases), ()


def _too_many(tmp_path, cases):
    return make_runs(["alpha", "beta"], cases), ("--count", "126")


def _unknown_excluded(tmp_path, cases):
    exclude = tmp_path / "exclude.txt"
    exclude.write_text("open-dev-001\nopen-dev-999\n", encoding="utf-8")
    return make_runs(["alpha", "beta"], cases), ("--exclude", str(exclude))


def _other_questions(tmp_path, cases):
    runs = make_runs(["alpha", "beta"], cases)
    runs[0] = replace(runs[0], info=replace(runs[0].info, dataset_sha256="f" * 64))
    return runs, ()


@pytest.mark.parametrize(
    ("make", "message"),
    [
        (_one_setup, "at least two setups, not 1"),
        (_too_many, "can't draw 126 items"),
        (_unknown_excluded, "open-dev-999"),
        (_other_questions, "asked other questions"),
    ],
)
def test_input_it_cant_use_exits_2_and_writes_nothing(cli, tmp_path, make, message):
    cases = make_cases()
    runs, args = make(tmp_path, cases)

    code, out, err = cli(runs, cases, *args)

    assert code == 2
    assert out == ""
    assert err.startswith("grade-sheet: ") and message in err
    assert not (tmp_path / "out").exists()


def test_too_few_says_how_many_each_setup_could_give(cli):
    cases = make_cases(dev_open=10, test_open=10, closed=0)
    runs = [
        *make_runs(
            ["alpha"],
            cases,
            failed={f"open-test-{n:03d}" for n in range(1, 11)}
            | {f"open-dev-{n:03d}" for n in range(1, 6)},
        ),
        *make_runs(["beta"], cases),
    ]

    code, _, err = cli(runs, cases, "--count", "16")

    assert code == 2
    assert "example/alpha-model rev-a1 q8 temperature=0 could give 5 of its 8" in err
    assert "example/beta-model rev-b2 q4 temperature=0 could give 20 of its 8" in err


def test_a_question_is_drawn_once_even_if_each_setup_alone_has_enough():
    # Each setup has 60 questions, but they are the same 60, and 100 items need 100.
    cases = make_cases(dev_open=0, test_open=60, closed=0)

    with pytest.raises(SheetError, match="can't draw 100 items"):
        draw_sheet(
            make_runs(["alpha", "beta"], cases, splits=("test",)),
            cases,
            count=100,
            rng=random.Random(0),
        )


def test_an_existing_output_file_is_never_overwritten(cli, tmp_path):
    cases = make_cases()
    out = tmp_path / "out"
    out.mkdir()
    (out / "sheet.json").write_text("graded already\n", encoding="utf-8")

    code, _, err = cli(make_runs(["alpha", "beta"], cases), cases, out=out)

    assert code == 2
    assert "already exists" in err
    assert (out / "sheet.json").read_text(encoding="utf-8") == "graded already\n"
    assert sorted(path.name for path in out.iterdir()) == ["sheet.json"]


def test_changing_one_character_of_an_answer_makes_load_sheet_raise(cli, tmp_path):
    cases = make_cases()
    assert cli(make_runs(["alpha", "beta"], cases), cases, "--count", "10")[0] == 0
    path = tmp_path / "out" / "sheet.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    answer = raw["items"][3]["answer"]
    raw["items"][3]["answer"] = ("X" if answer[0] != "X" else "Y") + answer[1:]
    path.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    with pytest.raises(SheetError, match="changed after it was drawn"):
        load_sheet(path)


def test_a_key_of_another_sheet_is_refused(cli, tmp_path):
    cases = make_cases()
    runs = make_runs(["alpha", "beta"], cases)
    assert cli(runs, cases, "--count", "10", "--seed", "1", out=tmp_path / "one")[0] == 0
    assert cli(runs, cases, "--count", "10", "--seed", "2", out=tmp_path / "two")[0] == 0

    with pytest.raises(SheetError, match="is not the sheet's"):
        load_key(tmp_path / "two" / "key.json", sheet=load_sheet(tmp_path / "one" / "sheet.json"))
