"""The admission service as `make serve` runs it: build_app and admission/__main__.py."""

import asyncio
import json
import logging
import os
import re

import httpx
import pytest
import uvicorn
from lab_serving import composition
from lab_serving.admission.__main__ import main
from lab_serving.backends.base import StreamEvent, check_stream_contract
from lab_serving.clock import VirtualClock
from lab_serving.composition import build_app
from lab_serving.settings import ServingSettings
from labkit.settings import SettingsError

START = 100.0
BODY = {"prompt": "fictitious zebra prompt", "max_tokens": 8}
LONG_BODY = {**BODY, "max_tokens": 200}


@pytest.fixture(autouse=True)
def no_lab_variables(monkeypatch):
    for name in list(os.environ):
        if name.startswith("LAB_"):
            monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def restore_root_logger():
    """main() configures the root logger; put back what the test started with."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


@pytest.fixture
def uvicorn_runs(monkeypatch):
    """Replace uvicorn.run with a recorder of (app, keyword arguments)."""
    runs = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: runs.append((app, kwargs)))
    return runs


def client_for(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def request(app, method, path, **kwargs):
    async def send():
        async with asyncio.timeout(5), client_for(app) as client:
            return await client.request(method, path, **kwargs)

    return asyncio.run(send())


def scrape(app):
    return request(app, "GET", "/metrics").text


def events(reply):
    payloads = [json.loads(line.removeprefix("data: ")) for line in reply.text.split("\n\n")[:-1]]
    return [StreamEvent(kind=payload.pop("type"), **payload) for payload in payloads]


# --- build_app ---


def test_the_default_app_streams_on_the_given_clock():
    clock = VirtualClock(start=START)

    app = build_app(ServingSettings(), clock)

    reply = request(app, "POST", "/v1/generate", json=BODY)

    assert reply.status_code == 200
    streamed = events(reply)
    check_stream_contract(streamed)
    assert [event.kind for event in streamed] == ["token"] * 8 + ["usage", "done"]
    # One step of LAB_FAKE_STEP_MS (10 ms) per token.
    assert clock.now() == pytest.approx(START + 0.08)
    # The app times the stream on the same clock: the first token took one step.
    [ttft] = re.findall(r"^lab_ttft_seconds_sum\S* (\S+)$", scrape(app), re.MULTILINE)
    assert float(ttft) == pytest.approx(0.01)


@pytest.mark.parametrize("path", ["/healthz", "/readyz", "/metrics"])
def test_the_default_app_answers_its_probes(path):
    app = build_app(ServingSettings(), VirtualClock(start=START))
    assert request(app, "GET", path).status_code == 200


def test_a_second_concurrent_request_is_rejected_until_the_first_finishes(monkeypatch):
    backends = []
    build_backend = composition.build_backend

    def recording_build_backend(*args):
        backends.append(build_backend(*args))
        return backends[-1]

    monkeypatch.setattr(composition, "build_backend", recording_build_backend)
    app = build_app(ServingSettings(token_budget_concurrency=1), VirtualClock(start=START))
    [backend] = backends

    async def scenario():
        async with asyncio.timeout(5), client_for(app) as client:
            first = asyncio.create_task(client.post("/v1/generate", json=LONG_BODY))
            while backend.sim.snapshot().running == 0:
                await asyncio.sleep(0)
            second = await client.post("/v1/generate", json=BODY)
            assert not first.done()
            return await first, second, await client.post("/v1/generate", json=BODY)

    first, second, third = asyncio.run(scenario())

    assert second.status_code == 503
    assert second.headers["retry-after"] == "1"
    assert second.json() == {"error": "over_capacity"}
    for admitted in (first, third):
        assert admitted.status_code == 200
        check_stream_contract(events(admitted))


def test_two_apps_in_one_process_have_separate_metrics():
    one, two = (build_app(ServingSettings(), VirtualClock(start=START)) for _ in range(2))
    before = scrape(two)

    assert request(one, "POST", "/v1/generate", json=BODY).status_code == 200

    assert 'lab_requests_total{status="ok"} 1.0' in scrape(one)
    assert scrape(two) == before


def test_a_builders_settings_error_propagates(monkeypatch):
    monkeypatch.delitem(composition.BACKEND_BUILDERS, "fake")
    with pytest.raises(SettingsError, match="LAB_INFERENCE_BACKEND=fake"):
        build_app(ServingSettings(), VirtualClock(start=START))


# --- main ---


def test_main_serves_the_app_on_loopback_by_default(monkeypatch, uvicorn_runs):
    # A zero-length step, so the system clock never waits.
    monkeypatch.setenv("LAB_FAKE_STEP_MS", "0")

    assert main() == 0

    [(app, kwargs)] = uvicorn_runs
    assert kwargs == {
        "host": "127.0.0.1",
        "port": 8080,
        "log_config": None,
        "timeout_graceful_shutdown": 5,
    }
    reply = request(app, "POST", "/v1/generate", json=BODY)
    assert reply.status_code == 200
    check_stream_contract(events(reply))


def test_main_takes_host_and_port_from_the_environment(monkeypatch, uvicorn_runs):
    monkeypatch.setenv("LAB_HTTP_HOST", "127.0.0.2")
    monkeypatch.setenv("LAB_HTTP_PORT", "18080")

    assert main() == 0

    [(_, kwargs)] = uvicorn_runs
    assert (kwargs["host"], kwargs["port"]) == ("127.0.0.2", 18080)


def test_logging_is_configured_before_uvicorn_runs(monkeypatch, capsys):
    monkeypatch.setenv("LAB_SERVICE_NAME", "demo-service")
    monkeypatch.setattr(
        uvicorn, "run", lambda *args, **kwargs: logging.getLogger("uvicorn.error").info("started")
    )

    assert main() == 0

    [record] = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert (record["service"], record["msg"]) == ("demo-service", "started")


def test_a_missing_variable_exits_2_without_starting_uvicorn(monkeypatch, capsys, uvicorn_runs):
    monkeypatch.setenv("LAB_INFERENCE_BACKEND", "vllm")

    assert main() == 2

    assert "LAB_VLLM_BASE_URL" in capsys.readouterr().err
    assert uvicorn_runs == []


def test_a_settings_error_while_building_exits_2(monkeypatch, capsys, uvicorn_runs):
    monkeypatch.delitem(composition.BACKEND_BUILDERS, "fake")

    assert main() == 2

    assert "LAB_INFERENCE_BACKEND=fake" in capsys.readouterr().err
    assert uvicorn_runs == []
