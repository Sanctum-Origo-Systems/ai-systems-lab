"""``judge-check``: Cohen's kappa of the AI judge against the hand grades decides ``trusted``."""

import json
from pathlib import Path
from types import MappingProxyType

import pytest
from lab_evals.__main__ import main
from lab_evals.commands.gate import _trusted_judge
from lab_evals.grading import Key, KeyEntry, Sheet, SheetItem, round_items, write_sheet
from lab_evals.grading.grades import Grade, append_grades
from lab_evals.grading.sheet import sheet_id
from lab_evals.runfile import run_to_json
from lab_evals.types import Answer, Run, RunInfo, Score

JUDGE_NAME = "judge@example/grader/rev1/r3"
OTHER_JUDGE = "judge@example/other-grader/rev1/r3"
ALPHA = "20261201T090000Z-alpha-test"
BETA = "20261202T090000Z-beta-test"
MODELS = {ALPHA: "example/tiny", BETA: "example/small"}
NOTE = "invents a delivery fee for the fictitious Brightwick shop"


def table_grades(pp: int, pf: int, fp: int, ff: int) -> tuple[list[bool], list[bool]]:
    """Person and judge grades, in item order: both pass, person only, judge only, both fail."""
    person = [True] * (pp + pf) + [False] * (fp + ff)
    judge = [True] * pp + [False] * pf + [True] * fp + [False] * ff
    return person, judge


def number(index: int) -> str:
    return f"{index:03d}"


class Bench:
    """A graded sheet, its key, two judged runs of two setups, and the command over them."""

    def __init__(self, root: Path, capsys) -> None:
        self.root = root
        self.directory = root / "grading"
        self.out = root / "judge-check.json"
        self._capsys = capsys
        self.sheet: Sheet | None = None

    def make(
        self,
        person: list[bool],
        judge: list[bool],
        *,
        answers: dict[str, str] | None = None,
        judge_names: dict[str, str] | None = None,
        unscored: tuple[str, ...] = (),
        ungraded: tuple[str, ...] = (),
        cut_off: tuple[str, ...] = (),
        failed: tuple[str, ...] = (),
    ) -> Sheet:
        items = [
            SheetItem(
                item=number(index),
                prompt=f"Summarize the return rule of the fictitious Brightwick shop {index}.",
                rubric="It must mention the 30-day limit and invent nothing.",
                answer=(answers or {}).get(
                    number(index), f"Lamps from Brightwick shop {index} go back within 30 days."
                ),
            )
            for index in range(1, len(person) + 1)
        ]
        identity = sheet_id(items)
        entries = {
            item.item: KeyEntry(
                run_id=ALPHA if index % 2 else BETA, case_id=f"open-test-{item.item}", sample=0
            )
            for index, item in enumerate(items, start=1)
        }
        sheet = Sheet(sheet_id=identity, items=tuple(items))
        key = Key(sheet_id=identity, items=MappingProxyType(entries))
        write_sheet(self.directory, sheet, key)
        self.sheet = sheet
        self.grade(
            1,
            {
                item.item: passed
                for item, passed in zip(items, person, strict=True)
                if item.item not in ungraded
            },
        )
        for run_id in (ALPHA, BETA):
            mine = [
                (item, passed)
                for item, passed in zip(items, judge, strict=True)
                if entries[item.item].run_id == run_id
            ]
            self._write_run(run_id, mine, judge_names or {}, unscored, cut_off, failed)
        return sheet

    def _write_run(self, run_id, items, judge_names, unscored, cut_off, failed) -> None:
        answers = tuple(
            Answer(
                case_id=f"open-test-{item.item}",
                sample=0,
                status="503" if item.item in failed else "ok",
                text="" if item.item in failed else item.answer,
                output_tokens=0 if item.item in failed else 12,
                finish_reason=None
                if item.item in failed
                else ("length" if item.item in cut_off else "stop"),
            )
            for item, _ in items
        )
        scores = tuple(
            Score(
                case_id=f"open-test-{item.item}",
                sample=0,
                scorer=judge_names.get(item.item, JUDGE_NAME),
                passed=passed,
                reason="graded",
            )
            for item, passed in items
            if item.item not in unscored
        )
        info = RunInfo(
            run_id=run_id,
            started_at="2026-12-01T09:00:00Z",
            split="test",
            dataset_sha256="0" * 64,
            model=MODELS[run_id],
            model_revision="rev1",
            quantization="none",
            engine="vllm",
            engine_version="1.0",
            sampling={"temperature": "0"},
            samples=1,
            commit="abc1234",
            settings={"backend": "vllm"},
        )
        path = self.root / "results" / f"{run_id}.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(run_to_json(Run(info=info, answers=answers, scores=scores)))

    def grade(self, round_: int, grades: dict[str, bool], at: str = "2027-01-04T19:30:00Z"):
        """Add one line per grade to grades.jsonl, in item order."""
        append_grades(
            self.directory / "grades.jsonl",
            [
                Grade(
                    sheet_id=self.sheet.sheet_id,
                    item=item,
                    round=round_,
                    passed=passed,
                    note=NOTE,
                    at=at,
                )
                for item, passed in sorted(grades.items())
            ],
        )

    def retest(self, passed) -> list[str]:
        """Grade all of round 2's draw, ``passed(item)`` each. Returns the drawn items."""
        drawn = [item.item for item in round_items(self.sheet, 2)]
        self.grade(2, {item: passed(item) for item in drawn}, at="2027-01-12T19:30:00Z")
        return drawn

    def run(self, run_ids: tuple[str, ...] = (ALPHA, BETA)) -> tuple[int, str, str]:
        argv = ["judge-check", str(self.directory), "--out", str(self.out)]
        for run_id in run_ids:
            argv += ["--run", str(self.root / "results" / f"{run_id}.json")]
        code = main(argv)
        captured = self._capsys.readouterr()
        return code, captured.out, captured.err

    def result(self) -> dict:
        return json.loads(self.out.read_text(encoding="utf-8"))


@pytest.fixture
def bench(tmp_path, capsys) -> Bench:
    return Bench(tmp_path, capsys)


def test_a_judge_that_agrees_well_beyond_luck_is_trusted(bench):
    bench.make(*table_grades(45, 5, 10, 40))
    code, out, _ = bench.run()
    assert code == 0
    result = bench.result()
    assert result["table"] == [[45, 5], [10, 40]]
    assert result["items"] == 100
    assert result["agreement"] == pytest.approx(0.85)
    assert result["kappa"] == pytest.approx(0.70)
    assert result["kappa_low"] < 0.70 < result["kappa_high"]
    assert result["bar"] == 0.6
    assert result["trusted"] is True
    margin = result["kappa"] - result["kappa_low"]
    assert f"Kappa: 0.70, 95% range {result['kappa_low']:.2f} to" in out
    assert f"With 100 answers the true value could be about {margin:.2f} lower" in out
    assert "**Trusted: yes.**" in out


def test_a_judge_that_always_says_pass_agrees_95_percent_with_kappa_0(bench):
    bench.make(*table_grades(95, 0, 5, 0))
    code, out, _ = bench.run()
    assert code == 0
    result = bench.result()
    assert result["agreement"] == pytest.approx(0.95)
    assert result["kappa"] == pytest.approx(0.0)
    assert result["trusted"] is False
    assert "**Trusted: no.**" in out


def test_person_is_in_rows_and_judge_in_columns(bench):
    bench.make(*table_grades(40, 3, 7, 50))
    assert bench.run()[0] == 0
    result = bench.result()
    assert result["table"] == [[40, 3], [7, 50]]
    assert result["judge_too_strict"] == [number(index) for index in range(41, 44)]
    assert result["judge_too_kind"] == [number(index) for index in range(44, 51)]


def test_the_later_grade_of_an_item_counts(bench):
    sheet = bench.make(*table_grades(45, 5, 10, 40))
    bench.grade(1, {"001": False}, at="2027-01-05T19:30:00Z")
    assert bench.run()[0] == 0
    result = bench.result()
    assert sheet.items[0].item == "001"
    assert result["table"] == [[44, 5], [11, 40]]
    assert "001" in result["judge_too_kind"]


def test_everything_passed_by_both_has_no_kappa_and_is_not_trusted(bench):
    bench.make([True] * 100, [True] * 100)
    code, out, _ = bench.run()
    assert code == 0
    result = bench.result()
    assert result["agreement"] == 1.0
    assert result["kappa"] is None
    assert result["kappa_low"] is None
    assert result["kappa_high"] is None
    assert result["trusted"] is False
    assert "no failures to find" in out
    assert "**Trusted: no.**" in out


def test_the_file_has_the_fields_the_gate_reads_and_no_text(bench):
    sheet = bench.make(*table_grades(45, 5, 10, 40))
    assert bench.run()[0] == 0
    result = bench.result()
    assert list(result) == [
        "schema",
        "sheet_id",
        "judge",
        "items",
        "table",
        "agreement",
        "kappa",
        "kappa_low",
        "kappa_high",
        "bar",
        "trusted",
        "self",
        "by_model",
        "by_length",
        "judge_too_kind",
        "judge_too_strict",
    ]
    assert result["schema"] == 1
    assert result["sheet_id"] == sheet.sheet_id
    assert result["judge"] == JUDGE_NAME
    assert _trusted_judge(bench.out) == JUDGE_NAME
    text = bench.out.read_text(encoding="utf-8")
    assert NOTE not in text
    assert "Brightwick" not in text


def test_a_kappa_of_exactly_the_bar_is_trusted(bench):
    # 40, 10 / 10, 40: agreement 0.8 against 0.5 by luck, so kappa is exactly 0.6.
    bench.make(*table_grades(40, 10, 10, 40))
    code, out, _ = bench.run()
    assert code == 0
    result = bench.result()
    assert result["kappa"] == pytest.approx(0.6)
    assert result["trusted"] is True
    assert "**Trusted: yes.**" in out


def test_without_round_2_self_is_null(bench):
    bench.make(*table_grades(45, 5, 10, 40))
    code, out, _ = bench.run()
    assert code == 0
    assert bench.result()["self"] is None
    assert "round 2 has no grades" in out


def test_round_2_compares_the_person_with_their_own_round_1(bench):
    person, judge = table_grades(45, 5, 10, 40)
    bench.make(person, judge)
    first = {number(index): passed for index, passed in enumerate(person, start=1)}
    drawn = bench.retest(lambda item: first[item])
    flipped = drawn[0]
    bench.grade(2, {flipped: not first[flipped]}, at="2027-01-12T20:00:00Z")
    code, out, _ = bench.run()
    assert code == 0
    own = bench.result()["self"]
    assert own["items"] == 30
    assert sum(map(sum, own["table"])) == 30
    assert own["agreement"] == pytest.approx(29 / 30)
    assert own["table"][0][1] + own["table"][1][0] == 1
    assert "The person against themselves, the ceiling: 30 answers graded twice" in out
    assert "the rules are unclear" not in out


def test_self_is_round_1_in_rows_and_round_2_in_columns_not_the_judge(bench):
    # The judge disagrees with the person everywhere, so self can only be right if it ignores
    # the judge. One item that passed in round 1 fails in round 2: row pass, column fail.
    person, _ = table_grades(45, 5, 10, 40)
    bench.make(person, [not passed for passed in person])
    first = {number(index): passed for index, passed in enumerate(person, start=1)}
    drawn = [item.item for item in round_items(bench.sheet, 2)]
    flipped = next(item for item in drawn if first[item])
    bench.grade(
        2,
        {item: (not first[item]) if item == flipped else first[item] for item in drawn},
        at="2027-01-12T19:30:00Z",
    )
    code, _, _ = bench.run()
    assert code == 0
    own = bench.result()["self"]
    assert own["agreement"] == pytest.approx(29 / 30)
    assert own["table"][0][1] == 1
    assert own["table"][1][0] == 0


def test_a_person_at_exactly_the_bar_with_themselves_is_not_told_the_rules_are_unclear(bench):
    bench.make(*table_grades(45, 5, 10, 40))
    drawn = [item.item for item in round_items(bench.sheet, 2)]
    # A later round 1 line counts: 15 passes and 15 failures among the drawn items.
    bench.grade(
        1, {item: index < 15 for index, item in enumerate(drawn)}, at="2027-01-05T19:30:00Z"
    )
    # Round 2: 12, 3 / 3, 12. Agreement 0.8 against 0.5 by luck, so kappa is exactly 0.6.
    second = {item: index < 12 or 15 <= index < 18 for index, item in enumerate(drawn)}
    bench.grade(2, second, at="2027-01-12T19:30:00Z")
    code, out, _ = bench.run()
    assert code == 0
    own = bench.result()["self"]
    assert own["table"] == [[12, 3], [3, 12]]
    assert own["kappa"] == pytest.approx(0.6)
    assert "the rules are unclear" not in out


def test_a_person_below_the_bar_with_themselves_is_told_the_rules_are_unclear(bench):
    person, judge = table_grades(45, 5, 10, 40)
    bench.make(person, judge)
    first = {number(index): passed for index, passed in enumerate(person, start=1)}
    drawn = bench.retest(lambda item: first[item])
    # Flip a third of round 2: kappa well below 0.6.
    bench.grade(2, {item: not first[item] for item in drawn[:10]}, at="2027-01-12T20:00:00Z")
    code, out, _ = bench.run()
    assert code == 0
    result = bench.result()
    assert result["self"]["kappa"] < 0.6
    assert result["bar"] == 0.6
    assert result["trusted"] is True
    assert "the rules are unclear and need rewriting before any judge can pass" in out


def test_by_model_gives_agreement_and_count_per_setup(bench):
    # Odd items come from ALPHA, even ones from BETA. The judge disagrees on 4 odd and 1 even.
    person = [True] * 10
    judge = [True] * 10
    for index in (1, 3, 5, 7, 2):
        judge[index - 1] = False
    bench.make(person, judge)
    assert bench.run()[0] == 0
    by_model = bench.result()["by_model"]
    assert by_model == [
        {"setup": "example/small rev1 none temperature=0", "items": 5, "agreement": 0.8},
        {"setup": "example/tiny rev1 none temperature=0", "items": 5, "agreement": 0.2},
    ]


def test_by_length_cuts_thirds_by_the_rank_of_the_answer_length(bench):
    # 001-003 have the longest answers and 007-009 the shortest, against the item order.
    answers = {
        **{number(index): "A long answer about the fictitious garden." for index in (1, 2, 3)},
        **{number(index): "Mid answer." for index in (4, 5, 6)},
        **{number(index): "Short" for index in (7, 8, 9)},
    }
    person = [True, True, True, True, False, False, False, False, False]
    judge = [True, True, False, True, True, True, True, True, False]
    bench.make(person, judge, answers=answers)
    assert bench.run()[0] == 0
    thirds = bench.result()["by_length"]
    assert [third["third"] for third in thirds] == ["shortest", "middle", "longest"]
    assert [third["items"] for third in thirds] == [3, 3, 3]
    assert thirds[0]["person_pass_rate"] == 0.0
    assert thirds[0]["judge_pass_rate"] == pytest.approx(2 / 3)
    assert thirds[1]["person_pass_rate"] == pytest.approx(1 / 3)
    assert thirds[1]["judge_pass_rate"] == 1.0
    assert thirds[2]["person_pass_rate"] == 1.0
    assert thirds[2]["judge_pass_rate"] == pytest.approx(2 / 3)


def test_by_length_breaks_ties_by_item_number(bench):
    # All 7 answers are equally long, so the rank is the item order. The cuts are 7/3 and 14/3,
    # rounded: 001-002, 003-005 and 006-007.
    # Not symmetric, so ranking ties backwards gives other rates.
    person = [True, True, False, False, False, False, True]
    judge = [True] * 7
    bench.make(person, judge, answers={number(i): "Same length." for i in range(1, 8)})
    assert bench.run()[0] == 0
    thirds = bench.result()["by_length"]
    assert [third["items"] for third in thirds] == [2, 3, 2]
    assert [third["person_pass_rate"] for third in thirds] == [1.0, 0.0, 0.5]


def test_by_length_counts_characters_not_bytes(bench):
    # 3 characters, 5 characters in 10 bytes, 7 characters: by bytes the accented one is longest.
    answers = {number(1): "Oui", number(2): "Ééééé", number(3): "Bonjour"}
    bench.make([False, True, False], [True, True, True], answers=answers)
    assert bench.run()[0] == 0
    thirds = bench.result()["by_length"]
    assert [third["person_pass_rate"] for third in thirds] == [0.0, 1.0, 0.0]


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        pytest.param(
            lambda bench: bench.make(*table_grades(45, 5, 10, 40), unscored=("013",)),
            "013",
            id="missing-judge-score",
        ),
        pytest.param(
            lambda bench: bench.make(
                *table_grades(45, 5, 10, 40), judge_names={"007": OTHER_JUDGE}
            ),
            f"{JUDGE_NAME}, {OTHER_JUDGE}",
            id="two-judge-names",
        ),
        pytest.param(
            lambda bench: bench.make(*table_grades(45, 5, 10, 40), cut_off=("017", "064")),
            "item(s) 017, 064 have an answer that wasn't ok or was cut off at max_tokens",
            id="cut-off-answer",
        ),
        pytest.param(
            lambda bench: bench.make(*table_grades(45, 5, 10, 40), failed=("031",)),
            "item(s) 031 have an answer that wasn't ok or was cut off at max_tokens",
            id="answer-not-ok",
        ),
        pytest.param(
            lambda bench: bench.make(*table_grades(45, 5, 10, 40), ungraded=("042",)),
            "round 1 has 99 of 100 items graded, still empty: 042",
            id="unfinished-round-1",
        ),
        pytest.param(
            lambda bench: (
                bench.make(*table_grades(45, 5, 10, 40)),
                bench.grade(2, {item.item: True for item in round_items(bench.sheet, 2)[:29]}),
            ),
            "round 2 has 29 of 30 items graded",
            id="unfinished-round-2",
        ),
    ],
)
def test_input_that_cant_be_checked_exits_2_and_writes_nothing(bench, setup, message):
    setup(bench)
    code, out, err = bench.run()
    assert code == 2
    assert out == ""
    assert err.startswith("judge-check: ")
    assert message in err
    assert len(err.strip().splitlines()) == 1
    assert not bench.out.exists()


@pytest.mark.parametrize(
    ("run_ids", "message"),
    [
        pytest.param(
            (ALPHA,), f"the key names runs that weren't given with --run: {BETA}", id="missing"
        ),
        pytest.param((ALPHA, BETA, ALPHA), f"run {ALPHA} is given twice", id="twice"),
    ],
)
def test_the_runs_must_be_the_keys_runs_each_once(bench, run_ids, message):
    bench.make(*table_grades(45, 5, 10, 40))
    code, out, err = bench.run(run_ids)
    assert code == 2
    assert out == ""
    assert message in err
    assert not bench.out.exists()


def test_an_existing_out_file_is_never_replaced(bench):
    bench.make(*table_grades(45, 5, 10, 40))
    bench.out.write_text("kept\n")
    code, out, err = bench.run()
    assert code == 2
    assert "already exists" in err
    assert bench.out.read_text() == "kept\n"
