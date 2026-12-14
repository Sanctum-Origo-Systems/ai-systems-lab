"""Run the admission service: ``python -m lab_serving.admission``.

It takes no flags. ServingSettings reads everything from LAB_* variables, and the
defaults serve the fake backend on 127.0.0.1:8080. It traces its requests only if the
standard OTEL_* variables name an OTLP endpoint.
"""

import sys

import uvicorn
from labkit.log import configure_from_settings
from labkit.settings import SettingsError, load_settings
from labkit.tracing import configure_tracing, shutdown_tracing

from lab_serving.composition import build_app
from lab_serving.settings import ServingSettings

# How long Ctrl-C waits for open streams before closing them.
SHUTDOWN_TIMEOUT_S = 5


def main() -> int:
    provider = None
    try:
        try:
            settings = load_settings(ServingSettings)
            configure_from_settings(settings)
            # Not global, or libraries such as FastAPI would start to trace by themselves.
            provider = configure_tracing(settings.service_name, set_global=False)
            tracer = None if provider is None else provider.get_tracer("lab_serving")
            app = build_app(settings, tracer=tracer)
        except SettingsError as exc:
            print(exc, file=sys.stderr)
            return 2
        uvicorn.run(
            app,
            host=settings.http_host,
            port=settings.http_port,
            # uvicorn's own config would replace the logging configured above.
            log_config=None,
            timeout_graceful_shutdown=SHUTDOWN_TIMEOUT_S,
        )
        return 0
    finally:
        shutdown_tracing(provider)


if __name__ == "__main__":
    raise SystemExit(main())
