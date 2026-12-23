r"""number_match: the number on the answer's last ``Answer:`` line is close enough to the right one.

``expected = {"value": "<decimal>", "tolerance": "<decimal>"}``, both strings, the tolerance 0
or more. The answer passes if ``abs(got - value) <= tolerance`` in ``Decimal``.

The answer is the last line that starts with ``Answer:``, ignoring case, leading spaces and the
Markdown characters ``*``, ``_`` and backticks. A number elsewhere in the text is working, not an
answer. Each line is first unwrapped from common markup: heading and blockquote markers at the
start, one pair of math delimiters around the whole line, and ``\text{}``, ``\textbf{}`` and
``\boxed{}``, with the LaTeX escapes ``\$``, ``\%`` and ``{,}``. Unwrapping leaves a line alone
unless it starts with ``#`` or ``>``, is wrapped in math delimiters, or holds a backslash or a
brace, and no line that ``number_match@1`` passed does. So an answer it passed fails now only if
a later marked-up line gives another number, which is the last-line rule at work.

Decoration before the marker is then ignored too: any run of characters that are neither letters
nor digits, such as an emoji, a list bullet or a dash, as in ``✅ **Answer: 17.29**`` or
``- Answer: -5``, both before unwrapping and after, so ``✅ $$\text{Answer: } 17.29$$`` reads
too. The number is read after the colon, so a bullet never becomes its sign. Math delimiters,
backslashes, braces, brackets and parentheses don't count as decoration: they are markup, and
unwrapping alone decides them. A letter or digit before the marker still fails, as
in ``Final Answer:`` or ``1. Answer:``. A line ``number_match@2`` counted as an ``Answer:`` line
reads the same now, so an answer it passed fails only if a later decorated line gives another
number, again the last-line rule.

After the colon comes one number and nothing else: an optional currency sign, an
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
_LEADING = re.compile(r"[ \t]*(?:[#>][ \t]*)+")
_DELIMITERS = (("$$", "$$"), ("\\[", "\\]"), ("\\(", "\\)"), ("$", "$"))
_COMMAND = re.compile(r"\\(?:textbf|text|boxed)\{([^{}\\]*)\}")
_ESCAPES = (("\\$", "$"), ("\\%", "%"), ("{,}", ","))
# Markup that _unwrap decides; never skipped as decoration before the marker.
_NOT_DECORATION = frozenset("$\\{}[]()")
_DECIMAL = re.compile(r"-?[0-9]+(?:\.[0-9]+)?", re.ASCII)
_KEYS = ("tolerance", "value")
_SHOWN = 40


def _show(text: str) -> str:
    shown = text if len(text) <= _SHOWN else text[:_SHOWN] + "…"
    # backslashreplace keeps a lone surrogate from breaking the UTF-8 run file.
    quoted = json.dumps(shown, ensure_ascii=False)
    return quoted.encode("utf-8", "backslashreplace").decode("utf-8")


def _unwrap(line: str) -> str:
    """The line without the LaTeX and Markdown that can surround an answer line.

    A line that doesn't start with ``#`` or ``>``, isn't wrapped in math delimiters and holds no
    backslash or brace comes back unchanged.
    """
    leading = _LEADING.match(line)
    if leading:
        line = line[leading.end() :]
    stripped = line.strip(" \t")
    for opening, closing in _DELIMITERS:
        inner = len(stripped) - len(opening) - len(closing)
        if inner >= 0 and stripped.startswith(opening) and stripped.endswith(closing):
            line = stripped[len(opening) : len(stripped) - len(closing)]
            break
    if "\\" not in line and "{" not in line:
        return line
    for escape, plain in _ESCAPES:
        line = line.replace(escape, plain)
    while True:
        unwrapped = _COMMAND.sub(r"\1", line)
        if unwrapped == line:
            return line
        line = unwrapped


def _undecorate(line: str) -> str:
    """The line from its first letter, digit or piece of math markup on.

    Skips what can only be decoration before an ``Answer:`` marker: emoji, bullets, dashes and
    other symbols. Stops at a letter or digit, and at math markup, which ``_unwrap`` decides.
    Run before unwrapping, so decoration can't hide math delimiters, and after, so markup can't
    hide decoration.
    """
    start = 0
    while start < len(line):
        char = line[start]
        if char.isalnum() or char in _NOT_DECORATION:
            break
        start += 1
    return line[start:]


def _marker(line: str) -> re.Match[str] | None:
    """The ``Answer:`` marker and what follows its colon, if the line is an answer line."""
    return _ANSWER.fullmatch(_undecorate(_unwrap(_undecorate(line))))


def _last_answer(text: str) -> str | None:
    """What follows the colon on the last ``Answer:`` line, or None without one."""
    found = None
    for line in text.splitlines():
        match = _marker(line)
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
    name = "number_match@3"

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
