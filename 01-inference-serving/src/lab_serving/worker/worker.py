"""The worker: takes a job from the queue, generates its text and stores how it ended.

The queue delivers at least once, so two workers may run the same job. Two things keep that
from becoming two results:

- While a job generates, a heartbeat extends the message's visibility timeout (the lease),
  so a slow job isn't delivered again.
- ``JobStore.commit_terminal`` accepts only the first terminal record. This is the fence: a
  worker may lose its lease and carry on, because its result can't replace another one.

A message is deleted only once its job has a terminal record. A worker that dies before that
leaves the message to be delivered again.

The queue and the store are synchronous, so every call to them goes through run_blocking. A
slow call on the event loop would stop the heartbeat. An error one of them raises leaves
``run_once`` as it is, except in the heartbeat, and the message stays in the queue.

A backend's error message may quote the prompt, so a failed job stores a fixed code and the
log holds at most the type of an exception. The same goes for the spans: ``worker.job``
covers one message, and its child ``backend.stream`` the generation.
"""

import contextlib
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from typing import Any, Literal

import anyio
from anyio import to_thread
from labkit import request_id
from labkit.metrics import counter
from labkit.queue import InvalidReceiptError, Message, Queue
from labkit.tracing import set_error, start_span
from opentelemetry import trace
from opentelemetry.context import Context
from prometheus_client import CollectorRegistry

from lab_serving.admission.streaming import (
    BACKEND_ERROR,
    CLOSE_TIMEOUT_S,
    THROTTLED,
    replaced_cancellation,
)
from lab_serving.backends.base import (
    BackendThrottled,
    GenerateRequest,
    InferenceBackend,
    StreamEvent,
    error_code_of,
)
from lab_serving.clock import Clock
from lab_serving.jobs.store import JobStore, TerminalRecord

Outcome = Literal["invalid", "already_finished", "expired", "done", "duplicate", "retry", "failed"]

# The id becomes part of an object key, so nothing else may get that far.
_JOB_ID = re.compile(r"[0-9a-f]{32}")

_logger = logging.getLogger("lab_serving.worker")


class Worker:
    """Runs jobs one at a time. It registers its metric, so use one worker per registry.

    max_attempts must not be above the queue's own maximum receive count, or the queue
    moves a failing job to its dead-letter queue before it is marked ``failed``.
    """

    def __init__(
        self,
        queue: Queue,
        store: JobStore,
        backend: InferenceBackend,
        clock: Clock,
        registry: CollectorRegistry,
        *,
        visibility_s: int = 30,
        heartbeat_s: float = 10,
        max_attempts: int = 3,
        run_blocking: Callable[..., Awaitable[Any]] = to_thread.run_sync,
        tracer: trace.Tracer | None = None,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        if not 0 < heartbeat_s < visibility_s:
            raise ValueError("heartbeat_s must be above 0 and below visibility_s")
        self._queue = queue
        self._store = store
        self._backend = backend
        self._clock = clock
        self._visibility_s = visibility_s
        self._heartbeat_s = heartbeat_s
        self._max_attempts = max_attempts
        self._run_blocking = run_blocking
        self._tracer = trace.NoOpTracer() if tracer is None else tracer
        self._duplicates = counter(
            "lab_worker_duplicate_executions_total",
            "Generations that finished after another attempt had already ended the job.",
            registry=registry,
        )

    async def run_once(self) -> Outcome | None:
        """Handle at most one message. Returns what became of it, or None if there was none.

        Cancelling it closes the backend stream and leaves the message in the queue.
        """
        messages = await self._run_blocking(self._queue.receive, 1, self._visibility_s)
        if not messages:
            return None
        [message] = messages
        job_id = _job_id(message.body)
        with (
            request_id.bind(request_id.sanitize(message.attributes.get("request_id"))),
            # An empty context, so each message starts its own trace.
            start_span(self._tracer, "worker.job", context=Context()) as span,
        ):
            span.set_attribute("lab.attempt", message.receive_count)
            if job_id is not None:
                span.set_attribute("lab.job_id", job_id)
            outcome, output_tokens, error_code = await self._handle(message, job_id)
            span.set_attribute("lab.outcome", outcome)
            extra = {
                "outcome": outcome,
                "job_id": job_id,
                "attempt": message.receive_count,
                "output_tokens": output_tokens,
            }
            if error_code is not None:
                extra["error_code"] = error_code
            _logger.info("job message handled", extra=extra)
        return outcome

    async def _handle(
        self, message: Message, job_id: str | None
    ) -> tuple[Outcome, int | None, str | None]:
        """The outcome, the number of tokens generated if a generation completed, and the
        backend's error code if this attempt's generation raised one."""
        attempt = message.receive_count
        request = None
        if job_id is not None:
            request = await self._run_blocking(self._store.load, job_id)
        if request is None:
            return "invalid", None, None  # The queue's dead-letter rule removes the message.

        if await self._run_blocking(self._store.terminal, job_id) is not None:
            await self._delete(message)
            return "already_finished", None, None

        error_code = None
        if request.deadline is not None and self._clock.now() >= request.deadline:
            record = TerminalRecord(status="expired", attempt=attempt)
        else:
            # Two attempts can be open at once, and a backend may refuse an id in use.
            request = replace(request, request_id=f"{job_id}-{attempt}")
            record, error_code = await self._generate(request, message)
            if record.status == "failed" and attempt < self._max_attempts:
                return "retry", None, error_code

        committed = await self._run_blocking(self._store.commit_terminal, job_id, record)
        outcome: Outcome = record.status
        if record.status == "done" and not committed:
            self._duplicates.inc()
            outcome = "duplicate"
        await self._delete(message)
        return outcome, record.output_tokens, error_code

    async def _delete(self, message: Message) -> None:
        # A stale receipt means the message was delivered again. That delivery finds the
        # terminal record and deletes the message itself.
        with contextlib.suppress(InvalidReceiptError):
            await self._run_blocking(self._queue.delete, message.receipt)

    async def _generate(
        self, request: GenerateRequest, message: Message
    ) -> tuple[TerminalRecord, str | None]:
        """Run the backend while the heartbeat keeps the lease. The record is done or failed,
        and the code is the backend's error code if it raised one."""
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(self._heartbeat, message.receipt)
            with start_span(self._tracer, "backend.stream") as span:
                record, error_code = await self._collect(request, message.receive_count, span)
            tasks.cancel_scope.cancel()
        return record, error_code

    async def _heartbeat(self, receipt: str) -> None:
        """Extend the lease until cancelled, or until it is lost to another delivery."""
        while True:
            await self._clock.sleep(self._heartbeat_s)
            try:
                await self._run_blocking(self._queue.change_visibility, receipt, self._visibility_s)
            except InvalidReceiptError:
                return
            except Exception as exc:
                _logger.warning("heartbeat failed", extra={"error_type": type(exc).__name__})

    async def _collect(
        self, request: GenerateRequest, attempt: int, span: trace.Span
    ) -> tuple[TerminalRecord, str | None]:
        """Read the stream up to ``done``. Anything else it does is a failure. The code is
        the error code of the BackendError the backend raised, if any."""
        if span.is_recording():
            span.set_attribute("lab.backend", self._backend.name)
        text: list[str] = []
        usage: StreamEvent | None = None
        error = BACKEND_ERROR
        stream: AsyncIterator[StreamEvent] | None = None
        error_code: str | None = None
        try:
            stream = self._backend.stream(request)
            async for event in stream:
                if event.kind == "token":
                    if not text:
                        span.add_event("first_token")
                    text.append(event.text)
                elif event.kind == "usage":
                    usage = event
                elif event.kind == "done":
                    return TerminalRecord(
                        status="done",
                        attempt=attempt,
                        text="".join(text),
                        prompt_tokens=usage.prompt_tokens if usage else None,
                        output_tokens=usage.output_tokens if usage else None,
                        finish_reason=event.finish_reason,
                    ), None
                elif event.kind == "error":
                    break
            span.set_status(trace.StatusCode.ERROR)  # It failed without an exception.
        except Exception as exc:
            if (cancellation := replaced_cancellation(exc)) is not None:
                raise cancellation from None
            set_error(span, exc)
            error_code = error_code_of(exc)
            if error_code is not None:
                span.set_attribute("lab.error_code", error_code)
            if isinstance(exc, BackendThrottled):
                error = THROTTLED
        finally:
            span.set_attribute("lab.output_tokens", len(text))
            if stream is not None:
                await _close(stream)
        return TerminalRecord(status="failed", attempt=attempt, error=error), error_code


def _job_id(body: str) -> str | None:
    """The id in a body of exactly ``{"job_id": <32 lowercase hex>}``, or None."""
    try:
        fields = json.loads(body)
    except (ValueError, RecursionError):  # Deep nesting raises RecursionError.
        return None
    if not isinstance(fields, dict) or fields.keys() != {"job_id"}:
        return None
    job_id = fields["job_id"]
    if not isinstance(job_id, str) or _JOB_ID.fullmatch(job_id) is None:
        return None
    return job_id


async def _close(stream: AsyncIterator[StreamEvent]) -> None:
    """Close the stream, so the backend stops working on it. A failed close changes nothing."""
    with anyio.move_on_after(CLOSE_TIMEOUT_S, shield=True):
        try:
            await stream.aclose()
        except Exception as exc:
            if (cancellation := replaced_cancellation(exc)) is not None:
                raise cancellation from None
