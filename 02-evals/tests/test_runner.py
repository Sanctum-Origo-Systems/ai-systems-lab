"""answer_all: every sample of every case, a few at a time, sorted, and never one missing."""

import asyncio

import pytest
from lab_evals.runner import answer_all
from lab_evals.types import Answer, Case


def case(number: int) -> Case:
    return Case(
        id=f"extract-dev-{number:03d}",
        category="extract",
        split="dev",
        prompt=f"Fictitious question {number} about a paper lantern",
        max_tokens=8,
        scorer="json_match",
        expected={"value": number},
    )


def answer(c: Case, sample: int) -> Answer:
    return Answer(
        case_id=c.id, sample=sample, status="ok", text=f"{c.id}/{sample}", output_tokens=1
    )


def keys(answers):
    return [(a.case_id, a.sample) for a in answers]


class Tracked:
    """A fake ask that records how many calls run at once."""

    def __init__(self):
        self.running = 0
        self.most = 0
        self.started = []

    def enter(self, c, sample):
        self.started.append((c.id, sample))
        self.running += 1
        self.most = max(self.most, self.running)

    def leave(self):
        self.running -= 1


def test_concurrency_is_reached_but_never_passed_and_slow_early_questions_keep_their_place():
    cases = [case(n) for n in range(1, 9)]
    tracked = Tracked()
    last_started = asyncio.Event()

    async def ask(c, sample):
        tracked.enter(c, sample)
        try:
            if c is cases[0]:
                # The first question answers last. Yield a bounded number of times rather than
                # wait on the event, so a runner that never starts the last one fails, not hangs.
                for _ in range(10_000):
                    if last_started.is_set():
                        break
                    await asyncio.sleep(0)
                assert last_started.is_set(), "the last question never started"
            else:
                if c is cases[-1]:
                    last_started.set()
                for _ in range(3):
                    await asyncio.sleep(0)  # yields to the loop, waits no time
            return answer(c, sample)
        finally:
            tracked.leave()

    result = asyncio.run(answer_all(cases, ask, samples=1, concurrency=3))

    assert tracked.most == 3
    assert keys(result) == [(c.id, 0) for c in cases]
    assert [a.text for a in result] == [f"{c.id}/0" for c in cases]


def test_the_result_is_sorted_by_case_id_and_sample_whatever_the_input_order():
    cases = [case(n) for n in (3, 12, 1, 2)]

    async def ask(c, sample):
        return answer(c, sample)

    result = asyncio.run(answer_all(cases, ask, samples=11, concurrency=4))

    assert len(result) == len(cases) * 11
    assert keys(result) == sorted((c.id, s) for c in cases for s in range(11))


def test_two_samples_ask_each_case_for_sample_0_and_1():
    cases = [case(1), case(2)]
    asked = []

    async def ask(c, sample):
        asked.append((c.id, sample))
        return answer(c, sample)

    result = asyncio.run(answer_all(cases, ask, samples=2, concurrency=4))

    assert sorted(asked) == [
        ("extract-dev-001", 0),
        ("extract-dev-001", 1),
        ("extract-dev-002", 0),
        ("extract-dev-002", 1),
    ]
    assert keys(result) == sorted(asked)


def test_on_done_sees_every_answer_once():
    cases = [case(n) for n in range(1, 6)]
    seen = []

    async def ask(c, sample):
        return answer(c, sample)

    result = asyncio.run(answer_all(cases, ask, samples=2, concurrency=2, on_done=seen.append))

    assert sorted(keys(seen)) == keys(result)


def test_if_ask_raises_the_runner_raises_it_and_cancels_the_other_calls():
    cases = [case(n) for n in range(1, 6)]
    cancelled = []
    never = asyncio.Event()

    async def ask(c, sample):
        if c is cases[2]:
            raise RuntimeError("the fake service broke")
        try:
            await never.wait()
        except asyncio.CancelledError:
            cancelled.append(c.id)
            raise
        return answer(c, sample)  # pragma: no cover - never set

    with pytest.raises(RuntimeError, match="the fake service broke"):
        asyncio.run(answer_all(cases, ask, samples=1, concurrency=3))

    assert sorted(cancelled) == ["extract-dev-001", "extract-dev-002"]


def test_an_answer_for_another_case_or_sample_is_an_error():
    cases = [case(1), case(2)]

    async def ask(c, sample):
        return answer(cases[0], sample)

    with pytest.raises(ValueError, match="extract-dev-002"):
        asyncio.run(answer_all(cases, ask, samples=1, concurrency=1))


def test_cancelling_the_run_cancels_every_call_in_flight():
    cases = [case(n) for n in range(1, 6)]
    tracked = Tracked()
    cancelled = []
    never = asyncio.Event()

    async def ask(c, sample):
        tracked.enter(c, sample)
        try:
            await never.wait()
        except asyncio.CancelledError:
            cancelled.append(c.id)
            raise
        finally:
            tracked.leave()
        return answer(c, sample)  # pragma: no cover - never set

    async def main():
        task = asyncio.create_task(answer_all(cases, ask, samples=1, concurrency=2))
        while tracked.running < 2:
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())

    assert sorted(cancelled) == ["extract-dev-001", "extract-dev-002"]
    assert tracked.running == 0
    assert len(tracked.started) == 2  # nothing new started after the cancel


def test_no_cases_give_no_answers():
    async def ask(c, sample):  # pragma: no cover - nothing to ask
        raise AssertionError

    assert asyncio.run(answer_all([], ask, samples=3, concurrency=2)) == ()


@pytest.mark.parametrize(("samples", "concurrency"), [(0, 1), (1, 0), (-1, 4)])
def test_samples_and_concurrency_below_one_are_refused(samples, concurrency):
    async def ask(c, sample):  # pragma: no cover - refused before asking
        raise AssertionError

    with pytest.raises(ValueError, match="at least 1"):
        asyncio.run(answer_all([case(1)], ask, samples=samples, concurrency=concurrency))
