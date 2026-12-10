"""A closed-loop benchmark: a fixed prompt set, a concurrency sweep, TTFT and TPOT.

run_sweep() runs each concurrency level in turn. A level starts ``concurrency``
workers that share ``requests_per_level`` requests: each worker sends one request,
waits for it to finish and takes the next, so exactly ``concurrency`` requests are in
flight until the level drains. Request i uses prompt ``i % len(prompts)``, so every
run sends the same requests in the same order.

A Target sends one request and returns its stream events stamped with the clock,
plus a status. BackendTarget wraps any InferenceBackend in-process. On 429 or 503
the client retries after ``max(retry_after_s or 0, rng.uniform(0, min(cap, base *
2**n)))`` seconds before retry n (from 1), up to max_retries, sleeping on the
injected clock. The jitter spreads retries so throttled clients don't come back in
step. After max_retries a request keeps its last status.

Per request it records TTFT (first token time minus the start of the final attempt),
TPOT (mean gap between tokens after the first; None with fewer than 2 tokens),
status and retry count. Per level it reports counts by status, p50 and p99 of TTFT
and TPOT, and output tokens per second. Percentiles use the nearest-rank method over
successful requests with a value: the p-th percentile of n sorted values is the one
at rank ceil(p / 100 * n). It is always a measured value, never an interpolation.

The result is a JSON-serializable dict with ``meta`` (backend name, the settings in
use, Python and package versions, prompt-file hash, start time) and ``levels``.

The trade-off: a closed loop never offers more load than ``concurrency``, so it
measures latency at a fixed number of in-flight requests, not at a fixed arrival
rate. When the server slows down, the offered load drops with it.
"""

import asyncio
import hashlib
import json
import math
import platform
import random
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Literal, Protocol

from lab_serving.backends.base import (
    BackendError,
    BackendThrottled,
    GenerateRequest,
    InferenceBackend,
    StreamEventKind,
)
from lab_serving.clock import Clock

Status = Literal["ok", "429", "503", "504", "error"]
STATUSES: tuple[Status, ...] = ("ok", "429", "503", "504", "error")
RETRYABLE: frozenset[Status] = frozenset({"429", "503"})
PROMPT_SIZES = ("short", "medium", "long")
PACKAGES = ("lab-serving", "labkit")

# Rough characters per token for English text, used to size prompt_tokens.
CHARS_PER_TOKEN = 4


@dataclass(frozen=True)
class TimedEvent:
    """A stream event stamped with the injected clock's now()."""

    kind: StreamEventKind
    t: float


@dataclass(frozen=True)
class TargetResult:
    events: list[TimedEvent]
    status: Status
    retry_after_s: float | None = None


class Target(Protocol):
    """Something that serves one request. Its name becomes meta["backend"]."""

    name: str

    async def run(self, request: GenerateRequest) -> TargetResult: ...


class BackendTarget:
    """A Target over an InferenceBackend in the same process.

    BackendThrottled becomes status "503" with its retry_after_s. Any other
    BackendError, an ``error`` event or a stream that ends without ``done``
    becomes "error". It never retries; run_sweep does.
    """

    def __init__(self, backend: InferenceBackend, clock: Clock) -> None:
        self.backend = backend
        self.name = backend.name
        self._clock = clock

    async def run(self, request: GenerateRequest) -> TargetResult:
        events: list[TimedEvent] = []
        try:
            async for event in self.backend.stream(request):
                events.append(TimedEvent(event.kind, self._clock.now()))
        except BackendThrottled as exc:
            return TargetResult(events, "503", exc.retry_after_s)
        except BackendError:
            return TargetResult(events, "error")
        if not events or events[-1].kind != "done":
            return TargetResult(events, "error")
        return TargetResult(events, "ok")


@dataclass(frozen=True)
class Prompt:
    id: str
    size: str
    system_prompt: str
    prompt: str
    max_tokens: int

    @property
    def prompt_tokens(self) -> int:
        """Approximate tokens of system prompt plus prompt, at CHARS_PER_TOKEN."""
        chars = len(self.system_prompt) + len(self.prompt)
        return max(1, math.ceil(chars / CHARS_PER_TOKEN))


def parse_prompts(lines: Sequence[str]) -> list[Prompt]:
    """Parse JSONL prompt lines. Blank lines are skipped."""
    prompts: list[Prompt] = []
    for lineno, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
            prompt = Prompt(
                id=str(raw["id"]),
                size=str(raw["size"]),
                system_prompt=str(raw["system_prompt"]),
                prompt=str(raw["prompt"]),
                max_tokens=int(raw["max_tokens"]),
            )
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"prompt line {lineno}: {exc!r}") from exc
        if prompt.size not in PROMPT_SIZES:
            raise ValueError(f"prompt line {lineno}: unknown size {prompt.size!r}")
        if prompt.max_tokens < 1:
            raise ValueError(f"prompt line {lineno}: max_tokens must be at least 1")
        prompts.append(prompt)
    return prompts


def load_prompts(path: str | Path) -> list[Prompt]:
    with open(path, encoding="utf-8") as f:
        return parse_prompts(f.readlines())


def file_sha256(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _prompts_sha256(prompts: Sequence[Prompt]) -> str:
    """Hash of the prompts as canonical JSONL, for callers that didn't read a file."""
    lines = [
        json.dumps(
            {
                "id": p.id,
                "size": p.size,
                "system_prompt": p.system_prompt,
                "prompt": p.prompt,
                "max_tokens": p.max_tokens,
            },
            sort_keys=True,
        )
        for p in prompts
    ]
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def percentile(values: Sequence[float], p: float) -> float | None:
    """Nearest-rank percentile: the value at rank ceil(p / 100 * n). None when empty."""
    if not 0 < p <= 100:
        raise ValueError("p must be in (0, 100]")
    if not values:
        return None
    ordered = sorted(values)
    return ordered[math.ceil(p / 100 * len(ordered)) - 1]


def backoff_delay(
    retry: int,
    retry_after_s: float | None,
    rng: random.Random,
    *,
    base: float = 0.1,
    cap: float = 5.0,
) -> float:
    """Seconds to wait before retry number retry (from 1): Retry-After or full jitter."""
    return max(retry_after_s or 0.0, rng.uniform(0.0, min(cap, base * 2**retry)))


@dataclass(frozen=True)
class RequestRecord:
    index: int
    prompt_id: str
    status: Status
    retries: int
    ttft_s: float | None
    tpot_s: float | None
    output_tokens: int

    def to_dict(self) -> dict[str, object]:
        return {
            "index": self.index,
            "prompt_id": self.prompt_id,
            "status": self.status,
            "retries": self.retries,
            "ttft_s": self.ttft_s,
            "tpot_s": self.tpot_s,
            "output_tokens": self.output_tokens,
        }


def _timings(start: float, events: Sequence[TimedEvent]) -> tuple[float | None, float | None, int]:
    token_times = [e.t for e in events if e.kind == "token"]
    if not token_times:
        return None, None, 0
    ttft = token_times[0] - start
    tpot = None
    if len(token_times) >= 2:
        tpot = (token_times[-1] - token_times[0]) / (len(token_times) - 1)
    return ttft, tpot, len(token_times)


def _level_stats(
    concurrency: int, records: Sequence[RequestRecord], elapsed_s: float
) -> dict[str, object]:
    statuses = {s: 0 for s in STATUSES}
    for r in records:
        statuses[r.status] += 1
    ok = [r for r in records if r.status == "ok"]
    ttfts = [r.ttft_s for r in ok if r.ttft_s is not None]
    tpots = [r.tpot_s for r in ok if r.tpot_s is not None]
    tokens = sum(r.output_tokens for r in ok)
    return {
        "concurrency": concurrency,
        "count": len(records),
        "statuses": statuses,
        "ttft_p50_s": percentile(ttfts, 50),
        "ttft_p99_s": percentile(ttfts, 99),
        "tpot_p50_s": percentile(tpots, 50),
        "tpot_p99_s": percentile(tpots, 99),
        "output_tokens_per_s": tokens / elapsed_s if elapsed_s > 0 else None,
        "elapsed_s": elapsed_s,
        "requests": [r.to_dict() for r in records],
    }


def _versions() -> dict[str, str | None]:
    versions: dict[str, str | None] = {}
    for name in PACKAGES:
        try:
            versions[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            versions[name] = None
    return versions


async def run_sweep(
    target: Target,
    prompts: Sequence[Prompt],
    concurrencies: Sequence[int],
    requests_per_level: int,
    clock: Clock,
    rng: random.Random,
    max_retries: int = 3,
    *,
    settings: Mapping[str, object] | None = None,
    prompt_file_sha256: str | None = None,
    base: float = 0.1,
    cap: float = 5.0,
    on_backoff: Callable[[float], None] | None = None,
) -> dict[str, object]:
    """Run every concurrency level in order and return meta plus per-level stats.

    settings is the subset of configuration that shaped the run, recorded as is.
    prompt_file_sha256 is the hash of the prompt file (see file_sha256); without it
    the prompts are hashed as canonical JSONL. on_backoff sees each backoff delay
    before it is slept.
    """
    if not prompts:
        raise ValueError("prompts must not be empty")
    if requests_per_level < 1:
        raise ValueError("requests_per_level must be at least 1")
    if max_retries < 0:
        raise ValueError("max_retries must not be negative")
    if any(c < 1 for c in concurrencies):
        raise ValueError("every concurrency must be at least 1")

    meta = {
        "backend": target.name,
        "settings": dict(settings or {}),
        "python": platform.python_version(),
        "packages": _versions(),
        "prompt_file_sha256": prompt_file_sha256 or _prompts_sha256(prompts),
        "started_at": clock.now(),
    }

    async def one(concurrency: int, index: int) -> RequestRecord:
        prompt = prompts[index % len(prompts)]
        request = GenerateRequest(
            request_id=f"c{concurrency}-r{index}",
            prompt=f"{prompt.system_prompt}\n\n{prompt.prompt}",
            max_tokens=prompt.max_tokens,
            prompt_tokens=prompt.prompt_tokens,
        )
        retries = 0
        while True:
            start = clock.now()
            result = await target.run(request)
            if result.status not in RETRYABLE or retries >= max_retries:
                break
            retries += 1
            delay = backoff_delay(retries, result.retry_after_s, rng, base=base, cap=cap)
            if on_backoff is not None:
                on_backoff(delay)
            await clock.sleep(delay)
        ttft, tpot, tokens = _timings(start, result.events)
        return RequestRecord(index, prompt.id, result.status, retries, ttft, tpot, tokens)

    async def run_level(concurrency: int) -> dict[str, object]:
        records: list[RequestRecord | None] = [None] * requests_per_level
        next_index = 0

        async def worker() -> None:
            nonlocal next_index
            while next_index < requests_per_level:
                index = next_index
                next_index += 1
                records[index] = await one(concurrency, index)

        level_start = clock.now()
        async with asyncio.TaskGroup() as group:
            for _ in range(min(concurrency, requests_per_level)):
                group.create_task(worker())
        elapsed = clock.now() - level_start
        return _level_stats(concurrency, [r for r in records if r is not None], elapsed)

    levels = [await run_level(c) for c in concurrencies]
    return {"meta": meta, "levels": levels}
