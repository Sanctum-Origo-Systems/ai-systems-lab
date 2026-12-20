"""json_match: the answer is one JSON object, equal to the expected one.

``expected = {"value": <JSON object>}``. The whole answer, stripped, must be the object, or the
object inside one code fence. Values compare by JSON type: ``"12"`` isn't ``12``, ``true``
isn't ``1`` and ``null`` isn't a missing field. Numbers compare as ``Decimal``, so ``3`` equals
``3.0`` and ``0.1`` is exact. Strings compare after Unicode NFC. Extra, missing and duplicate
fields fail at any depth. Key order doesn't matter, list order does.
"""

import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from lab_evals.types import Answer, Case, Score

MAX_DEPTH = 100
"""Answers nested deeper than this fail before they are parsed, so parsing can't recurse."""

_FENCE = re.compile(r"```(?:json)?[ \t]*\r?\n(.*)```", re.DOTALL)
_SHOWN = 40
_KINDS = (dict, list, str, Decimal)


class _Refused(ValueError):
    """Why a text or an expected value is not usable JSON."""


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        key = _nfc(key)
        if key in result:
            raise _Refused(f"duplicate field {_show(key)}")
        result[key] = value
    return result


def _constant(name: str) -> Any:
    raise _Refused(f"{name} is not JSON")


def _too_deep(text: str) -> bool:
    """Whether brackets outside strings nest deeper than MAX_DEPTH."""
    depth = 0
    in_string = escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > MAX_DEPTH:
                return True
        elif char in "]}":
            depth -= 1
    return False


def _parse(text: str) -> dict[str, Any]:
    """The one JSON object that is the answer. Raises _Refused with the reason."""
    text = text.strip()
    fenced = _FENCE.fullmatch(text)
    if fenced:
        text = fenced[1].strip()
    if _too_deep(text):
        raise _Refused(f"nested deeper than {MAX_DEPTH} levels")
    try:
        value = json.loads(
            text,
            object_pairs_hook=_object,
            parse_float=Decimal,
            parse_int=Decimal,
            parse_constant=_constant,
        )
    except json.JSONDecodeError as error:
        if error.msg == "Extra data":
            raise _Refused("text after the JSON object") from None
        raise _Refused(f"not JSON: {error.msg.lower()}") from None
    except ArithmeticError:
        # Decimal refuses an exponent beyond its limits, such as 1e9999999999999999999.
        raise _Refused("a number out of range") from None
    if not isinstance(value, dict):
        raise _Refused(f"not a JSON object: got {_show(value)}")
    return value


def _canonical(value: Any, path: str) -> Any:
    """``value`` in the form the parser gives. Raises _Refused if it isn't JSON."""
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise _Refused(f"{path}: key {key!r} is not a string")
            if _nfc(key) in result:
                raise _Refused(f"{path}: duplicate field {_show(_nfc(key))}")
            result[_nfc(key)] = _canonical(item, _join(path, key))
        return result
    if isinstance(value, Sequence) and not isinstance(value, str | bytes):
        return [_canonical(item, f"{path}[{index}]") for index, item in enumerate(value)]
    if value is None or isinstance(value, str | bool):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float | Decimal):
        if not Decimal(value).is_finite():
            raise _Refused(f"{path}: {value} is not JSON")
        return Decimal(repr(value)) if isinstance(value, float) else value
    raise _Refused(f"{path}: {type(value).__name__} is not a JSON value")


def _join(path: str, key: str) -> str:
    return f"{path}.{key}" if path else key


def _show(value: Any) -> str:
    """A short JSON-like rendering of a value for a reason."""
    if isinstance(value, dict):
        return "an object"
    if isinstance(value, list):
        return "a list"
    if isinstance(value, str):
        shown = value if len(value) <= _SHOWN else value[:_SHOWN] + "…"
        # backslashreplace keeps a lone surrogate from breaking the UTF-8 run file.
        quoted = json.dumps(shown, ensure_ascii=False)
        return quoted.encode("utf-8", "backslashreplace").decode("utf-8")
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    return str(value)


def _same_type(expected: Any, got: Any) -> bool:
    if isinstance(expected, bool) or isinstance(got, bool):
        return isinstance(expected, bool) and isinstance(got, bool)
    if expected is None or got is None:
        return expected is None and got is None
    return any(isinstance(expected, kind) and isinstance(got, kind) for kind in _KINDS)


def _difference(expected: Any, got: Any, path: str) -> str | None:
    """Where ``got`` first differs from ``expected``, or None if they are equal."""
    where = f"field {path}" if path else "object"
    if not _same_type(expected, got):
        return f"{where}: expected {_show(expected)}, got {_show(got)}"
    if isinstance(expected, dict):
        for key in expected:
            if key not in got:
                return f"field {_join(path, key)}: missing"
        for key in got:
            if key not in expected:
                return f"field {_join(path, key)}: not expected"
        for key, item in expected.items():
            found = _difference(item, got[key], _join(path, key))
            if found:
                return found
        return None
    if isinstance(expected, list):
        if len(expected) != len(got):
            return f"{where}: expected {len(expected)} items, got {len(got)}"
        for index, (item, got_item) in enumerate(zip(expected, got, strict=True)):
            found = _difference(item, got_item, f"{path}[{index}]")
            if found:
                return found
        return None
    if isinstance(expected, str):
        equal = _nfc(expected) == _nfc(got)
    else:
        equal = expected == got
    return None if equal else f"{where}: expected {_show(expected)}, got {_show(got)}"


def _expected_value(expected: Mapping[str, Any]) -> dict[str, Any]:
    """The canonical expected object. Raises _Refused if ``expected`` is unusable."""
    if "value" not in expected:
        raise _Refused("missing key: value")
    unknown = sorted(str(key) for key in expected if key != "value")
    if unknown:
        raise _Refused(f"unknown key: {unknown[0]}")
    value = expected["value"]
    if not isinstance(value, Mapping):
        raise _Refused(f"value: expected a JSON object, got {type(value).__name__}")
    return _canonical(value, "value")


class JsonMatch:
    name = "json_match@1"

    def check_expected(self, expected: Mapping[str, Any]) -> str | None:
        try:
            _expected_value(expected)
        except _Refused as refused:
            return str(refused)
        return None

    async def score(self, case: Case, answer: Answer) -> Score:
        """Raises ValueError if the case's ``expected`` fails check_expected."""
        try:
            value = _expected_value(case.expected)
        except _Refused as refused:
            raise ValueError(f"case {case.id}: {refused}") from None
        if answer.status != "ok":
            passed, reason = False, f"answer status {answer.status}"
        else:
            try:
                difference = _difference(value, _parse(answer.text), "")
            except _Refused as refused:
                difference = str(refused)
            passed, reason = difference is None, difference or "equal"
        return Score(
            case_id=answer.case_id,
            sample=answer.sample,
            scorer=self.name,
            passed=passed,
            reason=reason,
        )


SCORERS = (JsonMatch(),)
