"""number_match: the number on the answer's last ``Answer:`` line is close enough to the right one.

``expected = {"value": "<decimal>", "tolerance": "<decimal>"}``, both strings, the tolerance 0
or more. The answer passes if ``abs(got - value) <= tolerance`` in ``Decimal``.

The answer is the last line that starts with ``Answer:``, ignoring case, leading spaces and the
Markdown characters ``*``, ``_`` and backticks. A number elsewhere in the text is working, not an
answer. After the colon comes one number and nothing else: an optional currency sign, an
optional sign, digits with correct thousands separators and an optional decimal part, then
optionally a ``%`` or one word as a unit, then an optional full stop. Markdown characters and
spaces around it are ignored.
"""

import json
import re
from collections.abc import Mapping
from decimal import Decimal, localcontext
from typing import Any

from lab_evals.types import Answer, Case, Score

_MARKDOWN = " \t*_`"
_ANSWER = re.compile(r"[\s*_`]*answer[*_`]*:(.*)", re.IGNORECASE | re.ASCII)
_NUMBER = re.compile(
    r"[$€£]?[ \t]*"
    r"(?P<sign>[+\-\u2212])?"
    r"(?P<digits>[1-9][0-9]{0,2}(?:,[0-9]{3})+(?:\.[0-9]+)?|[0-9]+(?:\.[0-9]+)?)"
    r"(?:[ \t]*(?:%|[^\W\d_]+))?"
    r"\.?"
)
_DECIMAL = re.compile(r"-?[0-9]+(?:\.[0-9]+)?", re.ASCII)
_KEYS = ("tolerance", "value")
_SHOWN = 40


def _show(text: str) -> str:
    shown = text if len(text) <= _SHOWN else text[:_SHOWN] + "…"
    # backslashreplace keeps a lone surrogate from breaking the UTF-8 run file.
    quoted = json.dumps(shown, ensure_ascii=False)
    return quoted.encode("utf-8", "backslashreplace").decode("utf-8")


def _last_answer(text: str) -> str | None:
    """What follows the colon on the last ``Answer:`` line, or None without one."""
    found = None
    for line in text.splitlines():
        match = _ANSWER.fullmatch(line)
        if match:
            found = match[1]
    return found


def _number(rest: str) -> Decimal | None:
    match = _NUMBER.fullmatch(rest.strip(_MARKDOWN))
    if not match:
        return None
    number = Decimal(match["digits"].replace(",", ""))
    return -number if match["sign"] in ("-", "\u2212") else number


def _exact_precision(*numbers: Decimal) -> int:
    """Digits enough that subtracting these numbers never rounds."""
    highest = max(number.adjusted() for number in numbers)
    lowest = min(int(number.as_tuple().exponent) for number in numbers)
    return highest - lowest + 2


def check_expected(expected: Mapping[str, Any]) -> str | None:
    for key in _KEYS:
        if key not in expected:
            return f"missing key: {key}"
    unknown = sorted(str(key) for key in expected if key not in _KEYS)
    if unknown:
        return f"unknown key: {unknown[0]}"
    for key in _KEYS:
        if not isinstance(expected[key], str):
            return f"{key}: expected a string, got {type(expected[key]).__name__}"
        if not _DECIMAL.fullmatch(expected[key]):
            return f"{key}: {_show(expected[key])} is not a decimal"
    if Decimal(expected["tolerance"]) < 0:
        return f"tolerance: {expected['tolerance']} is below 0"
    return None


class NumberMatch:
    name = "number_match@1"

    def check_expected(self, expected: Mapping[str, Any]) -> str | None:
        return check_expected(expected)

    async def score(self, case: Case, answer: Answer) -> Score:
        """Raises ValueError if the case's ``expected`` fails check_expected."""
        problem = check_expected(case.expected)
        if problem:
            raise ValueError(f"case {case.id}: {problem}")
        value = Decimal(case.expected["value"])
        tolerance = Decimal(case.expected["tolerance"])
        passed, reason = self._grade(answer, value, tolerance)
        return Score(
            case_id=answer.case_id,
            sample=answer.sample,
            scorer=self.name,
            passed=passed,
            reason=reason,
        )

    @staticmethod
    def _grade(answer: Answer, value: Decimal, tolerance: Decimal) -> tuple[bool, str]:
        if answer.status != "ok":
            return False, f"answer status {answer.status}"
        rest = _last_answer(answer.text)
        if rest is None:
            return False, "no line starting with Answer:"
        got = _number(rest)
        if got is None:
            return False, f"not one number after Answer: {_show(rest.strip())}"
        with localcontext(prec=_exact_precision(got, value)):
            off = abs(got - value)
        if off <= tolerance:
            return True, f"{got} is within {tolerance} of {value}"
        return False, f"expected {value} ± {tolerance}, got {got}"


SCORERS = (NumberMatch(),)
