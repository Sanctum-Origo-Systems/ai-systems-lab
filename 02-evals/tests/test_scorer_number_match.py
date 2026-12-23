"""number_match passes the number on the last Answer: line, and nothing that only looks like it."""

from types import MappingProxyType

import pytest
from lab_evals.scorers import load_scorers
from lab_evals.scorers.number_match import SCORERS
from lab_evals.types import Answer, Case, Score

pytestmark = pytest.mark.anyio

SCORER = SCORERS[0]
WORKING = "A kite costs 6 and a tail costs 1.\n6 * 7 = 42, so the total is 42.\n"


def make_case(expected) -> Case:
    return Case(
        id="math-012",
        category="math",
        split="dev",
        prompt="What do seven kites cost?",
        max_tokens=256,
        scorer="number_match",
        expected=expected,
    )


async def grade(text: str, value="42", tolerance="0", status: str = "ok") -> Score:
    answer = Answer(case_id="math-012", sample=1, status=status, text=text, output_tokens=12)
    return await SCORER.score(make_case({"value": value, "tolerance": tolerance}), answer)


PASS = [
    ("Answer: 42", "42"),
    ("answer: 42", "42"),
    ("ANSWER:42", "42"),
    ("   Answer: 42", "42"),
    ("**Answer:** 42", "42"),
    ("**Answer**: 42", "42"),
    ("`Answer: 42`", "42"),
    ("_Answer:_ **42**", "42"),
    ("Answer: 42.", "42"),
    ("Answer: 42.0", "42"),
    ("Answer: +42", "42"),
    ("Answer: -42", "-42"),
    ("Answer: \u221242", "-42"),
    ("Answer: $42", "42"),
    ("Answer: \u20ac42", "42"),
    ("Answer: \u00a342.", "42"),
    ("Answer: $-42", "-42"),
    ("Answer: 42%", "42"),
    ("Answer: 42 %", "42"),
    ("Answer: 42 kites.", "42"),
    ("Answer: 42km", "42"),
    ("Answer: $1,234.50", "1234.5"),
    ("Answer: 12,345,678", "12345678"),
    ("Answer: 0.10", "0.1"),
    ("Answer: 0042", "42"),
    (WORKING + "Answer: 42", "42"),
    (WORKING + "Answer: 42\n", "42"),
    ("Answer: 42\r\nThanks!", "42"),
    ("Answer: 41\nWait, I miscounted.\nAnswer: 42", "42"),
    ("Answer: 41\n  **answer:** 42", "42"),
]


@pytest.mark.parametrize(("text", "value"), PASS)
async def test_answers_that_pass(text, value):
    score = await grade(text, value=value)

    assert score.passed, score.reason


NEAR_MISSES = [
    # only the last Answer: line counts, and only a line that starts with it
    ("Answer: 42\nAnswer: 41", "42", "expected 42 ± 0, got 41"),
    ("Answer: 42\nOn second thought:\nAnswer: 41.", "42", "got 41"),
    ("Answer: 42\nAnswer: unsure", "42", 'not one number after Answer: "unsure"'),
    (WORKING, "42", "no line starting with Answer:"),
    (WORKING + "Answer: 41", "42", "got 41"),
    ("The answer is 42.", "42", "no line starting with Answer:"),
    ("The Answer: 42", "42", "no line starting with Answer:"),
    ("Answer 42", "42", "no line starting with Answer:"),
    ("Answer - 42", "42", "no line starting with Answer:"),
    ("Final Answer: 42", "42", "no line starting with Answer:"),
    ("Answers: 42", "42", "no line starting with Answer:"),
    ("An\u017fwer: 42", "42", "no line starting with Answer:"),
    # one number and nothing else
    ("Answer:", "42", 'not one number after Answer: ""'),
    ("Answer: 42 or 43", "42", 'not one number after Answer: "42 or 43"'),
    ("Answer: ¥42", "42", 'not one number after Answer: "¥42"'),
    ("Answer: 42 US dollars", "42", 'not one number after Answer: "42 US dollars"'),
    ("Answer: 42 42", "42", "not one number"),
    ("Answer: about 42", "42", "not one number"),
    ("Answer: 42 kites and tails", "42", "not one number"),
    ("Answer: 42 (approximately)", "42", "not one number"),
    ("Answer: 42%%", "42", "not one number"),
    ("Answer: 42% kites", "42", "not one number"),
    ("Answer: 42..", "42", "not one number"),
    ("Answer: 42!", "42", "not one number"),
    ("Answer: forty-two", "42", "not one number"),
    ("Answer: --42", "42", "not one number"),
    ("Answer: $$42", "42", "not one number"),
    ("Answer: 42$", "42", "not one number"),
    ("Answer: .42", "0.42", "not one number"),
    ("Answer: 42.5.1", "42.5", "not one number"),
    ("Answer: \u0664\u0662", "42", "not one number"),
    # commas only as correct thousands separators
    ("Answer: 1,23", "123", 'not one number after Answer: "1,23"'),
    ("Answer: 1,2345", "12345", "not one number"),
    ("Answer: 1234,567", "1234567", "not one number"),
    ("Answer: 12,34,567", "1234567", "not one number"),
    ("Answer: 0,042", "42", "not one number"),
    ("Answer: ,042", "42", "not one number"),
    ("Answer: 1,234,", "1234", "not one number"),
    ("Answer: 4,2", "42", "not one number"),
    # no exponents, no fractions
    ("Answer: 4.2e1", "42", "not one number"),
    ("Answer: 4.2E1", "42", "not one number"),
    ("Answer: 84/2", "42", "not one number"),
    ("Answer: 41 1/2", "41.5", "not one number"),
    # the wrong number
    ("Answer: -42", "42", "expected 42 ± 0, got -42"),
    ("Answer: 42,000", "42", "got 42000"),
    ("Answer: 42.01", "42", "got 42.01"),
    # broken input
    ("", "42", "no line starting with Answer:"),
    ("Answer: 42\x00", "42", "not one number"),
    ("Answer: 4\x002", "42", "not one number"),
    ("[" * 10_000, "42", "no line starting with Answer:"),
    ("Answer: " + "[" * 10_000, "42", "not one number"),
]


@pytest.mark.parametrize(("text", "value", "reason"), NEAR_MISSES)
async def test_near_misses_fail_with_their_reason(text, value, reason):
    score = await grade(text, value=value)

    assert not score.passed
    assert reason in score.reason


def test_the_tables_are_big_enough():
    assert len(PASS) >= 10
    assert len(NEAR_MISSES) >= 20


async def test_a_pass_says_how_close_it_was():
    score = await grade("Answer: 3.15", value="3.14", tolerance="0.01")

    assert score.reason == "3.15 is within 0.01 of 3.14"


async def test_a_wrong_number_says_what_was_expected():
    score = await grade("Answer: 41", value="42", tolerance="0.5")

    assert score.reason == "expected 42 ± 0.5, got 41"


@pytest.mark.parametrize(
    ("text", "passed"),
    [
        ("Answer: 10.05", True),
        ("Answer: 9.95", True),
        ("Answer: 10.06", False),
        ("Answer: 9.94", False),
        ("Answer: 10.0500", True),
        ("Answer: 10.0501", False),
    ],
)
async def test_a_value_exactly_at_the_tolerance_passes_and_the_next_hundredth_fails(text, passed):
    score = await grade(text, value="10", tolerance="0.05")

    assert score.passed is passed, score.reason


async def test_decimals_are_exact():
    assert (await grade("Answer: 0.3", value="0.1", tolerance="0.2")).passed
    assert not (await grade("Answer: 0.30000000000000004", value="0.1", tolerance="0.2")).passed


@pytest.mark.parametrize(
    ("text", "value", "tolerance"),
    [
        ("Answer: 10000000000000000000000000000001", "0", "10000000000000000000000000000000"),
        ("Answer: 999", "-2", "1000"),
        ("Answer: 1.0000000000000000000000000000001", "1", "0"),
    ],
)
async def test_the_comparison_never_rounds(text, value, tolerance):
    score = await grade(text, value=value, tolerance=tolerance)

    assert not score.passed


async def test_a_long_text_after_the_colon_is_cut_short_in_the_reason():
    score = await grade("Answer: " + "x" * 500)

    assert score.reason == f'not one number after Answer: "{"x" * 40}…"'


@pytest.mark.parametrize("status", ["429", "503", "504", "error"])
async def test_an_answer_that_is_not_ok_fails_whatever_its_text(status):
    score = await grade("Answer: 42", status=status)

    assert not score.passed
    assert score.reason == f"answer status {status}"


async def test_the_score_names_the_answer_and_the_scorer():
    score = await grade("Answer: 42")

    assert score == Score(
        case_id="math-012",
        sample=1,
        scorer="number_match@3",
        passed=True,
        reason="42 is within 0 of 42",
    )


@pytest.mark.parametrize(
    "expected",
    [
        {"value": "42", "tolerance": "0"},
        {"value": "-3.25", "tolerance": "0.01"},
        {"value": "0", "tolerance": "-0"},
        MappingProxyType({"value": "1234.5", "tolerance": "0.5"}),
    ],
)
def test_check_expected_accepts_decimal_strings(expected):
    assert SCORER.check_expected(expected) is None


@pytest.mark.parametrize(
    ("expected", "message"),
    [
        ({"tolerance": "0"}, "missing key: value"),
        ({"value": "42"}, "missing key: tolerance"),
        ({"value": "42", "tolerance": "0", "unit": "kites"}, "unknown key: unit"),
        ({"value": 42, "tolerance": "0"}, "value: expected a string, got int"),
        ({"value": "42", "tolerance": 0.5}, "tolerance: expected a string, got float"),
        ({"value": "42", "tolerance": None}, "tolerance: expected a string, got NoneType"),
        ({"value": "forty-two", "tolerance": "0"}, 'value: "forty-two" is not a decimal'),
        ({"value": "4.2e1", "tolerance": "0"}, 'value: "4.2e1" is not a decimal'),
        ({"value": "1,234", "tolerance": "0"}, 'value: "1,234" is not a decimal'),
        ({"value": "NaN", "tolerance": "0"}, 'value: "NaN" is not a decimal'),
        ({"value": " 42", "tolerance": "0"}, 'value: " 42" is not a decimal'),
        ({"value": "42", "tolerance": "Infinity"}, 'tolerance: "Infinity" is not a decimal'),
        ({"value": "42", "tolerance": "-0.01"}, "tolerance: -0.01 is below 0"),
    ],
)
def test_check_expected_names_what_is_wrong(expected, message):
    assert SCORER.check_expected(expected) == message


async def test_scoring_a_case_with_a_wrong_expected_raises():
    answer = Answer(case_id="math-012", sample=0, status="ok", text="Answer: 42", output_tokens=3)

    with pytest.raises(ValueError, match="case math-012: tolerance: -1 is below 0"):
        await SCORER.score(make_case({"value": "42", "tolerance": "-1"}), answer)


def test_load_scorers_finds_number_match():
    assert load_scorers()["number_match"] is SCORER
    assert SCORER.name == "number_match@3"


# Markup around the Answer: line, as models write it (#325). The shapes from the Bedrock run come
# first: a $$ block around \text{Answer: } N, \text{Answer: N}, \boxed{Answer: N} and a heading.
MARKUP = [
    "$$\n\\text{Answer: } 42\n$$",
    WORKING + "$$\n\\text{Answer: } 42\n$$",
    "\\text{Answer: 42}",
    "\\boxed{Answer: 42}",
    "### **Answer: 42**",
    "$$\\text{Answer: } 42$$",
    "$\\text{Answer: } 42$",
    "\\[ \\text{Answer: } 42 \\]",
    "\\( \\text{Answer: } 42 \\)",
    "\\textbf{Answer:} 42",
    "\\text{Answer: } \\boxed{42}",
    "\\boxed{\\text{Answer: } 42}",
    "\\text{Answer: } 42 \\text{ kites}",
    "# Answer: 42",
    "  ## Answer: 42",
    "> Answer: 42",
    "> ### **Answer:** 42",
    "#Answer:42",
    "$$ \\text{Answer: } \\$42 $$",
]


@pytest.mark.parametrize("text", MARKUP)
async def test_markup_around_the_answer_line_is_unwrapped(text):
    score = await grade(text)

    assert score.passed, score.reason
    assert score.reason == "42 is within 0 of 42"


@pytest.mark.parametrize("text", MARKUP)
async def test_markup_around_a_wrong_number_still_fails(text):
    score = await grade(text.replace("42", "41"))

    assert not score.passed
    assert score.reason == "expected 42 ± 0, got 41"


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("\\text{Answer: } 12.5\\%", "12.5"),
        ("$$\\text{Answer: } 1{,}234.50$$", "1234.5"),
        ("\\text{Answer: } -42", "-42"),
        ("\\text{Answer: } \u221242", "-42"),
    ],
)
async def test_latex_escapes_become_what_they_stand_for(text, value):
    score = await grade(text, value=value)

    assert score.passed, score.reason


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        # the marker is still required: a box alone may be a step of the working
        ("$$\n\\boxed{42}\n$$", "no line starting with Answer:"),
        ("\\boxed{42}", "no line starting with Answer:"),
        ("### Final Answer: 42", "no line starting with Answer:"),
        ("### Final Answer:\n$$\n\\boxed{42}\n$$", "no line starting with Answer:"),
        ("\\text{The answer: } 42", "no line starting with Answer:"),
        ("\\textit{Answer: 42}", "no line starting with Answer:"),
        ("$$ \\text{Answer: } 42", "no line starting with Answer:"),
        # the number rules after the colon are unchanged
        ("\\text{Answer: } 4.2e1", "not one number"),
        ("\\text{Answer: } 84/2", "not one number"),
        ("\\text{Answer: } \\frac{84}{2}", "not one number"),
        ("\\text{Answer: } 1{,}23", "not one number"),
        ("\\text{Answer: } 42 \\text{ US dollars}", "not one number"),
        # the last Answer: line still wins, whichever is marked up
        ("$$\n\\text{Answer: } 42\n$$\nAnswer: 41", "got 41"),
        ("Answer: 42\n### **Answer: 41**", "got 41"),
        # broken markup never raises or hangs
        ("\\boxed{" * 2_000 + "Answer: 42", "no line starting with Answer:"),
        ("\\text{" * 5_000, "no line starting with Answer:"),
        ("#" * 10_000, "no line starting with Answer:"),
    ],
)
async def test_markup_never_passes_what_plain_text_would_fail(text, reason):
    score = await grade(text)

    assert not score.passed
    assert reason in score.reason


@pytest.mark.parametrize(("text", "value"), PASS)
async def test_a_plain_answer_line_is_left_exactly_as_it_was(text, value):
    from lab_evals.scorers.number_match import _unwrap

    for line in text.splitlines():
        assert _unwrap(line) == line


async def test_deeply_nested_markup_unwraps_in_time():
    score = await grade("\\boxed{" * 2_000 + "Answer: 42" + "}" * 2_000)

    assert score.passed, score.reason


# The shape that failed under number_match@2: working, then a last line with an emoji before the
# bold marker. The number here is fictitious.
DECORATED = [
    WORKING + "✅ **Answer: 42**",
    "✅ Answer: 42",
    "✅Answer: 42",
    "→**Answer:**42",
    "✔️ Answer: 42",
    "👉 **Answer:** 42",
    "- Answer: 42",
    "* Answer: 42",
    "+ Answer: 42",
    "• Answer: 42",
    "→ Answer: 42",
    "— Answer: 42",
    "=> Answer: 42",
    "~ Answer: 42",
    "\u00a0✅\u200d Answer: 42",
    "> ✅ **Answer: 42**",
    "### ✅ **Answer: 42**",
    "✅ ### Answer: 42",
    "- **Answer**: 42",
    # decoration before math delimiters, and inside them
    "✅ $$\\text{Answer: } 42$$",
    "- $\\text{Answer: } 42$",
    "✅ \\boxed{Answer: 42}",
    "$$ ✅ \\text{Answer: } 42 $$",
    "\\text{✅ Answer: } 42",
]


@pytest.mark.parametrize("text", DECORATED)
async def test_decoration_before_the_marker_is_ignored(text):
    score = await grade(text)

    assert score.passed, score.reason
    assert score.reason == "42 is within 0 of 42"


@pytest.mark.parametrize("text", DECORATED)
async def test_decoration_around_a_wrong_number_still_fails(text):
    score = await grade(text.replace("42", "41"))

    assert not score.passed
    assert score.reason == "expected 42 ± 0, got 41"


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("- Answer: -5", "-5"),
        ("- Answer: 5", "5"),
        ("– Answer: \u22125", "-5"),
        ("✅ Answer: $-5", "-5"),
    ],
)
async def test_a_bullet_never_becomes_the_sign(text, value):
    score = await grade(text, value=value)

    assert score.passed, score.reason


async def test_a_dash_bullet_before_a_positive_answer_is_not_a_minus():
    score = await grade("- Answer: 5", value="-5")

    assert not score.passed
    assert score.reason == "expected -5 ± 0, got 5"


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        # a letter or digit before the marker still fails
        ("✅ Final Answer: 42", "no line starting with Answer:"),
        ("### ✅ Final Answer: 42", "no line starting with Answer:"),
        ("✅ The Answer: 42", "no line starting with Answer:"),
        ("1. Answer: 42", "no line starting with Answer:"),
        ("1) Answer: 42", "no line starting with Answer:"),
        ("① Answer: 42", "no line starting with Answer:"),
        ("a) Answer: 42", "no line starting with Answer:"),
        ("✅ Step 3 Answer: 42", "no line starting with Answer:"),
        ("✅ 最终 Answer: 42", "no line starting with Answer:"),
        ("é Answer: 42", "no line starting with Answer:"),
        # math markup is unwrapping's to decide, never skipped as decoration
        ("$$ \\text{Answer: } 42", "no line starting with Answer:"),
        ("$Answer: 42", "no line starting with Answer:"),
        ("(Answer: 42", "no line starting with Answer:"),
        ("[Answer: 42", "no line starting with Answer:"),
        ("{Answer: 42", "no line starting with Answer:"),
        (")Answer: 42", "no line starting with Answer:"),
        ("]Answer: 42", "no line starting with Answer:"),
        ("}Answer: 42", "no line starting with Answer:"),
        ("\\, Answer: 42", "no line starting with Answer:"),
        ("✅ $$Answer: 42", "no line starting with Answer:"),
        ("✅ \\boxed{42}", "no line starting with Answer:"),
        # the number rules after the colon are unchanged
        ("✅ Answer: 42 US dollars", "not one number"),
        ("✅ Answer: 42 ✅", "not one number"),
        ("- Answer: --42", "not one number"),
        ("✅ Answer:", 'not one number after Answer: ""'),
        # the marker must still be the last Answer: line
        ("✅ Answer: 42\nAnswer: 41", "got 41"),
        ("Answer: 42\n✅ Answer: 41", "got 41"),
        ("✅ Answer: 42\n- Answer: 41", "got 41"),
        # decoration alone is no marker
        (WORKING + "✅ 42", "no line starting with Answer:"),
        ("✅" * 10_000, "no line starting with Answer:"),
        ("✅" * 10_000 + "Answer: " + "[" * 10_000, "not one number"),
    ],
)
async def test_decoration_never_passes_what_plain_text_would_fail(text, reason):
    score = await grade(text)

    assert not score.passed
    assert reason in score.reason


@pytest.mark.parametrize(("text", "value"), PASS)
async def test_every_line_version_2_passed_reads_the_same(text, value):
    from lab_evals.scorers.number_match import _ANSWER, _marker, _unwrap

    for line in text.splitlines():
        before = _ANSWER.fullmatch(_unwrap(line))
        if before:
            after = _marker(line)
            assert after is not None
            assert after[1] == before[1]


@pytest.mark.parametrize("text", MARKUP)
async def test_every_marked_up_line_version_2_passed_reads_the_same(text):
    from lab_evals.scorers.number_match import _ANSWER, _marker, _unwrap

    for line in text.splitlines():
        before = _ANSWER.fullmatch(_unwrap(line))
        if before:
            after = _marker(line)
            assert after is not None
            assert after[1] == before[1]
