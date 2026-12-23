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
BackendThrottled, anything else BackendError. Both carry the error code, or the exception
type, as ``code``. Once the stream is open, throttling
before the first token still raises BackendThrottled, because the caller has sent
nothing yet and can act on it. Every other failure ends the stream with an ``error``
event. Messages carry only the error code or the exception type: AWS's message text can
quote the request, and prompts must stay out of logs and responses.

boto3 is synchronous, so the call, each event read and the close run in a worker
thread and never block the event loop. A cancelled stream() abandons the thread instead
of waiting for it: a read can be silent for 60 s. However the stream ends, the event
stream is closed exactly once, so Bedrock stops generating.

The adapter retries one thing: a ``converse_stream`` call that fails on a connection that
died while idle. A NAT gateway drops a connection after 350 s without traffic, so after a
quiet spell the first calls fail in milliseconds, in one of two ways. A reset of a pooled
keep-alive connection raises ConnectionClosedError. A connection the peer closes during the
TLS handshake raises SSLError. Neither comes with a response, and nothing has been
streamed, so another call can't duplicate output. Each failure discards its
connection, but with calls in flight together the next connection the pool hands out can
be dead too, so the call is made up to POOL_CONNECTIONS more times: there can't be more
dead connections than the pool holds. A certificate that fails validation also raises
SSLError, so it is tried that many more times, each failing in milliseconds, and then fails
as before.

Nothing else is retried. Throttling must reach admission as it happened. A read timeout
means the request went out and the model may be working, so a retry could wait 60 s again
each time. A connect timeout or EndpointConnectionError means the network or the endpoint
is really down, so the call fails fast. Anything after the stream opened may already be
generating. Retry policy for those belongs to the caller.
"""

import contextlib
import logging
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from functools import partial
from typing import Any

import boto3
from anyio import CapacityLimiter, move_on_after, to_thread
from botocore.client import BaseClient
from botocore.config import Config
from botocore.eventstream import ParserError
from botocore.exceptions import BotoCoreError, ClientError, ConnectionClosedError, SSLError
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

# What a converse_stream call raises on a connection that died while idle: a reset arrives
# as urllib3's ProtocolError, which botocore wraps in ConnectionClosedError, and a close
# during the TLS handshake as urllib3's SSLError, which botocore wraps in its SSLError.
# They sit in different branches of botocore's hierarchy (HTTPClientError and
# ConnectionError), so both are named. Nothing was streamed yet, so the call is made again.
_DEAD_CONNECTION = (ConnectionClosedError, SSLError)

# Connections the client keeps for reuse, botocore's default, set here so the retry bound
# can't drift from it. Every dead connection fails one call and is then discarded, so
# after this many retries a call must go out on a new connection.
POOL_CONNECTIONS = 10

_logger = logging.getLogger(__name__)

# StopIteration can't cross a thread future, so next() returns this at the end instead.
_END = object()

# How long stream() waits for the close. Must stay below the CLOSE_TIMEOUT_S that
# admission/streaming.py allows for closing the whole backend stream.
CLOSE_TIMEOUT_S = 2


def bedrock_client(region: str) -> BaseClient:
    """Build a bedrock-runtime client that makes one attempt per call.

    boto3's own retries would hide the throttling signal that admission acts on.
    """
    return boto3.client(
        "bedrock-runtime",
        region_name=region,
        config=Config(
            connect_timeout=5,
            read_timeout=60,
            retries={"total_max_attempts": 1},
            max_pool_connections=POOL_CONNECTIONS,
        ),
    )


def _error_code(exc: Exception) -> str | None:
    if isinstance(exc, ClientError):
        return exc.response.get("Error", {}).get("Code")
    return None


def _describe(exc: Exception) -> str:
    """The AWS error code, or the exception type. Never the message text."""
    return _error_code(exc) or type(exc).__name__


def _throttled(exc: Exception) -> BackendThrottled:
    return BackendThrottled(f"Bedrock throttled the request: {_describe(exc)}", code=_describe(exc))


class BedrockBackend:
    name = "bedrock"

    def __init__(self, model_id: str, client: BaseClient, max_context_tokens: int = 8192) -> None:
        self._model_id = model_id
        self._client = client
        self.capabilities = BackendCapabilities(
            engine_metrics=False, prefix_caching=False, max_context_tokens=max_context_tokens
        )

    async def stream(self, request: GenerateRequest) -> AsyncIterator[StreamEvent]:
        converse = partial(
            self._client.converse_stream,
            modelId=self._model_id,
            messages=[{"role": "user", "content": [{"text": request.prompt}]}],
            inferenceConfig={"maxTokens": request.max_tokens},
        )
        call = _StreamCall(converse)
        try:
            try:
                retries = 0
                while True:
                    try:
                        source = await to_thread.run_sync(call.run, abandon_on_cancel=True)
                        break
                    except _DEAD_CONNECTION as exc:
                        if retries == POOL_CONNECTIONS:
                            raise
                        retries += 1
                        _logger.info(
                            "backend call retried",
                            extra={"backend": self.name, "error_code": _describe(exc)},
                        )
                    # A failed call stored no stream, so it has nothing to close.
                    call = _StreamCall(converse)
            except (ClientError, BotoCoreError) as exc:
                # `from None` keeps AWS's message text out of logged tracebacks too.
                if _error_code(exc) in THROTTLE_CODES:
                    raise _throttled(exc) from None
                raise BackendError(
                    f"Bedrock request failed: {_describe(exc)}", code=_describe(exc)
                ) from None
            async for event in _events(iter(source)):
                yield event
        finally:
            to_close = call.finish()
            if to_close is not None:
                # Shielded: in a cancelled scope an unshielded await raises before the
                # close starts, and Bedrock would keep generating for a client that has
                # left. The close has its own limiter because the default pool may be
                # full of blocked reads, and waiting there could use up the timeout.
                with move_on_after(CLOSE_TIMEOUT_S, shield=True):
                    await to_thread.run_sync(
                        _close, to_close, abandon_on_cancel=True, limiter=CapacityLimiter(1)
                    )

    async def engine_metrics(self) -> EngineMetrics | None:
        """None: a managed service doesn't expose its engine's queue or KV cache."""
        return None

    async def health(self) -> bool:
        """Always True, which doesn't prove that Bedrock is reachable.

        The service's role can only invoke one model, so there is no free call to check
        with, and a paid generation per probe isn't worth it.
        """
        return True


class _StreamCall:
    """One converse_stream call, whose event stream is closed by exactly one side.

    A cancelled request can't interrupt the call, which may still return a stream. The
    lock decides who closes it: the request if the stream was stored before finish(),
    otherwise the worker thread that made the call.
    """

    def __init__(self, converse: Callable[[], dict[str, Any]]) -> None:
        self._converse = converse
        self._lock = threading.Lock()
        self._finished = False
        self._source: Any = None

    def run(self) -> Any:
        """Make the call and return the event stream. Runs in a worker thread."""
        source = self._converse()["stream"]
        with self._lock:
            if not self._finished:
                self._source = source
                return source
        _close(source)
        return None

    def finish(self) -> Any:
        """End the request. Returns the stream the caller must close, or None."""
        with self._lock:
            self._finished = True
            source, self._source = self._source, None
            return source


def _close(source: Any) -> None:
    # The stream's outcome is already decided; a failed close must not replace it.
    #
    # close() needs the lock that a blocked read holds, so alone it would wait for that
    # read, up to the 60 s read timeout. Shutting the socket down first wakes the read.
    # _raw_stream is private to botocore: if it is renamed, the close still happens, only
    # later. shutdown() raises on a stream that already finished, hence one suppress each.
    raw_stream = getattr(source, "_raw_stream", None)
    if raw_stream is not None:
        with contextlib.suppress(Exception):
            raw_stream.shutdown()
    with contextlib.suppress(Exception):
        source.close()


async def _events(source: Iterator[dict[str, Any]]) -> AsyncIterator[StreamEvent]:
    """Turn ConverseStream events into StreamEvents that follow the stream contract."""
    usage: dict[str, Any] = {}
    stop_reason: str | None = None
    sent_token = False
    while True:
        try:
            event = await to_thread.run_sync(next, source, _END, abandon_on_cancel=True)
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
