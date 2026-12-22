"""The shared types can't be changed after they are made, and can't be built by position."""

from dataclasses import FrozenInstanceError

import pytest
from lab_evals.types import JUDGE, Answer, Case, Run, RunInfo, Score, scorer_base

CASE = {
    "id": "extract-001",
    "category": "extract",
    "split": "dev",
    "prompt": "Which colour is the kite?",
    "max_tokens": 16,
    "scorer": "json_match",
    "expected": {"colour": "red"},
}
ANSWER = {
    "case_id": "extract-001",
    "sample": 0,
    "status": "ok",
    "text": "red",
    "output_tokens": 1,
}
SCORE = {
    "case_id": "extract-001",
    "sample": 0,
    "scorer": "json_match@1",
    "passed": True,
    "reason": "equal",
}
INFO = {
    "run_id": "20260102T030405Z-baseline",
    "started_at": "2026-01-02T03:04:05Z",
    "split": "dev",
    "dataset_sha256": "0" * 64,
    "model": "example/tiny",
    "model_revision": "abc123",
    "quantization": "none",
    "engine": "fake",
    "engine_version": "1.0",
    "sampling": {"temperature": "0"},
    "samples": 1,
    "commit": "def456",
    "settings": {},
}
RUN = {"info": RunInfo(**INFO), "answers": (), "scores": ()}
EVERY_TYPE = [(Case, CASE), (Answer, ANSWER), (Score, SCORE), (RunInfo, INFO), (Run, RUN)]


@pytest.mark.parametrize(("cls", "values"), EVERY_TYPE)
def test_the_types_are_frozen(cls, values):
    item = cls(**values)
    name = next(iter(values))
    with pytest.raises(FrozenInstanceError):
        setattr(item, name, "changed")


@pytest.mark.parametrize(("cls", "values"), EVERY_TYPE)
def test_the_types_take_keywords_only(cls, values):
    with pytest.raises(TypeError, match="positional"):
        cls(*values.values())


def test_the_only_defaults_are_must_pass_and_finish_reason():
    assert Case(**CASE).must_pass is False
    assert Answer(**ANSWER).finish_reason is None
    for cls, values in EVERY_TYPE:
        for name in values:
            with pytest.raises(TypeError, match=name):
                cls(**{key: value for key, value in values.items() if key != name})


@pytest.mark.parametrize(
    ("name", "base"),
    [
        ("json_match@1", "json_match"),
        ("judge@example:7b/abc/r1", JUDGE),
        ("judge@example@7b/abc/r1", JUDGE),
        ("json_match", "json_match"),
    ],
)
def test_scorer_base_is_what_comes_before_the_first_at(name, base):
    assert scorer_base(name) == base


@pytest.mark.parametrize(
    ("status", "finish_reason", "cut_off"),
    [
        ("ok", "length", True),
        ("ok", "stop", False),
        ("ok", None, False),
        ("timeout", "length", False),
        ("503", "length", False),
    ],
)
def test_only_an_answer_that_came_back_can_be_cut_off(status, finish_reason, cut_off):
    answer = Answer(
        case_id="math-dev-001",
        sample=0,
        status=status,
        text="Answer: 13.7" if status == "ok" else "",
        output_tokens=1024 if finish_reason == "length" else 12,
        finish_reason=finish_reason,
    )
    assert answer.cut_off is cut_off
