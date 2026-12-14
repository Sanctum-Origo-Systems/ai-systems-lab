"""A benchmark Target that calls the admission service over HTTP, as a real client does.

HttpTarget posts one request to ``<base_url>/v1/generate`` and reads the reply as
server-sent events. Each event is stamped with the clock when its line arrives, so TTFT
and TPOT include the network and the service's own overhead.

Every way a request can end becomes a status:

- 200 whose last event is ``done`` is ``ok``;
- 200 whose last event is ``error`` is ``503`` for the text ``throttled`` (what
  BackendTarget reports for BackendThrottled), ``504`` for ``deadline_exceeded`` and
  ``error`` for anything else;
- 429, 503 and 504 keep their number, with ``Retry-After`` in seconds if it is a number;
- everything else is ``error``: another HTTP status, a connection error or timeout, a
  stream with no final event or with events after it, and a ``data:`` line that isn't a
  JSON object with a known ``type``.

Events received before a failure are kept. HttpTarget never retries, sleeps or follows a
redirect. run_sweep does the retries.
"""

import json
from typing import Any, get_args

import httpx

from lab_serving.admission.streaming import THROTTLED
from lab_serving.backends.base import GenerateRequest, StreamEventKind
from lab_serving.backends.vllm import parse_retry_after
from lab_serving.bench.harness import Status, TargetResult, TimedEvent
from lab_serving.clock import Clock

DEADLINE_EXCEEDED = "deadline_exceeded"

_DATA_PREFIX = "data:"
_EVENT_KINDS = get_args(StreamEventKind)
_REJECTIONS: dict[int, Status] = {429: "429", 503: "503", 504: "504"}
_ERROR_EVENTS: dict[str, Status] = {THROTTLED: "503", DEADLINE_EXCEEDED: "504"}


class HttpTarget:
    """A Target over a running admission service.

    The caller owns http_client, including its timeouts and connection limits. priority
    is sent with every request, whatever the GenerateRequest says.
    """

    def __init__(
        self,
        base_url: str,
        http_client: httpx.AsyncClient,
        clock: Clock,
        caller: str | None = None,
        priority: str = "interactive",
        *,
        name: str = "http",
    ) -> None:
        self.name = name
        self._url = f"{base_url.rstrip('/')}/v1/generate"
        self._client = http_client
        self._clock = clock
        self._caller = caller
        self._priority = priority

    async def run(self, request: GenerateRequest) -> TargetResult:
        headers = {"X-Request-ID": request.request_id}
        if self._caller is not None:
            headers["X-Lab-Caller"] = self._caller
        body = {
            "prompt": request.prompt,
            "max_tokens": request.max_tokens,
            "priority": self._priority,
        }
        events: list[TimedEvent] = []
        try:
            async with self._client.stream(
                "POST", self._url, json=body, headers=headers, follow_redirects=False
            ) as response:
                if response.status_code in _REJECTIONS:
                    retry_after_s = parse_retry_after(response.headers.get("Retry-After"))
                    return TargetResult(events, _REJECTIONS[response.status_code], retry_after_s)
                if response.status_code != 200:
                    return TargetResult(events, "error")
                status, usage = await self._read_stream(response, events)
                return TargetResult(events, status, None, *usage)
        except httpx.HTTPError:
            return TargetResult(events, "error")

    async def _read_stream(
        self, response: httpx.Response, events: list[TimedEvent]
    ) -> tuple[Status, tuple[int | None, int | None]]:
        """Append each event to events as it arrives.

        Returns the stream's status and the prompt and output tokens of its usage event.
        """
        final: Status | None = None
        usage: tuple[int | None, int | None] = (None, None)
        # Read to the end even after the final event, to catch anything that follows it.
        async for line in response.aiter_lines():
            if not line.startswith(_DATA_PREFIX):
                continue  # blank separators, comments and other SSE fields
            arrived_at = self._clock.now()
            payload = _parse_event(line[len(_DATA_PREFIX) :])
            if payload is None or final is not None:
                return "error", usage
            events.append(TimedEvent(payload["type"], arrived_at))
            if payload["type"] == "usage":
                usage = (_count(payload.get("prompt_tokens")), _count(payload.get("output_tokens")))
            elif payload["type"] == "done":
                final = "ok"
            elif payload["type"] == "error":
                text = payload.get("text")
                final = _ERROR_EVENTS.get(text, "error") if isinstance(text, str) else "error"
        return "error" if final is None else final, usage


def _count(value: object) -> int | None:
    """value if it can be a token count, else None."""
    return value if type(value) is int and value >= 0 else None


def _parse_event(data: str) -> dict[str, Any] | None:
    """The event in one data line, or None unless it is an object with a known type."""
    try:
        payload = json.loads(data)
    except (ValueError, RecursionError):
        return None
    if not isinstance(payload, dict) or payload.get("type") not in _EVENT_KINDS:
        return None
    return payload
