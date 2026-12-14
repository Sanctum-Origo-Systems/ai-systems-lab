import asyncio
import random

import pytest
from lab_serving.bench.harness import Prompt, TargetResult, TimedEvent
from lab_serving.bench.load import WORDS, Load, count_prompts, run_loads, shared_prefix_prompts
from lab_serving.clock import VirtualClock


class SlowTarget:
    """Answers after ``seconds`` with one token, and knows how many requests it runs."""

    name = "slow"

    def __init__(self, clock, seconds, fail=None):
        self.clock, self.seconds, self.fail = clock, seconds, fail
        self.running = self.most = 0
        self.seen = []

    async def run(self, request):
        self.seen.append(request)
        self.running += 1
        self.most = max(self.most, self.running)
        try:
            await self.clock.sleep(self.seconds)
        finally:
            self.running -= 1
        if self.fail:
            raise self.fail
        return TargetResult([TimedEvent("token", self.clock.now())], "ok")


def prompts(n=3):
    return [Prompt(f"p{i}", "short", "sys", f"say {i}", 4) for i in range(n)]


def run(clock, loads, **kwargs):
    async def main():
        task = asyncio.create_task(run_loads(loads, clock, random.Random(0), **kwargs))
        for _ in range(10_000):
            if task.done():
                break
            await asyncio.sleep(0)
        return await task

    return asyncio.run(main())


def test_a_bounded_load_sends_each_request_once_from_its_clients():
    clock = VirtualClock()
    target = SlowTarget(clock, 1.0)
    records, elapsed = run(clock, [Load("a", target, prompts(), clients=2, requests=6)])
    assert sorted(r.index for r in records["a"]) == list(range(6))
    assert [r.prompt for r in target.seen[:4]] == [f"sys\n\nsay {i}" for i in (0, 1, 2, 0)]
    assert target.most == 2
    assert elapsed == 3.0
    assert {r.started_s for r in records["a"]} == {0.0, 1.0, 2.0}


def test_an_endless_load_stops_with_the_last_bounded_one_and_drops_what_is_unfinished():
    clock = VirtualClock()
    light, heavy = SlowTarget(clock, 2.0), SlowTarget(clock, 1.5)
    records, elapsed = run(
        clock,
        [Load("light", light, prompts(), 1, 2), Load("heavy", heavy, prompts(), clients=3)],
    )
    assert elapsed == 4.0
    assert len(records["light"]) == 2
    assert len(records["heavy"]) == 6  # two rounds of 3 in 4 s, the third is cut off
    assert len(heavy.seen) == 9
    assert heavy.running == 0


def test_a_duration_alone_ends_every_load():
    clock = VirtualClock()
    target = SlowTarget(clock, 1.0)
    records, elapsed = run(clock, [Load("a", target, prompts(), 1)], duration_s=3.5)
    assert (len(records["a"]), elapsed) == (3, 3.5)


def test_a_failing_target_is_not_hidden():
    clock = VirtualClock()
    with pytest.raises(ZeroDivisionError):
        run(clock, [Load("a", SlowTarget(clock, 1.0, ZeroDivisionError()), prompts(), 1, 2)])
    clock = VirtualClock()
    broken = Load("b", SlowTarget(clock, 1.0, ZeroDivisionError()), prompts(), 1)
    with pytest.raises(ZeroDivisionError):
        run(clock, [Load("a", SlowTarget(clock, 1.0), prompts(), 1, 3), broken])


@pytest.mark.parametrize(
    "loads",
    [
        [Load("a", None, prompts(), 1, 1), Load("a", None, prompts(), 1, 1)],
        [Load("a", None, prompts(), 1)],
    ],
)
def test_a_set_of_loads_that_cannot_end_or_be_told_apart_is_refused(loads):
    with pytest.raises(ValueError):
        run(VirtualClock(), loads)


def test_count_prompts_differ_from_the_first_word_on_and_are_repeatable():
    made = count_prompts(50, 256, random.Random(1), filler=12)
    assert made == count_prompts(50, 256, random.Random(1), filler=12)
    assert len({p.system_prompt for p in made}) == 50
    assert {p.max_tokens for p in made} == {256}
    assert len({p.id for p in made}) == 50


def test_filler_sets_the_number_of_words():
    [prompt] = count_prompts(1, 8, random.Random(1), filler=2950)
    words = prompt.system_prompt.split()
    assert len(words) == 2950
    assert set(words) <= set(WORDS)
    assert prompt.size == "long"


def test_spread_varies_the_length_of_the_answers_within_its_bounds():
    lengths = {p.max_tokens for p in count_prompts(400, 128, random.Random(1), spread=96)}
    assert (min(lengths), max(lengths)) == (32, 224)


def test_shared_prefix_prompts_share_only_the_prefix():
    made = shared_prefix_prompts(5, 300, 20, 16, random.Random(1))
    assert len({p.system_prompt for p in made}) == 1
    assert len(made[0].system_prompt.split()) == 300
    endings = [p.prompt.split()[:20] for p in made]
    assert len(set(map(tuple, endings))) == 5
    assert all(word in WORDS for ending in endings for word in ending)
