"""Run the worker: ``python -m lab_serving.worker``.

It takes no flags. ServingSettings reads everything from LAB_* variables. With the default
in-memory queue it runs, but no other process can send it a job. It traces its jobs only if
the standard OTEL_* variables name an OTLP endpoint.
"""

import sys

from labkit.health import HealthChecks
from labkit.log import configure_from_settings
from labkit.settings import SettingsError, load_settings
from labkit.tracing import configure_tracing, shutdown_tracing
from prometheus_client import CollectorRegistry

from lab_serving.clock import SystemClock
from lab_serving.composition import build_backend, build_worker
from lab_serving.lifecycle import run_until_signalled
from lab_serving.settings import ServingSettings
from lab_serving.worker import service


def main() -> int:
    clock = SystemClock()
    registry = CollectorRegistry()
    provider = None
    try:
        try:
            settings = load_settings(ServingSettings)
            configure_from_settings(settings)
            # Not global, or libraries such as FastAPI would start to trace by themselves.
            provider = configure_tracing(settings.service_name, set_global=False)
            tracer = None if provider is None else provider.get_tracer("lab_serving")
            backend = build_backend(settings, clock)
            worker = build_worker(settings, backend, clock, registry, tracer=tracer)
        except SettingsError as exc:
            print(exc, file=sys.stderr)
            return 2
        checks = HealthChecks()
        # The server starts before the loop, which replaces this check with the real one.
        checks.add_readiness(service.BACKEND_CHECK, lambda: False)
        run_until_signalled(
            settings,
            checks,
            registry,
            lambda stop_event: service.run(settings, worker, backend, clock, stop_event, checks),
        )
        return 0
    finally:
        shutdown_tracing(provider)


if __name__ == "__main__":
    raise SystemExit(main())
