"""The job routes: POST /v1/jobs to submit, GET /v1/jobs/{job_id} to poll.

A submission is checked like a /v1/generate request, up to and including the quota. It is
then stored, then queued, and only then answered with a 202. It asks no admission policy
and waits for no dispatch slot, because a job uses no engine capacity until a worker takes
it.

The object store and the queue are synchronous, so each call runs in a worker thread and
a slow one doesn't hold up the event loop. If either raises, the client gets a 503 with a
fixed body. The exception reaches neither the client nor the log, because its message may
quote the prompt. The span ``jobs.submit`` covers a valid submission and holds at most the
exception's type.
"""

import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from anyio import to_thread
from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from labkit import request_id
from labkit.queue import Queue
from labkit.tracing import set_error, start_span
from opentelemetry import trace
from opentelemetry.context import Context

from lab_serving.admission.estimate import estimate_tokens
from lab_serving.admission.parsing import deadline_exceeded, over_quota, read_request
from lab_serving.admission.quotas import QuotaBook
from lab_serving.backends.base import GenerateRequest
from lab_serving.clock import Clock
from lab_serving.jobs.store import JobStore

RETRY_AFTER_S = 1

# The id becomes part of an object key, so nothing else may get that far.
_JOB_ID = re.compile(r"[0-9a-f]{32}")

_logger = logging.getLogger("lab_serving.jobs")


@dataclass(frozen=True)
class Jobs:
    """What the job routes need. create_app serves them only if it is given one."""

    store: JobStore
    queue: Queue
    id_factory: Callable[[], str] = request_id.new_id
    """Must return 32 lowercase hex characters. GET answers 404 for any other id."""


def jobs_router(
    jobs: Jobs,
    clock: Clock,
    quotas: QuotaBook | None,
    max_request_bytes: int,
    *,
    tracer: trace.Tracer | None = None,
) -> APIRouter:
    router = APIRouter()
    spans = trace.NoOpTracer() if tracer is None else tracer

    def release_quota(request: GenerateRequest, refund_tokens: int = 0) -> None:
        if quotas is not None:
            quotas.release(request.caller, refund_tokens)

    @router.post("/v1/jobs")
    async def submit(http_request: Request) -> Response:
        # Not from the injected clock: the SDK ends the span with time_ns too.
        started_ns = time.time_ns()
        request = await read_request(http_request, max_request_bytes)
        if isinstance(request, Response):
            return request
        with start_span(spans, "jobs.submit", context=Context(), start_time=started_ns) as span:
            span.set_attribute("lab.priority", request.priority)
            return await accept(request, span)

    async def accept(request: GenerateRequest, span: trace.Span) -> Response:
        """Store and queue a valid request, unless its deadline or the quota refuses it."""
        if request.deadline is not None and clock.now() >= request.deadline:
            _report(span, request, "deadline_exceeded")
            return deadline_exceeded()
        quota_tokens = 0
        if quotas is not None:
            quota_tokens = estimate_tokens(request)
            decision = quotas.check(request.caller, quota_tokens, request.priority)
            if not decision.admit:
                _report(span, request, "rejected_quota")
                return over_quota(decision)
        try:
            job_id = jobs.id_factory()
            await to_thread.run_sync(jobs.store.create, job_id, request)
            await to_thread.run_sync(
                jobs.queue.send,
                json.dumps({"job_id": job_id}),
                {"request_id": request.request_id},
            )
        except BaseException as exc:
            release_quota(request, quota_tokens)
            _report(span, request, "error")
            if not isinstance(exc, Exception):
                raise
            set_error(span, exc)
            return _unavailable()
        # Nothing here learns when the job ends, so the slot can't be held until then.
        release_quota(request)
        _report(span, request, "accepted", job_id=job_id)
        return JSONResponse({"job_id": job_id}, 202)

    # :path, because an encoded slash arrives decoded and would otherwise miss this route.
    @router.get("/v1/jobs/{job_id:path}")
    async def poll(http_request: Request, job_id: str) -> Response:
        # The router drops a newline at the end of the path, so job_id alone can look valid.
        as_sent = http_request.scope["path"].endswith(f"/{job_id}")
        if not as_sent or _JOB_ID.fullmatch(job_id) is None:
            return _not_found()
        try:
            answer = await to_thread.run_sync(_describe, jobs.store, job_id)
        except Exception:
            return _unavailable()
        if answer is None:
            return _not_found()
        return JSONResponse(answer, headers={"Cache-Control": "no-store"})

    return router


def _describe(store: JobStore, job_id: str) -> dict[str, Any] | None:
    """The body of a poll's 200, or None if there is no such job."""
    status = store.status(job_id)
    if status == "unknown":
        return None
    answer: dict[str, Any] = {"job_id": job_id, "status": status}
    if status == "queued":
        return answer
    record = store.terminal(job_id)
    if record is None:  # It expired from the bucket since the first read.
        return None
    if status == "done":
        answer["text"] = record.text
        answer["finish_reason"] = record.finish_reason
        answer["usage"] = {
            "prompt_tokens": record.prompt_tokens,
            "output_tokens": record.output_tokens,
        }
    elif status == "failed":
        answer["error"] = record.error
    return answer


def _report(
    span: trace.Span, request: GenerateRequest, status: str, *, job_id: str | None = None
) -> None:
    """Put the status and the job id on the span and in the submission's one INFO record.

    Neither has a field for the prompt or an exception's message.
    """
    span.set_attribute("lab.status", status)
    if job_id is not None:
        span.set_attribute("lab.job_id", job_id)
    extra: dict[str, Any] = {
        "status": status,
        "priority": request.priority,
        "prompt_tokens": request.prompt_tokens,
    }
    if job_id is not None:
        extra["job_id"] = job_id
    _logger.info("job submission finished", extra=extra)


def _not_found() -> Response:
    return JSONResponse({"error": "not_found"}, 404)


def _unavailable() -> Response:
    return JSONResponse({"error": "unavailable"}, 503, headers={"Retry-After": str(RETRY_AFTER_S)})
