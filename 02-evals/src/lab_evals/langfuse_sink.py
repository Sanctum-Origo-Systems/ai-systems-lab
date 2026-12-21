"""A RunSink that stores a scored run in Langfuse as a dataset and an experiment.

The questions become one dataset per split and question set, ``lab-evals-<split>-<hash8>``.
Each item's id is ``<hash8>-<case id>``, so writing again reuses the same items instead of
adding new ones. The run becomes one experiment run named after its run id. Its task returns
the answer already in the run, and its one evaluator returns the score already in the run:
uploading asks no model and grades nothing, so Langfuse shows the run file's pass and fail
counts exactly.

This module never imports ``langfuse``. The caller passes the client and the class that
builds an evaluation result (``langfuse.Evaluation``), so it is tested without the package.
"""

from collections.abc import Callable, Iterable, Mapping
from typing import Any, Protocol

from lab_evals.cases import dataset_sha256
from lab_evals.types import Answer, Case, Run, Score, scorer_base

EXPERIMENT = "lab-evals"
"""The experiment every run is uploaded under."""

MAX_CONCURRENCY = 4
"""How many items Langfuse handles at once. The task and evaluator only look values up."""


class LangfuseClient(Protocol):
    """The part of ``langfuse.Langfuse`` the sink calls."""

    def create_dataset(self, *, name: str) -> Any: ...

    def create_dataset_item(
        self,
        *,
        dataset_name: str,
        id: str,
        input: Any,
        expected_output: Any,
        metadata: Any,
    ) -> Any: ...

    def get_dataset(self, name: str) -> Any:
        """A dataset whose ``items`` have ``id``, ``input``, ``expected_output``, ``metadata``."""
        ...

    def run_experiment(self, **kwargs: Any) -> Any:
        """A result whose ``item_results`` holds one entry per item that finished."""
        ...

    def flush(self) -> None: ...


def no_answer(status: str) -> str:
    """The task's output for an answer that never came."""
    return f"[no answer: {status}]"


def _plain(value: Any) -> Any:
    """``value`` with every mapping a dict and every tuple a list, as JSON holds it."""
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(item) for item in value]
    return value


class LangfuseSink:
    """A RunSink that uploads a scored run, with ``samples`` 1, as a Langfuse experiment.

    ``cases`` must be the questions the run asked. ``evaluation`` builds one evaluator result
    from ``name``, ``value``, ``data_type`` and ``comment``: pass ``langfuse.Evaluation``.

    ``item_results`` is how many item results the last ``run_experiment`` returned, or None
    before the first ``write``. Fewer than the run's answers means some never reached Langfuse.
    """

    def __init__(
        self,
        client: LangfuseClient,
        cases: Iterable[Case],
        evaluation: Callable[..., Any],
    ) -> None:
        self._client = client
        self._cases = tuple(sorted(cases, key=lambda case: case.id))
        self._evaluation = evaluation
        self.item_results: int | None = None

    def write(self, run: Run) -> None:
        """Upload ``run``: the dataset, its items, the experiment run, then flush.

        Raises ValueError, before any call to the client, if ``samples`` isn't 1, if the cases
        don't hash to the run's ``dataset_sha256``, if an answer's case isn't among them, or if
        any answer has no score.
        """
        answers, scores = self._check(run)
        prefix = run.info.dataset_sha256[:8]
        dataset = f"lab-evals-{run.info.split}-{prefix}"

        self._client.create_dataset(name=dataset)
        for case in self._cases:
            self._client.create_dataset_item(
                dataset_name=dataset,
                id=f"{prefix}-{case.id}",
                input=case.prompt,
                expected_output=_plain(case.expected),
                metadata={
                    "category": case.category,
                    "case_id": case.id,
                    "must_pass": case.must_pass,
                },
            )

        by_item = {f"{prefix}-{case_id}": answer for case_id, answer in answers.items()}
        items = [item for item in self._client.get_dataset(dataset).items if item.id in by_item]

        def task(*, item: Any, **kwargs: Any) -> str:
            answer = by_item.get(item.id)
            if answer is None:
                raise ValueError(f"dataset item {item.id} has no answer in run {run.info.run_id}")
            return answer.text if answer.status == "ok" else no_answer(answer.status)

        def evaluator(
            *,
            input: Any,
            output: Any,
            expected_output: Any,
            metadata: Mapping[str, Any] | None,
            **kwargs: Any,
        ) -> Any:
            case_id = (metadata or {}).get("case_id")
            score = scores.get(case_id) if isinstance(case_id, str) else None
            if score is None:
                raise ValueError(f"no score in run {run.info.run_id} for case {case_id!r}")
            return self._evaluation(
                name=scorer_base(score.scorer),
                value=score.passed,
                data_type="BOOLEAN",
                comment=score.reason,
            )

        result = self._client.run_experiment(
            name=EXPERIMENT,
            run_name=run.info.run_id,
            data=items,
            task=task,
            evaluators=[evaluator],
            max_concurrency=MAX_CONCURRENCY,
            metadata=_metadata(run, scores.values()),
        )
        self.item_results = len(result.item_results)
        self._client.flush()

    def _check(self, run: Run) -> tuple[dict[str, Answer], dict[str, Score]]:
        """The run's answers and scores by case id, or ValueError if it can't be uploaded."""
        info = run.info
        if info.samples != 1:
            raise ValueError(
                f"run {info.run_id} has samples {info.samples}: only runs with samples 1 can "
                "be uploaded, since each question is one dataset item"
            )
        found = dataset_sha256(self._cases)
        if found != info.dataset_sha256:
            raise ValueError(
                f"the questions given aren't the ones run {info.run_id} asked: their hash is "
                f"{found}, not {info.dataset_sha256}"
            )
        known = {case.id for case in self._cases}
        unknown = sorted({a.case_id for a in run.answers} - known)
        if unknown:
            raise ValueError(f"case {unknown[0]} has an answer but isn't one of the questions")
        by_key = {(score.case_id, score.sample): score for score in run.scores}
        missing = [a for a in run.answers if (a.case_id, a.sample) not in by_key]
        if missing:
            raise ValueError(
                f"{len(missing)} of {len(run.answers)} answers have no score, the first is "
                f"case {missing[0].case_id}: score and judge run {info.run_id} before uploading it"
            )
        answers = {answer.case_id: answer for answer in run.answers}
        scores = {answer.case_id: by_key[(answer.case_id, answer.sample)] for answer in run.answers}
        return answers, scores


def _metadata(run: Run, scores: Iterable[Score]) -> dict[str, str]:
    """The experiment run's metadata: what was measured, every value a string."""
    info = run.info
    metadata = {
        "model": info.model,
        "model_revision": info.model_revision,
        "quantization": info.quantization,
        "engine": info.engine,
        "engine_version": info.engine_version,
    }
    for name, value in sorted(info.sampling.items()):
        metadata[f"sampling.{name}"] = value
    metadata["commit"] = info.commit
    metadata["scorers"] = ",".join(sorted({score.scorer for score in scores}))
    return metadata
