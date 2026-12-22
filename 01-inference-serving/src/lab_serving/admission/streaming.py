"""Server-sent events for an admitted request, with a reservation that can't leak.

encode_event turns one StreamEvent into one SSE message. AdmittedStreamResponse
streams a backend's events to the client and gives the policy's reservation back
however the response ends: done, a backend failure, a passed deadline, a client that
leaves, a failed send, or a cancelled handler task. When the backend's first token
arrives, before it is sent, the response calls ``policy.on_first_token(request)``,
once. Cleanup always runs in this order:

1. close the backend stream if it was opened, so the engine stops working on the request;
2. release the dispatch slot if one is held;
3. ``policy.release(request)``;
4. ``on_finish(StreamOutcome)``.

The close is shielded from cancel scopes and limited to CLOSE_TIMEOUT_S, so a backend
that hangs on close can't hold the reservation forever. The slot comes after the close so
that the engine never runs more requests than there are slots.

With a Dispatcher, the response sends the status line and then waits for a slot before it
opens the backend stream. The deadline and a disconnect end the wait as they end the
stream, and then the backend is never called.

A request with a deadline is also watched by a timer on the injected clock. If the
deadline passes before ``done`` or ``error`` was sent, the read or send in progress is
cancelled and the backend stream is closed at once. Only then does the client get an
``error`` event, DEADLINE_EXCEEDED. Sending it is limited to CLOSE_TIMEOUT_S too, so a
client that isn't reading can't hold the reservation either.

The status line goes out before the backend's first event is read, so a failure is
always an ``error`` event on a 200. Its text is a fixed code: THROTTLED, BACKEND_ERROR
or DEADLINE_EXCEEDED. What the backend said never reaches the client, because it may
quote the prompt. This module logs nothing for the same reason: it reports the
exception's type name in the outcome, and the app decides what to record.

With a tracer, the wait for a slot and the backend stream each get a span, children of the
request's span. The app owns that one and ends it in ``on_finish``.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Literal

import anyio
from anyio.abc import TaskGroup
from labkit.tracing import set_error, start_span
from opentelemetry import trace
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from lab_serving.admission.dispatch import Dispatcher, Slot
from lab_serving.admission.policy import AdmissionPolicy
from lab_serving.backends.base import (
    BackendThrottled,
    GenerateRequest,
    InferenceBackend,
    StreamEvent,
    error_code_of,
)
from lab_serving.clock import Clock

THROTTLED = "throttled"
BACKEND_ERROR = "backend_error"
DEADLINE_EXCEEDED = "deadline_exceeded"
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
    status: Literal["ok", "cancelled", "error", "deadline_exceeded"]
    """ok once ``done`` was sent, error once a backend failure's ``error`` event was sent.
    Before either, whichever came first: deadline_exceeded if the deadline passed, or
    cancelled if the client left or the task was cancelled."""
    output_tokens: int
    """Number of token events sent."""
    first_token_at: float | None
    last_token_at: float | None
    error_type: str | None
    """Type name of the exception the backend raised. None when it raised nothing:
    it yielded ``error`` or ended early, or the stream didn't fail. Always None for
    deadline_exceeded."""
    error_code: str | None = None
    """The ``code`` of the BackendError the backend raised: the upstream error code or the
    type of its cause. None whenever error_type is None, and when the exception carried
    no code."""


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
        dispatcher: Dispatcher | None = None,
        tracer: trace.Tracer | None = None,
        request_span: trace.Span = trace.INVALID_SPAN,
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
        self._dispatcher = dispatcher
        self._tracer = trace.NoOpTracer() if tracer is None else tracer
        self._request_span = request_span
        self._stream_span = trace.INVALID_SPAN
        self._slot: Slot | None = None
        self._stream: AsyncIterator[StreamEvent] | None = None
        self._status: Literal["ok", "cancelled", "error", "deadline_exceeded"] = "cancelled"
        self._disconnected = False
        self._closed = False
        self._output_tokens = 0
        self._told_first_token = False
        self._first_token_at: float | None = None
        self._last_token_at: float | None = None
        self._error_type: str | None = None
        self._error_code: str | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Current until on_finish has returned, so the child spans and the log line belong to it.
        with trace.use_span(
            self._request_span, record_exception=False, set_status_on_exception=False
        ):
            await self._respond(receive, send)

    async def _respond(self, receive: Receive, send: Send) -> None:
        if self._dispatcher is None:
            self._stream = self._open_stream()
        try:
            async with anyio.create_task_group() as tasks:
                # Watched for every spec_version: a client that leaves while the backend
                # is silent is noticed without waiting for the next send to fail.
                tasks.start_soon(self._cancel_on_disconnect, receive, tasks.cancel_scope)
                try:
                    await self._send_stream(send, tasks)
                except OSError:
                    pass  # The client is gone. Backend errors never get here.
                tasks.cancel_scope.cancel()
        finally:
            try:
                await self._close()
            finally:
                try:
                    if self._slot is not None:
                        self._dispatcher.release(self._slot)
                finally:
                    try:
                        self._policy.release(self._request)
                    finally:
                        self._on_finish(self._outcome())

    def _outcome(self) -> StreamOutcome:
        expired = self._status == "deadline_exceeded"
        return StreamOutcome(
            status=self._status,
            output_tokens=self._output_tokens,
            first_token_at=self._first_token_at,
            last_token_at=self._last_token_at,
            error_type=None if expired else self._error_type,
            error_code=None if expired else self._error_code,
        )

    def _open_stream(self) -> AsyncIterator[StreamEvent]:
        """Open the backend stream and its span. _close() ends both."""
        # Not a with block: a passed deadline closes the stream before its last event is sent.
        self._stream_span = self._tracer.start_span("backend.stream")
        if self._stream_span.is_recording():
            self._stream_span.set_attribute("lab.backend", self._backend.name)
        try:
            return self._backend.stream(self._request)
        except Exception as exc:
            # stream() may fail before it returns an iterator. Report that like any
            # other failure before the first token.
            return _failed_stream(exc)

    async def _send_stream(self, send: Send, tasks: TaskGroup) -> None:
        # Sent before the deadline can cancel anything, so the final event always has a
        # status line in front of it.
        await send(
            {
                "type": "http.response.start",
                "status": self.status_code,
                "headers": self.raw_headers,
            }
        )
        if self._request.deadline is None:
            await self._dispatch(send)
        else:
            with anyio.CancelScope() as expiry:
                tasks.start_soon(self._watch_deadline, self._request.deadline, expiry)
                await self._dispatch(send)

        if self._status == "deadline_exceeded":
            await self._close()
            with anyio.move_on_after(CLOSE_TIMEOUT_S):
                await _send_event(send, StreamEvent(kind="error", text=DEADLINE_EXCEEDED))
                await _send_end(send)
        elif self._status != "cancelled":
            await _send_end(send)

    async def _dispatch(self, send: Send) -> None:
        """Wait for a slot if there is a dispatcher, then stream the backend's events."""
        if self._dispatcher is not None:
            with start_span(self._tracer, "admission.queue_wait"):
                self._slot = await self._dispatcher.acquire(self._request)
            # One loop turn, so a disconnect or a cancellation that arrived together with
            # the slot takes effect before the backend is called.
            await asyncio.sleep(0)
            if self._disconnected or self._expire_if_due():
                return
            self._stream = self._open_stream()
        await self._send_events(self._stream, send)

    async def _send_events(self, stream: AsyncIterator[StreamEvent], send: Send) -> None:
        """Send events until a terminal one was sent or the deadline has passed.

        The clock is checked here as well as in _watch_deadline, because the watcher
        doesn't get to run while the backend has events ready and send doesn't block.
        """
        while self._status == "cancelled" and not self._expire_if_due():
            event = await self._next_event(stream)
            if event.kind == "token" and not self._told_first_token:
                # The engine has the request now, so its metrics count it from here on.
                self._told_first_token = True
                self._policy.on_first_token(self._request)
            if self._expire_if_due():
                return
            await _send_event(send, event)
            # A terminal event that was sent wins over a deadline that passed just as
            # its send completed, so these assignments may replace deadline_exceeded.
            if event.kind == "token":
                self._last_token_at = self._clock.now()
                if self._first_token_at is None:
                    self._first_token_at = self._last_token_at
                    self._stream_span.add_event("first_token")
                self._output_tokens += 1
            elif event.kind == "done":
                self._status = "ok"
            elif event.kind == "error":
                self._status = "error"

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
            self._stream_span.set_status(trace.StatusCode.ERROR)
            return StreamEvent(kind="error", text=BACKEND_ERROR)
        if (cancellation := replaced_cancellation(failure)) is not None:
            raise cancellation
        self._error_type = type(failure).__name__
        self._error_code = error_code_of(failure)
        set_error(self._stream_span, failure)
        if self._error_code is not None:
            self._stream_span.set_attribute("lab.error_code", self._error_code)
        if not isinstance(failure, BackendThrottled):
            return StreamEvent(kind="error", text=BACKEND_ERROR)
        on_throttled = getattr(self._policy, "on_throttled", None)
        if on_throttled is not None:
            on_throttled()
        return StreamEvent(kind="error", text=THROTTLED)

    async def _watch_deadline(self, deadline: float, expiry: anyio.CancelScope) -> None:
        # A loop, because a timer may wake just before the clock reaches the deadline.
        while not self._expire_if_due():
            await self._clock.sleep(deadline - self._clock.now())
        expiry.cancel()

    def _expire_if_due(self) -> bool:
        """Whether the deadline has passed. If it has, and nothing ended the stream
        before it, the status becomes deadline_exceeded."""
        deadline = self._request.deadline
        if deadline is None or self._clock.now() < deadline:
            return False
        if self._status == "cancelled" and not self._disconnected:
            self._status = "deadline_exceeded"
        return True

    async def _cancel_on_disconnect(
        self, receive: Receive, cancel_scope: anyio.CancelScope
    ) -> None:
        while (await receive())["type"] != "http.disconnect":
            pass
        self._disconnected = True
        cancel_scope.cancel()

    async def _close(self) -> None:
        """Close the backend stream if it was opened, and only once: a close that hung
        isn't waited for again."""
        if self._stream is None or self._closed:
            return
        self._closed = True
        try:
            with anyio.move_on_after(CLOSE_TIMEOUT_S, shield=True):
                try:
                    await self._stream.aclose()
                except Exception:
                    pass  # The response is over, and the reservation must still be released.
        finally:
            self._stream_span.set_attribute("lab.output_tokens", self._output_tokens)
            self._stream_span.end()


async def _send_event(send: Send, event: StreamEvent) -> None:
    await send({"type": "http.response.body", "body": encode_event(event), "more_body": True})


async def _send_end(send: Send) -> None:
    await send({"type": "http.response.body", "body": b"", "more_body": False})


async def _failed_stream(error: Exception) -> AsyncIterator[StreamEvent]:
    raise error
    yield  # Makes this an async generator.


def replaced_cancellation(error: Exception) -> asyncio.CancelledError | None:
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
