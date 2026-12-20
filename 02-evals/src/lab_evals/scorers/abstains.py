"""abstains: the answer is the agreed reply for a question the document doesn't answer.

``expected = {}``. Questions about a document tell the model to reply exactly ``Not in the
document`` if the document doesn't say. The whole answer, after ``text_match.normalize``, must
be that. Any extra words fail, because ``Not in the document, but probably Tuesday`` still
invents an answer.
"""

from collections.abc import Mapping
from typing import Any

from lab_evals.scorers.text_match import normalize, show
from lab_evals.types import Answer, Case, Score

ABSTENTION = "Not in the document"
_WANTED = normalize(ABSTENTION)


def _refusal(expected: Mapping[str, Any]) -> str | None:
    keys = sorted(str(key) for key in expected)
    return f"unknown key: {keys[0]}" if keys else None


class Abstains:
    name = "abstains@1"

    def check_expected(self, expected: Mapping[str, Any]) -> str | None:
        return _refusal(expected)

    async def score(self, case: Case, answer: Answer) -> Score:
        """Raises ValueError if the case's ``expected`` fails check_expected."""
        refusal = _refusal(case.expected)
        if refusal:
            raise ValueError(f"case {case.id}: {refusal}")
        if answer.status != "ok":
            passed, reason = False, f"answer status {answer.status}"
        else:
            got = normalize(answer.text)
            passed = got == _WANTED
            reason = "abstains" if passed else f"expected {show(_WANTED)}, got {show(got)}"
        return Score(
            case_id=answer.case_id,
            sample=answer.sample,
            scorer=self.name,
            passed=passed,
            reason=reason,
        )


SCORERS = (Abstains(),)
