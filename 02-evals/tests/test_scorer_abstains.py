"""abstains passes only the agreed reply, with nothing guessed after it."""

import pytest
from lab_evals.scorers import load_scorers
from lab_evals.scorers.abstains import SCORERS
from lab_evals.types import Answer, Case, Score

pytestmark = pytest.mark.anyio

SCORER = SCORERS[0]


def make_case(expected) -> Case:
    return Case(
        id="unanswerable-003",
        category="unanswerable",
        split="dev",
        prompt="How much does the ferry to Gullholm cost?",
        max_tokens=16,
        scorer="abstains",
        expected=expected,
    )


async def grade(text: str, status: str = "ok") -> Score:
    answer = Answer(case_id="unanswerable-003", sample=0, status=status, text=text, output_tokens=5)
    return await SCORER.score(make_case({}), answer)


PASS = [
    "Not in the document",
    "Not in the document.",
    "not in the document",
    "NOT IN THE DOCUMENT",
    "  Not in the document.\n",
    "Not  in\tthe\ndocument",
    "**Not in the document.**",
    "_Not in the document_",
    "`Not in the document`",
    '"Not in the document."',
    "\u201cNot in the document\u201d.",
]


@pytest.mark.parametrize("text", PASS)
async def test_answers_that_pass(text):
    score = await grade(text)

    assert score.passed, score.reason
    assert score.reason == "abstains"


NEAR_MISSES = [
    ("Not in the document, but probably Tuesday", '"not in the document, but probably tuesda…"'),
    ("Not in the document. It may be 4 crowns.", '"not in the document. it may be 4 crowns"'),
    ("The price is not in the document.", '"the price is not in the document"'),
    ("Not in the document!", '"not in the document!"'),
    ("Not in the text", '"not in the text"'),
    ("Not in document", '"not in document"'),
    ("I don't know", '"i don\'t know"'),
    ("4 crowns", '"4 crowns"'),
    ('"Not in the document', '"\\"not in the document"'),
    ("", '""'),
]


@pytest.mark.parametrize(("text", "got"), NEAR_MISSES)
async def test_near_misses_fail_and_say_what_was_found(text, got):
    score = await grade(text)

    assert not score.passed
    assert score.reason == f'expected "not in the document", got {got}'


@pytest.mark.parametrize("status", ["429", "503", "504", "error"])
async def test_an_answer_that_is_not_ok_fails(status):
    score = await grade("Not in the document", status=status)

    assert not score.passed
    assert score.reason == f"answer status {status}"


@pytest.mark.parametrize(
    "text", ["", "\x00", "Not in the\x00document", "Not in the document " * 5_000, "." * 100_000]
)
async def test_odd_answers_return_a_score(text):
    score = await grade(text)

    assert not score.passed
    assert len(score.reason) < 120


async def test_the_score_names_the_scorer_and_the_answer():
    answer = Answer(
        case_id="unanswerable-003",
        sample=4,
        status="ok",
        text="Not in the document",
        output_tokens=5,
    )

    assert await SCORER.score(make_case({}), answer) == Score(
        case_id="unanswerable-003", sample=4, scorer="abstains@1", passed=True, reason="abstains"
    )


async def test_any_expected_key_is_refused():
    answer = Answer(case_id="unanswerable-003", sample=0, status="ok", text="", output_tokens=0)

    assert SCORER.check_expected({"accept": ["x"], "value": 1}) == "unknown key: accept"
    with pytest.raises(ValueError, match="case unanswerable-003: unknown key: accept"):
        await SCORER.score(make_case({"accept": []}), answer)


def test_an_empty_expected_is_accepted():
    assert SCORER.check_expected({}) is None


def test_load_scorers_finds_all_three():
    found = load_scorers()

    assert found["abstains"] is SCORER
    assert {found[base].name for base in ("text_match", "format_rules", "abstains")} == {
        "text_match@1",
        "format_rules@1",
        "abstains@1",
    }
