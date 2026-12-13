"""What the worker and the autoscaler share: a loop that runs until SIGTERM or SIGINT.

Neither is a web service, so labkit's HealthServer answers /healthz, /readyz and /metrics
from threads of its own while the loop runs on asyncio. A signal only sets an event. The
loop decides where it can stop.
"""

import asyncio
import signal
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from labkit.health import HealthChecks, serve_from_settings
from labkit.metrics import render
from prometheus_client import CollectorRegistry

from lab_serving.settings import ServingSettings


async def unless_stopped[T](stop_event: asyncio.Event, work: Coroutine[Any, Any, T]) -> T | None:
    """The result of work, or None if stop_event is set first, which cancels work."""
    working = asyncio.create_task(work)
    stopped = asyncio.create_task(stop_event.wait())
    try:
        await asyncio.wait({working, stopped}, return_when=asyncio.FIRST_COMPLETED)
        return working.result() if working.done() else None
    finally:
        working.cancel()
        stopped.cancel()
        await asyncio.gather(working, stopped, return_exceptions=True)


def run_until_signalled(
    settings: ServingSettings,
    checks: HealthChecks,
    registry: CollectorRegistry,
    loop: Callable[[asyncio.Event], Awaitable[None]],
) -> None:
    """Run loop(stop_event) next to a health server. SIGTERM and SIGINT set the event."""

    async def with_signals() -> None:
        stop_event = asyncio.Event()
        for signum in (signal.SIGTERM, signal.SIGINT):
            asyncio.get_running_loop().add_signal_handler(signum, stop_event.set)
        await loop(stop_event)

    server = serve_from_settings(settings, checks, lambda: render(registry))
    try:
        asyncio.run(with_signals())
    finally:
        server.stop()
