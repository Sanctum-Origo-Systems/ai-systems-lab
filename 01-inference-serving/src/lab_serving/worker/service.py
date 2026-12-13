"""The worker's loop: run jobs one after another while the backend is healthy.

It asks the backend's health before it receives anything. With no GPU server running, the
engine is unreachable and takes minutes to start. A worker that received anyway would use up
a job's attempts before the server was up, and hide the backlog the autoscaler scales on.
"""

import asyncio
import logging

from labkit.health import HealthChecks, ReadinessCheck

from lab_serving.backends.base import InferenceBackend
from lab_serving.clock import Clock
from lab_serving.lifecycle import unless_stopped
from lab_serving.settings import ServingSettings
from lab_serving.worker.worker import Worker

BACKEND_CHECK = "backend"

# How long a readiness probe waits for backend.health().
CHECK_TIMEOUT_S = 2.0

_logger = logging.getLogger("lab_serving.worker")


async def run(
    settings: ServingSettings,
    worker: Worker,
    backend: InferenceBackend,
    clock: Clock,
    stop_event: asyncio.Event,
    checks: HealthChecks,
) -> None:
    """Run jobs until stop_event is set. A job in progress is always finished first."""
    checks.add_readiness(BACKEND_CHECK, _health_check(backend))
    while not stop_event.is_set():
        outcome = None
        try:
            healthy = await unless_stopped(stop_event, backend.health())
            # The event may have been set while the backend answered.
            if healthy is True and not stop_event.is_set():
                outcome = await worker.run_once()
        except Exception as exc:
            # Only the type: a message may quote a prompt or hold an account ID.
            _logger.warning("worker pass failed", extra={"error_type": type(exc).__name__})
        if outcome is None:
            await unless_stopped(stop_event, clock.sleep(settings.worker_idle_s))


def _health_check(backend: InferenceBackend) -> ReadinessCheck:
    """backend.health() as a check that the health server's threads can call."""
    loop = asyncio.get_running_loop()

    def check() -> bool:
        health = asyncio.run_coroutine_threadsafe(backend.health(), loop)
        try:
            return health.result(timeout=CHECK_TIMEOUT_S)
        finally:
            health.cancel()  # Does nothing if it has finished.

    return check
