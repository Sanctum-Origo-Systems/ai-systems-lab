"""Arithmetic questions from seeded templates: computed answers, stated units, one unused number."""

import random
from collections.abc import Callable
from decimal import Decimal

import pytest
from lab_evals.__main__ import main
from lab_evals.cases import CASES_ROOT, COMPOSITION, SPLITS, load_cases, prompt_key
from lab_evals.commands.generate_cases import SEEDS
from lab_evals.scorers import load_scorers
from lab_evals.templates import Draft, generate
from lab_evals.templates import math as templates
from lab_evals.types import Answer, Case

CENT = Decimal("0.01")
ENDING = "Work it out step by step, then end with a last line of the form `Answer: <number>`."
UNITS = (
    "euros", "minutes", "grams", "square metres",
    "jars", "tins", "bags", "boxes", "bottles", "packets",
)  # fmt: skip


def committed(split: str) -> tuple[Case, ...]:
    """The clean math questions of ``split``: their noisy twins are tested in test_noise."""
    return tuple(
        c
        for c in load_cases(CASES_ROOT, split, load_scorers())
        if c.category == "math" and not c.noisy
    )


def as_the_command_does() -> dict[str, tuple[Case, ...]]:
    """Both splits of math, generated the way ``generate-cases`` generates them."""
    test = generate("math", "test", COMPOSITION["test"]["math"], SEEDS["test"])
    avoid = [c.prompt for c in test]
    dev = generate("math", "dev", COMPOSITION["dev"]["math"], SEEDS["dev"], avoid=avoid)
    return {"test": test, "dev": dev}


def every_question() -> list[Case]:
    made = [c for split in SPLITS for c in committed(split)]
    return made + list(generate("math", "dev", 120, 99))


@pytest.fixture
def problems(monkeypatch) -> dict[str, tuple[str, templates.Problem]]:
    """Every problem the math templates draw from now on, by prompt, with its writer's name."""
    seen: dict[str, tuple[str, templates.Problem]] = {}

    def recording(writer: templates.Writer) -> Callable[[random.Random], Draft]:
        def template(rng: random.Random) -> Draft:
            problem = templates.draw(writer, rng)
            made = templates.draft(problem)
            seen[made.prompt] = (writer.__name__, problem)
            return made

        return template

    monkeypatch.setattr(templates, "TEMPLATES", tuple(recording(w) for w in templates.WRITERS))
    return seen


# --- the committed files ----------------------------------------------------------------------


def test_regenerating_gives_both_math_files_and_leaves_the_extract_files_unchanged(tmp_path):
    assert main(["generate-cases", "--root", str(tmp_path)]) == 0

    for category in ("math", "extract"):
        for split in SPLITS:
            name = f"{split}/{category}.jsonl"
            assert (tmp_path / name).read_bytes() == (CASES_ROOT / name).read_bytes(), name


def test_check_cases_finds_no_problem_and_shows_80_and_20_for_math(capsys):
    assert main(["check-cases"]) == 0

    rows = [line.split() for line in capsys.readouterr().out.splitlines()]
    assert ["test", "math", "80", "80", "80"] in rows
    assert ["dev", "math", "20", "20", "20"] in rows


@pytest.mark.parametrize("split", SPLITS)
def test_every_committed_question_is_a_number_match_question_of_400_tokens(split):
    cases = committed(split)

    assert len(cases) == COMPOSITION[split]["math"]
    assert [c.id for c in cases] == [f"math-{split}-{n:03d}" for n in range(1, len(cases) + 1)]
    for case in cases:
        assert (case.scorer, case.max_tokens, case.must_pass) == ("number_match", 1024, False)
        assert set(case.expected) == {"value", "tolerance"}
        assert case.expected["tolerance"] == "0"


def test_no_prompt_is_in_both_splits_or_twice_in_one():
    keys = [prompt_key(c.prompt) for split in SPLITS for c in committed(split)]
    assert len(set(keys)) == len(keys) == 100


def test_generating_neither_reads_nor_moves_the_global_random_state():
    random.seed(11)
    state = random.getstate()
    first = generate("math", "dev", 20, 1)
    assert random.getstate() == state

    random.seed(12)
    assert generate("math", "dev", 20, 1) == first


# --- answers ----------------------------------------------------------------------------------


def answer(case: Case, text: str) -> Answer:
    return Answer(case_id=case.id, sample=0, status="ok", text=text, output_tokens=9)


@pytest.mark.anyio
async def test_the_expected_answer_passes_the_real_scorer_and_one_cent_off_fails():
    scorer = load_scorers()["number_match"]
    for case in every_question():
        value = Decimal(case.expected["value"])
        assert (await scorer.score(case, answer(case, f"Answer: {value}"))).passed, case.id
        for off in (value + CENT, value - CENT):
            wrong = await scorer.score(case, answer(case, f"Answer: {off}"))
            assert not wrong.passed, (case.id, off)


def test_the_answer_is_above_0_has_two_decimals_at_most_and_is_not_a_number_in_the_prompt():
    for case in every_question():
        value = Decimal(case.expected["value"])
        assert value > 0, case.id
        assert value == value.quantize(CENT), case.id
        assert value not in templates.numbers(case.prompt), case.id
        assert case.expected["value"] == templates.decimal_text(value), case.id


def test_every_prompt_states_the_unit_and_ends_by_asking_for_the_answer_line():
    for case in every_question():
        assert case.prompt.endswith(ENDING), case.id
        unit = case.prompt.split("Give the answer in ", 1)[1].split(".", 1)[0]
        assert unit in UNITS, case.id
        assert ":" not in case.prompt.split("\n\n")[0], case.id  # no times like 1:30


def test_numbers_reads_prices_percentages_and_decimals():
    text = "2 mugs at €13.40, 10% off, a 4-minute walk, 5.8 m wide, 80 km/h."
    assert templates.numbers(text) == tuple(
        Decimal(n) for n in ("2", "13.40", "10", "4", "5.8", "80")
    )


@pytest.mark.parametrize("split", SPLITS)
def test_every_story_holds_its_unused_number(problems, split):
    as_the_command_does()

    for case in committed(split):
        _, problem = problems[case.prompt]
        assert case.prompt.startswith(f"{problem.story} {problem.question}\n\n")
        assert Decimal(problem.unused) in templates.numbers(problem.story), case.id
        assert Decimal(problem.unused) != problem.answer, case.id


@pytest.mark.parametrize("split", SPLITS)
def test_every_template_is_used_in_every_20_questions_in_a_row(problems, split):
    made = as_the_command_does()
    assert made[split] == committed(split)
    used = [problems[case.prompt][0] for case in committed(split)]
    names = [writer.__name__ for writer in templates.WRITERS]

    assert len(names) >= 6
    for start in range(len(used) - 19):
        assert set(used[start : start + 20]) == set(names), start


def test_each_template_writes_one_kind_of_problem_and_the_templates_follow_the_writers():
    assert [t.__name__ for t in templates.TEMPLATES] == [w.__name__ for w in templates.WRITERS]
    for template, writer in zip(templates.TEMPLATES, templates.WRITERS, strict=True):
        made = templates.draft(templates.draw(writer, random.Random(3)))
        assert template(random.Random(3)) == made


# --- drawing again ----------------------------------------------------------------------------


def problem(story: str, answer: Decimal) -> templates.Problem:
    return templates.Problem(
        story=story, question="How many?", unit="minutes", answer=answer, unused="9"
    )


def writer_of(*results: Callable[[], templates.Problem]) -> templates.Writer:
    calls = iter(results)

    def writer(rng: random.Random) -> templates.Problem:
        return next(calls)()

    return writer


@pytest.mark.parametrize(
    ("bad", "why"),
    [
        (lambda: problem("It takes 7 and 9.", Decimal(7)), "the answer is in the prompt"),
        (lambda: problem("It takes 7.0 and 9.", Decimal(7)), "the answer is in the prompt"),
        (lambda: problem("It takes 3 and 9.", Decimal("1.125")), "three decimals"),
        (lambda: problem("It takes 3 and 9.", Decimal(0)), "the answer is 0"),
        (lambda: problem("It takes 3 and 9.", Decimal(-2)), "the answer is below 0"),
        (lambda: problem("It takes 3 and 9.", Decimal(10) / 3), "the division is inexact"),
    ],
)
def test_draw_draws_again_until_the_problem_is_usable(bad, why):
    good = problem("It takes 3 and 9.", Decimal("12.5"))
    writer = writer_of(bad, lambda: good)

    assert templates.draw(writer, random.Random(1)) == good, why


def test_draw_gives_up_after_max_tries(monkeypatch):
    monkeypatch.setattr(templates, "MAX_TRIES", 3)
    bad = problem("It takes 7 and 9.", Decimal(7))
    writer = writer_of(*[lambda: bad] * 3, lambda: problem("It takes 3.", Decimal(12)))

    with pytest.raises(ValueError, match="no usable problem in 3 tries"):
        templates.draw(writer, random.Random(1))


def test_decimal_text_writes_no_exponent_and_no_trailing_zeros():
    assert templates.decimal_text(Decimal("100.00")) == "100"
    assert templates.decimal_text(Decimal("12.50")) == "12.5"
    assert templates.decimal_text(Decimal("0.05")) == "0.05"


# --- one question per template, worked out by hand --------------------------------------------


def hand_checked(name: str) -> Draft:
    (template,) = [t for t in templates.TEMPLATES if t.__name__ == name]
    return template(random.Random(5))


def test_discount_by_hand():
    made = hand_checked("discount")

    assert made.prompt.startswith(
        "At Gorsebrook Emporium, Ines buys 2 tea towels at €13.40 each and one mug for €7.80. "
        "Ines has had a loyalty card there for 4 years, and it takes 10% off the whole bill. "
        "How much does Ines pay?\n\nGive the answer in euros. "
    )
    # 2 x 13.40 = 26.80, plus 7.80 is 34.60, and 10% off leaves 31.14. The 4 years don't count.
    assert made.expected == {"value": "31.14", "tolerance": "0"}


def test_travel_by_hand():
    made = hand_checked("travel")

    assert made.prompt.startswith(
        "Ines drives 50 km from Harrowmere to Brackwater at an average of 100 km/h, stops in "
        "Brackwater for 15 minutes, then drives 80 km on to Calvet Down at an average of 80 km/h. "
        "The car's fuel tank holds 38 litres. How many minutes does the whole trip from "
        "Harrowmere to Calvet Down take, stop included?\n\nGive the answer in minutes. "
    )
    # 50 km at 100 km/h is 30 minutes, then the 15-minute stop, then 80 km at 80 km/h is 60.
    assert made.expected == {"value": "105", "tolerance": "0"}


def test_recipe_by_hand():
    made = hand_checked("recipe")

    assert made.prompt.startswith(
        "A recipe for 8 bread rolls uses 440 g of flour and 40 g of sugar. Ines wants to make 24 "
        "bread rolls and has 640 g of flour in the cupboard. How many more grams of flour does "
        "Ines need to buy?\n\nGive the answer in grams. "
    )
    # 24 rolls are 3 times the recipe: 3 x 440 = 1320 g, less the 640 g in the cupboard.
    assert made.expected == {"value": "680", "tolerance": "0"}


def test_stock_by_hand():
    made = hand_checked("stock")

    assert made.prompt.startswith(
        "The Quillby General Store storeroom in Fennick Cross holds 227 packets of oats on Monday "
        "morning. It sells 30 packets a day for the next 7 days. Then a delivery brings 9 crates "
        "of 18 packets each. The storeroom has shelf space for 1800 packets. How many packets of "
        "oats are in the storeroom after the delivery?\n\nGive the answer in packets. "
    )
    # 7 x 30 = 210 sold leaves 17, and 9 x 18 = 162 arrive.
    assert made.expected == {"value": "179", "tolerance": "0"}


def test_bill_by_hand():
    made = hand_checked("bill")

    assert made.prompt.startswith(
        "6 friends have dinner at the Quillby Bistro, a 4-minute walk from the station. The food "
        "comes to €142.40 and the drinks to €50.80. They add a 15% tip to the whole bill and "
        "split it evenly. How much does each friend pay?\n\nGive the answer in euros. "
    )
    # 142.40 + 50.80 = 193.20, with 15% on top 222.18, and 222.18 / 6 = 37.03.
    assert made.expected == {"value": "37.03", "tolerance": "0"}


def test_area_by_hand():
    made = hand_checked("area")

    assert made.prompt.startswith(
        "The floor of Ines's utility room is a rectangle 5.2 m long and 5.8 m wide, under a "
        "ceiling 2.6 m high. A built-in cupboard stands on a 1.5 m by 0.5 m part of the floor. "
        "Ines wants to cover the rest of the floor with cork tiles. How many square metres of "
        "floor need tiles?\n\nGive the answer in square metres. "
    )
    # 5.2 x 5.8 = 30.16, less the cupboard's 1.5 x 0.5 = 0.75.
    assert made.expected == {"value": "29.41", "tolerance": "0"}


def test_every_template_has_a_hand_checked_test():
    tested = {name.removeprefix("test_").removesuffix("_by_hand") for name in globals()}
    assert {w.__name__ for w in templates.WRITERS} <= tested
