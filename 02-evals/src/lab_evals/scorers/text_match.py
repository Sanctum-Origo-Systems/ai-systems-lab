"""text_match: the whole answer is one of the accepted short answers.

``expected = {"accept": ["Tuesday", "on Tuesday"]}``. The answer and every accepted text go
through ``normalize``, then must be equal. There is no substring search: ``not Tuesday`` and
``Tuesday or Wednesday`` fail.
"""

import json
import unicodedata
from collections.abc import Mapping
from typing import Any

from lab_evals.types import Answer, Case, Score

_QUOTES = {'"': '"', "'": "'", "\u201c": "\u201d", "\u2018": "\u2019"}
_MARKUP = "*_`"
_SHOWN = 40


class _Refused(ValueError):
    """Why a case's ``expected`` is not usable."""


def normalize(text: str) -> str:
    """``text`` without what surrounds a short answer, case-folded, with single spaces.

    After Unicode NFC, this repeats until nothing changes: strip whitespace at both ends, remove
    one ``.`` at the end, remove runs of ``*``, ``_`` and backticks at both ends, and remove one
    pair of matching quotes around the whole text. Then it case-folds and collapses every inner
    run of whitespace to one space. Nothing inside the answer is removed, and a quote without
    its match at the other end stays.
    """
    text = unicodedata.normalize("NFC", text)
    # Indices instead of slices, so a long run of dots or quotes costs linear time.
    start, end = 0, len(text)
    while True:
        before = (start, end)
        while start < end and text[start].isspace():
            start += 1
        while end > start and text[end - 1].isspace():
            end -= 1
        if end > start and text[end - 1] == ".":
            end -= 1
        while start < end and text[start] in _MARKUP:
            start += 1
        while end > start and text[end - 1] in _MARKUP:
            end -= 1
        if end - start >= 2 and _QUOTES.get(text[start]) == text[end - 1]:
            start += 1
            end -= 1
        if (start, end) == before:
            break
    return " ".join(text[start:end].casefold().split())


def show(text: str) -> str:
    """A short quoted rendering of a text for a reason."""
    shown = text if len(text) <= _SHOWN else text[:_SHOWN] + "…"
    # backslashreplace keeps a lone surrogate from breaking the UTF-8 run file.
    quoted = json.dumps(shown, ensure_ascii=False)
    return quoted.encode("utf-8", "backslashreplace").decode("utf-8")


def _accepted(expected: Mapping[str, Any]) -> tuple[str, ...]:
    """The normalized accepted texts. Raises _Refused if ``expected`` is unusable."""
    if "accept" not in expected:
        raise _Refused("missing key: accept")
    unknown = sorted(str(key) for key in expected if key != "accept")
    if unknown:
        raise _Refused(f"unknown key: {unknown[0]}")
    accept = expected["accept"]
    if not isinstance(accept, list | tuple):
        raise _Refused(f"accept: expected a list, got {type(accept).__name__}")
    if not accept:
        raise _Refused("accept: empty list")
    texts = []
    for index, item in enumerate(accept):
        if not isinstance(item, str):
            raise _Refused(f"accept[{index}]: expected a string, got {type(item).__name__}")
        if not normalize(item):
            raise _Refused(f"accept[{index}]: empty string after normalizing")
        texts.append(normalize(item))
    return tuple(texts)


class TextMatch:
    name = "text_match@1"

    def check_expected(self, expected: Mapping[str, Any]) -> str | None:
        try:
            _accepted(expected)
        except _Refused as refused:
            return str(refused)
        return None

    async def score(self, case: Case, answer: Answer) -> Score:
        """Raises ValueError if the case's ``expected`` fails check_expected."""
        try:
            accepted = _accepted(case.expected)
        except _Refused as refused:
            raise ValueError(f"case {case.id}: {refused}") from None
        if answer.status != "ok":
            passed, reason = False, f"answer status {answer.status}"
        else:
            got = normalize(answer.text)
            passed = got in accepted
            reason = f"matches {show(got)}" if passed else f"not an accepted answer: {show(got)}"
        return Score(
            case_id=answer.case_id,
            sample=answer.sample,
            scorer=self.name,
            passed=passed,
            reason=reason,
        )


SCORERS = (TextMatch(),)
