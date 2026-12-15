"""Admission policies: whether a request may go to the engine now.

A policy answers each request with a Decision. A capacity rejection uses status
503 with a Retry-After hint: the server is out of room for now. 429 is never used
for capacity. It tells a client that it sent too much, not that the server is full.

The gateway calls ``await decide(request)`` before streaming,
``on_first_token(request)`` when an admitted request's first token arrives from the
backend, and ``release(request)`` once an admitted request ends, however it ends.
``inflight_tokens`` is the number of tokens the policy has reserved for admitted
requests that are not yet released.

- OffPolicy admits everything. It is the baseline the other policies are measured
  against.
- EngineMetricsPolicy reads the engine's own state. The primary signal is
  num_requests_waiting: a request that would only join a long engine queue is
  rejected at once instead of waiting there. The engine's counts move only once a
  request reaches it, so the policy also counts the requests it has admitted that
  have had neither a first token nor a release, and holds running + waiting + those
  below what the engine runs plus max_waiting. The secondary signal is
  kv_cache_usage: a nearly full cache means new work will preempt running work.
  If the backend can't report metrics, the policy fails closed and rejects.
- TokenBudgetPolicy reserves estimate_tokens(request) for each admitted request.
  It rejects once those reservations would exceed a token budget, or once the
  concurrency cap is reached. When the backend pushes back, on_throttled() shrinks
  the budget for a cooldown.

OffPolicy and EngineMetricsPolicy reserve no tokens, so their inflight_tokens is
always 0. OffPolicy's release, and the on_first_token of OffPolicy and
TokenBudgetPolicy, do nothing.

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

    def on_first_token(self, request: GenerateRequest) -> None: ...

    def release(self, request: GenerateRequest) -> None: ...


class OffPolicy:
    """Admit every request."""

    def __init__(self) -> None:
        self.inflight_tokens = 0

    async def decide(self, request: GenerateRequest) -> Decision:
        return Decision(admit=True)

    def on_first_token(self, request: GenerateRequest) -> None:
        pass

    def release(self, request: GenerateRequest) -> None:
        pass


class EngineMetricsPolicy:
    """Reject with 503 when the engine's queue or KV cache is at its threshold.

    The checks run in this order, and the first match wins:

    1. engine_metrics_unavailable: the backend reported no metrics.
    2. engine_queue_full: num_requests_waiting is at least max_waiting.
    3. engine_queue_full: running + waiting + pending is at least max_num_seqs +
       max_waiting. pending is the number of requests this policy admitted that have
       had neither a first token nor a release. The engine's counts don't show them
       yet, so without this check every request decided on the same metrics would be
       admitted.
    4. kv_cache_full: kv_cache_usage is at least max_kv_usage.

    An admitted request counts as pending until on_first_token or release, whichever
    comes first, and only once. The checks and the count happen with nothing awaited
    between them, so requests decided together see each other. Until its first token
    a request may be counted both by the engine and in pending, which makes the policy
    a little stricter while prompts are read.
    """

    def __init__(
        self,
        backend: InferenceBackend,
        max_num_seqs: int,
        max_waiting: int,
        max_kv_usage: float,
        retry_after_s: int,
    ) -> None:
        if max_num_seqs < 1:
            raise ValueError("max_num_seqs must be at least 1")
        if max_waiting < 1:
            raise ValueError("max_waiting must be at least 1")
        if not 0 < max_kv_usage <= 1:
            raise ValueError("max_kv_usage must be in (0, 1]")
        if retry_after_s < 0:
            raise ValueError("retry_after_s must not be negative")
        self._backend = backend
        self._max_num_seqs = max_num_seqs
        self._max_waiting = max_waiting
        self._max_kv_usage = max_kv_usage
        self._retry_after_s = retry_after_s
        # Keyed by id() and holding the request, so an id can't be reused while counted.
        self._pending: dict[int, GenerateRequest] = {}
        self.inflight_tokens = 0

    @property
    def pending(self) -> int:
        """Admitted requests that have had neither a first token nor a release."""
        return len(self._pending)

    async def decide(self, request: GenerateRequest) -> Decision:
        metrics = await self._backend.engine_metrics()
        # Nothing is awaited from here on, so the checks and the count are one step.
        if metrics is None:
            return self._reject("engine_metrics_unavailable")
        if metrics.num_requests_waiting >= self._max_waiting:
            return self._reject("engine_queue_full")
        in_engine = metrics.num_requests_running + metrics.num_requests_waiting
        if in_engine + self.pending >= self._max_num_seqs + self._max_waiting:
            return self._reject("engine_queue_full")
        if metrics.kv_cache_usage >= self._max_kv_usage:
            return self._reject("kv_cache_full")
        self._pending[id(request)] = request
        return Decision(admit=True)

    def on_first_token(self, request: GenerateRequest) -> None:
        """Stop counting the request: the engine's metrics show it from now on."""
        self._pending.pop(id(request), None)

    def release(self, request: GenerateRequest) -> None:
        """Stop counting the request, unless its first token already did."""
        self._pending.pop(id(request), None)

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

    def on_first_token(self, request: GenerateRequest) -> None:
        pass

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
                settings.engine_max_num_seqs,
                settings.admission_max_waiting,
                settings.admission_max_kv_usage,
                settings.admission_retry_after_s,
            )
    raise SettingsError(f"unknown {env_name('admission_policy')}={settings.admission_policy!r}")
