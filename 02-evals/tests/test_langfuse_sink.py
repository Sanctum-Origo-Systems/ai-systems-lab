"""LangfuseSink: a scored run uploaded as a dataset and an experiment, through a fake client.

The fake client records every call and plays ``run_experiment`` the way Langfuse does: it calls
the task with each item, then every evaluator with the item's fields and the task's output. No
test needs the ``langfuse`` package, a network or a model.
"""

import subprocess
import sys
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from lab_evals.cases import dataset_sha256
from lab_evals.client import GenerateClient
from lab_evals.langfuse_sink import LangfuseSink
from lab_evals.types import JUDGE, Answer, Case, Run, RunInfo, Score


def extract(number: int) -> Case:
    return Case(
        id=f"extract-dev-{number:03d}",
        category="extract",
        split="dev",
        prompt=f"Fictitious receipt {number}: how many paper kites were sold?",
        max_tokens=32,
        scorer="json_match",
        expected={"value": {"kites": number}},
        must_pass=number == 1,
    )


def math(number: int) -> Case:
    return Case(
        id=f"math-dev-{number:03d}",
        category="math",
        split="dev",
        prompt=f"Fictitious orchard {number}: how many lanterns are left?",
        max_tokens=64,
        scorer="number_match",
        expected={"value": str(number), "tolerance": "0"},
    )


def open_case(number: int) -> Case:
    return Case(
        id=f"open-dev-{number:03d}",
        category="open",
        split="dev",
        prompt=f"Fictitious town {number}: describe the lantern festival.",
        max_tokens=256,
        scorer=JUDGE,
        expected={"rubric": "Mentions the lanterns."},
    )


CASES = (extract(1), extract(2), math(1), math(2), open_case(1))
HASH = dataset_sha256(CASES)
PREFIX = HASH[:8]
DATASET = f"lab-evals-dev-{PREFIX}"
JUDGE_NAME = "judge@example/judge-model/rev-0002/r1"


def info(**changes) -> RunInfo:
    base = RunInfo(
        run_id="20260304T050607Z-small-model",
        started_at="2026-03-04T05:06:07Z",
        split="dev",
        dataset_sha256=HASH,
        model="example/tiny-model",
        model_revision="rev-0001",
        quantization="16bit",
        engine="vllm",
        engine_version="0.0.0",
        sampling={"temperature": "0", "top_p": "1"},
        samples=1,
        commit="0123456789abcdef",
        settings={"backend": "vllm"},
    )
    return replace(base, **changes)


def ok(case: Case, text: str) -> Answer:
    return Answer(
        case_id=case.id, sample=0, status="ok", text=text, output_tokens=3, finish_reason="stop"
    )


def failed(case: Case, status: str) -> Answer:
    return Answer(case_id=case.id, sample=0, status=status, text="", output_tokens=0)


def score(case: Case, name: str, passed: bool, reason: str) -> Score:
    return Score(case_id=case.id, sample=0, scorer=name, passed=passed, reason=reason)


def scored_run() -> Run:
    """Every answer scored: two code scorers, the judge, and one failed request."""
    e1, e2, m1, m2, o1 = CASES
    return Run(
        info=info(),
        answers=(
            ok(e1, '{"kites": 1}'),
            ok(e2, '{"kites": 7}'),
            ok(m1, "Answer: 1"),
            failed(m2, "503"),
            ok(o1, "Lanterns float down the river."),
        ),
        scores=(
            score(e1, "json_match@1", True, "matches"),
            score(e2, "json_match@1", False, "kites is 7, not 2"),
            score(m1, "number_match@1", True, "1 is within 0 of 1"),
            score(m2, "number_match@1", False, "no answer (503)"),
            score(o1, JUDGE_NAME, True, "mentions the lanterns"),
        ),
    )


@dataclass(frozen=True, kw_only=True)
class FakeEvaluation:
    name: str
    value: Any
    data_type: str
    comment: str


class FakeClient:
    """Records calls in order and keeps dataset items by id, as Langfuse upserts them."""

    def __init__(self, *, reorder=None, keep: int | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.items: dict[str, SimpleNamespace] = {}
        self.reorder = reorder or (lambda items: items)
        self.keep = keep
        self.outputs: dict[str, Any] = {}
        self.evaluations: dict[str, list[Any]] = {}

    def create_dataset(self, **kwargs):
        self.calls.append(("create_dataset", kwargs))

    def create_dataset_item(self, **kwargs):
        self.calls.append(("create_dataset_item", kwargs))
        self.items[kwargs["id"]] = SimpleNamespace(
            id=kwargs["id"],
            input=kwargs["input"],
            expected_output=kwargs["expected_output"],
            metadata=kwargs["metadata"],
        )

    def get_dataset(self, name):
        self.calls.append(("get_dataset", {"name": name}))
        return SimpleNamespace(items=self.reorder(list(self.items.values())))

    def run_experiment(self, **kwargs):
        self.calls.append(("run_experiment", kwargs))
        results = []
        for item in kwargs["data"]:
            output = kwargs["task"](item=item)
            evaluations = [
                evaluator(
                    input=item.input,
                    output=output,
                    expected_output=item.expected_output,
                    metadata=item.metadata,
                )
                for evaluator in kwargs["evaluators"]
            ]
            self.outputs[item.id] = output
            self.evaluations[item.id] = evaluations
            results.append(SimpleNamespace(item=item, output=output, evaluations=evaluations))
        if self.keep is not None:
            results = results[: self.keep]
        return SimpleNamespace(item_results=results)

    def flush(self):
        self.calls.append(("flush", {}))


def item_id(case: Case) -> str:
    return f"{PREFIX}-{case.id}"


def test_write_makes_the_dataset_items_and_experiment_in_order():
    client = FakeClient()
    sink = LangfuseSink(client, CASES, FakeEvaluation)

    assert sink.write(scored_run()) is None

    names = [name for name, _ in client.calls]
    assert names == [
        "create_dataset",
        *["create_dataset_item"] * len(CASES),
        "get_dataset",
        "run_experiment",
        "flush",
    ]
    assert client.calls[0][1] == {"name": DATASET}
    items = [kwargs for name, kwargs in client.calls if name == "create_dataset_item"]
    assert items == [
        {
            "dataset_name": DATASET,
            "id": item_id(case),
            "input": case.prompt,
            "expected_output": dict(case.expected),
            "metadata": {
                "category": case.category,
                "case_id": case.id,
                "must_pass": case.must_pass,
            },
        }
        for case in sorted(CASES, key=lambda case: case.id)
    ]
    assert items[0]["metadata"]["must_pass"] is True
    assert client.calls[-3][1] == {"name": DATASET}

    experiment = client.calls[-2][1]
    assert experiment["name"] == "lab-evals"
    assert experiment["run_name"] == "20260304T050607Z-small-model"
    assert experiment["max_concurrency"] == 4
    assert sorted(item.id for item in experiment["data"]) == sorted(item_id(c) for c in CASES)
    assert len(experiment["evaluators"]) == 1
    assert experiment["metadata"] == {
        "model": "example/tiny-model",
        "model_revision": "rev-0001",
        "quantization": "16bit",
        "engine": "vllm",
        "engine_version": "0.0.0",
        "sampling.temperature": "0",
        "sampling.top_p": "1",
        "commit": "0123456789abcdef",
        "scorers": f"json_match@1,{JUDGE_NAME},number_match@1",
    }
    assert all(type(value) is str for value in experiment["metadata"].values())


def test_writing_twice_reuses_the_same_item_ids():
    client = FakeClient()
    sink = LangfuseSink(client, CASES, FakeEvaluation)

    sink.write(scored_run())
    first = [kw["id"] for name, kw in client.calls if name == "create_dataset_item"]
    client.calls.clear()
    sink.write(scored_run())
    second = [kw["id"] for name, kw in client.calls if name == "create_dataset_item"]

    assert first == second
    assert len(set(first)) == len(CASES)
    assert len(client.items) == len(CASES)


def test_only_the_items_this_run_answered_are_sent():
    client = FakeClient()
    stray = SimpleNamespace(
        id=f"{PREFIX}-extract-dev-999", input="", expected_output={}, metadata={}
    )
    client.items[stray.id] = stray
    run = scored_run()
    asked = Run(info=run.info, answers=run.answers[:2], scores=run.scores[:2])

    LangfuseSink(client, CASES, FakeEvaluation).write(asked)

    experiment = client.calls[-2][1]
    assert sorted(item.id for item in experiment["data"]) == [
        item_id(extract(1)),
        item_id(extract(2)),
    ]


def test_items_in_another_order_still_pair_with_their_own_answer_and_score():
    client = FakeClient(reorder=lambda items: list(reversed(items)))
    run = scored_run()

    LangfuseSink(client, CASES, FakeEvaluation).write(run)

    sent = [item.id for item in client.calls[-2][1]["data"]]
    assert sent == list(reversed([item_id(c) for c in sorted(CASES, key=lambda c: c.id)]))
    for answer, expected in zip(run.answers, run.scores, strict=True):
        key = f"{PREFIX}-{answer.case_id}"
        if answer.status == "ok":
            assert client.outputs[key] == answer.text
        [evaluation] = client.evaluations[key]
        assert (evaluation.value, evaluation.comment) == (expected.passed, expected.reason)


def test_a_failed_request_is_sent_with_its_failed_score_and_totals_match():
    client = FakeClient()
    run = scored_run()

    LangfuseSink(client, CASES, FakeEvaluation).write(run)

    [evaluation] = client.evaluations[item_id(math(2))]
    assert client.outputs[item_id(math(2))] == "[no answer: 503]"
    assert evaluation == FakeEvaluation(
        name="number_match", value=False, data_type="BOOLEAN", comment="no answer (503)"
    )
    values = [e.value for evaluations in client.evaluations.values() for e in evaluations]
    passed = sum(score.passed for score in run.scores)
    assert values.count(True) == passed == 3
    assert values.count(False) == len(run.scores) - passed == 2


def test_evaluations_come_from_the_injected_class_under_the_scorer_base_name():
    client = FakeClient()

    LangfuseSink(client, CASES, FakeEvaluation).write(scored_run())

    assert client.evaluations == {
        item_id(extract(1)): [
            FakeEvaluation(name="json_match", value=True, data_type="BOOLEAN", comment="matches")
        ],
        item_id(extract(2)): [
            FakeEvaluation(
                name="json_match", value=False, data_type="BOOLEAN", comment="kites is 7, not 2"
            )
        ],
        item_id(math(1)): [
            FakeEvaluation(
                name="number_match",
                value=True,
                data_type="BOOLEAN",
                comment="1 is within 0 of 1",
            )
        ],
        item_id(math(2)): [
            FakeEvaluation(
                name="number_match", value=False, data_type="BOOLEAN", comment="no answer (503)"
            )
        ],
        item_id(open_case(1)): [
            FakeEvaluation(
                name="judge", value=True, data_type="BOOLEAN", comment="mentions the lanterns"
            )
        ],
    }
    for evaluations in client.evaluations.values():
        assert all(type(e.value) is bool for e in evaluations)


def test_write_asks_no_model(monkeypatch):
    asked = []

    async def ask(self, case, sample):
        asked.append((case.id, sample))
        raise AssertionError("the sink must not ask the model")

    def send(self, request, **kwargs):
        asked.append(str(request.url))
        raise AssertionError("the sink must not make a request")

    async def send_async(self, request, **kwargs):
        asked.append(str(request.url))
        raise AssertionError("the sink must not make a request")

    monkeypatch.setattr(GenerateClient, "ask", ask)
    monkeypatch.setattr(httpx.Client, "send", send)
    monkeypatch.setattr(httpx.AsyncClient, "send", send_async)
    client = FakeClient()

    LangfuseSink(client, CASES, FakeEvaluation).write(scored_run())

    assert asked == []
    assert len(client.outputs) == len(CASES)


def test_importing_the_sink_does_not_import_langfuse():
    code = (
        "import sys, lab_evals.langfuse_sink; "
        "print(any(m == 'langfuse' or m.startswith('langfuse.') for m in sys.modules))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "False"


def test_answers_without_scores_are_refused_with_how_many_before_any_call():
    client = FakeClient()
    run = scored_run()
    unscored = Run(info=run.info, answers=run.answers, scores=run.scores[:3])
    sink = LangfuseSink(client, CASES, FakeEvaluation)

    with pytest.raises(ValueError, match=r"2 of 5 answers have no score"):
        sink.write(unscored)
    assert client.calls == []
    assert sink.item_results is None


def test_more_than_one_sample_is_refused_before_any_call():
    client = FakeClient()
    run = scored_run()

    with pytest.raises(ValueError, match="samples 2"):
        LangfuseSink(client, CASES, FakeEvaluation).write(replace(run, info=info(samples=2)))
    assert client.calls == []


def test_a_case_set_with_another_hash_is_refused_before_any_call():
    client = FakeClient()

    with pytest.raises(ValueError, match="aren't the ones run"):
        LangfuseSink(client, CASES[:-1], FakeEvaluation).write(scored_run())
    assert client.calls == []


def test_an_answer_to_a_question_not_among_the_cases_is_refused_before_any_call():
    client = FakeClient()
    run = scored_run()
    stray = replace(run.answers[0], case_id="extract-dev-999")
    stray_score = replace(run.scores[0], case_id="extract-dev-999")
    run = replace(run, answers=(*run.answers, stray), scores=(*run.scores, stray_score))

    with pytest.raises(ValueError, match="extract-dev-999 has an answer but isn't one"):
        LangfuseSink(client, CASES, FakeEvaluation).write(run)
    assert client.calls == []


def test_item_results_counts_what_run_experiment_returned():
    client = FakeClient(keep=3)
    sink = LangfuseSink(client, CASES, FakeEvaluation)
    assert sink.item_results is None

    run = scored_run()
    sink.write(run)

    assert sink.item_results == 3
    assert sink.item_results < len(run.answers)
