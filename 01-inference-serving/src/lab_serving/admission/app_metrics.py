"""Metrics and the per-request log record for the admission app.

AdmissionMetrics owns every metric the app exports, on the registry the caller
passes in. It has no clock: callers pass times read from their own Clock. Labels
are only the decision, the status and the backend name. Client-supplied values
(request id, caller) are never labels, because each new value would add a series.

log_request writes the one INFO record per request. It takes the name of an
exception's type, never the exception, and has no parameter for generated text, so
neither an error message nor model output can reach the log. The prompt is logged
only when log_payloads is true.
"""

import logging
from typing import Any, Literal

from labkit.metrics import counter, gauge, histogram
from prometheus_client import CollectorRegistry

from lab_serving.backends.base import GenerateRequest, safe_error_code

TTFT_BUCKETS = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60)
TPOT_BUCKETS = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1)

_logger = logging.getLogger("lab_serving.admission")


class AdmissionMetrics:
    """Counts decisions and outcomes, tracks in-flight tokens, and times streams.

    Each request ends in exactly one of rejected(), over_quota(), expired(), failed() or
    finished(), so it is counted once in lab_requests_total. An admitted request also calls
    admitted() and released() with the same token estimate.
    """

    def __init__(self, registry: CollectorRegistry, backend_name: str) -> None:
        self._decisions = counter(
            "lab_admission_decisions_total",
            "Admission decisions.",
            labels=("decision",),
            registry=registry,
        )
        self._requests = counter(
            "lab_requests_total",
            "Requests by final status.",
            labels=("status",),
            registry=registry,
        )
        self._ttft = histogram(
            "lab_ttft_seconds",
            "Time from handler start to the first token.",
            labels=("backend",),
            buckets=TTFT_BUCKETS,
            registry=registry,
        ).labels(backend=backend_name)
        self._tpot = histogram(
            "lab_tpot_seconds",
            "Mean time per output token after the first.",
            labels=("backend",),
            buckets=TPOT_BUCKETS,
            registry=registry,
        ).labels(backend=backend_name)
        self._inflight = gauge(
            "lab_inflight_tokens",
            "Estimated tokens of admitted requests that are not yet released.",
            registry=registry,
        )

    def admitted(self, tokens: int) -> None:
        self._decisions.labels(decision="admitted").inc()
        self._inflight.inc(tokens)

    def rejected(self) -> None:
        """Count a capacity rejection, which is also the request's final status."""
        self._decisions.labels(decision="rejected").inc()
        self._requests.labels(status="rejected_capacity").inc()

    def over_quota(self) -> None:
        """Count a quota rejection, 403 or 429. The policy was never asked."""
        self._requests.labels(status="rejected_quota").inc()

    def released(self, tokens: int) -> None:
        self._inflight.dec(tokens)

    def expired(self) -> None:
        """Count a request whose deadline passed before the policy was asked."""
        self._requests.labels(status="deadline_exceeded").inc()

    def failed(self) -> None:
        """Count an error for a request that was never admitted."""
        self._requests.labels(status="error").inc()

    def finished(
        self,
        status: Literal["ok", "cancelled", "error", "deadline_exceeded"],
        started_at: float,
        first_token_at: float | None,
        last_token_at: float | None,
        output_tokens: int,
    ) -> None:
        """Count an admitted request's outcome and observe its TTFT and TPOT.

        TTFT is observed whenever a first token arrived, whatever the status. TPOT
        needs a complete stream with at least 2 tokens. The gauge is left to released().
        """
        self._requests.labels(status=status).inc()
        if first_token_at is None:
            return
        self._ttft.observe(first_token_at - started_at)
        if status == "ok" and last_token_at is not None and output_tokens >= 2:
            self._tpot.observe((last_token_at - first_token_at) / (output_tokens - 1))


def log_request(
    request: GenerateRequest,
    *,
    status: str,
    backend: str,
    output_tokens: int = 0,
    reason: str | None = None,
    error_type: str | None = None,
    error_code: str | None = None,
    log_payloads: bool = False,
) -> None:
    """Emit the request's one INFO record. Pass reason only for a rejection.

    error_type is the exception's type name, which the caller extracts. error_code is the
    backend's code for the failure, such as an AWS error code, and is checked again here:
    anything but a short identifier is left out.
    """
    extra: dict[str, Any] = {
        "status": status,
        "backend": backend,
        "priority": request.priority,
        "prompt_tokens": request.prompt_tokens,
        "output_tokens": output_tokens,
    }
    if reason is not None:
        extra["reason"] = reason
    if error_type is not None:
        extra["error_type"] = error_type
    if (code := safe_error_code(error_code)) is not None:
        extra["error_code"] = code
    if log_payloads:
        extra["prompt"] = request.prompt
    _logger.info("request finished", extra=extra)
