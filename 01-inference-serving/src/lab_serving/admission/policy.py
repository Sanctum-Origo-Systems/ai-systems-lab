"""Admission policies: whether a request may go to the engine now.

A policy answers each request with a Decision. A capacity rejection uses status
503 with a Retry-After hint: the server is out of room for now. 429 is never used
for capacity. It tells a client that it sent too much, not that the server is full.

The gateway calls ``await decide(request)`` before streaming, and ``release(request)``
once an admitted request ends, however it ends. ``inflight_tokens`` is the number
of tokens the policy has reserved for admitted requests that are not yet released.

- OffPolicy admits everything. It is the baseline the other policies are measured
  against.
- EngineMetricsPolicy reads the engine's own state. The primary signal is
  num_requests_waiting: a request that would only join a long engine queue is
  rejected at once instead of waiting there. The secondary signal is
  kv_cache_usage: a nearly full cache means new work will preempt running work.
  If the backend can't report metrics, the policy fails closed and rejects.
- TokenBudgetPolicy reserves estimate_tokens(request) for each admitted request.
  It rejects once those reservations would exceed a token budget, or once the
  concurrency cap is reached. When the backend pushes back, on_throttled() shrinks
  the budget for a cooldown.

OffPolicy and EngineMetricsPolicy reserve no tokens, so their inflight_tokens is
always 0 and their release does nothing.

policy_from_settings builds the policy that LAB_ADMISSION_POLICY names.
"""

import math
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from labkit.settings import SettingsError

from lab_serving.admission.estimate import estimate_tokens
from lab_serving.backends.base import GenerateRequest, InferenceBackend
from lab_serving.clock import Clock
from lab_serving.settings import ServingSettings, env_name

CAPACITY_STATUS = 503


@dataclass(frozen=True)
class Decision:
    admit: bool
    status: int | None = None
    """HTTP status for a rejection (503 for capacity); None when admitted."""
    reason: str = ""
    retry_after_s: int | None = None
    """Whole seconds the caller should wait before retrying, for a rejection.

    An int because it becomes the HTTP Retry-After header, which takes whole seconds.
    """


@runtime_checkable
class AdmissionPolicy(Protocol):
    inflight_tokens: int

    async def decide(self, request: GenerateRequest) -> Decision: ...

    def release(self, request: GenerateRequest) -> None: ...


class OffPolicy:
    """Admit every request."""

    def __init__(self) -> None:
        self.inflight_tokens = 0

    async def decide(self, request: GenerateRequest) -> Decision:
        return Decision(admit=True)

    def release(self, request: GenerateRequest) -> None:
        pass


class EngineMetricsPolicy:
    """Reject with 503 when the engine's waiting queue or KV cache is at its threshold."""

    def __init__(
        self,
        backend: InferenceBackend,
        max_waiting: int,
        max_kv_usage: float,
        retry_after_s: int,
    ) -> None:
        if max_waiting < 1:
            raise ValueError("max_waiting must be at least 1")
        if not 0 < max_kv_usage <= 1:
            raise ValueError("max_kv_usage must be in (0, 1]")
        if retry_after_s < 0:
            raise ValueError("retry_after_s must not be negative")
        self._backend = backend
        self._max_waiting = max_waiting
        self._max_kv_usage = max_kv_usage
        self._retry_after_s = retry_after_s
        self.inflight_tokens = 0

    async def decide(self, request: GenerateRequest) -> Decision:
        metrics = await self._backend.engine_metrics()
        if metrics is None:
            return self._reject("engine_metrics_unavailable")
        if metrics.num_requests_waiting >= self._max_waiting:
            return self._reject("engine_queue_full")
        if metrics.kv_cache_usage >= self._max_kv_usage:
            return self._reject("kv_cache_full")
        return Decision(admit=True)

    def release(self, request: GenerateRequest) -> None:
        pass

    def _reject(self, reason: str) -> Decision:
        return Decision(
            admit=False,
            status=CAPACITY_STATUS,
            reason=reason,
            retry_after_s=self._retry_after_s,
        )


class TokenBudgetPolicy:
    """Reserve estimated tokens per admitted request, within a budget and a concurrency cap.

    A request is admitted when inflight_tokens + estimate_tokens(request) is at most
    the effective budget and fewer than max_concurrency requests are in flight. The
    rejection reasons are checked in this order, and the first match wins:

    1. request_exceeds_budget: the request alone is larger than budget_tokens (the
       configured budget, not the throttled one), so it can never fit.
    2. concurrency_full: max_concurrency requests are already in flight.
    3. token_budget_full: the request doesn't fit the effective budget right now.

    on_throttled() cuts the effective budget to max(1, floor(budget_tokens *
    throttle_factor)) until throttle_cooldown_s has passed on the clock since the
    latest call. Each new call restarts the cooldown, and the cuts never compound.
    Throttling evicts nothing that is already in flight. New requests are rejected
    until they fit.
    """

    def __init__(
        self,
        budget_tokens: int,
        max_concurrency: int,
        clock: Clock,
        retry_after_s: int,
        throttle_factor: float = 0.5,
        throttle_cooldown_s: float = 10,
    ) -> None:
        if budget_tokens < 1:
            raise ValueError("budget_tokens must be at least 1")
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1")
        if not 0 < throttle_factor <= 1:
            raise ValueError("throttle_factor must be in (0, 1]")
        if throttle_cooldown_s < 0:
            raise ValueError("throttle_cooldown_s must not be negative")
        if retry_after_s < 0:
            raise ValueError("retry_after_s must not be negative")
        self.budget_tokens = budget_tokens
        self.max_concurrency = max_concurrency
        self.throttle_factor = throttle_factor
        self.throttle_cooldown_s = throttle_cooldown_s
        self._clock = clock
        self._retry_after_s = retry_after_s
        self._throttled_budget = max(1, math.floor(budget_tokens * throttle_factor))
        self._last_throttled_at: float | None = None
        self.inflight_tokens = 0
        self.inflight_count = 0

    @property
    def effective_budget_tokens(self) -> int:
        """The budget in force now: throttled during a cooldown, configured otherwise."""
        if self._last_throttled_at is None:
            return self.budget_tokens
        if self._clock.now() - self._last_throttled_at >= self.throttle_cooldown_s:
            return self.budget_tokens
        return self._throttled_budget

    async def decide(self, request: GenerateRequest) -> Decision:
        cost = estimate_tokens(request)
        if cost > self.budget_tokens:
            return self._reject("request_exceeds_budget")
        if self.inflight_count >= self.max_concurrency:
            return self._reject("concurrency_full")
        if self.inflight_tokens + cost > self.effective_budget_tokens:
            return self._reject("token_budget_full")
        self.inflight_tokens += cost
        self.inflight_count += 1
        return Decision(admit=True)

    def release(self, request: GenerateRequest) -> None:
        """Return an admitted request's tokens. A release with nothing to return raises."""
        cost = estimate_tokens(request)
        if self.inflight_count < 1 or cost > self.inflight_tokens:
            raise ValueError("release() without a matching admitted request")
        self.inflight_tokens -= cost
        self.inflight_count -= 1

    def on_throttled(self) -> None:
        """Shrink the budget for throttle_cooldown_s from now, restarting any cooldown."""
        self._last_throttled_at = self._clock.now()

    def _reject(self, reason: str) -> Decision:
        return Decision(
            admit=False,
            status=CAPACITY_STATUS,
            reason=reason,
            retry_after_s=self._retry_after_s,
        )


def policy_from_settings(
    settings: ServingSettings, backend: InferenceBackend, clock: Clock
) -> AdmissionPolicy:
    """Build the policy that LAB_ADMISSION_POLICY names, and check the backend supports it.

    engine_metrics on a backend that reports no engine metrics raises SettingsError
    here, at construction. The mismatch fails at startup instead of rejecting every
    request.
    """
    match settings.admission_policy:
        case "off":
            return OffPolicy()
        case "token_budget":
            return TokenBudgetPolicy(
                settings.token_budget_tokens,
                settings.token_budget_concurrency,
                clock,
                settings.admission_retry_after_s,
            )
        case "engine_metrics":
            if not backend.capabilities.engine_metrics:
                raise SettingsError(
                    f"{env_name('admission_policy')}=engine_metrics needs a backend that "
                    f"reports engine metrics, but {env_name('inference_backend')} selects "
                    f"backend {backend.name!r}, which doesn't"
                )
            return EngineMetricsPolicy(
                backend,
                settings.admission_max_waiting,
                settings.admission_max_kv_usage,
                settings.admission_retry_after_s,
            )
    raise SettingsError(f"unknown {env_name('admission_policy')}={settings.admission_policy!r}")
