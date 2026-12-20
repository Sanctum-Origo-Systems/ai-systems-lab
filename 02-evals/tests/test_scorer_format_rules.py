"""format_rules passes an answer only if every rule holds, and names the first one that doesn't."""

import re

import pytest
from lab_evals.scorers import load_scorers
from lab_evals.scorers.format_rules import SCORERS
from lab_evals.types import Answer, Case, Score

pytestmark = pytest.mark.anyio

SCORER = SCORERS[0]
THREE = "- The harbour opens at six\n- Boats leave from pier 4\n- Tickets cost 3 crowns"
WORDS_20 = " ".join(f"w{number}" for number in range(20))


def make_case(expected) -> Case:
    return Case(
        id="format-021",
        category="format",
        split="dev",
        prompt="Describe the harbour at Gullholm in three bullets.",
        max_tokens=128,
        scorer="format_rules",
        expected=expected,
    )


async def grade(text: str, *rules, status: str = "ok") -> Score:
    answer = Answer(case_id="format-021", sample=1, status=status, text=text, output_tokens=30)
    return await SCORER.score(make_case({"rules": list(rules)}), answer)


def bullets(count):
    return {"rule": "bullets", "count": count}


def lines(count):
    return {"rule": "lines", "count": count}


def max_words(count):
    return {"rule": "max_words", "count": count}


def min_words(count):
    return {"rule": "min_words", "count": count}


def forbidden_characters(characters):
    return {"rule": "forbidden_characters", "characters": characters}


def required_words(*words):
    return {"rule": "required_words", "words": list(words)}


def forbidden_words(*words):
    return {"rule": "forbidden_words", "words": list(words)}


def letter_case(value):
    return {"rule": "letter_case", "value": value}


PASS = [
    (THREE, bullets(3)),
    ("* one\n* two\n* three", bullets(3)),
    ("\u2022 one\n\u2022 two\n\u2022 three", bullets(3)),
    ("1. one\n2. two\n3) three", bullets(3)),
    ("10. ten\n11. eleven", bullets(2)),
    ("  - one\n\n\t- two\n   \n- three\n", bullets(3)),
    ("- one\r\n- two\r\n- three", bullets(3)),
    ("-  wide gap", bullets(1)),
    ("First line\nSecond line", lines(2)),
    ("\nFirst line\n\n   \nSecond line\n\n", lines(2)),
    ("- a bullet is a line", lines(1)),
    (WORDS_20, max_words(20)),
    ("Short.", max_words(20)),
    ("1. one\n2. two", max_words(2)),
    ("room_12", max_words(2)),
    ("don't stop the cross-harbour ferry", max_words(5)),
    ("x \u2014 y", max_words(2)),
    ("one two three four five six seven eight nine ten", min_words(10)),
    (WORDS_20, min_words(20)),
    ("The harbour opens at six", forbidden_characters(",;")),
    ("- no commas here", forbidden_characters(",;")),
    ("The harbour opens at six", required_words("harbour")),
    ("THE HARBOUR OPENS", required_words("harbour", "opens")),
    ("The harbour's gate", required_words("harbour's")),
    ("A cross-harbour ferry", required_words("cross-harbour")),
    ("Caf\u00e9 at the pier", required_words("Cafe\u0301")),
    ("1. one\n2. two", forbidden_words("1", "2")),
    ("A category of boats", forbidden_words("cat")),
    ("An everyday sight", forbidden_words("very")),
    ("The harbour is quiet", forbidden_words("very", "really")),
    ("the harbour opens at 6, - and closes!", letter_case("lower")),
    ("THE HARBOUR OPENS AT 6.", letter_case("upper")),
    ("\u00e9t\u00e9 \u5c71", letter_case("lower")),
    ("- harbour\n- pier\n- boats", bullets(3), letter_case("lower"), max_words(3)),
]


@pytest.mark.parametrize(("text", "rules"), [(text, rules) for text, *rules in PASS])
async def test_answers_that_pass(text, rules):
    score = await grade(text, *rules)

    assert score.passed, score.reason
    assert score.reason == "all rules hold"


NEAR_MISSES = [
    (
        "Here are three:\n" + THREE,
        bullets(3),
        'bullets: line 1 is not a bullet: "Here are three:"',
    ),
    (THREE + "\n- Gulls nest on the roof", bullets(3), "bullets: expected 3 bullets, got 4"),
    ("- one\n- two", bullets(3), "bullets: expected 3 bullets, got 2"),
    (THREE + "\nThat's all.", bullets(3), 'bullets: line 4 is not a bullet: "That\'s all."'),
    ("-one\n-two\n-three", bullets(3), 'bullets: line 1 is not a bullet: "-one"'),
    ("+ one\n+ two", bullets(2), 'bullets: line 1 is not a bullet: "+ one"'),
    ("1: one\n2: two", bullets(2), 'bullets: line 1 is not a bullet: "1: one"'),
    ("**one**\n**two**", bullets(2), 'bullets: line 1 is not a bullet: "**one**"'),
    ("1.5 crowns\n2.5 crowns", bullets(2), 'bullets: line 1 is not a bullet: "1.5 crowns"'),
    ("a. one\nb. two", bullets(2), 'bullets: line 1 is not a bullet: "a. one"'),
    ("- one\n-\n- three", bullets(3), 'bullets: line 2 is not a bullet: "-"'),
    ("One line", lines(2), "lines: expected 2 lines, got 1"),
    ("One\nTwo\nThree", lines(2), "lines: expected 2 lines, got 3"),
    (WORDS_20 + " w20", max_words(20), "max_words: expected at most 20 words, got 21"),
    ("1. one two\n2. three", max_words(2), "max_words: expected at most 2 words, got 3"),
    ("one two three", min_words(10), "min_words: expected at least 10 words, got 3"),
    ("- \u2014 - * ...", min_words(1), "min_words: expected at least 1 words, got 0"),
    (
        "The harbour, at six",
        forbidden_characters(",;"),
        'forbidden_characters: found forbidden character ","',
    ),
    (
        "Six; or seven",
        forbidden_characters(",;"),
        'forbidden_characters: found forbidden character ";"',
    ),
    (
        "- one\n- two",
        forbidden_characters("-"),
        'forbidden_characters: found forbidden character "-"',
    ),
    ("A category of boats", required_words("cat"), 'required_words: missing required word "cat"'),
    ("The harbours", required_words("harbour"), 'required_words: missing required word "harbour"'),
    (
        "The harbour's gate",
        required_words("harbour"),
        'required_words: missing required word "harbour"',
    ),
    (
        "The harbour opens",
        required_words("harbour", "pier"),
        'required_words: missing required word "pier"',
    ),
    ("A cat sat", forbidden_words("cat"), 'forbidden_words: found forbidden word "cat"'),
    ("A VERY big boat", forbidden_words("very"), 'forbidden_words: found forbidden word "very"'),
    ("A very big boat", forbidden_words("Very"), 'forbidden_words: found forbidden word "very"'),
    ("**very** big", forbidden_words("very"), 'forbidden_words: found forbidden word "very"'),
    (
        "the harbour opens at Six",
        letter_case("lower"),
        'letter_case: found "S", which is not lower case',
    ),
    ("THE HARBOUR OPENs", letter_case("upper"), 'letter_case: found "s", which is not upper case'),
    ("caf\u00c9", letter_case("lower"), 'letter_case: found "\u00c9", which is not lower case'),
    (
        "\u01c5 is titlecase",
        letter_case("lower"),
        'letter_case: found "\u01c5", which is not lower case',
    ),
]


@pytest.mark.parametrize(
    ("text", "rule", "reason"), NEAR_MISSES, ids=[reason for _, _, reason in NEAR_MISSES]
)
async def test_near_misses_fail_and_name_the_rule(text, rule, reason):
    score = await grade(text, rule)

    assert not score.passed
    assert score.reason == reason


async def test_with_two_rules_the_reason_names_the_one_that_broke():
    rules = (bullets(3), max_words(10))
    breaks_second = "- one two three\n- four five six\n- seven eight nine ten eleven"

    score = await grade(breaks_second, *rules)

    assert not score.passed
    assert score.reason == "max_words: expected at most 10 words, got 11"


async def test_with_two_broken_rules_the_reason_names_the_first():
    score = await grade("A VERY, long answer", forbidden_words("very"), forbidden_characters(","))

    assert score.reason == 'forbidden_words: found forbidden word "very"'


@pytest.mark.parametrize("text", ["", " ", "\n\n", "\t \r\n"])
@pytest.mark.parametrize(
    "rules",
    [
        [max_words(20)],
        [forbidden_characters(",")],
        [forbidden_words("very")],
        [letter_case("lower")],
    ],
)
async def test_an_empty_answer_fails_every_rule_set(text, rules):
    score = await grade(text, *rules)

    assert not score.passed
    assert score.reason == "empty answer"


@pytest.mark.parametrize("status", ["429", "503", "504", "error"])
async def test_an_answer_that_is_not_ok_fails(status):
    score = await grade("", max_words(20), status=status)

    assert not score.passed
    assert score.reason == f"answer status {status}"


EVERY_RULE = [
    bullets(3),
    lines(3),
    max_words(20),
    min_words(1),
    forbidden_characters(";"),
    required_words("harbour"),
    forbidden_words("very"),
    letter_case("lower"),
]


@pytest.mark.parametrize(
    "text",
    [
        "\x00",
        "- harbour\x00\n- pier\n- boats",
        "harbour " * 12_500,
        "- " * 50_000,
        "1" * 100_000,
        "'-" * 50_000,
        "\ud800",
    ],
)
async def test_odd_answers_return_a_score(text):
    score = await grade(text, *EVERY_RULE)

    assert isinstance(score.passed, bool)
    assert len(score.reason) < 120


async def test_the_score_names_the_scorer_and_the_answer():
    answer = Answer(case_id="format-021", sample=3, status="ok", text=THREE, output_tokens=20)

    assert await SCORER.score(make_case({"rules": [bullets(3)]}), answer) == Score(
        case_id="format-021",
        sample=3,
        scorer="format_rules@1",
        passed=True,
        reason="all rules hold",
    )


REFUSED = [
    ({}, "missing key: rules"),
    ({"rules": [bullets(3)], "rule": "bullets"}, "unknown key: rule"),
    ({"rules": bullets(3)}, "rules: expected a list, got dict"),
    ({"rules": []}, "rules: empty list"),
    ({"rules": ["bullets"]}, "rules[0]: expected an object, got str"),
    ({"rules": [{"count": 3}]}, "rules[0]: missing key: rule"),
    ({"rules": [{"rule": 3}]}, "rules[0].rule: expected a string, got int"),
    ({"rules": [bullets(3), {"rule": "colour"}]}, 'rules[1]: unknown rule "colour"'),
    ({"rules": [{"rule": "bullets"}]}, "rules[0]: missing key: count"),
    ({"rules": [{"rule": "bullets", "count": 3, "words": []}]}, "rules[0]: unknown key: words"),
    ({"rules": [bullets(True)]}, "rules[0].count: expected a whole number, got bool"),
    ({"rules": [lines(2.0)]}, "rules[0].count: expected a whole number, got float"),
    ({"rules": [max_words("20")]}, "rules[0].count: expected a whole number, got str"),
    ({"rules": [min_words(0)]}, "rules[0].count: must be at least 1, got 0"),
    ({"rules": [bullets(-1)]}, "rules[0].count: must be at least 1, got -1"),
    ({"rules": [forbidden_characters("")]}, "rules[0].characters: empty string"),
    ({"rules": [forbidden_characters([","])]}, "rules[0].characters: expected a string, got list"),
    (
        {"rules": [{"rule": "required_words", "words": "harbour"}]},
        "rules[0].words: expected a list, got str",
    ),
    ({"rules": [required_words()]}, "rules[0].words: empty list"),
    ({"rules": [forbidden_words("very", "")]}, "rules[0].words[1]: empty string"),
    ({"rules": [forbidden_words(3)]}, "rules[0].words[0]: expected a string, got int"),
    ({"rules": [required_words("New York")]}, 'rules[0].words[0]: "New York" is not one word'),
    ({"rules": [required_words("cat,")]}, 'rules[0].words[0]: "cat," is not one word'),
    ({"rules": [letter_case("title")]}, 'rules[0].value: expected lower or upper, got "title"'),
    ({"rules": [letter_case(None)]}, "rules[0].value: expected a string, got NoneType"),
]


@pytest.mark.parametrize(("expected", "message"), REFUSED, ids=[message for _, message in REFUSED])
async def test_unusable_expected_is_refused(expected, message):
    answer = Answer(case_id="format-021", sample=0, status="ok", text=THREE, output_tokens=20)

    assert SCORER.check_expected(expected) == message
    with pytest.raises(ValueError, match=re.escape(f"case format-021: {message}")):
        await SCORER.score(make_case(expected), answer)


def test_every_rule_is_accepted():
    assert SCORER.check_expected({"rules": EVERY_RULE}) is None


def test_load_scorers_finds_it():
    assert load_scorers()["format_rules"] is SCORER
