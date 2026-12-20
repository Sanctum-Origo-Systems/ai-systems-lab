"""Asks stage 01's admission service one question over HTTP, as a user would.

An eval measures what a user gets, so the client talks to ``POST /v1/generate`` and never to
an engine. ``ask`` always returns an Answer: a request that fails is a failed answer, never a
missing one, or an overloaded service would score better than it is.

Each try ends one of these ways:

- 200 whose last event is ``done``: ``ok``;
- 429 or 503, or 200 whose last event is ``error`` with the text ``throttled``: tried again,
  ``429`` or ``503`` (``503`` for ``throttled``) if no tries are left;
- 504, or an ``error`` event with the text ``deadline_exceeded``: ``504``, not tried again;
- a refused connection or a timeout before a status arrived: tried again, ``error`` if no
  tries are left;
- anything else: ``error``, not tried again. That is another status, another error event, a
  stream that breaks or has no final event, a line that isn't a JSON object with a known
  ``type``, and an event after the final one.

The base URL comes from the caller. This module holds no URL and no port.
"""

import json
import math
import random
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

import httpx
from prometheus_client.parser import text_string_to_metric_families

from lab_evals.types import Answer, AnswerStatus, Case

BACKEND_SAMPLE = "lab_ttft_seconds_count"
"""The sample whose ``backend`` label names the backend. The service exports it at startup."""
SAFE_BACKEND = re.compile(r"(?!\.)[A-Za-z0-9._-]{1,64}")

MAX_RETRY_AFTER_S = 60.0
BACKOFF_STEPS_S = (1.0, 2.0, 4.0, 8.0, 16.0)
"""The wait after attempts 1 to 5 without a usable Retry-After, before jitter."""

_EVENT_TYPES = frozenset({"token", "usage", "done", "error"})
_DATA_PREFIX = "data:"
_REJECTIONS: dict[int, AnswerStatus] = {429: "429", 503: "503"}
# A high surrogate with the low one after it, or any other surrogate on its own.
_SURROGATES = re.compile("[\ud800-\udbff][\udc00-\udfff]|[\ud800-\udfff]")


class ServiceError(Exception):
    """backend() can't tell which backend answers. str() is the reason, without the URL."""


@dataclass(frozen=True)
class _Try:
    """How one attempt ended."""

    status: AnswerStatus
    retry: bool = False
    retry_after_s: float | None = None
    text: str = ""
    output_tokens: int = 0
    finish_reason: str | None = None


class GenerateClient:
    """A client of one admission service.

    The caller owns http, including its timeouts. sleep waits between attempts, and rng
    jitters the waits that Retry-After doesn't set. max_attempts counts every try.
    """

    def __init__(
        self,
        base_url: str,
        http: httpx.AsyncClient,
        *,
        sleep: Callable[[float], Awaitable[None]],
        rng: random.Random,
        max_attempts: int = 6,
        caller: str = "lab-evals",
        priority: Literal["interactive", "batch"] = "batch",
    ) -> None:
        if max_attempts < 1:
            raise ValueError(f"max_attempts must be at least 1, got {max_attempts}")
        self._base = base_url.removesuffix("/")
        self._http = http
        self._sleep = sleep
        self._rng = rng
        self._max_attempts = max_attempts
        self._caller = caller
        self._priority = priority

    async def ready(self) -> bool:
        """Whether GET /readyz answered 200. A network error is False."""
        try:
            response = await self._http.get(f"{self._base}/readyz", follow_redirects=False)
        except httpx.HTTPError:
            return False
        return response.status_code == 200

    async def backend(self) -> str:
        """The one backend the service names in /metrics, such as ``vllm``, or ServiceError."""
        try:
            response = await self._http.get(f"{self._base}/metrics", follow_redirects=False)
        except httpx.HTTPError as exc:
            # Not str(exc): it can hold the URL.
            raise ServiceError(f"GET /metrics failed: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise ServiceError(f"GET /metrics returned HTTP {response.status_code}")
        try:
            names = {
                sample.labels["backend"]
                for family in text_string_to_metric_families(response.text)
                for sample in family.samples
                if sample.name == BACKEND_SAMPLE and "backend" in sample.labels
            }
        except (ValueError, IndexError) as exc:  # the parser raises either on malformed text
            raise ServiceError("GET /metrics did not return Prometheus text") from exc
        if len(names) != 1:
            raise ServiceError(f"/metrics names {len(names)} backends in {BACKEND_SAMPLE}")
        name = names.pop()
        if not SAFE_BACKEND.fullmatch(name):
            raise ServiceError(f"backend name {name[:80]!r} from /metrics is not a safe name")
        return name

    async def ask(self, case: Case, sample: int) -> Answer:
        """One sample of case's answer, after up to max_attempts tries. Never raises for
        what the server or the network does."""
        attempt = 1
        while True:
            result = await self._try(case, f"{case.id}-{sample}-{attempt}")
            if not result.retry or attempt >= self._max_attempts:
                break
            await self._sleep(self._wait(attempt, result.retry_after_s))
            attempt += 1
        if result.status != "ok":
            return Answer(
                case_id=case.id, sample=sample, status=result.status, text="", output_tokens=0
            )
        return Answer(
            case_id=case.id,
            sample=sample,
            status="ok",
            text=result.text,
            output_tokens=result.output_tokens,
            finish_reason=result.finish_reason,
        )

    def _wait(self, attempt: int, retry_after_s: float | None) -> float:
        """Seconds to wait after the given failed attempt."""
        if retry_after_s is not None:
            return min(retry_after_s, MAX_RETRY_AFTER_S)
        step = BACKOFF_STEPS_S[min(attempt, len(BACKOFF_STEPS_S)) - 1]
        return step * self._rng.uniform(0.5, 1.0)

    async def _try(self, case: Case, request_id: str) -> _Try:
        body = {"prompt": case.prompt, "max_tokens": case.max_tokens, "priority": self._priority}
        headers = {"X-Lab-Caller": self._caller, "X-Request-ID": request_id}
        try:
            async with self._http.stream(
                "POST",
                f"{self._base}/v1/generate",
                json=body,
                headers=headers,
                follow_redirects=False,
            ) as response:
                if response.status_code in _REJECTIONS:
                    retry_after_s = _retry_after(response.headers.get("Retry-After"))
                    return _Try(_REJECTIONS[response.status_code], True, retry_after_s)
                if response.status_code == 504:
                    return _Try("504")
                if response.status_code != 200:
                    return _Try("error")
                try:
                    return await _read_stream(response)
                except httpx.HTTPError:
                    return _Try("error")  # the stream broke after its status arrived
        except (httpx.ConnectError, httpx.TimeoutException):
            return _Try("error", retry=True)  # no status arrived
        except httpx.HTTPError:
            return _Try("error")


async def _read_stream(response: httpx.Response) -> _Try:
    """The outcome of a 200 response's event stream, read to its end."""
    texts: list[str] = []
    output_tokens = 0
    finish_reason: str | None = None
    final: _Try | None = None
    malformed = False
    # Read to the end even after the final event, to catch anything that follows it.
    async for line in response.aiter_lines():
        if malformed or not line or line.startswith(":"):
            continue  # blank separators and comments; after a bad line, drain the rest
        event = _parse_event(line)
        if event is None or final is not None:
            malformed = True
            continue
        kind = event["type"]
        if kind == "token":
            piece = event.get("text")
            if not isinstance(piece, str):
                malformed = True
                continue
            texts.append(piece)
        elif kind == "usage":
            count = event.get("output_tokens")
            output_tokens = count if type(count) is int and count >= 0 else 0
        elif kind == "done":
            reason = event.get("finish_reason")
            finish_reason = _writable(reason) if isinstance(reason, str) else None
            final = _Try("ok")
        else:
            final = _error_event(event.get("text"))
    if malformed or final is None:
        return _Try("error")
    if final.status != "ok":
        return final
    text = _writable("".join(texts))
    return _Try("ok", text=text, output_tokens=output_tokens, finish_reason=finish_reason)


def _error_event(text: object) -> _Try:
    if text == "throttled":
        return _Try("503", retry=True)
    if text == "deadline_exceeded":
        return _Try("504")
    return _Try("error")


def _parse_event(line: str) -> dict[str, Any] | None:
    """The event in one ``data:`` line, or None unless it is an object with a known type."""
    if not line.startswith(_DATA_PREFIX):
        return None
    try:
        event = json.loads(line[len(_DATA_PREFIX) :])
    except (ValueError, RecursionError):
        return None
    if not isinstance(event, dict) or event.get("type") not in _EVENT_TYPES:
        return None
    return event


def _retry_after(value: str | None) -> float | None:
    """Seconds from a Retry-After header that is a finite number of 0 or more, else None."""
    if value is None:
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def _writable(text: str) -> str:
    """text that UTF-8 can encode: a surrogate pair becomes its character, a lone half U+FFFD.

    JSON can carry half of a pair, and one such answer would stop the run file being written.
    """
    return _SURROGATES.sub(_join_surrogates, text)


def _join_surrogates(match: re.Match[str]) -> str:
    pair = match.group()
    if len(pair) == 1:
        return "\ufffd"
    high, low = ord(pair[0]) - 0xD800, ord(pair[1]) - 0xDC00
    return chr(0x10000 + (high << 10) + low)
