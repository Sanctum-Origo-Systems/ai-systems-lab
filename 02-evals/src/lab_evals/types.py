"""Types shared by every part of the evals: a question, an answer, a score and a run.

A run asks a model every question of one split, ``samples`` times each. Answering, scoring
and judging are separate steps over one run, so a run may have answers without scores.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol

Split = Literal["dev", "test"]
Category = Literal["extract", "math", "format", "grounded", "unanswerable", "open"]
AnswerStatus = Literal["ok", "429", "503", "504", "error"]

JUDGE = "judge"
"""Reserved scorer name: an AI judge grades these cases, not code."""


@dataclass(frozen=True, kw_only=True)
class Case:
    """One test question."""

    id: str
    category: Category
    split: Split
    prompt: str
    max_tokens: int
    scorer: str
    """Base name of the one scorer that grades this case, or JUDGE."""
    expected: Mapping[str, Any]
    """What the scorer compares the answer with. Scorer.check_expected checks its shape."""
    must_pass: bool = False
    twin: str | None = None
    """For a noisy question, the id of the clean question it is a copy of. None for a clean one."""

    @property
    def noisy(self) -> bool:
        """Whether this is the noisy twin of another question: the same task, typed carelessly."""
        return self.twin is not None


CUT_OFF = "length"
"""The ``finish_reason`` of an answer that stopped at its question's ``max_tokens``."""


@dataclass(frozen=True, kw_only=True)
class Answer:
    """What the model replied to one sample of a case."""

    case_id: str
    sample: int
    status: AnswerStatus
    text: str
    """Empty unless status is ``ok``. An ``ok`` answer can be empty too."""
    output_tokens: int
    finish_reason: str | None = None

    @property
    def cut_off(self) -> bool:
        """Whether the answer came back but stopped at its question's ``max_tokens``."""
        return self.status == "ok" and self.finish_reason == CUT_OFF


@dataclass(frozen=True, kw_only=True)
class Score:
    """The grade of one answer."""

    case_id: str
    sample: int
    scorer: str
    """Full name of the scorer or judge, with its version."""
    passed: bool
    reason: str


@dataclass(frozen=True, kw_only=True)
class RunInfo:
    """What a run measured, with everything needed to repeat it."""

    run_id: str
    started_at: str
    split: Split
    dataset_sha256: str
    model: str
    model_revision: str
    quantization: str
    engine: str
    engine_version: str
    sampling: Mapping[str, str]
    samples: int
    commit: str
    settings: Mapping[str, str]
    """Free text from the person running it. It ends up in a public repository."""


@dataclass(frozen=True, kw_only=True)
class Run:
    info: RunInfo
    answers: tuple[Answer, ...]
    scores: tuple[Score, ...]
    """At most one per answer. Scores may be missing."""


class Scorer(Protocol):
    """Grades answers in code."""

    name: str
    """``<base>@<version>``, for example ``json_match@1``."""

    def check_expected(self, expected: Mapping[str, Any]) -> str | None:
        """What is wrong with a case's ``expected``, or None if this scorer can use it."""
        ...

    async def score(self, case: Case, answer: Answer) -> Score: ...


class Judge(Protocol):
    """Grades answers with a model."""

    name: str
    """``judge@<model>/<revision>/r<rubric version>``."""

    async def grade(self, case: Case, answer: Answer) -> Score: ...


class RunSink(Protocol):
    """Somewhere to put a run."""

    def write(self, run: Run) -> None: ...


def scorer_base(name: str) -> str:
    """The part of a scorer's or judge's name before the first ``@``."""
    return name.partition("@")[0]
