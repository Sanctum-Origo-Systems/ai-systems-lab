"""An InferenceBackend over a vLLM server's OpenAI-compatible HTTP API.

``stream(request)`` POSTs a streaming chat completion to
``{base_url}/v1/chat/completions`` with ``X-Request-Id`` set to the request id and
``stream_options.include_usage`` on, then turns the server-sent events into
StreamEvents:

- each non-empty content delta is one ``token`` event. Role-only and empty deltas
  yield nothing, so they never count as a first token;
- the usage chunk becomes ``usage`` (``completion_tokens`` is ``output_tokens``).
  It is held until ``[DONE]``: a stream that breaks after the usage chunk must end
  in ``error``, and the contract forbids ``error`` after ``usage``;
- ``[DONE]`` yields ``usage`` and then ``done``, carrying the ``finish_reason`` of
  the last choice that had one.

Until the server answers with a 2xx status, failures raise: 429 and 503 raise
BackendThrottled with a numeric ``Retry-After`` (else None), any other status and
any transport failure raise BackendError. Status messages name the code and never
include the response body. Once a 2xx response has started, failures end the stream
with an ``error`` event instead: a transport failure, a malformed chunk, a stream
that ends without ``[DONE]``, or a ``[DONE]`` with no usage chunk before it.

Closing the iterator early closes the HTTP response, which makes vLLM abort the
request. The adapter never retries; retry policy belongs to the caller.
"""

import json
import math
from collections.abc import AsyncIterator
from typing import Any

import httpx

from lab_serving.backends.base import (
    BackendCapabilities,
    BackendError,
    BackendThrottled,
    EngineMetrics,
    GenerateRequest,
    StreamEvent,
)
from lab_serving.backends.vllm_metrics import MetricsParseError, parse_engine_metrics

THROTTLE_STATUSES = frozenset({429, 503})
_DATA_PREFIX = "data:"
_DONE = "[DONE]"


def parse_retry_after(value: str | None) -> float | None:
    """Seconds from a numeric Retry-After header, or None if it isn't one."""
    if value is None:
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def _status_error(status: int, retry_after: str | None) -> BackendError:
    if status in THROTTLE_STATUSES:
        return BackendThrottled(
            f"vLLM throttled the request with HTTP {status}",
            retry_after_s=parse_retry_after(retry_after),
            code=f"http_{status}",
        )
    return BackendError(f"vLLM returned HTTP {status}", code=f"http_{status}")


class VllmBackend:
    name = "vllm"

    def __init__(
        self,
        base_url: str,
        model: str,
        http_client: httpx.AsyncClient,
        max_context_tokens: int,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._client = http_client
        self.capabilities = BackendCapabilities(
            engine_metrics=True, prefix_caching=True, max_context_tokens=max_context_tokens
        )

    def _chat_request(self, request: GenerateRequest) -> httpx.Request:
        body = {
            "model": self._model,
            "messages": [{"role": "user", "content": request.prompt}],
            "max_tokens": request.max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        return self._client.build_request(
            "POST",
            f"{self._base_url}/v1/chat/completions",
            json=body,
            headers={"X-Request-Id": request.request_id},
        )

    async def stream(self, request: GenerateRequest) -> AsyncIterator[StreamEvent]:
        try:
            response = await self._client.send(self._chat_request(request), stream=True)
        except httpx.HTTPError as exc:
            raise BackendError(
                f"vLLM request failed: {type(exc).__name__}: {exc}", code=type(exc).__name__
            ) from exc
        try:
            if not response.is_success:
                raise _status_error(response.status_code, response.headers.get("Retry-After"))
            async for event in _events(response):
                yield event
        finally:
            await response.aclose()

    async def engine_metrics(self) -> EngineMetrics | None:
        try:
            response = await self._client.get(f"{self._base_url}/metrics")
        except httpx.HTTPError:
            return None
        if not response.is_success:
            return None
        try:
            return parse_engine_metrics(response.text)
        except MetricsParseError:
            return None

    async def health(self) -> bool:
        try:
            response = await self._client.get(f"{self._base_url}/health")
        except httpx.HTTPError:
            return False
        return response.status_code == 200


async def _events(response: httpx.Response) -> AsyncIterator[StreamEvent]:
    """Turn a 2xx SSE chat stream into StreamEvents that follow the stream contract."""
    usage: StreamEvent | None = None
    finish_reason: str | None = None
    try:
        async for line in response.aiter_lines():
            if not line.startswith(_DATA_PREFIX):
                continue  # blank separators, comments and other SSE fields
            data = line[len(_DATA_PREFIX) :].strip()
            if data == _DONE:
                if usage is None:
                    yield StreamEvent(kind="error", text="vLLM stream ended without a usage chunk")
                    return
                yield usage
                yield StreamEvent(kind="done", finish_reason=finish_reason)
                return
            chunk = _parse_chunk(data)
            if chunk is None:
                yield StreamEvent(kind="error", text="vLLM sent a malformed stream chunk")
                return
            for choice in chunk.get("choices") or ():
                delta = choice.get("delta") or {}
                content = delta.get("content")
                if isinstance(content, str) and content:
                    yield StreamEvent(kind="token", text=content)
                if choice.get("finish_reason") is not None:
                    finish_reason = choice["finish_reason"]
            if chunk.get("usage"):
                usage = _usage_event(chunk["usage"])
                if usage is None:
                    yield StreamEvent(kind="error", text="vLLM sent a malformed usage chunk")
                    return
    except httpx.HTTPError as exc:
        yield StreamEvent(kind="error", text=f"vLLM stream failed: {type(exc).__name__}")
        return
    yield StreamEvent(kind="error", text="vLLM stream ended without [DONE]")


def _parse_chunk(data: str) -> dict[str, Any] | None:
    try:
        chunk = json.loads(data)
    except json.JSONDecodeError:
        return None
    if not isinstance(chunk, dict):
        return None
    choices = chunk.get("choices")
    if choices is not None and not (
        isinstance(choices, list) and all(isinstance(c, dict) for c in choices)
    ):
        return None
    return chunk


def _usage_event(usage: Any) -> StreamEvent | None:
    if not isinstance(usage, dict):
        return None
    prompt_tokens = usage.get("prompt_tokens")
    output_tokens = usage.get("completion_tokens")
    if not isinstance(prompt_tokens, int) or not isinstance(output_tokens, int):
        return None
    return StreamEvent(kind="usage", prompt_tokens=prompt_tokens, output_tokens=output_tokens)
