# The one image behind admission, worker and autoscaler, locally and on ECS. It has no command
# of its own: compose.yaml and the ECS task definitions each pass `python -m lab_serving.<name>`.
#
# Build from the repo root, so that uv sees the whole workspace and .dockerignore applies:
#   docker build -f 01-inference-serving/services/serving/Dockerfile -t ai-systems-lab/serving:local .
# No BuildKit-only syntax: it must build with Docker's older builder too.

FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f /uv /usr/local/bin/uv
ENV UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
# .dockerignore reduces these two to pyproject.toml, README.md and src/.
COPY lib/ lib/
COPY 01-inference-serving/ 01-inference-serving/
# Not installed: `uv sync --locked` fails if the metadata of a workspace member is missing.
COPY 02-evals/pyproject.toml 02-evals/
RUN uv sync --locked --package lab-serving --no-dev --no-editable

# Same base, so the virtual environment's link to the interpreter still works.
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
COPY --from=build /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
# The root file system is read-only at run time, so /tmp is the only writable path.
VOLUME /tmp
USER 10001:10001
