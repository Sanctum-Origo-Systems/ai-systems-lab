"""Replica-count policy driven by leading signals of demand.

GPU and CPU utilization rise only after work is already running, so a policy
that scales on them reacts late. This policy reads signals that rise first:
requests sitting in the job queue, requests waiting inside the engine, and KV
cache pressure. Signals deliberately has no utilization field.

decide() applies these rules in order:

1. From 0 replicas, any backlog (queue_depth + waiting) above 0 asks for 1
   replica. Backlog per replica is undefined with no replicas, and one replica
   is enough to start draining while the next decision sizes the pool.
2. Scale up when backlog per replica exceeds target_backlog_per_replica, to
   ceil(backlog / target) replicas, or when kv_cache_usage is above kv_high, to
   one more than current. The larger of the two wins.
3. Scale down by exactly one replica once every signal has stayed below its low
   mark for scale_down_cooldown_s on the injected clock. The KV low mark is
   kv_low. The backlog low mark is the backlog that one fewer replica could hold
   at the target, so a scale-down never triggers a scale-up on the next call.
   Each scale-down restarts the cooldown, unless scale_down_failed() reports that it
   couldn't be carried out.
4. Otherwise hold the current count.

The result is always clamped to [min_replicas, max_replicas].

The trade-off: scale-up is immediate and scale-down is slow and one step at a
time. A burst after a quiet spell pays for idle replicas during the cooldown
rather than for a cold start on every dip.
"""

import math
from dataclasses import dataclass

from lab_serving.clock import Clock


@dataclass(frozen=True)
class Signals:
    queue_depth: int
    """Jobs waiting in the job queue."""
    waiting: int
    """Requests admitted to the engines but not yet running."""
    kv_cache_usage: float
    """Fraction of the KV cache in use, from 0 to 1."""
    current_replicas: int


@dataclass(frozen=True)
class ScaleDecision:
    desired: int
    reason: str


class ScalePolicy:
    def __init__(
        self,
        *,
        target_backlog_per_replica: float,
        kv_high: float,
        kv_low: float,
        max_replicas: int,
        scale_down_cooldown_s: float,
        clock: Clock,
        min_replicas: int = 0,
    ) -> None:
        if target_backlog_per_replica <= 0:
            raise ValueError("target_backlog_per_replica must be positive")
        if not 0 <= kv_low <= kv_high:
            raise ValueError("need 0 <= kv_low <= kv_high")
        if not 0 <= min_replicas <= max_replicas:
            raise ValueError("need 0 <= min_replicas <= max_replicas")
        if scale_down_cooldown_s < 0:
            raise ValueError("scale_down_cooldown_s must not be negative")
        self._target = target_backlog_per_replica
        self._kv_high = kv_high
        self._kv_low = kv_low
        self._min = min_replicas
        self._max = max_replicas
        self._cooldown = scale_down_cooldown_s
        self._clock = clock
        self._low_since: float | None = None
        self._low_since_before_scale_down: float | None = None

    def scale_down_failed(self) -> None:
        """Take back the cooldown that the last decision, a scale-down, started.

        Call it if that scale-down couldn't be carried out. The next decide() then asks for
        it again, unless a signal has risen meanwhile.
        """
        self._low_since = self._low_since_before_scale_down

    def decide(self, signals: Signals) -> ScaleDecision:
        current = signals.current_replicas
        backlog = signals.queue_depth + signals.waiting
        desired, reason = self._raw_decision(signals, current, backlog)
        clamped = min(max(desired, self._min), self._max)
        if clamped != desired:
            reason = f"{reason}; clamped to [{self._min}, {self._max}]"
        return ScaleDecision(clamped, reason)

    def _raw_decision(self, signals: Signals, current: int, backlog: int) -> tuple[int, str]:
        if current <= 0:
            self._low_since = None
            if backlog > 0:
                return 1, f"scale from zero: backlog {backlog} > 0"
            return current, "idle at zero replicas"

        candidates: list[tuple[int, str]] = []
        if backlog / current > self._target:
            needed = math.ceil(backlog / self._target)
            candidates.append(
                (needed, f"backlog per replica {backlog / current:g} > target {self._target:g}")
            )
        kv = signals.kv_cache_usage
        if kv > self._kv_high:
            candidates.append((current + 1, f"kv_cache_usage {kv:g} > kv_high {self._kv_high:g}"))
        if candidates:
            self._low_since = None
            desired, _ = max(candidates, key=lambda c: c[0])
            return desired, "scale up: " + "; ".join(r for _, r in candidates)

        backlog_low = backlog <= self._target * (current - 1)
        if not (backlog_low and kv < self._kv_low):
            self._low_since = None
            return current, "hold: signals within bounds"

        now = self._clock.now()
        if self._low_since is None:
            self._low_since = now
        elapsed = now - self._low_since
        low_for = f"signals low for {elapsed:g}s"
        if elapsed < self._cooldown:
            return current, f"hold: {low_for} < cooldown {self._cooldown:g}s"
        self._low_since_before_scale_down = self._low_since
        self._low_since = now
        return current - 1, f"scale down: {low_for} >= cooldown {self._cooldown:g}s"
