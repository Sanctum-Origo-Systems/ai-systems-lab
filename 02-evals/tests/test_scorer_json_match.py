"""json_match passes one JSON object equal to the expected one, and nothing that looks like it."""

from types import MappingProxyType

import pytest
from lab_evals.scorers import load_scorers
from lab_evals.scorers.json_match import MAX_DEPTH, SCORERS
from lab_evals.types import Answer, Case, Score

pytestmark = pytest.mark.anyio

SCORER = SCORERS[0]
ORDER = {
    "order": {
        "id": "ORD-0042",
        "items": [{"sku": "KITE-RED", "qty": 2}, {"sku": "TAIL-BLUE", "qty": 1}],
        "paid": True,
        "note": None,
    }
}
ORDER_TEXT = (
    '{"order": {"id": "ORD-0042", "items": [{"sku": "KITE-RED", "qty": 2}, '
    '{"sku": "TAIL-BLUE", "qty": 1}], "paid": true, "note": null}}'
)


def make_case(expected) -> Case:
    return Case(
        id="extract-007",
        category="extract",
        split="dev",
        prompt="Return the order as JSON.",
        max_tokens=128,
        scorer="json_match",
        expected=expected,
    )


async def grade(value, text: str, status: str = "ok") -> Score:
    answer = Answer(case_id="extract-007", sample=3, status=status, text=text, output_tokens=9)
    return await SCORER.score(make_case({"value": value}), answer)


PASS = [
    ({"total": 12}, '{"total": 12}'),
    ({"total": 12}, '\n  {"total": 12}  \n'),
    ({"total": 12}, '```json\n{"total": 12}\n```'),
    ({"total": 12}, '```\n{"total": 12}\n```'),
    ({"total": 12}, '```json\r\n{"total": 12}\r\n```'),
    ({"total": 12}, '{"total": 12.0}'),
    ({"total": 12}, '{"total": 1.2e1}'),
    ({"total": 3.0}, '{"total": 3}'),
    ({"rate": 0.1}, '{"rate": 0.10}'),
    ({"a": 1, "b": 2}, '{"b": 2, "a": 1}'),
    ({"name": "Caf\u00e9"}, '{"name": "Cafe\u0301"}'),
    ({"name": "Cafe\u0301"}, '{"name": "Caf\\u00e9"}'),
    ({"Caf\u00e9": 1}, '{"Cafe\u0301": 1}'),
    ({}, "{}"),
    (ORDER, ORDER_TEXT),
    (ORDER, "```json\n" + ORDER_TEXT + "\n```"),
    ({"note": "[" * 10_000}, '{"note": "' + "[" * 10_000 + '"}'),
    ({"note": 'say "[{" twice\\'}, '{"note": "say \\"[{\\" twice\\\\"}'),
    ({"big": 10**30}, '{"big": 1000000000000000000000000000000}'),
    ({"list": [1, "two", None, False, [3]]}, '{"list": [1.0, "two", null, false, [3]]}'),
]


@pytest.mark.parametrize(("value", "text"), PASS)
async def test_answers_that_pass(value, text):
    score = await grade(value, text)

    assert score.passed, score.reason
    assert score.reason == "equal"


NEAR_MISSES = [
    # JSON types are strict
    ({"total": 12}, '{"total": "12"}', 'field total: expected 12, got "12"'),
    ({"total": 1}, '{"total": true}', "field total: expected 1, got true"),
    ({"paid": True}, '{"paid": 1}', "field paid: expected true, got 1"),
    ({"paid": False}, '{"paid": 0}', "field paid: expected false, got 0"),
    ({"paid": False}, '{"paid": null}', "field paid: expected false, got null"),
    ({"note": None}, '{"note": ""}', 'field note: expected null, got ""'),
    ({"note": None}, '{"note": false}', "field note: expected null, got false"),
    ({"total": 12}, '{"total": [12]}', "field total: expected 12, got a list"),
    ({"total": [12]}, '{"total": {"0": 12}}', "field total: expected a list, got an object"),
    ({"total": {"eur": 12}}, '{"total": 12}', "field total: expected an object, got 12"),
    ({"total": 12}, '{"total": 12.5}', "field total: expected 12, got 12.5"),
    ({"rate": 0.1}, '{"rate": 0.11}', "field rate: expected 0.1, got 0.11"),
    # null isn't a missing field, and extra or missing fields fail at any depth
    ({"total": 12, "note": None}, '{"total": 12}', "field note: missing"),
    ({"total": 12}, '{"total": 12, "note": null}', "field note: not expected"),
    (ORDER, ORDER_TEXT.replace('"paid": true, ', ""), "field order.paid: missing"),
    (ORDER, ORDER_TEXT.replace('"qty": 1}', '"qty": 1, "gift": false}'), "items[1].gift: not"),
    (ORDER, ORDER_TEXT.replace('"qty": 1}', '"qty": "1"}'), 'items[1].qty: expected 1, got "1"'),
    # duplicate keys fail even when the last value is right
    ({"total": 12}, '{"total": 11, "total": 12}', 'duplicate field "total"'),
    ({"o": {"t": 12}}, '{"o": {"t": 12, "t": 12}}', 'duplicate field "t"'),
    ({"Caf\u00e9": 1}, '{"Caf\u00e9": 1, "Cafe\u0301": 1}', "duplicate field"),
    # strings: case and spaces count
    ({"name": "Kite"}, '{"name": "kite"}', 'field name: expected "Kite", got "kite"'),
    ({"name": "Kite"}, '{"name": "Kite "}', 'expected "Kite", got "Kite "'),
    ({"name": "red kite"}, '{"name": "red  kite"}', "field name"),
    # lists keep their order and length
    ({"ids": [1, 2]}, '{"ids": [2, 1]}', "field ids[0]: expected 1, got 2"),
    ({"ids": [1, 2]}, '{"ids": [1, 2, 3]}', "field ids: expected 2 items, got 3"),
    # the whole answer is the object
    ({"total": 12}, '{"total": 12}\nHope this helps!', "text after the JSON object"),
    ({"total": 12}, 'Sure! {"total": 12}', "not JSON"),
    ({"total": 12}, '{"total": 12} {"total": 12}', "text after the JSON object"),
    ({"total": 12}, '{"total": 12}\n{"total": 12}', "text after the JSON object"),
    ({"total": 12}, '```json\n{"total": 12}\n```\nDone.', "not JSON"),
    ({"total": 12}, 'Here it is:\n```json\n{"total": 12}\n```', "not JSON"),
    ({"total": 12}, '```json\n{"total": 12}\n```\n```json\n{"total": 12}\n```', "text after"),
    ({"total": 12}, '```python\n{"total": 12}\n```', "not JSON"),
    ({"total": 12}, '```json {"total": 12} ```', "not JSON"),
    ({"total": 12}, '[{"total": 12}]', "not a JSON object: got a list"),
    ({"total": 12}, '"{\\"total\\": 12}"', 'not a JSON object: got "{\\"total\\": 12}"'),
    ({"total": 12}, "{'total': 12}", "not JSON"),
    ({"total": 12}, '{"total": 12,}', "not JSON"),
    ({"total": 12}, '\ufeff{"total": 12}', "not JSON"),
    # NaN and Infinity are not JSON
    ({"total": 12}, '{"total": NaN}', "NaN is not JSON"),
    ({"total": 12}, '{"total": Infinity}', "Infinity is not JSON"),
    ({"total": 12}, '{"total": -Infinity}', "-Infinity is not JSON"),
    # broken input
    ({"total": 12}, "", "not JSON"),
    ({"total": 12}, "   \n ", "not JSON"),
    ({"total": 12}, '{"total": 12}\x00', "text after the JSON object"),
    ({"name": "Kite"}, '{"name": "Ki\x00te"}', "not JSON"),
    ({"total": 12}, "[" * 10_000, f"nested deeper than {MAX_DEPTH} levels"),
    ({"total": 12}, "[" * 10_000 + "]" * 10_000, "nested deeper"),
    ({"total": 12}, '{"a":' * 10_000, "nested deeper"),
    ({"total": 12}, '{"total": 1e9999999999999999999}', "a number out of range"),
    ({"total": 12}, '{"total": 1e-9999999999999999999}', "a number out of range"),
]


@pytest.mark.parametrize(("value", "text", "reason"), NEAR_MISSES)
async def test_near_misses_fail_with_their_reason(value, text, reason):
    score = await grade(value, text)

    assert not score.passed
    assert reason in score.reason


def test_the_tables_are_big_enough():
    assert len(PASS) >= 10
    assert len(NEAR_MISSES) >= 20


async def test_the_reason_quotes_a_wrong_string_as_json():
    score = await grade({"total": 12}, '{"total": "12"}')

    assert score.reason == 'field total: expected 12, got "12"'


async def test_a_long_wrong_string_is_cut_short_in_the_reason():
    score = await grade({"note": "short"}, '{"note": "' + "x" * 500 + '"}')

    assert score.reason == f'field note: expected "short", got "{"x" * 40}…"'


async def test_a_lone_surrogate_in_a_reason_can_still_be_written_as_utf8():
    score = await grade({"note": "ok"}, '{"note": "\\ud800"}')

    assert not score.passed
    score.reason.encode("utf-8")


async def test_nesting_up_to_the_limit_is_parsed_and_one_more_level_is_not():
    deepest = "[" * (MAX_DEPTH - 1) + "]" * (MAX_DEPTH - 1)
    allowed = await grade({"a": []}, '{"a": ' + deepest + "}")
    refused = await grade({"a": []}, '{"a": [' + deepest + "]}")

    assert allowed.reason == "field a: expected 0 items, got 1"
    assert refused.reason == f"nested deeper than {MAX_DEPTH} levels"


async def test_closed_brackets_do_not_count_towards_the_depth():
    siblings = ", ".join(f'"k{index}": [[]]' for index in range(MAX_DEPTH))
    score = await grade({"a": 1}, "{" + siblings + "}")

    assert "nested" not in score.reason


@pytest.mark.parametrize("status", ["429", "503", "504", "error"])
async def test_an_answer_that_is_not_ok_fails_whatever_its_text(status):
    score = await grade({"total": 12}, '{"total": 12}', status=status)

    assert not score.passed
    assert score.reason == f"answer status {status}"


async def test_the_score_names_the_answer_and_the_scorer():
    score = await grade({"total": 12}, '{"total": 12}')

    assert score == Score(
        case_id="extract-007", sample=3, scorer="json_match@1", passed=True, reason="equal"
    )


@pytest.mark.parametrize(
    "expected",
    [
        {"value": {"total": 12}},
        {"value": {}},
        {"value": MappingProxyType({"items": ({"qty": 2.5},)})},
        {"value": ORDER},
    ],
)
def test_check_expected_accepts_a_json_object(expected):
    assert SCORER.check_expected(expected) is None


@pytest.mark.parametrize(
    ("expected", "message"),
    [
        ({}, "missing key: value"),
        ({"values": {"total": 12}}, "missing key: value"),
        ({"value": {"total": 12}, "tolerance": "0"}, "unknown key: tolerance"),
        ({"value": [{"total": 12}]}, "value: expected a JSON object, got list"),
        ({"value": '{"total": 12}'}, "value: expected a JSON object, got str"),
        ({"value": None}, "value: expected a JSON object, got NoneType"),
        ({"value": {"total": float("nan")}}, "value.total: nan is not JSON"),
        ({"value": {"total": [float("inf")]}}, "value.total[0]: inf is not JSON"),
        ({"value": {"total": {1, 2}}}, "value.total: set is not a JSON value"),
        ({"value": {"total": b"12"}}, "value.total: bytes is not a JSON value"),
        ({"value": {1: "one"}}, "value: key 1 is not a string"),
        ({"value": {"Caf\u00e9": 1, "Cafe\u0301": 2}}, 'value: duplicate field "Café"'),
    ],
)
def test_check_expected_names_what_is_wrong(expected, message):
    assert SCORER.check_expected(expected) == message


async def test_scoring_a_case_with_a_wrong_expected_raises():
    answer = Answer(case_id="extract-007", sample=0, status="ok", text="{}", output_tokens=1)

    with pytest.raises(ValueError, match="case extract-007: missing key: value"):
        await SCORER.score(make_case({}), answer)


def test_load_scorers_finds_json_match():
    assert load_scorers()["json_match"] is SCORER
    assert SCORER.name == "json_match@1"
