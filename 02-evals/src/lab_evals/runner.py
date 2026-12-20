"""Asks every question of a split, several at a time, and collects one answer per sample.

Scoring and judging are later steps over the run file, because the judge and the model under
test can't share one GPU. This module only asks.
"""

import asyncio
from collections.abc import Awaitable, Callable, Iterable

from lab_evals.types import Answer, Case

Ask = Callable[[Case, int], Awaitable[Answer]]
"""``ask(case, sample)``, such as ``GenerateClient.ask``."""


async def answer_all(
    cases: Iterable[Case],
    ask: Ask,
    *,
    samples: int,
    concurrency: int,
    on_done: Callable[[Answer], None] | None = None,
) -> tuple[Answer, ...]:
    """Every sample of every case, sorted by ``(case_id, sample)``.

    At most ``concurrency`` calls of ``ask`` run at once, started in case order. ``on_done`` is
    called once per answer, as it arrives. If ``ask`` raises, or returns an answer for another
    case or sample, the other calls are cancelled and that error is raised, so an answer can
    never go missing silently. Cancelling this call cancels every call still running.
    """
    if samples < 1:
        raise ValueError(f"samples must be at least 1, got {samples}")
    if concurrency < 1:
        raise ValueError(f"concurrency must be at least 1, got {concurrency}")
    jobs = iter([(case, sample) for case in cases for sample in range(samples)])
    answers: list[Answer] = []

    async def worker() -> None:
        # One shared iterator: each worker takes the next job when it is free.
        for case, sample in jobs:
            answer = await ask(case, sample)
            if (answer.case_id, answer.sample) != (case.id, sample):
                raise ValueError(
                    f"asked case {case.id} sample {sample}, got an answer for case "
                    f"{answer.case_id} sample {answer.sample}"
                )
            answers.append(answer)
            if on_done is not None:
                on_done(answer)

    try:
        async with asyncio.TaskGroup() as group:
            for _ in range(concurrency):
                group.create_task(worker())
    except ExceptionGroup as failed:
        # The first failure. The TaskGroup has cancelled the other calls already.
        raise failed.exceptions[0] from None
    return tuple(sorted(answers, key=lambda answer: (answer.case_id, answer.sample)))
