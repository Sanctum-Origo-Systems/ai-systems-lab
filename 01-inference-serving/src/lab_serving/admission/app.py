"""The admission service's HTTP API: POST /v1/generate, /healthz, /readyz and /metrics.

create_app wires parts the caller has already built. It reads no environment variables
and puts its metrics only on the registry it is given, so one process can hold several
independent apps. Given a Jobs, it also serves the /v1/jobs routes of jobs/api.py.

A valid /v1/generate request ends in one of five ways. One whose X-Lab-Deadline has already passed
gets a 504 without reaching the quotas, the policy or the backend. One over its caller's
quota gets a 429, or a 403 for a priority class it may not use, without reaching the
policy. An admitted one streams through AdmittedStreamResponse, which owns the reservation
from then on and waits for a dispatch slot before it calls the backend. One the policy
rejects gets a 503 with Retry-After. One that fails before the stream takes over gets a
500, and its reservation is returned here. Error bodies hold fixed codes and field names
only: the prompt, a policy's or a 429's reason and an exception's message never reach the
client.

A request that passed the quota check holds a slot of its caller's quota until it ends.
The stream's on_finish frees it. Every path that ends before the stream takes over frees
it here and also refunds the tokens, because no work was done.

With a tracer, a valid request gets the span ``admission.request``. The response streams after
the handler has returned, so the span ends where the request's one status is reported.
"""

import asyncio
import time
from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from labkit.metrics import render
from labkit.request_id import RequestIdMiddleware
from labkit.tracing import set_error, start_span
from opentelemetry import trace
from opentelemetry.context import Context
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry

from lab_serving.admission.app_metrics import AdmissionMetrics, log_request
from lab_serving.admission.dispatch import Dispatcher
from lab_serving.admission.estimate import estimate_tokens
from lab_serving.admission.fairness import FairScheduler
from lab_serving.admission.parsing import deadline_exceeded, over_quota, read_request
from lab_serving.admission.policy import CAPACITY_STATUS, AdmissionPolicy, Decision
from lab_serving.admission.quotas import QuotaBook
from lab_serving.admission.streaming import AdmittedStreamResponse, StreamOutcome
from lab_serving.backends.base import GenerateRequest, InferenceBackend
from lab_serving.clock import Clock
from lab_serving.jobs.api import Jobs, jobs_router
from lab_serving.settings import ServingSettings

DEFAULT_RETRY_AFTER_S = 1


def create_app(
    settings: ServingSettings,
    backend: InferenceBackend,
    policy: AdmissionPolicy,
    clock: Clock,
    registry: CollectorRegistry,
    quotas: QuotaBook | None = None,
    dispatcher: Dispatcher | None = None,
    jobs: Jobs | None = None,
    *,
    tracer: trace.Tracer | None = None,
) -> FastAPI:
    """Build the app. Without quotas, only the policy limits what a caller may use.

    Without a dispatcher, the app builds one with settings.dispatch_concurrency slots.
    Without jobs, the /v1/jobs routes don't exist. Without a tracer, there are no spans.
    """
    if tracer is None:
        tracer = trace.NoOpTracer()
    if dispatcher is None:
        dispatcher = Dispatcher(FairScheduler(), settings.dispatch_concurrency)
    app = FastAPI(
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        # Otherwise FASTAPI_OTEL_AUTO_CONFIGURE could add exporters from the environment, and
        # with a global provider FastAPI would record URLs and follow a client's traceparent.
        telemetry={"auto_configure": False, "tracing": False, "metrics": False, "logs": False},
    )
    app.add_middleware(RequestIdMiddleware)
    metrics = AdmissionMetrics(registry, backend.name)

    def finish(
        span: trace.Span,
        request: GenerateRequest,
        status: str,
        *,
        output_tokens: int = 0,
        reason: str | None = None,
        error_type: str | None = None,
        error_code: str | None = None,
    ) -> None:
        """Put the request's one status on its span and in its log record, and end the span.

        The span must be the current one, so that the record gets its trace_id.
        """
        span.set_attributes({"lab.status": status, "lab.output_tokens": output_tokens})
        if status == "error":
            span.set_status(trace.StatusCode.ERROR, error_type)
            if error_code is not None:
                span.set_attribute("lab.error_code", error_code)
        log_request(
            request,
            status=status,
            backend=backend.name,
            output_tokens=output_tokens,
            reason=reason,
            error_type=error_type,
            error_code=error_code,
            log_payloads=settings.log_payloads,
        )
        span.end()

    def release_quota(request: GenerateRequest, refund_tokens: int = 0) -> None:
        if quotas is not None:
            quotas.release(request.caller, refund_tokens)

    def stream_admitted(
        request: GenerateRequest, started_at: float, quota_tokens: int, span: trace.Span
    ) -> Response:
        """Hand an admitted request to its stream, or return its reservation and answer 500.

        quota_tokens is what the request took from its caller's quota.
        """
        gauge_tokens = 0
        try:
            tokens = estimate_tokens(request)
            metrics.admitted(tokens)
            gauge_tokens = tokens

            def on_finish(outcome: StreamOutcome) -> None:
                with _ended_on_error(span):
                    # First, so a failing metric or log call can't leak the slot.
                    release_quota(request)
                    metrics.released(tokens)
                    metrics.finished(
                        outcome.status,
                        started_at,
                        outcome.first_token_at,
                        outcome.last_token_at,
                        outcome.output_tokens,
                    )
                    finish(
                        span,
                        request,
                        outcome.status,
                        output_tokens=outcome.output_tokens,
                        error_type=outcome.error_type,
                        error_code=outcome.error_code,
                    )

            return AdmittedStreamResponse(
                backend, policy, request, clock, on_finish, dispatcher, tracer, span
            )
        except BaseException as exc:
            release_quota(request, quota_tokens)
            policy.release(request)
            metrics.released(gauge_tokens)
            cancelled = isinstance(exc, asyncio.CancelledError)
            status = "cancelled" if cancelled else "error"
            metrics.finished(status, started_at, None, None, 0)
            finish(span, request, status, error_type=None if cancelled else type(exc).__name__)
            if not isinstance(exc, Exception):
                raise
            return _internal_error()

    @app.post("/v1/generate")
    async def generate(http_request: Request) -> Response:
        # Not from the injected clock: the SDK ends the span with time_ns too.
        started_ns = time.time_ns()
        started_at = clock.now()
        request = await read_request(http_request, settings.max_request_bytes)
        if isinstance(request, Response):
            return request
        # An empty context, so each request starts its own trace.
        span = tracer.start_span("admission.request", context=Context(), start_time=started_ns)
        span.set_attributes(
            {
                "lab.backend": backend.name,
                "lab.priority": request.priority,
                "lab.prompt_tokens": request.prompt_tokens,
            }
        )
        with (
            trace.use_span(span, record_exception=False, set_status_on_exception=False),
            _ended_on_error(span),
        ):
            return await admit(request, started_at, span)

    async def admit(request: GenerateRequest, started_at: float, span: trace.Span) -> Response:
        """Answer a valid request: with its stream if it is admitted, else with an error."""
        # Checked once the body has arrived, to cover a deadline that passed meanwhile.
        if request.deadline is not None and clock.now() >= request.deadline:
            metrics.expired()
            finish(span, request, "deadline_exceeded")
            return deadline_exceeded()
        quota_tokens = 0
        if quotas is not None:
            quota_tokens = estimate_tokens(request)
            quota_decision = quotas.check(request.caller, quota_tokens, request.priority)
            if not quota_decision.admit:
                metrics.over_quota()
                finish(span, request, "rejected_quota", reason=quota_decision.reason)
                return over_quota(quota_decision)
        try:
            with start_span(tracer, "admission.decide") as decide_span:
                decision = await policy.decide(request)
                decide_span.set_attribute("lab.admitted", decision.admit)
        except BaseException as exc:
            release_quota(request, quota_tokens)
            if not isinstance(exc, Exception):
                raise
            metrics.failed()
            finish(span, request, "error", error_type=type(exc).__name__)
            return _internal_error()
        # Nothing is awaited from here until the response runs, so a cancellation that
        # arrives now is raised inside the response, which returns the reservation.
        if decision.admit:
            return stream_admitted(request, started_at, quota_tokens, span)
        release_quota(request, quota_tokens)
        metrics.rejected()
        finish(span, request, "rejected_capacity", reason=decision.reason)
        return _over_capacity(decision)

    if jobs is not None:
        app.include_router(
            jobs_router(jobs, clock, quotas, settings.max_request_bytes, tracer=tracer)
        )

    @app.get("/healthz")
    async def healthz() -> Response:
        return JSONResponse({"status": "ok"})

    @app.get("/readyz")
    async def readyz() -> Response:
        try:
            healthy = await backend.health()
        except Exception:
            healthy = False
        if healthy:
            return JSONResponse({"status": "ok"})
        return JSONResponse({"status": "unavailable"}, 503)

    @app.get("/metrics")
    async def metrics_page() -> Response:
        return Response(render(registry), media_type=CONTENT_TYPE_LATEST)

    return app


@contextmanager
def _ended_on_error(span: trace.Span) -> Iterator[None]:
    """End the request's span if the block raises before finish() has ended it.

    Either the request was cancelled while the policy decided, which isn't a failure and is
    counted under no status, or reporting the status failed.
    """
    try:
        yield
    except BaseException as exc:
        if span.is_recording():
            if not isinstance(exc, asyncio.CancelledError):
                set_error(span, exc)
            span.end()
        raise


def _over_capacity(decision: Decision) -> Response:
    status = CAPACITY_STATUS if decision.status is None else decision.status
    retry_after_s = (
        DEFAULT_RETRY_AFTER_S if decision.retry_after_s is None else decision.retry_after_s
    )
    return JSONResponse(
        {"error": "over_capacity"}, status, headers={"Retry-After": str(retry_after_s)}
    )


def _internal_error() -> Response:
    return JSONResponse({"error": "internal"}, 500)
