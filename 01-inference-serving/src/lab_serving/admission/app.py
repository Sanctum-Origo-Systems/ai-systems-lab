"""The admission service's HTTP API: POST /v1/generate, /healthz, /readyz and /metrics.

create_app wires parts the caller has already built. It reads no environment variables
and puts its metrics only on the registry it is given, so one process can hold several
independent apps.

A valid request ends in one of five ways. One whose X-Lab-Deadline has already passed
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
import json
import re
from typing import Literal, NoReturn

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from labkit import request_id
from labkit.metrics import render
from labkit.request_id import RequestIdMiddleware
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.requests import ClientDisconnect

from lab_serving.admission.app_metrics import AdmissionMetrics, log_request
from lab_serving.admission.body import BodyTooLarge, read_limited_body
from lab_serving.admission.dispatch import Dispatcher
from lab_serving.admission.estimate import estimate_prompt_tokens, estimate_tokens
from lab_serving.admission.fairness import FairScheduler
from lab_serving.admission.policy import CAPACITY_STATUS, AdmissionPolicy, Decision
from lab_serving.admission.quotas import (
    CALLER_HEADER,
    PRIORITY_NOT_ALLOWED,
    PRIORITY_STATUS,
    QUOTA_STATUS,
    QuotaBook,
    read_caller,
)
from lab_serving.admission.streaming import (
    DEADLINE_EXCEEDED,
    AdmittedStreamResponse,
    StreamOutcome,
)
from lab_serving.backends.base import GenerateRequest, InferenceBackend
from lab_serving.clock import Clock
from lab_serving.settings import ServingSettings

MAX_OUTPUT_TOKENS = 4096
DEFAULT_RETRY_AFTER_S = 1

DEADLINE_HEADER = "X-Lab-Deadline"
# Epoch seconds. Eleven digits reach the year 5138, so a millisecond timestamp is refused
# instead of meaning "never". float() alone would accept nan, inf, signs and exponents.
_DEADLINE = re.compile(r"[0-9]{1,11}(\.[0-9]{1,9})?")


class _GenerateBody(BaseModel):
    """The request body. Strict, so "16", true and 16.0 are not integers."""

    model_config = ConfigDict(strict=True, extra="ignore")

    prompt: str = Field(min_length=1)
    max_tokens: int = Field(ge=1, le=MAX_OUTPUT_TOKENS)
    priority: Literal["interactive", "batch"] = "interactive"


def create_app(
    settings: ServingSettings,
    backend: InferenceBackend,
    policy: AdmissionPolicy,
    clock: Clock,
    registry: CollectorRegistry,
    quotas: QuotaBook | None = None,
    dispatcher: Dispatcher | None = None,
) -> FastAPI:
    """Build the app. Without quotas, only the policy limits what a caller may use.

    Without a dispatcher, the app builds one with settings.dispatch_concurrency slots.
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
        try:
            deadline = _read_deadline(http_request)
        except ValueError:
            return JSONResponse({"error": "invalid_deadline"}, 400)
        try:
            body = await _read_body(http_request, settings.max_request_bytes)
        except BodyTooLarge:
            # Without the header the server would receive the rest of the upload to reuse
            # the connection.
            return JSONResponse(
                {"error": "request_too_large"}, 413, headers={"Connection": "close"}
            )
        if not isinstance(body, _GenerateBody):
            return JSONResponse({"error": "invalid_request", "fields": body}, 422)
        request = GenerateRequest(
            request_id=request_id.current(),
            prompt=body.prompt,
            max_tokens=body.max_tokens,
            prompt_tokens=estimate_prompt_tokens(body.prompt),
            priority=body.priority,
            caller=read_caller(http_request.headers.getlist(CALLER_HEADER)),
            deadline=deadline,
        )
        # Checked once the body has arrived, to cover a deadline that passed meanwhile.
        if deadline is not None and clock.now() >= deadline:
            metrics.expired()
            log(request, "deadline_exceeded")
            return JSONResponse({"error": DEADLINE_EXCEEDED}, 504)
        quota_tokens = 0
        if quotas is not None:
            quota_tokens = estimate_tokens(request)
            quota_decision = quotas.check(request.caller, quota_tokens, request.priority)
            if not quota_decision.admit:
                metrics.over_quota()
                log(request, "rejected_quota", reason=quota_decision.reason)
                return _over_quota(quota_decision)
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


def _read_deadline(request: Request) -> float | None:
    """The X-Lab-Deadline value, or None without one. Raises ValueError if it is malformed."""
    values = request.headers.getlist(DEADLINE_HEADER)
    if not values:
        return None
    if len(values) > 1 or _DEADLINE.fullmatch(values[0]) is None:
        raise ValueError(f"{DEADLINE_HEADER} must be one epoch time in seconds")
    return float(values[0])


async def _read_body(request: Request, limit: int) -> _GenerateBody | list[str]:
    """The valid body, or the sorted names of the fields that failed.

    The list is empty when there is no JSON object to check. Raises BodyTooLarge if the
    body is over limit bytes. FastAPI's own body parsing isn't used because it answers 400
    for invalid UTF-8 and quotes the input in its 422.
    """
    if not _is_json(request.headers.get("content-type", "")):
        return []
    try:
        # Decoded here because json.loads(bytes) would also accept UTF-16 and UTF-32.
        text = (await read_limited_body(request, limit)).decode("utf-8")
        payload = json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError, ClientDisconnect):
        return []
    if not isinstance(payload, dict):
        return []
    try:
        return _GenerateBody.model_validate(payload)
    except ValidationError as exc:
        return sorted({str(error["loc"][0]) for error in exc.errors(include_input=False)})


def _is_json(content_type: str) -> bool:
    media_type = content_type.partition(";")[0].strip().lower()
    return media_type == "application/json" or (
        media_type.startswith("application/") and media_type.endswith("+json")
    )


def _reject_constant(name: str) -> NoReturn:
    raise ValueError(f"{name} is not JSON")


def _over_quota(decision: Decision) -> Response:
    if decision.status == PRIORITY_STATUS:
        return JSONResponse({"error": PRIORITY_NOT_ALLOWED}, PRIORITY_STATUS)
    headers = {}
    if decision.retry_after_s is not None:
        headers["Retry-After"] = str(decision.retry_after_s)
    return JSONResponse({"error": "over_quota"}, QUOTA_STATUS, headers=headers)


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
