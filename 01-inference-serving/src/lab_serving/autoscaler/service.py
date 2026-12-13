"""The autoscaler's loop: read the signals, ask the policy, set the count.

The current count is the last one set successfully. It starts at the minimum, because the
autoscaler has no permission to read the size of the group it scales.

Without the queue's depth nothing is decided. An engine that can't be read counts as idle,
so a server that never comes up is still scaled away after the cooldown.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from anyio import to_thread
from labkit.health import HealthChecks
from labkit.queue import Queue

from lab_serving.autoscaler.actuator import ScaleActuator
from lab_serving.autoscaler.policy import ScalePolicy, Signals
from lab_serving.backends.base import EngineMetrics, InferenceBackend
from lab_serving.clock import Clock
from lab_serving.lifecycle import unless_stopped
from lab_serving.settings import ServingSettings

SIGNALS_CHECK = "signals"
STILL_RUNNING = "requests still running"

_IDLE_ENGINE = EngineMetrics(
    num_requests_running=0, num_requests_waiting=0, kv_cache_usage=0.0, num_preemptions=0
)

_logger = logging.getLogger("lab_serving.autoscaler")


async def run(
    settings: ServingSettings,
    queue: Queue,
    backend: InferenceBackend,
    policy: ScalePolicy,
    actuator: ScaleActuator,
    clock: Clock,
    stop_event: asyncio.Event,
    checks: HealthChecks,
    *,
    run_blocking: Callable[..., Awaitable[Any]] = to_thread.run_sync,
) -> None:
    """Decide and set the count every autoscaler_interval_s until stop_event is set."""
    signals_read = False
    checks.add_readiness(SIGNALS_CHECK, lambda: signals_read)
    current = settings.autoscaler_min_replicas

    while not stop_event.is_set():
        depth = await _queue_depth(queue, run_blocking)
        engine: EngineMetrics | None = _IDLE_ENGINE
        if depth is not None and current > 0 and backend.capabilities.engine_metrics:
            engine = await _engine_metrics(backend, stop_event)
        if stop_event.is_set():
            return  # The event may have cut the engine read short.
        signals_read = depth is not None and engine is not None

        if depth is not None:
            engine = engine or _IDLE_ENGINE
            decision = policy.decide(
                Signals(
                    queue_depth=depth,
                    waiting=engine.num_requests_waiting,
                    kv_cache_usage=engine.kv_cache_usage,
                    current_replicas=current,
                )
            )
            desired, reason = decision.desired, decision.reason
            if desired == 0 and engine.num_requests_running > 0:
                desired, reason = 1, STILL_RUNNING
            try:
                await run_blocking(actuator.set_desired, desired, reason)
            except Exception as exc:
                _warn("setting the replica count failed", exc)
                if desired < current:
                    policy.scale_down_failed()
            else:
                current = desired

        await unless_stopped(stop_event, clock.sleep(settings.autoscaler_interval_s))


async def _queue_depth(queue: Queue, run_blocking: Callable[..., Awaitable[Any]]) -> int | None:
    """The number of queued jobs, or None if it can't be read."""
    try:
        return await run_blocking(queue.approximate_depth)
    except Exception as exc:
        _warn("reading the queue depth failed", exc)
        return None


async def _engine_metrics(
    backend: InferenceBackend, stop_event: asyncio.Event
) -> EngineMetrics | None:
    """The engine's metrics, or None if they can't be read or stop_event is set first."""
    try:
        return await unless_stopped(stop_event, backend.engine_metrics())
    except Exception as exc:
        _warn("reading the engine metrics failed", exc)
        return None


def _warn(message: str, exc: Exception) -> None:
    # Only the type: AWS's messages can hold ARNs and account IDs.
    _logger.warning(message, extra={"error_type": type(exc).__name__})
