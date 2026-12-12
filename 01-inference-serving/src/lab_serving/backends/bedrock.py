"""An InferenceBackend over Amazon Bedrock's ConverseStream API.

``stream(request)`` calls ``converse_stream`` on a boto3 ``bedrock-runtime`` client
with the prompt as one user message, then turns the response's events into
StreamEvents:

- each ``contentBlockDelta`` with non-empty text is one ``token`` event. Reasoning and
  tool-use deltas, and every other event kind, yield nothing;
- ``metadata.usage`` becomes ``usage``. It is held until the stream ends: a stream that
  breaks after it must end in ``error``, and the contract forbids ``error`` after
  ``usage``;
- the end of the stream yields ``usage`` and then ``done``, carrying the mapped
  ``messageStop.stopReason``. Without a ``messageStop`` or integer usage counts the
  stream ends in ``error`` instead.

Failures of the ``converse_stream`` call raise: ThrottlingException raises
BackendThrottled, anything else BackendError. Once the stream is open, throttling
before the first token still raises BackendThrottled, because the caller has sent
nothing yet and can act on it. Every other failure ends the stream with an ``error``
event. Messages carry only the error code or the exception type: AWS's message text can
quote the request, and prompts must stay out of logs and responses.

boto3 is synchronous, so the call, each event read and the close run in a worker
thread and never block the event loop. The adapter never retries; retry policy belongs
to the caller.
"""

import contextlib
from collections.abc import AsyncIterator, Iterator
from functools import partial
from typing import Any

import boto3
from anyio import CancelScope, to_thread
from botocore.client import BaseClient
from botocore.config import Config
from botocore.eventstream import ParserError
from botocore.exceptions import BotoCoreError, ClientError
from botocore.parsers import ResponseParserError
from urllib3.exceptions import HTTPError

from lab_serving.backends.base import (
    BackendCapabilities,
    BackendError,
    BackendThrottled,
    EngineMetrics,
    GenerateRequest,
    StreamEvent,
)

# The converse_stream call reports the first spelling, an event in the stream the second.
THROTTLE_CODES = frozenset({"ThrottlingException", "throttlingException"})

# Stop reasons with an equivalent in the finish_reason values the other backends use.
FINISH_REASONS = {"max_tokens": "length", "end_turn": "stop", "stop_sequence": "stop"}

# What reading an open stream can raise. botocore doesn't wrap the last three: urllib3
# errors come straight from the socket read, the parser errors from a corrupt frame.
_STREAM_FAILURES = (ClientError, BotoCoreError, HTTPError, ParserError, ResponseParserError)

# StopIteration can't cross a thread future, so next() returns this at the end instead.
_END = object()


def bedrock_client(region: str) -> BaseClient:
    """Build a bedrock-runtime client that makes one attempt per call.

    boto3's own retries would hide the throttling signal that admission acts on.
    """
    return boto3.client(
        "bedrock-runtime",
        region_name=region,
        config=Config(connect_timeout=5, read_timeout=60, retries={"total_max_attempts": 1}),
    )


def _error_code(exc: Exception) -> str | None:
    if isinstance(exc, ClientError):
        return exc.response.get("Error", {}).get("Code")
    return None


def _describe(exc: Exception) -> str:
    """The AWS error code, or the exception type. Never the message text."""
    return _error_code(exc) or type(exc).__name__


def _throttled(exc: Exception) -> BackendThrottled:
    return BackendThrottled(f"Bedrock throttled the request: {_describe(exc)}")


class BedrockBackend:
    name = "bedrock"

    def __init__(self, model_id: str, client: BaseClient, max_context_tokens: int = 8192) -> None:
        self._model_id = model_id
        self._client = client
        self.capabilities = BackendCapabilities(
            engine_metrics=False, prefix_caching=False, max_context_tokens=max_context_tokens
        )

    async def stream(self, request: GenerateRequest) -> AsyncIterator[StreamEvent]:
        call = partial(
            self._client.converse_stream,
            modelId=self._model_id,
            messages=[{"role": "user", "content": [{"text": request.prompt}]}],
            inferenceConfig={"maxTokens": request.max_tokens},
        )
        try:
            response = await to_thread.run_sync(call)
        except (ClientError, BotoCoreError) as exc:
            # `from None` keeps AWS's message text out of logged tracebacks too.
            if _error_code(exc) in THROTTLE_CODES:
                raise _throttled(exc) from None
            raise BackendError(f"Bedrock request failed: {_describe(exc)}") from None
        source = response["stream"]
        try:
            async for event in _events(iter(source)):
                yield event
        finally:
            # Shielded: in a cancelled scope an unshielded await raises before the close
            # starts, and Bedrock would keep generating for a client that has left.
            with CancelScope(shield=True):
                await to_thread.run_sync(_close, source)

    async def engine_metrics(self) -> EngineMetrics | None:
        """None: a managed service doesn't expose its engine's queue or KV cache."""
        return None

    async def health(self) -> bool:
        """Always True, which doesn't prove that Bedrock is reachable.

        The service's role can only invoke one model, so there is no free call to check
        with, and a paid generation per probe isn't worth it.
        """
        return True


def _close(source: Any) -> None:
    # The stream's outcome is already decided; a failed close must not replace it.
    with contextlib.suppress(Exception):
        source.close()


async def _events(source: Iterator[dict[str, Any]]) -> AsyncIterator[StreamEvent]:
    """Turn ConverseStream events into StreamEvents that follow the stream contract."""
    usage: dict[str, Any] = {}
    stop_reason: str | None = None
    sent_token = False
    while True:
        try:
            event = await to_thread.run_sync(next, source, _END)
        except _STREAM_FAILURES as exc:
            if not sent_token and _error_code(exc) in THROTTLE_CODES:
                raise _throttled(exc) from None
            yield StreamEvent(kind="error", text=f"Bedrock stream failed: {_describe(exc)}")
            return
        if event is _END:
            break
        if "contentBlockDelta" in event:
            text = event["contentBlockDelta"].get("delta", {}).get("text")
            if text:
                sent_token = True
                yield StreamEvent(kind="token", text=text)
        elif "messageStop" in event:
            stop_reason = event["messageStop"].get("stopReason")
        elif "metadata" in event:
            usage = event["metadata"].get("usage", {})
    if stop_reason is None:
        yield StreamEvent(kind="error", text="Bedrock stream ended without a stop reason")
        return
    prompt_tokens = usage.get("inputTokens")
    output_tokens = usage.get("outputTokens")
    if not isinstance(prompt_tokens, int) or not isinstance(output_tokens, int):
        yield StreamEvent(kind="error", text="Bedrock stream ended without usage counts")
        return
    yield StreamEvent(kind="usage", prompt_tokens=prompt_tokens, output_tokens=output_tokens)
    yield StreamEvent(kind="done", finish_reason=FINISH_REASONS.get(stop_reason, stop_reason))
