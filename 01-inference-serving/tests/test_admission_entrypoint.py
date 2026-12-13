"""build_app wires quotas, jobs and dispatch from LAB_* variables, and FR-4 holds for the result.

test_local_serve.py covers the rest of build_app and main: streaming, capacity, host and port.
"""

import asyncio
import json
import logging
import os
import re
import socket

import httpx
import pytest
import uvicorn
from lab_serving import composition
from lab_serving.admission.__main__ import main
from lab_serving.backends.base import StreamEvent, check_stream_contract
from lab_serving.clock import VirtualClock
from lab_serving.composition import build_app
from lab_serving.settings import ServingSettings
from labkit.objectstore_s3 import S3ObjectStore
from labkit.queue_sqs import SqsQueue
from labkit.settings import SettingsError, load_settings

START = 1_700_000_000.0
# 23 bytes of prompt are ceil(23 / 4) = 6 tokens, plus 8 of output: 14 against a quota.
BODY = {"prompt": "fictitious zebra prompt", "max_tokens": 8}
BATCH_BODY = {**BODY, "priority": "batch"}
QUEUE_URL = "http://elasticmq.test:9324/000000000000/jobs"
BUCKET = "lab-serving-results-test"

QUOTAS = """
[default]
tokens_per_minute = 20
max_concurrency = 4
max_priority = "interactive"

[callers.demo-nightly-batch]
tokens_per_minute = 1000
max_concurrency = 4
max_priority = "batch"
"""


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    for name in list(os.environ):
        if name.startswith(("LAB_", "AWS_")):
            monkeypatch.delenv(name)
    for name in ("QUEUE_ENDPOINT", "S3_ENDPOINT"):
        monkeypatch.delenv(name, raising=False)
    # Keep real ~/.aws files out, and stop botocore probing EC2 metadata for credentials.
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "fake-test-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "fake-test-secret")


@pytest.fixture(autouse=True)
def restore_root_logger():
    """main() configures the root logger; put back what the test started with."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


@pytest.fixture
def no_network(monkeypatch):
    """Fail the test if anything opens a network connection."""

    def refuse(*args, **kwargs):
        raise AssertionError("unexpected network call")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


@pytest.fixture
def uvicorn_runs(monkeypatch):
    """Replace uvicorn.run with a recorder of (app, keyword arguments)."""
    runs = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: runs.append((app, kwargs)))
    return runs


@pytest.fixture
def clock():
    return VirtualClock(start=START)


@pytest.fixture
def quota_file(monkeypatch, tmp_path):
    path = tmp_path / "quotas.toml"
    path.write_text(QUOTAS)
    monkeypatch.setenv("LAB_QUOTA_FILE", str(path))
    return path


def build(clock):
    """The app as the service builds it: from the environment."""
    return build_app(load_settings(ServingSettings), clock)


def client_for(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def request(app, method, path, *, caller=None, **kwargs):
    headers = {} if caller is None else {"X-Lab-Caller": caller}

    async def send():
        async with asyncio.timeout(5), client_for(app) as client:
            return await client.request(method, path, headers=headers, **kwargs)

    return asyncio.run(send())


def generate(app, body=BODY, caller=None):
    return request(app, "POST", "/v1/generate", json=body, caller=caller)


# --- the default environment ---


def test_the_default_app_serves_every_route(clock):
    app = build(clock)

    generated = generate(app)
    assert generated.status_code == 200
    payloads = [
        json.loads(line.removeprefix("data: ")) for line in generated.text.split("\n\n")[:-1]
    ]
    streamed = [StreamEvent(kind=payload.pop("type"), **payload) for payload in payloads]
    check_stream_contract(streamed)
    assert [event.kind for event in streamed] == ["token"] * 8 + ["usage", "done"]

    submitted = request(app, "POST", "/v1/jobs", json=BODY)
    assert submitted.status_code == 202
    job_id = submitted.json()["job_id"]
    polled = request(app, "GET", f"/v1/jobs/{job_id}")
    assert polled.status_code == 200
    assert polled.json() == {"job_id": job_id, "status": "queued"}

    for path in ("/healthz", "/readyz", "/metrics"):
        assert request(app, "GET", path).status_code == 200


def test_a_submitted_job_is_put_on_the_built_queue(clock, monkeypatch):
    queues = []
    build_queue = composition.build_queue

    def recording_build_queue(*args):
        queues.append(build_queue(*args))
        return queues[-1]

    monkeypatch.setattr(composition, "build_queue", recording_build_queue)

    job_id = request(build(clock), "POST", "/v1/jobs", json=BODY).json()["job_id"]

    [queue] = queues
    [message] = queue.receive(visibility_timeout=5)
    assert json.loads(message.body) == {"job_id": job_id}
    # Visibility runs on the clock build_app was given.
    assert queue.receive() == []
    clock.advance(6)
    assert len(queue.receive()) == 1


# --- quotas ---


def test_a_caller_over_its_quota_gets_429_until_it_refills(clock, quota_file):
    app = build(clock)
    assert generate(app).status_code == 200

    refused = generate(app)

    assert refused.status_code == 429
    assert refused.json() == {"error": "over_quota"}
    # The quota refills on the clock build_app was given.
    clock.advance(int(refused.headers["retry-after"]))
    assert generate(app).status_code == 200


def test_a_batch_only_caller_gets_403_for_an_interactive_request(clock, quota_file):
    app = build(clock)

    refused = generate(app, caller="demo-nightly-batch")

    assert refused.status_code == 403
    assert refused.json() == {"error": "priority_not_allowed"}
    assert generate(app, BATCH_BODY, caller="demo-nightly-batch").status_code == 200


def test_jobs_and_streams_draw_on_the_same_quota(clock, quota_file):
    app = build(clock)
    assert request(app, "POST", "/v1/jobs", json=BODY).status_code == 202

    assert request(app, "POST", "/v1/jobs", json=BODY).status_code == 429
    assert generate(app).status_code == 429


def test_without_a_quota_file_there_are_no_quotas(clock):
    app = build(clock)

    for caller in (None, None, "demo-nightly-batch", "demo-nightly-batch"):
        assert generate(app, caller=caller).status_code == 200


def test_a_relative_quota_file_is_found_from_the_working_directory(clock, quota_file, monkeypatch):
    monkeypatch.chdir(quota_file.parent)
    monkeypatch.setenv("LAB_QUOTA_FILE", quota_file.name)
    app = build(clock)

    assert generate(app, caller="demo-nightly-batch").status_code == 403


def test_the_quota_file_is_read_once_at_startup(clock, quota_file):
    app = build(clock)
    quota_file.unlink()

    assert generate(app, caller="demo-nightly-batch").status_code == 403


@pytest.fixture(params=["missing", "empty name", "not TOML", "no default table"])
def bad_quota_file(request, monkeypatch, tmp_path):
    path = tmp_path / "quotas.toml"
    if request.param == "not TOML":
        path.write_text("[default")
    elif request.param == "no default table":
        path.write_text("")
    monkeypatch.setenv("LAB_QUOTA_FILE", "" if request.param == "empty name" else str(path))


def test_a_bad_quota_file_is_a_settings_error_before_anything_is_built(
    clock, bad_quota_file, monkeypatch
):
    built = []
    for name in ("build_backend", "build_queue", "build_object_store"):
        monkeypatch.setattr(composition, name, lambda *args, name=name: built.append(name))

    with pytest.raises(SettingsError, match="LAB_QUOTA_FILE"):
        build(clock)

    assert built == []


def test_main_exits_2_on_a_bad_quota_file(bad_quota_file, uvicorn_runs, capsys):
    assert main() == 2

    assert "LAB_QUOTA_FILE" in capsys.readouterr().err
    assert uvicorn_runs == []


# --- adapters ---


def set_aws_adapters(monkeypatch):
    monkeypatch.setenv("LAB_QUEUE_BACKEND", "sqs")
    monkeypatch.setenv("LAB_JOB_QUEUE_URL", QUEUE_URL)
    monkeypatch.setenv("LAB_OBJECT_STORE_BACKEND", "s3")
    monkeypatch.setenv("LAB_RESULTS_BUCKET", BUCKET)


def test_the_aws_adapters_are_built_without_a_network_call(clock, monkeypatch, no_network):
    set_aws_adapters(monkeypatch)
    given = []
    create_app = composition.create_app

    def recording_create_app(*args, **kwargs):
        given.append(kwargs["jobs"])
        return create_app(*args, **kwargs)

    monkeypatch.setattr(composition, "create_app", recording_create_app)

    app = build(clock)

    [jobs] = given
    assert isinstance(jobs.queue, SqsQueue)
    assert jobs.queue._url == QUEUE_URL
    assert isinstance(jobs.store._objects, S3ObjectStore)
    assert jobs.store._objects._bucket == BUCKET
    assert request(app, "GET", "/healthz").status_code == 200


@pytest.mark.parametrize(
    ("selected", "variable", "value"),
    [
        (
            {"LAB_QUEUE_BACKEND": "sqs", "LAB_JOB_QUEUE_URL": QUEUE_URL},
            "QUEUE_ENDPOINT",
            "elasticmq.test:9324",
        ),
        (
            {"LAB_OBJECT_STORE_BACKEND": "s3", "LAB_RESULTS_BUCKET": BUCKET},
            "S3_ENDPOINT",
            "objectstore.test",
        ),
        (
            {"LAB_INFERENCE_BACKEND": "bedrock", "LAB_BEDROCK_MODEL_ID": "example.fictional-v1"},
            "LAB_AWS_REGION",
            "not a region",
        ),
        (
            {"LAB_INFERENCE_BACKEND": "vllm", "LAB_VLLM_MODEL": "lab-fictional-chat-7b"},
            "LAB_VLLM_BASE_URL",
            "http://vllm.test:port",
        ),
    ],
    ids=["sqs", "s3", "bedrock", "vllm"],
)
def test_a_malformed_url_or_region_is_a_settings_error(
    clock, monkeypatch, no_network, selected, variable, value
):
    for name, setting in {**selected, variable: value}.items():
        monkeypatch.setenv(name, setting)

    with pytest.raises(SettingsError, match=variable):
        build(clock)


# --- dispatch ---


@pytest.mark.parametrize("limit", [1, 3])
def test_dispatch_concurrency_limits_the_open_backend_streams(clock, monkeypatch, limit):
    monkeypatch.setenv("LAB_DISPATCH_CONCURRENCY", str(limit))
    build_fake = composition.BACKEND_BUILDERS["fake"]
    open_now = 0
    peak = 0

    def build_counting(*args):
        backend = build_fake(*args)
        stream = backend.stream

        async def counted(generate_request):
            nonlocal open_now, peak
            open_now += 1
            peak = max(peak, open_now)
            try:
                async for event in stream(generate_request):
                    yield event
            finally:
                open_now -= 1

        backend.stream = counted
        return backend

    monkeypatch.setitem(composition.BACKEND_BUILDERS, "fake", build_counting)
    app = build(clock)

    async def scenario():
        async with asyncio.timeout(5), client_for(app) as client:
            return await asyncio.gather(
                *(client.post("/v1/generate", json=BODY) for _ in range(limit + 3))
            )

    replies = asyncio.run(scenario())

    assert [reply.status_code for reply in replies] == [200] * (limit + 3)
    assert all('"done"' in reply.text for reply in replies)
    assert (peak, open_now) == (limit, 0)


# --- FR-4: JSON logs and metrics ---


async def exchange(port, method, path, request_id, body=None):
    """One HTTP/1.1 request on its own connection. Returns everything the server sent."""
    payload = b"" if body is None else json.dumps(body).encode()
    head = (
        f"{method} {path} HTTP/1.1\r\nHost: test\r\nConnection: close\r\n"
        f"X-Request-ID: {request_id}\r\nX-Lab-Caller: demo-nightly-batch\r\n"
        f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n\r\n"
    )
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(head.encode() + payload)
    reply = await reader.read()
    writer.close()
    return reply.decode()


def test_every_log_line_of_a_request_is_json_with_service_and_request_id(
    monkeypatch, quota_file, uvicorn_runs, capsys
):
    """Through uvicorn on a loopback port, because its access log is part of the contract."""
    monkeypatch.setenv("LAB_SERVICE_NAME", "demo-admission")
    # A zero-length step, so the system clock never waits.
    monkeypatch.setenv("LAB_FAKE_STEP_MS", "0")
    assert main() == 0
    [(app, kwargs)] = uvicorn_runs
    server = uvicorn.Server(uvicorn.Config(app, **{**kwargs, "port": 0}))

    async def scenario():
        async with asyncio.timeout(10):
            serving = asyncio.create_task(server.serve())
            while not server.started:
                await asyncio.sleep(0)
            port = server.servers[0].sockets[0].getsockname()[1]
            capsys.readouterr()  # uvicorn's startup lines belong to no request.
            replies = [
                await exchange(port, "POST", "/v1/generate", "req-generate", BATCH_BODY),
                await exchange(port, "POST", "/v1/generate", "req-forbidden", BODY),
                await exchange(port, "POST", "/v1/jobs", "req-job", BATCH_BODY),
                await exchange(port, "GET", "/readyz", "req-ready"),
            ]
            # The app logs a stream after its last byte, so wait for the handlers to end.
            while server.server_state.tasks:
                await asyncio.sleep(0)
            written = capsys.readouterr().err
            server.should_exit = True
            await serving
            return replies, written

    replies, written = asyncio.run(scenario())

    assert [reply.split()[1] for reply in replies] == ["200", "403", "202", "200"]
    records = [json.loads(line) for line in written.splitlines()]
    assert {record["service"] for record in records} == {"demo-admission"}
    assert sorted((record["request_id"], record["logger"]) for record in records) == [
        ("req-forbidden", "lab_serving.admission"),
        ("req-forbidden", "uvicorn.access"),
        ("req-generate", "lab_serving.admission"),
        ("req-generate", "uvicorn.access"),
        ("req-job", "lab_serving.jobs"),
        ("req-job", "uvicorn.access"),
        ("req-ready", "uvicorn.access"),
    ]


def test_the_metrics_page_has_exactly_the_contracts_families(clock):
    app = build(clock)
    assert generate(app).status_code == 200

    page = request(app, "GET", "/metrics").text

    families = set(re.findall(r"^# TYPE (\S+) ", page, re.MULTILINE))
    # prometheus_client writes when each counter and histogram was created under a TYPE line
    # of its own. Those belong to the family they describe.
    created = {
        "lab_admission_decisions_created",
        "lab_requests_created",
        "lab_ttft_seconds_created",
        "lab_tpot_seconds_created",
    }
    assert families - created == {
        "lab_admission_decisions_total",
        "lab_requests_total",
        "lab_ttft_seconds",
        "lab_tpot_seconds",
        "lab_inflight_tokens",
    }
