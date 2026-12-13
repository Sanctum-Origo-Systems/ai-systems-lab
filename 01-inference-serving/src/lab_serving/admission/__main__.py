"""Run the admission service: ``python -m lab_serving.admission``.

It takes no flags. ServingSettings reads everything from LAB_* variables, and the
defaults serve the fake backend on 127.0.0.1:8080.
"""

import sys

import uvicorn
from labkit.log import configure_from_settings
from labkit.settings import SettingsError, load_settings

from lab_serving.composition import build_app
from lab_serving.settings import ServingSettings

# How long Ctrl-C waits for open streams before closing them.
SHUTDOWN_TIMEOUT_S = 5


def main() -> int:
    try:
        settings = load_settings(ServingSettings)
        configure_from_settings(settings)
        app = build_app(settings)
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


if __name__ == "__main__":
    raise SystemExit(main())
