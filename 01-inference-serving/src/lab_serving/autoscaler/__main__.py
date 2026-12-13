"""Run the autoscaler: ``python -m lab_serving.autoscaler``.

It takes no flags. ServingSettings reads everything from LAB_* variables. By default it
writes its decisions to stdout and scales nothing. Logs go to stderr.
"""

import sys

from labkit.health import HealthChecks
from labkit.log import configure_from_settings
from labkit.settings import SettingsError, load_settings
from prometheus_client import CollectorRegistry

from lab_serving.autoscaler import service
from lab_serving.clock import SystemClock
from lab_serving.composition import (
    build_actuator,
    build_backend,
    build_queue,
    build_scale_policy,
)
from lab_serving.lifecycle import run_until_signalled
from lab_serving.settings import ServingSettings


def main() -> int:
    clock = SystemClock()
    try:
        settings = load_settings(ServingSettings)
        configure_from_settings(settings)
        queue = build_queue(settings, clock)
        backend = build_backend(settings, clock)
        policy = build_scale_policy(settings, clock)
        actuator = build_actuator(settings, sys.stdout, clock)
    except SettingsError as exc:
        print(exc, file=sys.stderr)
        return 2
    checks = HealthChecks()
    # The server starts before the loop, which replaces this check with the real one.
    checks.add_readiness(service.SIGNALS_CHECK, lambda: False)
    run_until_signalled(
        settings,
        checks,
        CollectorRegistry(),
        lambda stop_event: service.run(
            settings, queue, backend, policy, actuator, clock, stop_event, checks
        ),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
