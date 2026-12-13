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
"""

import asyncio

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from labkit.metrics import render
from labkit.request_id import RequestIdMiddleware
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
) -> FastAPI:
    """Build the app. Without quotas, only the policy limits what a caller may use.

    Without a dispatcher, the app builds one with settings.dispatch_concurrency slots.
    Without jobs, the /v1/jobs routes don't exist.
    """
    if dispatcher is None:
        dispatcher = Dispatcher(FairScheduler(), settings.dispatch_concurrency)
    app = FastAPI(
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        # Otherwise FASTAPI_OTEL_AUTO_CONFIGURE could add exporters from the environment.
        telemetry={"auto_configure": False},
    )
    app.add_middleware(RequestIdMiddleware)
    metrics = AdmissionMetrics(registry, backend.name)

    def log(
        request: GenerateRequest,
        status: str,
        *,
        output_tokens: int = 0,
        reason: str | None = None,
        error_type: str | None = None,
    ) -> None:
        log_request(
            request,
            status=status,
            backend=backend.name,
            output_tokens=output_tokens,
            reason=reason,
            error_type=error_type,
            log_payloads=settings.log_payloads,
        )

    def release_quota(request: GenerateRequest, refund_tokens: int = 0) -> None:
        if quotas is not None:
            quotas.release(request.caller, refund_tokens)

    def stream_admitted(request: GenerateRequest, started_at: float, quota_tokens: int) -> Response:
        """Hand an admitted request to its stream, or return its reservation and answer 500.

        quota_tokens is what the request took from its caller's quota.
        """
        gauge_tokens = 0
        try:
            tokens = estimate_tokens(request)
            metrics.admitted(tokens)
            gauge_tokens = tokens

            def on_finish(outcome: StreamOutcome) -> None:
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
                log(
                    request,
                    outcome.status,
                    output_tokens=outcome.output_tokens,
                    error_type=outcome.error_type,
                )

            return AdmittedStreamResponse(backend, policy, request, clock, on_finish, dispatcher)
        except BaseException as exc:
            release_quota(request, quota_tokens)
            policy.release(request)
            metrics.released(gauge_tokens)
            cancelled = isinstance(exc, asyncio.CancelledError)
            status = "cancelled" if cancelled else "error"
            metrics.finished(status, started_at, None, None, 0)
            log(request, status, error_type=None if cancelled else type(exc).__name__)
            if not isinstance(exc, Exception):
                raise
            return _internal_error()

    @app.post("/v1/generate")
    async def generate(http_request: Request) -> Response:
        started_at = clock.now()
        request = await read_request(http_request, settings.max_request_bytes)
        if isinstance(request, Response):
            return request
        # Checked once the body has arrived, to cover a deadline that passed meanwhile.
        if request.deadline is not None and clock.now() >= request.deadline:
            metrics.expired()
            log(request, "deadline_exceeded")
            return deadline_exceeded()
        quota_tokens = 0
        if quotas is not None:
            quota_tokens = estimate_tokens(request)
            quota_decision = quotas.check(request.caller, quota_tokens, request.priority)
            if not quota_decision.admit:
                metrics.over_quota()
                log(request, "rejected_quota", reason=quota_decision.reason)
                return over_quota(quota_decision)
        try:
            decision = await policy.decide(request)
        except BaseException as exc:
            release_quota(request, quota_tokens)
            if not isinstance(exc, Exception):
                raise
            metrics.failed()
            log(request, "error", error_type=type(exc).__name__)
            return _internal_error()
        # Nothing is awaited from here until the response runs, so a cancellation that
        # arrives now is raised inside the response, which returns the reservation.
        if decision.admit:
            return stream_admitted(request, started_at, quota_tokens)
        release_quota(request, quota_tokens)
        metrics.rejected()
        log(request, "rejected_capacity", reason=decision.reason)
        return _over_capacity(decision)

    if jobs is not None:
        app.include_router(jobs_router(jobs, clock, quotas, settings.max_request_bytes))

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
