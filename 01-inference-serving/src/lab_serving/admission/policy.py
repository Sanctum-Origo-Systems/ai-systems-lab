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

Neither policy reserves tokens, so their inflight_tokens is always 0 and release
does nothing.
"""

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from lab_serving.backends.base import GenerateRequest, InferenceBackend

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
