"""text_match passes a whole answer equal to an accepted one, and nothing that only contains it."""

import re

import pytest
from lab_evals.scorers import load_scorers
from lab_evals.scorers.text_match import SCORERS, normalize
from lab_evals.types import Answer, Case, Score

pytestmark = pytest.mark.anyio

SCORER = SCORERS[0]
ACCEPT = ["Tuesday", "on Tuesday"]


def make_case(expected) -> Case:
    return Case(
        id="extract-007",
        category="extract",
        split="dev",
        prompt="On which day does the ferry to Gullholm leave?",
        max_tokens=16,
        scorer="text_match",
        expected=expected,
    )


async def grade(text: str, accept=ACCEPT, status: str = "ok") -> Score:
    answer = Answer(case_id="extract-007", sample=2, status=status, text=text, output_tokens=3)
    return await SCORER.score(make_case({"accept": accept}), answer)


PASS = [
    "Tuesday",
    "tuesday",
    "TUESDAY",
    "Tuesday.",
    "  Tuesday\n",
    "On Tuesday",
    "on   Tuesday",
    "on\tTuesday",
    "**Tuesday**",
    "_Tuesday_",
    "`Tuesday`",
    '"Tuesday"',
    "'Tuesday'",
    "\u201cTuesday\u201d",
    "\u2018Tuesday\u2019",
    '**"Tuesday."**',
    '"Tuesday".',
    '`"Tuesday"`.',
    "Tuesday...",
    "**On Tuesday.**\n",
]


@pytest.mark.parametrize("text", PASS)
async def test_answers_that_pass(text):
    score = await grade(text)

    assert score.passed, score.reason
    assert score.reason.startswith("matches ")


NEAR_MISSES = [
    ("not Tuesday", '"not tuesday"'),
    ("Tuesday or Wednesday", '"tuesday or wednesday"'),
    ("It leaves on Tuesday.", '"it leaves on tuesday"'),
    ("Tuesday, I think", '"tuesday, i think"'),
    ("Wednesday", '"wednesday"'),
    ("Tues", '"tues"'),
    ("Not in the document", '"not in the document"'),
    ('"Tuesday', '"\\"tuesday"'),
    ("\u201cTuesday", '"\u201ctuesday"'),
    ('"Tuesday\u201d', '"\\"tuesday\u201d"'),
    ("Tuesday!", '"tuesday!"'),
    ("Tue sday", '"tue sday"'),
    ("", '""'),
]


@pytest.mark.parametrize(("text", "got"), NEAR_MISSES)
async def test_near_misses_fail_and_say_what_was_found(text, got):
    score = await grade(text)

    assert not score.passed
    assert score.reason == f"not an accepted answer: {got}"


@pytest.mark.parametrize(
    ("text", "normal"),
    [
        ('**"Tuesday."**', "tuesday"),
        ("`Tuesday`", "tuesday"),
        ("room_12", "room_12"),
        ("**room_12**", "room_12"),
        ("the *blue* door", "the *blue* door"),
        ("the  `blue`\n door.", "the `blue` door"),
        ('"Tuesday', '"tuesday'),
        ("Tuesday'", "tuesday'"),
        ('"a" and "b"', 'a" and "b'),
        ("3.5", "3.5"),
        ("v1.2.", "v1.2"),
        ("'", "'"),
        ("\"'\u201cTuesday\u201d'\"", "tuesday"),
        ("Cafe\u0301", "caf\u00e9"),
        ("Stra\u00dfe", "strasse"),
        ("**", ""),
        ("", ""),
    ],
)
def test_normalize_strips_only_around_the_answer(text, normal):
    assert normalize(text) == normal


async def test_room_12_keeps_its_underscore():
    assert (await grade("room_12", accept=["room 12"])).passed is False
    assert (await grade("**room_12**", accept=["room_12"])).passed


async def test_accepted_texts_are_normalized_too():
    score = await grade("caf\u00e9", accept=['**"Cafe\u0301."**'])

    assert score.passed, score.reason


@pytest.mark.parametrize("status", ["429", "503", "504", "error"])
async def test_an_answer_that_is_not_ok_fails(status):
    score = await grade("", status=status)

    assert not score.passed
    assert score.reason == f"answer status {status}"


@pytest.mark.parametrize(
    "text",
    ["", "\x00", "Tues\x00day", "Tuesday " * 12_500, "." * 100_000, '"' * 100_000, "\ud800"],
)
async def test_odd_answers_return_a_score(text):
    score = await grade(text)

    assert not score.passed
    assert len(score.reason) < 100


async def test_the_score_names_the_scorer_and_the_answer():
    score = await grade("Tuesday")

    assert score == Score(
        case_id="extract-007",
        sample=2,
        scorer="text_match@1",
        passed=True,
        reason='matches "tuesday"',
    )


@pytest.mark.parametrize(
    ("expected", "message"),
    [
        ({}, "missing key: accept"),
        ({"accept": ["Tuesday"], "value": "Tuesday"}, "unknown key: value"),
        ({"accept": "Tuesday"}, "accept: expected a list, got str"),
        ({"accept": []}, "accept: empty list"),
        ({"accept": ["Tuesday", 2]}, "accept[1]: expected a string, got int"),
        ({"accept": ["Tuesday", ""]}, "accept[1]: empty string after normalizing"),
        ({"accept": ['"**"']}, "accept[0]: empty string after normalizing"),
    ],
)
async def test_unusable_expected_is_refused(expected, message):
    answer = Answer(case_id="extract-007", sample=0, status="ok", text="Tuesday", output_tokens=1)

    assert SCORER.check_expected(expected) == message
    with pytest.raises(ValueError, match=re.escape(f"case extract-007: {message}")):
        await SCORER.score(make_case(expected), answer)


def test_usable_expected_is_accepted():
    assert SCORER.check_expected({"accept": ACCEPT}) is None


def test_load_scorers_finds_it():
    assert load_scorers()["text_match"] is SCORER
