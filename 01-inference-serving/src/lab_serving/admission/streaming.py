"""Server-sent events for an admitted request, with a reservation that can't leak.

encode_event turns one StreamEvent into one SSE message. AdmittedStreamResponse
streams a backend's events to the client and gives the policy's reservation back
however the response ends: done, a backend failure, a client that leaves, a failed
send, or a cancelled handler task. Cleanup always runs in this order:

1. close the backend stream, so the engine stops working on the request;
2. ``policy.release(request)``;
3. ``on_finish(StreamOutcome)``.

The close is shielded from cancel scopes and limited to CLOSE_TIMEOUT_S, so a backend
that hangs on close can't hold the reservation forever.

The status line goes out before the backend's first event is read, so a failure is
always an ``error`` event on a 200. Its text is a fixed code, THROTTLED or
BACKEND_ERROR. What the backend said never reaches the client, because it may quote
the prompt. This module logs nothing for the same reason: it reports the exception's
type name in the outcome, and the app decides what to record.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Literal

import anyio
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from lab_serving.admission.policy import AdmissionPolicy
from lab_serving.backends.base import (
    BackendThrottled,
    GenerateRequest,
    InferenceBackend,
    StreamEvent,
)
from lab_serving.clock import Clock

THROTTLED = "throttled"
BACKEND_ERROR = "backend_error"
CLOSE_TIMEOUT_S = 5

_FIELDS = {
    "token": ("text",),
    "usage": ("prompt_tokens", "output_tokens"),
    "done": ("finish_reason",),
    "error": ("text",),
}


def encode_event(event: StreamEvent) -> bytes:
    """One SSE message: the event's type and only the fields that type carries.

    json.dumps escapes newlines and non-ASCII text, so the data is always one line.
    """
    payload = {"type": event.kind}
    payload.update((name, getattr(event, name)) for name in _FIELDS[event.kind])
    return f"data: {json.dumps(payload)}\n\n".encode()


@dataclass(frozen=True)
class StreamOutcome:
    status: Literal["ok", "cancelled", "error"]
    """ok once ``done`` was sent, error once an ``error`` event was sent, else cancelled."""
    output_tokens: int
    """Number of token events sent."""
    first_token_at: float | None
    last_token_at: float | None
    error_type: str | None
    """Type name of the exception the backend raised. None when it raised nothing:
    it yielded ``error`` or ended early, or the stream didn't fail."""


class AdmittedStreamResponse(Response):
    """Stream one admitted request as SSE, then release it exactly once.

    A client disconnect (``http.disconnect`` from receive, or an OSError from send)
    ends ``__call__`` normally. Cancelling the handler task still raises
    CancelledError, after the cleanup.
    """

    media_type = "text/event-stream"

    def __init__(
        self,
        backend: InferenceBackend,
        policy: AdmissionPolicy,
        request: GenerateRequest,
        clock: Clock,
        on_finish: Callable[[StreamOutcome], None],
    ) -> None:
        # Response.__init__ would render an empty body and send "Content-Length: 0".
        self.status_code = 200
        self.background = None
        self.init_headers({"Cache-Control": "no-store"})
        self._backend = backend
        self._policy = policy
        self._request = request
        self._clock = clock
        self._on_finish = on_finish
        self._status: Literal["ok", "cancelled", "error"] = "cancelled"
        self._output_tokens = 0
        self._first_token_at: float | None = None
        self._last_token_at: float | None = None
        self._error_type: str | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        stream = self._open_stream()
        try:
            async with anyio.create_task_group() as tasks:
                # Watched for every spec_version: a client that leaves while the backend
                # is silent is noticed without waiting for the next send to fail.
                tasks.start_soon(_cancel_on_disconnect, receive, tasks.cancel_scope)
                try:
                    await self._send_stream(stream, send)
                except OSError:
                    pass  # The client is gone. Backend errors never get here.
                tasks.cancel_scope.cancel()
        finally:
            try:
                await _close(stream)
            finally:
                try:
                    self._policy.release(self._request)
                finally:
                    self._on_finish(
                        StreamOutcome(
                            status=self._status,
                            output_tokens=self._output_tokens,
                            first_token_at=self._first_token_at,
                            last_token_at=self._last_token_at,
                            error_type=self._error_type,
                        )
                    )

    def _open_stream(self) -> AsyncIterator[StreamEvent]:
        try:
            return self._backend.stream(self._request)
        except Exception as exc:
            # stream() may fail before it returns an iterator. Report that like any
            # other failure before the first token.
            return _failed_stream(exc)

    async def _send_stream(self, stream: AsyncIterator[StreamEvent], send: Send) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": self.status_code,
                "headers": self.raw_headers,
            }
        )
        while self._status == "cancelled":
            event = await self._next_event(stream)
            await send(
                {"type": "http.response.body", "body": encode_event(event), "more_body": True}
            )
            if event.kind == "token":
                self._last_token_at = self._clock.now()
                if self._first_token_at is None:
                    self._first_token_at = self._last_token_at
                self._output_tokens += 1
            elif event.kind == "done":
                self._status = "ok"
            elif event.kind == "error":
                self._status = "error"
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def _next_event(self, stream: AsyncIterator[StreamEvent]) -> StreamEvent:
        """The backend's next event, with every kind of failure turned into a fixed code."""
        failure: Exception | None = None
        try:
            event = await anext(stream)
            if event.kind in ("token", "usage", "done"):
                return event
        except StopAsyncIteration:
            pass
        except Exception as exc:
            failure = exc

        # Outside the except block, so an exception raised from here on doesn't carry
        # the backend's exception, and its message, as __context__ into a traceback.
        if failure is None:
            return StreamEvent(kind="error", text=BACKEND_ERROR)
        if (cancellation := _replaced_cancellation(failure)) is not None:
            raise cancellation
        self._error_type = type(failure).__name__
        if not isinstance(failure, BackendThrottled):
            return StreamEvent(kind="error", text=BACKEND_ERROR)
        on_throttled = getattr(self._policy, "on_throttled", None)
        if on_throttled is not None:
            on_throttled()
        return StreamEvent(kind="error", text=THROTTLED)


async def _cancel_on_disconnect(receive: Receive, cancel_scope: anyio.CancelScope) -> None:
    while (await receive())["type"] != "http.disconnect":
        pass
    cancel_scope.cancel()


async def _failed_stream(error: Exception) -> AsyncIterator[StreamEvent]:
    raise error
    yield  # Makes this an async generator.


async def _close(stream: AsyncIterator[StreamEvent]) -> None:
    with anyio.move_on_after(CLOSE_TIMEOUT_S, shield=True):
        try:
            await stream.aclose()
        except Exception:
            pass  # The response is over, and the reservation must still be released.


def _replaced_cancellation(error: Exception) -> asyncio.CancelledError | None:
    """The cancellation of this task that error took the place of, if any.

    A backend whose cleanup fails while it is being cancelled raises that failure
    instead of CancelledError. That is still a cancellation, not a backend error.
    """
    if not asyncio.current_task().cancelling():
        return None
    cause: BaseException | None = error
    while cause is not None and not isinstance(cause, asyncio.CancelledError):
        cause = cause.__context__
    return cause
