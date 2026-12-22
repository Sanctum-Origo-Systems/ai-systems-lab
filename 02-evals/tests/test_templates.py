"""Questions from seeded templates: the same seed gives the same bytes, and answers are computed."""

import json
import os
import random
import re
import subprocess
import sys
from collections.abc import Callable
from decimal import Decimal

import lab_evals.templates as templates_package
import pytest
from lab_evals.__main__ import main
from lab_evals.cases import CASES_ROOT, CATEGORIES, COMPOSITION, SPLITS, load_cases, prompt_key
from lab_evals.commands.generate_cases import SEEDS
from lab_evals.scorers import load_scorers
from lab_evals.templates import MAX_REDRAWS, Draft, extract, generate, template_categories
from lab_evals.types import Answer, Case

DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def committed(split: str) -> tuple[Case, ...]:
    """The clean extract questions of ``split``: their noisy twins are tested in test_noise."""
    return tuple(
        c
        for c in load_cases(CASES_ROOT, split, load_scorers())
        if c.category == "extract" and not c.noisy
    )


def draft(prompt: str) -> Draft:
    return Draft(prompt=prompt, expected={"value": {"n": 1}}, scorer="json_match", max_tokens=200)


@pytest.fixture
def documents(monkeypatch) -> dict[str, tuple[str, extract.Document]]:
    """Every document the extract templates write from now on, by prompt, with its writer."""
    seen: dict[str, tuple[str, extract.Document]] = {}

    def recording(writer: extract.Writer) -> Callable[[random.Random], Draft]:
        def template(rng: random.Random) -> Draft:
            document = writer(rng)
            made = extract.draft(document)
            seen[made.prompt] = (writer.__name__, document)
            return made

        return template

    monkeypatch.setattr(extract, "TEMPLATES", tuple(recording(w) for w in extract.WRITERS))
    return seen


# --- the committed files ----------------------------------------------------------------------


def test_regenerating_gives_the_committed_files_byte_for_byte(tmp_path, capsys):
    typed = [c for c in CATEGORIES if c not in template_categories()]
    for split in SEEDS:
        for category in typed:
            name = f"{split}/{category}.jsonl"
            (tmp_path / split).mkdir(exist_ok=True)
            (tmp_path / name).write_bytes((CASES_ROOT / name).read_bytes())

    assert main(["generate-cases", "--root", str(tmp_path)]) == 0

    made = [f"{split}/{c}.jsonl" for c in template_categories() for split in SEEDS]
    twins = [f"{split}/{c}-noisy.jsonl" for c in CATEGORIES for split in SEEDS]
    written = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*.jsonl"))
    committed = sorted(str(p.relative_to(CASES_ROOT)) for p in CASES_ROOT.rglob("*.jsonl"))
    assert written == committed
    assert set(written) == set(made) | set(twins) | {f"{s}/{c}.jsonl" for c in typed for s in SEEDS}
    assert "extract" in template_categories()
    for name in made + twins:
        assert (tmp_path / name).read_bytes() == (CASES_ROOT / name).read_bytes(), name
    assert capsys.readouterr().out.split() == [str(tmp_path / name) for name in made + twins]


def test_the_command_uses_the_agreed_seeds_and_writes_test_before_dev():
    assert list(SEEDS.items()) == [("test", 2), ("dev", 1)]


def test_check_cases_finds_no_problem_and_shows_80_and_20_for_extract(capsys):
    assert main(["check-cases"]) == 0

    rows = [line.split() for line in capsys.readouterr().out.splitlines()]
    assert ["test", "extract", "80", "80", "80"] in rows
    assert ["dev", "extract", "20", "20", "20"] in rows


@pytest.mark.parametrize("split", SPLITS)
def test_every_committed_question_is_a_json_match_question_of_200_tokens(split):
    cases = committed(split)

    assert len(cases) == COMPOSITION[split]["extract"]
    assert [c.id for c in cases] == [f"extract-{split}-{n:03d}" for n in range(1, len(cases) + 1)]
    for case in cases:
        assert (case.scorer, case.max_tokens, case.must_pass) == ("json_match", 200, False)


def test_no_prompt_is_in_both_splits_or_twice_in_one():
    keys = [prompt_key(c.prompt) for split in SPLITS for c in committed(split)]
    assert len(set(keys)) == len(keys) == 100


# --- seeds ------------------------------------------------------------------------------------

PRINT_PROMPTS = (
    "import json; from lab_evals.templates import generate; "
    "print(json.dumps([c.prompt for c in generate('extract', 'test', 80, 2)]))"
)


@pytest.mark.parametrize("hash_seed", ["0", "1", "4242"])
def test_the_same_seed_gives_the_same_prompts_in_a_new_process(hash_seed):
    env = {**os.environ, "PYTHONHASHSEED": hash_seed}
    result = subprocess.run(
        [sys.executable, "-c", PRINT_PROMPTS],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=True,
    )

    here = [c.prompt for c in generate("extract", "test", 80, 2)]
    assert json.loads(result.stdout) == here


def test_two_seeds_give_different_prompts():
    first = {c.prompt for c in generate("extract", "test", 80, 2)}
    second = {c.prompt for c in generate("extract", "test", 80, 3)}

    assert first.isdisjoint(second)


def test_generating_neither_reads_nor_moves_the_global_random_state():
    random.seed(11)
    state = random.getstate()
    first = generate("extract", "dev", 20, 1)
    assert random.getstate() == state

    random.seed(12)
    assert generate("extract", "dev", 20, 1) == first


# --- answers ----------------------------------------------------------------------------------


def changed(value):
    """``value`` with one visible difference, of the same JSON type."""
    if isinstance(value, str):
        return value + "x"
    return value + 1


def every_question() -> list[Case]:
    made = [c for split in SPLITS for c in committed(split)]
    return made + list(generate("extract", "dev", 60, 99))


@pytest.mark.anyio
async def test_the_expected_answer_passes_the_real_scorer_and_one_changed_field_fails():
    scorer = load_scorers()["json_match"]
    for case in every_question():
        value = case.expected["value"]
        right = Answer(
            case_id=case.id, sample=0, status="ok", text=json.dumps(value), output_tokens=9
        )
        assert (await scorer.score(case, right)).passed, case.id
        for name in value:
            wrong = {**value, name: changed(value[name])}
            answer = Answer(
                case_id=case.id, sample=0, status="ok", text=json.dumps(wrong), output_tokens=9
            )
            score = await scorer.score(case, answer)
            assert not score.passed, (case.id, name)
            assert f"field {name}:" in score.reason


def test_every_fields_json_type_is_stated_in_the_prompt():
    for case in every_question():
        for name, value in case.expected["value"].items():
            assert type(value) in (str, int, float), (case.id, name)
            if not isinstance(value, str):
                stated = "number"
            elif DATE.fullmatch(value):
                stated = "string, YYYY-MM-DD"
            else:
                stated = "string"
            lines = [line for line in case.prompt.splitlines() if line.startswith(f'- "{name}": ')]
            assert len(lines) == 1, (case.id, name)
            assert lines[0].endswith(f"({stated})"), (case.id, name)


# --- what each text holds ---------------------------------------------------------------------


def as_the_command_does() -> dict[str, tuple[Case, ...]]:
    """Both splits of extract, generated the way ``generate-cases`` generates them."""
    test = generate("extract", "test", COMPOSITION["test"]["extract"], SEEDS["test"])
    avoid = [c.prompt for c in test]
    dev = generate("extract", "dev", COMPOSITION["dev"]["extract"], SEEDS["dev"], avoid=avoid)
    return {"test": test, "dev": dev}


def json_type(value) -> str:
    return "string" if isinstance(value, str) else "number"


def test_the_recording_templates_make_the_committed_questions(documents):
    made = as_the_command_does()

    for split in SPLITS:
        assert made[split] == committed(split)
        assert all(case.prompt in documents for case in made[split])


@pytest.mark.parametrize("split", SPLITS)
def test_the_wrong_candidate_is_in_every_text_and_differs_from_the_answer(documents, split):
    as_the_command_does()

    for case in committed(split):
        _, document = documents[case.prompt]
        text = case.prompt.split("\n---\n", 1)[1]
        assert text == document.text + "\n---"
        value = case.expected["value"]
        assert document.decoys, case.id
        for decoy in document.decoys:
            assert decoy.shown in text, (case.id, decoy)
            assert decoy.value != value[decoy.field], (case.id, decoy)
            assert json_type(decoy.value) == json_type(value[decoy.field]), (case.id, decoy)


@pytest.mark.parametrize("split", SPLITS)
def test_every_template_is_used_in_every_20_questions_in_a_row(documents, split):
    as_the_command_does()
    used = [documents[case.prompt][0] for case in committed(split)]
    names = [writer.__name__ for writer in extract.WRITERS]

    assert len(names) >= 6
    for start in range(len(used) - 19):
        assert set(used[start : start + 20]) == set(names), start


def test_each_template_writes_one_kind_of_text_and_the_templates_follow_the_writers():
    assert [t.__name__ for t in extract.TEMPLATES] == [w.__name__ for w in extract.WRITERS]
    for template, writer in zip(extract.TEMPLATES, extract.WRITERS, strict=True):
        assert template(random.Random(3)) == extract.draft(writer(random.Random(3)))


# --- one question per template, worked out by hand --------------------------------------------


def hand_checked(name: str) -> Draft:
    (template,) = [t for t in extract.TEMPLATES if t.__name__ == name]
    return template(random.Random(5))


def test_order_by_hand():
    made = hand_checked("order")

    for line in [
        "Order ORD-95463, placed on 3 January 2026, for Ines Thistlewood.",
        "This order replaces order ORD-79473, which was cancelled.",
        "4 x garden trowel at $3.62 each",
        "2 x seed tray at $7.92 each",
        "Shipping: $3.95",
    ]:
        assert line in made.prompt.splitlines()
    # 4 x 3.62 + 2 x 7.92 = 30.32, and 3.95 shipping makes 34.27.
    total = Decimal("4") * Decimal("3.62") + 2 * Decimal("7.92") + Decimal("3.95")
    assert total == Decimal("34.27")
    assert made.expected == {
        "value": {
            "order_number": "ORD-95463",
            "customer": "Ines Thistlewood",
            "placed_on": "2026-01-03",
            "total": 34.27,
        }
    }


def test_booking_by_hand():
    made = hand_checked("booking")

    for line in [
        "Booking BK753159 at Vellmoor House",
        "Guest: Ines Thistlewood",
        "Old dates: arriving 9 December 2026, leaving 15 December 2026.",
        "New dates: arriving 26 January 2027, leaving 31 January 2027.",
        "Adults: 1",
    ]:
        assert line in made.prompt.splitlines()
    assert made.expected == {
        "value": {
            "reference": "BK753159",
            "guest": "Ines Thistlewood",
            "check_in": "2027-01-26",
            "check_out": "2027-01-31",
            "adults": 1,
        }
    }


def test_delivery_by_hand():
    made = hand_checked("delivery")

    for line in [
        "Delivery note DN-5185",
        "From: Corrowlane Kitchenware, 32 Larkspur Lane, Calvet Down",
        "To: Lev Thistlewood, 84 Ambergate Way, Brackwater",
        "Parcels: 1",
        "Total weight: 8.5 kg",
        "Dispatched: 2025-04-26",
        "Expected delivery: 2025-04-29",
    ]:
        assert line in made.prompt.splitlines()
    assert made.expected == {
        "value": {
            "note_number": "DN-5185",
            "recipient": "Lev Thistlewood",
            "town": "Brackwater",
            "parcels": 1,
            "weight_kg": 8.5,
            "delivery_date": "2025-04-29",
        }
    }


def test_meeting_by_hand():
    made = hand_checked("meeting")

    for line in [
        "Notes from the events team meeting, 2025-06-10",
        "Taken by: Lev Nettlefold",
        "Present: Lev Nettlefold, Mira Ambermoss, Pim Marrowby, Nils Dunmerrow, Kaia Quillfeather",
        "- The next meeting has moved from 2025-06-24 in room D4 to 2025-06-26 in room C19.",
    ]:
        assert line in made.prompt.splitlines()
    assert made.expected == {
        "value": {
            "meeting_date": "2025-06-10",
            "note_taker": "Lev Nettlefold",
            "present": 5,  # five names after "Present:"
            "next_meeting": "2025-06-26",
            "room": "C19",
        }
    }


def test_repair_by_hand():
    made = hand_checked("repair")

    for line in [
        "Repair ticket RT-91644",
        "Customer: Ines Gorsebrook, 100 Larkspur Lane, Calvet Down",
        "Reported by the customer on 23 February 2025.",
        "Visited on 25 February 2025 by technician Lev Quillfeather.",
        "Part replaced: control board, $33.54",
        "Labour: 3 hours at $68.00 per hour, $204.00",
        "Total charged: $237.54",
    ]:
        assert line in made.prompt.splitlines()
    # 3 hours x 68.00 = 204.00, plus the 33.54 part is 237.54.
    assert 3 * Decimal("68.00") + Decimal("33.54") == Decimal("237.54")
    assert made.expected == {
        "value": {
            "ticket": "RT-91644",
            "technician": "Lev Quillfeather",
            "visit_date": "2025-02-25",
            "part": "control board",
            "total": 237.54,
        }
    }


def test_library_by_hand():
    made = hand_checked("library")

    for line in [
        "Fennick Cross Public Library: overdue notice, 2026-06-05",
        "Member number: M655787",
        'The book "The Lantern Keeper of Vellmoor" by Mira Quillfeather was borrowed on '
        "2026-04-22 and first due back on 2026-05-13. It was renewed once, and the new due date "
        "was 2026-05-27.",
        "It is now 9 days late. The fine is $0.10 per day, $0.90 so far.",
    ]:
        assert line in made.prompt.splitlines()
    # 27 May to 5 June is 9 days; 9 x 0.10 = 0.90.
    assert made.expected == {
        "value": {
            "member_number": "M655787",
            "title": "The Lantern Keeper of Vellmoor",
            "due_date": "2026-05-27",
            "days_late": 9,
            "fine": 0.9,
        }
    }


def test_every_template_has_a_hand_checked_test():
    tested = {name.removeprefix("test_").removesuffix("_by_hand") for name in globals()}
    assert {w.__name__ for w in extract.WRITERS} <= tested


# --- generate ---------------------------------------------------------------------------------


def test_ids_run_from_001_and_the_draft_becomes_the_case():
    cases = generate("extract", "dev", 3, 1)
    first = extract.TEMPLATES[0](random.Random(1))

    assert [c.id for c in cases] == ["extract-dev-001", "extract-dev-002", "extract-dev-003"]
    assert {(c.category, c.split, c.must_pass) for c in cases} == {("extract", "dev", False)}
    assert (cases[0].prompt, cases[0].expected) == (first.prompt, first.expected)
    assert (cases[0].scorer, cases[0].max_tokens) == (first.scorer, first.max_tokens)


def test_zero_questions_is_an_empty_tuple():
    assert generate("extract", "test", 0, 1) == ()


@pytest.mark.parametrize(
    ("category", "split", "count"),
    [
        ("recipes", "dev", 1),
        ("extract", "train", 1),
        ("extract", "dev", -1),
        ("extract", "dev", 1000),
    ],
)
def test_bad_arguments_are_a_value_error(category, split, count):
    with pytest.raises(ValueError):
        generate(category, split, count, 1)


def test_a_category_with_an_empty_templates_tuple_is_a_value_error(monkeypatch):
    monkeypatch.setattr(extract, "TEMPLATES", ())

    with pytest.raises(ValueError, match="no templates"):
        generate("extract", "dev", 1, 1)


OPEN_TEMPLATES = """
from lab_evals.templates import Draft


def ask(rng):
    return Draft(
        prompt=f"Describe kite {rng.randrange(10**9)}.",
        expected={"rubric": "Names a colour."},
        scorer="judge",
        max_tokens=64,
    )


TEMPLATES = (ask,)
"""


def test_a_new_module_named_after_a_category_adds_its_templates(tmp_path, monkeypatch):
    # "open" is judged, so it will never have a module of its own here.
    assert "open" not in template_categories()
    monkeypatch.setattr(templates_package, "__path__", [*templates_package.__path__, str(tmp_path)])
    (tmp_path / "open.py").write_text(OPEN_TEMPLATES)
    monkeypatch.delitem(sys.modules, f"{templates_package.__name__}.open", raising=False)
    try:
        assert template_categories() == ("extract", "math", "open")
        cases = generate("open", "dev", 2, 1)
    finally:
        sys.modules.pop(f"{templates_package.__name__}.open", None)
        vars(templates_package).pop("open", None)

    assert [c.id for c in cases] == ["open-dev-001", "open-dev-002"]
    assert all(c.prompt.startswith("Describe kite ") and c.scorer == "judge" for c in cases)


def test_templates_are_read_from_the_module_at_each_call(monkeypatch):
    monkeypatch.setattr(extract, "TEMPLATES", (lambda rng: draft(f"Q{rng.randrange(10**9)}"),))

    cases = generate("extract", "dev", 2, 1)
    assert [c.prompt[0] for c in cases] == ["Q", "Q"]


def repeating(repeats: int):
    """A template that gives one prompt, then ``repeats`` copies of it, then new ones."""
    calls = iter(range(10**6))

    def template(rng: random.Random) -> Draft:
        call = next(calls)
        return draft("same" if call <= repeats else f"new {call}")

    return template


def test_a_repeated_prompt_is_drawn_again_up_to_max_redraws(monkeypatch):
    monkeypatch.setattr(extract, "TEMPLATES", (repeating(MAX_REDRAWS),))

    cases = generate("extract", "dev", 2, 1)
    assert [c.prompt for c in cases] == ["same", f"new {MAX_REDRAWS + 1}"]


def test_more_repeats_than_max_redraws_is_a_value_error(monkeypatch):
    monkeypatch.setattr(extract, "TEMPLATES", (repeating(MAX_REDRAWS + 1),))

    with pytest.raises(ValueError, match="redraws"):
        generate("extract", "dev", 2, 1)


def test_prompts_to_avoid_are_compared_like_check_cases_compares_them(monkeypatch):
    monkeypatch.setattr(extract, "TEMPLATES", (repeating(0),))

    cases = generate("extract", "dev", 1, 1, avoid=["  SAME\n"])
    assert [c.prompt for c in cases] == ["new 1"]


def test_two_draws_that_differ_only_in_case_and_spacing_are_a_repeat(monkeypatch):
    # check-cases would refuse the pair, so generate must draw the second one again.
    prompts = iter(["Same  Prompt", "same prompt\n", "Another prompt"])
    monkeypatch.setattr(extract, "TEMPLATES", (lambda rng: draft(next(prompts)),))

    cases = generate("extract", "dev", 2, 1)
    assert [c.prompt for c in cases] == ["Same  Prompt", "Another prompt"]
