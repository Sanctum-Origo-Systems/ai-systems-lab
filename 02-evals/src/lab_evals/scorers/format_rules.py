"""format_rules: the answer follows formatting instructions that code can check.

``expected = {"rules": [...]}``, at least one rule, and all must hold. The first rule that fails
is the reason.

| Rule | Holds if |
|---|---|
| ``{"rule": "bullets", "count": 3}`` | every non-blank line is a bullet, and there are exactly 3 |
| ``{"rule": "lines", "count": 2}`` | there are exactly 2 non-blank lines |
| ``{"rule": "max_words", "count": 20}`` | at most 20 words |
| ``{"rule": "min_words", "count": 10}`` | at least 10 words |
| ``{"rule": "forbidden_characters", "characters": ",;"}`` | none of them appears |
| ``{"rule": "required_words", "words": ["harbour"]}`` | each appears as a whole word |
| ``{"rule": "forbidden_words", "words": ["very"]}`` | none appears as a whole word |
| ``{"rule": "letter_case", "value": "lower"}`` | no letter has the other case |

A bullet line starts, after spaces, with ``-``, ``*``, ``•``, or digits followed by ``.`` or
``)``, then a space and some text. A word is a run of letters and digits, with apostrophes and
hyphens allowed inside it. A bullet's marker isn't a word. Words compare ignoring case.
``forbidden_characters`` looks at the whole answer, bullet markers included. An empty answer
fails every rule set.
"""

import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from lab_evals.scorers.text_match import show
from lab_evals.types import Answer, Case, Score

_BULLET = re.compile(r"[ \t]*(?:[-*\u2022]|[0-9]+[.)])[ \t]+(\S.*)", re.DOTALL)
_WORD = re.compile(r"[^\W_]+(?:['\u2019-][^\W_]+)*")
_CASES = {"lower": ("Lu", "Lt"), "upper": ("Ll", "Lt")}


class _Refused(ValueError):
    """Why a case's ``expected`` is not usable."""


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


@dataclass(frozen=True)
class _Text:
    """An answer taken apart once, for every rule to look at."""

    text: str
    lines: tuple[str, ...]
    """The non-blank lines."""
    words: tuple[str, ...]
    """Every word outside bullet markers, case-folded."""

    @classmethod
    def of(cls, text: str) -> "_Text":
        text = _nfc(text)
        lines = tuple(line for line in text.splitlines() if line.strip())
        words: list[str] = []
        for line in lines:
            bullet = _BULLET.fullmatch(line)
            words.extend(word.casefold() for word in _WORD.findall(bullet[1] if bullet else line))
        return cls(text=text, lines=lines, words=tuple(words))


def _bullets(count: int, text: _Text) -> str | None:
    for number, line in enumerate(text.lines, start=1):
        if not _BULLET.fullmatch(line):
            return f"line {number} is not a bullet: {show(line.strip())}"
    if len(text.lines) != count:
        return f"expected {count} bullets, got {len(text.lines)}"
    return None


def _lines(count: int, text: _Text) -> str | None:
    if len(text.lines) != count:
        return f"expected {count} lines, got {len(text.lines)}"
    return None


def _max_words(count: int, text: _Text) -> str | None:
    if len(text.words) > count:
        return f"expected at most {count} words, got {len(text.words)}"
    return None


def _min_words(count: int, text: _Text) -> str | None:
    if len(text.words) < count:
        return f"expected at least {count} words, got {len(text.words)}"
    return None


def _forbidden_characters(characters: str, text: _Text) -> str | None:
    for character in text.text:
        if character in characters:
            return f"found forbidden character {show(character)}"
    return None


def _required_words(words: list[str], text: _Text) -> str | None:
    found = set(text.words)
    for word in words:
        if word.casefold() not in found:
            return f"missing required word {show(word)}"
    return None


def _forbidden_words(words: list[str], text: _Text) -> str | None:
    forbidden = {word.casefold() for word in words}
    for word in text.words:
        if word in forbidden:
            return f"found forbidden word {show(word)}"
    return None


def _letter_case(value: str, text: _Text) -> str | None:
    wrong = _CASES[value]
    for character in text.text:
        if unicodedata.category(character) in wrong:
            return f"found {show(character)}, which is not {value} case"
    return None


def _check_count(count: Any) -> Any:
    if isinstance(count, bool) or not isinstance(count, int):
        raise _Refused(f"expected a whole number, got {type(count).__name__}")
    if count < 1:
        raise _Refused(f"must be at least 1, got {count}")
    return count


def _check_characters(characters: Any) -> Any:
    if not isinstance(characters, str):
        raise _Refused(f"expected a string, got {type(characters).__name__}")
    if not characters:
        raise _Refused("empty string")
    return _nfc(characters)


def _check_words(words: Any) -> Any:
    if not isinstance(words, list | tuple):
        raise _Refused(f"expected a list, got {type(words).__name__}")
    if not words:
        raise _Refused("empty list")
    checked = []
    for index, word in enumerate(words):
        if not isinstance(word, str):
            raise _Refused(f"[{index}]: expected a string, got {type(word).__name__}")
        if not word:
            raise _Refused(f"[{index}]: empty string")
        word = _nfc(word)
        # A text that isn't one word could never match one, so the rule would mean nothing.
        if not _WORD.fullmatch(word):
            raise _Refused(f"[{index}]: {show(word)} is not one word")
        checked.append(word)
    return checked


def _check_case(value: Any) -> Any:
    if not isinstance(value, str):
        raise _Refused(f"expected a string, got {type(value).__name__}")
    if value not in _CASES:
        raise _Refused(f"expected lower or upper, got {show(value)}")
    return value


_Check = Callable[[Any, _Text], str | None]
_RULES: dict[str, tuple[str, Callable[[Any], Any], _Check]] = {
    "bullets": ("count", _check_count, _bullets),
    "lines": ("count", _check_count, _lines),
    "max_words": ("count", _check_count, _max_words),
    "min_words": ("count", _check_count, _min_words),
    "forbidden_characters": ("characters", _check_characters, _forbidden_characters),
    "required_words": ("words", _check_words, _required_words),
    "forbidden_words": ("words", _check_words, _forbidden_words),
    "letter_case": ("value", _check_case, _letter_case),
}


def _rule(rule: Any, where: str) -> tuple[str, Any, _Check]:
    """One rule's name, checked parameter and check. Raises _Refused if it is unusable."""
    if not isinstance(rule, Mapping):
        raise _Refused(f"{where}: expected an object, got {type(rule).__name__}")
    if "rule" not in rule:
        raise _Refused(f"{where}: missing key: rule")
    name = rule["rule"]
    if not isinstance(name, str):
        raise _Refused(f"{where}.rule: expected a string, got {type(name).__name__}")
    if name not in _RULES:
        raise _Refused(f"{where}: unknown rule {show(name)}")
    key, check_parameter, check = _RULES[name]
    unknown = sorted(str(item) for item in rule if item not in ("rule", key))
    if unknown:
        raise _Refused(f"{where}: unknown key: {unknown[0]}")
    if key not in rule:
        raise _Refused(f"{where}: missing key: {key}")
    try:
        parameter = check_parameter(rule[key])
    except _Refused as refused:
        separator = "" if str(refused).startswith("[") else ": "
        raise _Refused(f"{where}.{key}{separator}{refused}") from None
    return name, parameter, check


def _rules(expected: Mapping[str, Any]) -> list[tuple[str, Any, _Check]]:
    """Every rule, checked. Raises _Refused if ``expected`` is unusable."""
    if "rules" not in expected:
        raise _Refused("missing key: rules")
    unknown = sorted(str(key) for key in expected if key != "rules")
    if unknown:
        raise _Refused(f"unknown key: {unknown[0]}")
    rules = expected["rules"]
    if not isinstance(rules, list | tuple):
        raise _Refused(f"rules: expected a list, got {type(rules).__name__}")
    if not rules:
        raise _Refused("rules: empty list")
    return [_rule(rule, f"rules[{index}]") for index, rule in enumerate(rules)]


class FormatRules:
    name = "format_rules@1"

    def check_expected(self, expected: Mapping[str, Any]) -> str | None:
        try:
            _rules(expected)
        except _Refused as refused:
            return str(refused)
        return None

    async def score(self, case: Case, answer: Answer) -> Score:
        """Raises ValueError if the case's ``expected`` fails check_expected."""
        try:
            rules = _rules(case.expected)
        except _Refused as refused:
            raise ValueError(f"case {case.id}: {refused}") from None
        if answer.status != "ok":
            passed, reason = False, f"answer status {answer.status}"
        elif not answer.text.strip():
            passed, reason = False, "empty answer"
        else:
            text = _Text.of(answer.text)
            failures = (
                f"{name}: {problem}"
                for name, parameter, check in rules
                if (problem := check(parameter, text)) is not None
            )
            failure = next(failures, None)
            passed, reason = failure is None, failure or "all rules hold"
        return Score(
            case_id=answer.case_id,
            sample=answer.sample,
            scorer=self.name,
            passed=passed,
            reason=reason,
        )


SCORERS = (FormatRules(),)
