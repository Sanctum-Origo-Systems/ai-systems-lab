"""Loads for the experiments: prompts of a known length, and several groups of clients at once.

run_sweep() in harness.py runs one group of clients at a time. Some questions need two: a
light caller beside a heavy one, or steady streams while long prompts arrive. run_loads()
runs any number of groups together. A group with ``requests`` ends when they are done. A
group without runs until every bounded group has ended, or until ``duration_s`` has passed
if there is none, and its unfinished requests are dropped.

Where speed is the question, every answer must have the same length. The engine's "ignore
the end token" switch isn't part of the admission API, so count_prompts() asks for a list
of numbers far longer than ``max_tokens``. "Count and never stop" doesn't work: the model
often stops after ten. Each prompt starts with its own random words,
so no two share a first block and prefix caching can't help by accident.
"""

import asyncio
import itertools
import random
from collections.abc import Sequence
from dataclasses import dataclass

from lab_serving.bench.harness import Prompt, RequestRecord, Target, run_request
from lab_serving.clock import Clock

# Common words that tokenizers keep whole, so a word is about one token.
WORDS = (
    "river stone lamp garden window paper bridge cloud market silver winter table forest "
    "engine letter harbour music yellow station summer pocket ladder mirror village copper "
    "basket island candle orange button meadow rocket"
).split()
LISTING = 3000
COUNT = (
    "Ignore the words above. Write out every whole number from {start} to {end}, one per line. "
    "Output only the numbers."
)


def words(n: int, rng: random.Random) -> str:
    return " ".join(rng.choice(WORDS) for _ in range(n))


def _count(rng: random.Random) -> str:
    start = rng.randrange(1000, 5000)
    return COUNT.format(start=start, end=start + LISTING)


def count_prompts(
    n: int,
    max_tokens: int,
    rng: random.Random,
    filler: int = 12,
    name: str = "count",
    spread: int = 0,
) -> list[Prompt]:
    """n prompts, each with its own filler words and an answer that reaches max_tokens.

    Answers of one length end together, so the clients come back in waves. ``spread`` moves
    each max_tokens by up to that much either way, which breaks the waves up.
    """
    return [
        Prompt(
            id=f"{name}-{i}",
            size="short" if filler < 100 else "long",
            system_prompt=words(filler, rng),
            prompt=_count(rng),
            max_tokens=max_tokens + (rng.randint(-spread, spread) if spread else 0),
        )
        for i in range(n)
    ]


def shared_prefix_prompts(
    n: int, prefix: int, ending: int, max_tokens: int, rng: random.Random, name: str = "shared"
) -> list[Prompt]:
    """n prompts with the same first ``prefix`` words and ``ending`` words of their own."""
    shared = words(prefix, rng)
    return [
        Prompt(
            id=f"{name}-{i}",
            size="long",
            system_prompt=shared,
            prompt=f"{words(ending, rng)} {_count(rng)}",
            max_tokens=max_tokens,
        )
        for i in range(n)
    ]


@dataclass(frozen=True)
class Load:
    """``clients`` closed-loop clients that take turns through ``prompts``."""

    name: str
    target: Target
    prompts: Sequence[Prompt]
    clients: int
    requests: int | None = None


async def run_loads(
    loads: Sequence[Load],
    clock: Clock,
    rng: random.Random,
    max_retries: int = 3,
    duration_s: float | None = None,
) -> tuple[dict[str, list[RequestRecord]], float]:
    """Run the loads together. Returns each one's finished requests and the elapsed seconds."""
    if len({load.name for load in loads}) != len(loads):
        raise ValueError("load names must be unique")
    if duration_s is None and not any(load.requests for load in loads):
        raise ValueError("without a duration, at least one load needs a number of requests")
    records: dict[str, list[RequestRecord]] = {load.name: [] for load in loads}
    started = clock.now()

    def clients(load: Load) -> list[asyncio.Task[None]]:
        indexes = iter(range(load.requests)) if load.requests else itertools.count()

        async def client() -> None:
            for index in indexes:
                prompt = load.prompts[index % len(load.prompts)]
                records[load.name].append(
                    await run_request(
                        load.target,
                        prompt.request(f"{load.name}-r{index}"),
                        clock,
                        rng,
                        max_retries,
                        index=index,
                        prompt_id=prompt.id,
                        load_start=started,
                    )
                )

        return [asyncio.create_task(client()) for _ in range(load.clients)]

    bounded = [t for load in loads if load.requests for t in clients(load)]
    endless = [t for load in loads if not load.requests for t in clients(load)]
    try:
        if bounded:
            await asyncio.gather(*bounded)
        if duration_s is not None:
            await clock.sleep(max(0.0, started + duration_s - clock.now()))
        elapsed = clock.now() - started
    finally:
        for task in bounded + endless:
            task.cancel()
        results = await asyncio.gather(*bounded, *endless, return_exceptions=True)
    for result in results:
        if isinstance(result, Exception):
            raise result
    return records, elapsed
