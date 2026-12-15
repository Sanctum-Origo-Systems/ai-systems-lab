import asyncio
import io
import json
import logging
import os

import httpx
import pytest
from fastapi import FastAPI
from lab_serving.admission import app as app_module
from lab_serving.admission.app import create_app
from lab_serving.admission.estimate import estimate_prompt_tokens, estimate_tokens
from lab_serving.admission.policy import (
    Decision,
    EngineMetricsPolicy,
    OffPolicy,
    TokenBudgetPolicy,
)
from lab_serving.backends.base import (
    BackendCapabilities,
    BackendError,
    BackendThrottled,
    GenerateRequest,
    StreamEvent,
    check_stream_contract,
)
from lab_serving.backends.fake import FakeBackend
from lab_serving.clock import VirtualClock
from lab_serving.settings import ServingSettings
from lab_serving.sim.engine import SimConfig
from labkit import request_id
from labkit.log import configure_logging
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry

START = 100.0
PROMPT = "fictitious zebra prompt"
OUTPUT = "fictitious walrus output"
REASON = "fictitious-internal-reason"
MAX_TOKENS = 8
BODY = {"prompt": PROMPT, "max_tokens": MAX_TOKENS}
# 23 bytes of prompt are ceil(23 / 4) = 6 tokens, plus 8 of output.
COST = 14
JSON = {"content-type": "application/json"}

USAGE = StreamEvent(kind="usage", prompt_tokens=6, output_tokens=2)
DONE = StreamEvent(kind="done", finish_reason="stop")
HANG = object()


def token(text=OUTPUT):
    return StreamEvent(kind="token", text=text)


class ScriptedBackend:
    """Plays a script: a number sleeps, HANG waits forever, an exception is raised,
    a callable is called and an event is yielded."""

    name = "scripted"
    capabilities = BackendCapabilities(
        engine_metrics=False, prefix_caching=False, max_context_tokens=8192
    )

    def __init__(self, clock, *script, health=True):
        self._clock = clock
        self._script = script
        self._health = health

    async def stream(self, request):
        for step in self._script:
            if step is HANG:
                await asyncio.Event().wait()
            elif isinstance(step, int | float):
                await self._clock.sleep(step)
            elif isinstance(step, Exception):
                raise step
            elif isinstance(step, StreamEvent):
                yield step
            else:
                step()

    async def engine_metrics(self):
        return None

    async def health(self):
        if isinstance(self._health, Exception):
            raise self._health
        return self._health


class StubPolicy:
    """Gives one fixed answer, or raises it, and records every call."""

    inflight_tokens = 0

    def __init__(self, answer):
        self._answer = answer
        self.decided = []
        self.bound_ids = []
        self.released = []

    async def decide(self, request):
        self.decided.append(request)
        self.bound_ids.append(request_id.current())
        if isinstance(self._answer, Exception):
            raise self._answer
        return self._answer

    def on_first_token(self, request):
        pass

    def release(self, request):
        self.released.append(request)


def fake_backend(clock, max_num_seqs=8):
    return FakeBackend(
        SimConfig(
            kv_bytes_per_token=1,
            kv_budget_bytes=16 * 1024,
            block_size=16,
            max_num_seqs=max_num_seqs,
        ),
        clock,
        step_seconds=0.5,
    )


class Lab:
    """One app on its own clock and registry, over the fake backend unless told otherwise."""

    def __init__(self, *script, policy=None, backend=None, **settings):
        self.clock = VirtualClock(start=START)
        if backend is None:
            backend = ScriptedBackend(self.clock, *script) if script else fake_backend(self.clock)
        self.backend = backend
        self.policy = policy or TokenBudgetPolicy(1000, 4, self.clock, retry_after_s=1)
        self.registry = CollectorRegistry()
        self.app = create_app(
            ServingSettings(**settings), self.backend, self.policy, self.clock, self.registry
        )

    def request(self, method, path, **kwargs):
        async def main():
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await asyncio.wait_for(client.request(method, path, **kwargs), 5)

        return asyncio.run(main())

    def get(self, path):
        return self.request("GET", path)

    def generate(self, body=BODY, **kwargs):
        return self.request("POST", "/v1/generate", json=body, **kwargs)

    async def drive(self, receive_after_body):
        """Call the ASGI app with BODY. receive_after_body() gives what follows the body."""
        body = json.dumps(BODY).encode()
        requests = iter([{"type": "http.request", "body": body, "more_body": False}])
        messages = []

        async def receive():
            if (message := next(requests, None)) is not None:
                return message
            return await receive_after_body()

        async def send(message):
            messages.append(message)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/generate",
            "raw_path": b"/v1/generate",
            "root_path": "",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
            "client": ("127.0.0.1", 50000),
            "server": ("test", 80),
        }
        await asyncio.wait_for(self.app(scope, receive, send), 5)
        return messages

    def generate_then_disconnect(self, after):
        async def disconnect():
            await self.clock.sleep(after)
            return {"type": "http.disconnect"}

        return asyncio.run(self.drive(disconnect))

    def counts(self, name, label):
        return {
            sample.labels[label]: sample.value
            for family in self.registry.collect()
            for sample in family.samples
            if sample.name == name
        }

    @property
    def decisions(self):
        return self.counts("lab_admission_decisions_total", "decision")

    @property
    def statuses(self):
        return self.counts("lab_requests_total", "status")

    @property
    def gauge(self):
        return self.registry.get_sample_value("lab_inflight_tokens")

    def assert_nothing_in_flight(self):
        assert self.gauge == 0
        assert self.policy.inflight_tokens == 0
        assert self.policy.inflight_count == 0


def events(reply):
    *chunks, rest = reply.text.split("\n\n")
    assert rest == ""
    assert all(chunk.startswith("data: ") for chunk in chunks)
    payloads = [json.loads(chunk.removeprefix("data: ")) for chunk in chunks]
    return [StreamEvent(kind=payload.pop("type"), **payload) for payload in payloads]


@pytest.fixture(autouse=True)
def no_lab_variables(monkeypatch):
    """ServingSettings reads LAB_*; each test passes the settings it needs instead."""
    for name in list(os.environ):
        if name.startswith("LAB_"):
            monkeypatch.delenv(name)


@pytest.fixture
def log_stream():
    """Every record of the test at DEBUG, formatted as JSON by labkit's own handler."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    stream = io.StringIO()
    configure_logging("demo-service", level="DEBUG", stream=stream)
    yield stream
    for handler in list(root.handlers):
        if handler not in handlers:
            root.removeHandler(handler)
    root.setLevel(level)


def app_records(log_stream):
    records = [json.loads(line) for line in log_stream.getvalue().splitlines()]
    return [record for record in records if record["logger"] == "lab_serving.admission"]


# --- admitted ---


def test_an_admitted_request_streams_the_backends_events():
    reply = Lab().generate()

    assert reply.status_code == 200
    assert reply.headers["content-type"].split(";")[0] == "text/event-stream"
    assert reply.headers["cache-control"] == "no-store"
    streamed = events(reply)
    check_stream_contract(streamed)
    assert streamed == [
        *(token(f" tok{n}") for n in range(MAX_TOKENS)),
        StreamEvent(kind="usage", prompt_tokens=6, output_tokens=MAX_TOKENS),
        StreamEvent(kind="done", finish_reason="length"),
    ]


def test_the_policy_sees_the_request_the_client_described():
    policy = StubPolicy(Decision(admit=True))
    lab = Lab(policy=policy)

    reply = lab.generate({**BODY, "caller": "someone", "deadline": 5}, headers={})
    batch = lab.generate({**BODY, "priority": "batch"}, headers={"X-Request-ID": "req-777"})

    assert reply.status_code == batch.status_code == 200
    first, second = policy.decided
    # Unknown fields are ignored, so caller and deadline keep their defaults.
    assert first == GenerateRequest(
        request_id=policy.bound_ids[0],
        prompt=PROMPT,
        max_tokens=MAX_TOKENS,
        prompt_tokens=estimate_prompt_tokens(PROMPT),
        priority="interactive",
        caller="anonymous",
        deadline=None,
    )
    assert first.request_id == reply.headers["x-request-id"]
    assert (second.request_id, second.priority) == ("req-777", "batch")
    assert policy.bound_ids[1] == "req-777"
    assert policy.released == policy.decided


@pytest.mark.parametrize("max_tokens", [1, 4096])
def test_max_tokens_bounds_are_inclusive(max_tokens):
    policy = StubPolicy(Decision(admit=False))
    assert Lab(policy=policy).generate({**BODY, "max_tokens": max_tokens}).status_code == 503
    assert policy.decided[0].max_tokens == max_tokens


def test_a_one_character_prompt_is_valid():
    policy = StubPolicy(Decision(admit=False))
    assert Lab(policy=policy).generate({**BODY, "prompt": "z"}).status_code == 503
    assert policy.decided[0].prompt == "z"


@pytest.mark.parametrize(
    "content_type",
    ["application/json; charset=utf-8", "Application/JSON", "application/problem+json"],
)
def test_json_content_types_are_accepted(content_type):
    reply = Lab().request(
        "POST",
        "/v1/generate",
        content=json.dumps(BODY),
        headers={"content-type": content_type},
    )
    assert reply.status_code == 200


# --- rejected ---


def test_a_saturated_engine_rejects_with_503_and_retry_after():
    clock = VirtualClock(start=START)
    backend = fake_backend(clock, max_num_seqs=1)
    for n in range(2):
        backend.sim.add(f"queued-{n}", prompt_tokens=4, max_tokens=4)
    policy = EngineMetricsPolicy(
        backend, max_num_seqs=1, max_waiting=2, max_kv_usage=1.0, retry_after_s=3
    )

    reply = Lab(backend=backend, policy=policy).generate()

    assert reply.status_code == 503
    assert reply.headers["retry-after"] == "3"
    assert reply.json() == {"error": "over_capacity"}


@pytest.mark.parametrize(
    ("decision", "status", "retry_after"),
    [
        (Decision(admit=False, status=503, retry_after_s=7), 503, "7"),
        (Decision(admit=False, status=None, retry_after_s=None), 503, "1"),
        (Decision(admit=False, status=503, retry_after_s=0), 503, "0"),
        (Decision(admit=False, status=429, retry_after_s=2), 429, "2"),
    ],
)
def test_the_decision_sets_the_status_and_retry_after(decision, status, retry_after):
    policy = StubPolicy(decision)
    lab = Lab(policy=policy)

    reply = lab.generate()

    assert (reply.status_code, reply.headers["retry-after"]) == (status, retry_after)
    assert reply.json() == {"error": "over_capacity"}
    assert policy.released == []
    assert lab.decisions == {"rejected": 1}
    assert lab.statuses == {"rejected_capacity": 1}
    assert lab.gauge == 0


def test_a_rejections_reason_is_logged_but_not_sent(log_stream):
    reply = Lab(policy=StubPolicy(Decision(admit=False, status=503, reason=REASON))).generate()

    assert reply.status_code == 503
    assert REASON not in reply.text
    assert REASON not in str(reply.headers.raw)
    [record] = app_records(log_stream)
    assert (record["status"], record["reason"]) == ("rejected_capacity", REASON)
    assert record["output_tokens"] == 0


# --- invalid ---


def without(field):
    return {name: value for name, value in BODY.items() if name != field}


INVALID_FIELDS = [
    ({**BODY, "max_tokens": 0}, ["max_tokens"]),
    ({**BODY, "max_tokens": 4097}, ["max_tokens"]),
    ({**BODY, "max_tokens": "16"}, ["max_tokens"]),
    ({**BODY, "max_tokens": True}, ["max_tokens"]),
    ({**BODY, "max_tokens": 16.0}, ["max_tokens"]),
    ({**BODY, "max_tokens": None}, ["max_tokens"]),
    (without("max_tokens"), ["max_tokens"]),
    ({**BODY, "priority": PROMPT}, ["priority"]),
    ({**BODY, "priority": None}, ["priority"]),
    ({**BODY, "priority": "\ud800"}, ["priority"]),
    ({**BODY, "prompt": ""}, ["prompt"]),
    ({**BODY, "prompt": [PROMPT]}, ["prompt"]),
    ({**BODY, "prompt": f"{PROMPT}\ud800"}, ["prompt"]),
    (without("prompt"), ["prompt"]),
    ({"priority": "urgent", PROMPT: 1}, ["max_tokens", "priority", "prompt"]),
    ([BODY], []),
    (PROMPT, []),
    (None, []),
]
VALID = json.dumps(BODY).encode()
UNPARSEABLE = [
    (VALID[:-1], JSON),
    (b"", JSON),
    (VALID.replace(b"zebra", b"\xff\xfe"), JSON),
    (json.dumps(BODY).encode("utf-16"), JSON),
    (VALID[:-1] + b', "extra": NaN}', JSON),
    (b"[" * 100_000, JSON),
    (VALID, {"content-type": "text/plain"}),
    (VALID, {"content-type": "application/jsonl"}),
    (VALID, {}),
]


@pytest.mark.parametrize(
    ("content", "headers", "fields"),
    [(json.dumps(body).encode(), JSON, fields) for body, fields in INVALID_FIELDS]
    + [(content, headers, []) for content, headers in UNPARSEABLE],
)
def test_an_invalid_body_names_its_fields_and_touches_nothing(content, headers, fields, log_stream):
    policy = StubPolicy(Decision(admit=True))
    lab = Lab(policy=policy)
    before = lab.get("/metrics").text

    reply = lab.request("POST", "/v1/generate", content=content, headers=headers)

    assert reply.status_code == 422
    assert reply.json() == {"error": "invalid_request", "fields": fields}
    assert "fictitious" not in reply.text
    assert policy.decided == []
    assert lab.get("/metrics").text == before
    assert "fictitious" not in log_stream.getvalue()


def test_a_client_that_leaves_while_sending_its_body_never_reaches_the_policy():
    policy = StubPolicy(Decision(admit=True))
    lab = Lab(policy=policy)

    async def main():
        async def receive():
            return {"type": "http.disconnect"}

        sent = []

        async def send(message):
            sent.append(message)

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/v1/generate",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
        }
        await lab.app(scope, receive, send)
        return sent

    assert asyncio.run(main())[0]["status"] == 422
    assert policy.decided == []


# --- failures before the stream ---


def test_a_policy_that_raises_gives_a_500_and_releases_nothing(log_stream):
    policy = StubPolicy(RuntimeError(f"cannot decide {PROMPT}"))
    lab = Lab(policy=policy)

    reply = lab.generate()

    assert reply.status_code == 500
    assert reply.json() == {"error": "internal"}
    assert policy.released == []
    assert lab.statuses == {"error": 1}
    assert lab.decisions == {}
    assert lab.gauge == 0
    [record] = app_records(log_stream)
    assert (record["status"], record["error_type"]) == ("error", "RuntimeError")
    assert record["output_tokens"] == 0
    assert PROMPT not in log_stream.getvalue()


@pytest.mark.parametrize("broken", ["estimate_tokens", "AdmittedStreamResponse"])
def test_a_failure_after_admission_returns_the_reservation(monkeypatch, log_stream, broken):
    def fail(*args):
        raise RuntimeError(f"cannot serve {PROMPT}")

    monkeypatch.setattr(app_module, broken, fail)
    lab = Lab()

    reply = lab.generate()

    assert reply.status_code == 500
    assert reply.json() == {"error": "internal"}
    lab.assert_nothing_in_flight()
    assert lab.statuses == {"error": 1}
    [record] = app_records(log_stream)
    assert (record["status"], record["error_type"]) == ("error", "RuntimeError")
    assert PROMPT not in log_stream.getvalue()


def cancelled_request(lab):
    async def main():
        task = asyncio.create_task(lab.drive(asyncio.Event().wait))
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())


def assert_counted_as_one_cancellation(lab, log_stream):
    lab.assert_nothing_in_flight()
    assert lab.decisions == {"admitted": 1}
    assert lab.statuses == {"cancelled": 1}
    [record] = app_records(log_stream)
    assert record["status"] == "cancelled"
    assert "error_type" not in record


def test_a_cancellation_between_decide_and_the_response_returns_the_reservation(log_stream):
    class CancelledOnceAdmitted(TokenBudgetPolicy):
        async def decide(self, request):
            decision = await super().decide(request)
            # Delivered at the task's next suspension, after decide() has returned.
            # wait_for runs the app in this task, so this is the handler's own task.
            asyncio.current_task().cancel()
            return decision

    lab = Lab(policy=CancelledOnceAdmitted(1000, 4, VirtualClock(start=START), retry_after_s=1))

    cancelled_request(lab)

    assert_counted_as_one_cancellation(lab, log_stream)
    snapshot = lab.backend.sim.snapshot()
    assert (snapshot.running, snapshot.waiting) == (0, 0)


def test_a_cancellation_while_the_response_is_built_returns_the_reservation(
    monkeypatch, log_stream
):
    def cancelled(*args):
        raise asyncio.CancelledError

    monkeypatch.setattr(app_module, "AdmittedStreamResponse", cancelled)
    lab = Lab()

    cancelled_request(lab)

    assert_counted_as_one_cancellation(lab, log_stream)


# --- streaming outcomes ---


@pytest.mark.parametrize(
    ("ending", "status", "error_type"),
    [
        ([USAGE, DONE], "ok", None),
        ([BackendError("down")], "error", "BackendError"),
        ([BackendThrottled()], "error", "BackendThrottled"),
        ([HANG], "cancelled", None),
    ],
)
def test_tokens_are_in_flight_only_while_the_request_streams(
    ending, status, error_type, log_stream
):
    seen = []
    lab = Lab(1, token(), lambda: seen.append((lab.gauge, lab.policy.inflight_tokens)), *ending)

    if status == "cancelled":
        lab.generate_then_disconnect(after=5)
    else:
        lab.generate()

    request = GenerateRequest("r1", PROMPT, MAX_TOKENS, prompt_tokens=6)
    assert estimate_tokens(request) == COST
    assert seen == [(COST, COST)]
    lab.assert_nothing_in_flight()
    assert lab.decisions == {"admitted": 1}
    assert lab.statuses == {status: 1}
    [record] = app_records(log_stream)
    assert (record["status"], record["output_tokens"]) == (status, 1)
    assert record.get("error_type") == error_type


def test_ttft_and_tpot_match_the_streams_timing():
    # Tokens at 2.0, 2.25, 2.5 and 3.5 s: TTFT 2.0, TPOT (3.5 - 2.0) / 3 = 0.5.
    lab = Lab(2.0, token(), 0.25, token(), 0.25, token(), 1.0, token(), 9, USAGE, DONE)

    lab.generate()
    lab.generate()

    page = lab.get("/metrics").text.splitlines()
    assert 'lab_ttft_seconds_count{backend="scripted"} 2.0' in page
    assert 'lab_ttft_seconds_sum{backend="scripted"} 4.0' in page
    assert 'lab_tpot_seconds_count{backend="scripted"} 2.0' in page
    assert 'lab_tpot_seconds_sum{backend="scripted"} 1.0' in page


def test_ttft_includes_the_time_spent_receiving_the_body():
    lab = Lab(2.0, token(), USAGE, DONE)

    async def slow_upload():
        await lab.clock.sleep(3.0)
        yield json.dumps(BODY).encode()

    lab.request("POST", "/v1/generate", content=slow_upload(), headers=JSON)

    page = lab.get("/metrics").text.splitlines()
    assert 'lab_ttft_seconds_sum{backend="scripted"} 5.0' in page


# --- logging ---


LEAKY = f"{PROMPT} {OUTPUT}"


@pytest.mark.parametrize(
    ("script", "policy", "body", "status"),
    [
        ([token(), USAGE, DONE], OffPolicy(), BODY, "ok"),
        ([token()], StubPolicy(Decision(admit=False)), BODY, "rejected_capacity"),
        ([token(), BackendError(LEAKY)], OffPolicy(), BODY, "error"),
        ([token()], StubPolicy(RuntimeError(LEAKY)), BODY, "error"),
        ([token()], OffPolicy(), {**BODY, "max_tokens": 0}, None),
    ],
    ids=["ok", "rejected", "backend-failed", "policy-failed", "invalid"],
)
def test_neither_prompt_nor_output_is_logged_by_default(script, policy, body, status, log_stream):
    Lab(*script, policy=policy).generate(body)

    expected = [] if status is None else [status]
    assert [record["status"] for record in app_records(log_stream)] == expected
    assert PROMPT not in log_stream.getvalue()
    assert OUTPUT not in log_stream.getvalue()


@pytest.mark.parametrize("policy", [OffPolicy(), StubPolicy(Decision(admit=False))])
def test_log_payloads_adds_the_prompt_but_never_the_output(policy, log_stream):
    Lab(token(), USAGE, DONE, policy=policy, log_payloads=True).generate()

    [record] = app_records(log_stream)
    assert record["prompt"] == PROMPT
    assert OUTPUT not in log_stream.getvalue()


@pytest.mark.parametrize(
    "policy",
    [OffPolicy(), StubPolicy(Decision(admit=False)), StubPolicy(RuntimeError())],
    ids=["admitted", "rejected", "failed"],
)
def test_each_record_carries_its_requests_id(policy, log_stream):
    lab = Lab(token(), USAGE, DONE, policy=policy)

    for name in ("req-1", "req-2"):
        assert lab.generate(headers={"X-Request-ID": name}).headers["x-request-id"] == name

    assert [record["request_id"] for record in app_records(log_stream)] == ["req-1", "req-2"]


# --- health and metrics ---


def test_healthz_is_ok_even_when_the_backend_is_not():
    clock = VirtualClock(start=START)
    reply = Lab(backend=ScriptedBackend(clock, health=False)).get("/healthz")
    assert (reply.status_code, reply.json()) == (200, {"status": "ok"})


def test_readyz_is_ok_over_a_healthy_backend():
    reply = Lab().get("/readyz")
    assert (reply.status_code, reply.json()) == (200, {"status": "ok"})


@pytest.mark.parametrize("health", [False, BackendError("fictitious detail")])
def test_readyz_is_503_when_the_backend_is_unhealthy_or_raises(health):
    clock = VirtualClock(start=START)
    reply = Lab(backend=ScriptedBackend(clock, health=health)).get("/readyz")
    assert (reply.status_code, reply.json()) == (503, {"status": "unavailable"})


def test_metrics_count_each_request_once():
    clock = VirtualClock(start=START)
    # Room for one request of COST tokens, but not for one with 100 output tokens.
    lab = Lab(policy=TokenBudgetPolicy(50, 4, clock, retry_after_s=1))

    assert lab.generate().status_code == 200
    assert lab.generate({**BODY, "max_tokens": 100}).status_code == 503

    reply = lab.get("/metrics")
    assert reply.status_code == 200
    assert reply.headers["content-type"] == CONTENT_TYPE_LATEST
    page = reply.text.splitlines()
    assert 'lab_admission_decisions_total{decision="admitted"} 1.0' in page
    assert 'lab_admission_decisions_total{decision="rejected"} 1.0' in page
    assert 'lab_requests_total{status="ok"} 1.0' in page
    assert 'lab_requests_total{status="rejected_capacity"} 1.0' in page
    assert "lab_inflight_tokens 0.0" in page


def test_client_values_never_become_labels():
    lab = Lab()
    lab.generate({**BODY, "priority": "batch"}, headers={"X-Request-ID": "req-777"})
    page = lab.get("/metrics").text
    assert "req-777" not in page
    assert "batch" not in page


def test_two_apps_in_one_process_have_separate_metrics():
    one, two = Lab(), Lab()
    before = two.get("/metrics").text

    assert one.generate().status_code == 200

    assert two.get("/metrics").text == before
    assert one.get("/metrics").text != before


# --- construction ---


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_schema_and_docs_pages_are_off(path):
    app = Lab().app
    assert isinstance(app, FastAPI)
    assert (app.docs_url, app.redoc_url, app.openapi_url) == (None, None, None)
    assert Lab().get(path).status_code == 404


class RecordingEnviron(dict):
    def __init__(self, *args):
        super().__init__(*args)
        self.read = set()

    def __getitem__(self, name):
        self.read.add(name)
        return super().__getitem__(name)

    def __contains__(self, name):
        self.read.add(name)
        return super().__contains__(name)

    def get(self, name, default=None):
        self.read.add(name)
        return super().get(name, default)


def test_create_app_takes_no_configuration_from_the_environment(monkeypatch):
    settings = ServingSettings()
    clock = VirtualClock(start=START)
    environ = RecordingEnviron(
        # OTEL_SDK_DISABLED keeps FastAPI from installing exporters if this ever fails.
        {"FASTAPI_OTEL_AUTO_CONFIGURE": "true", "OTEL_SDK_DISABLED": "true"}
    )
    monkeypatch.setattr(os, "environ", environ)

    app = create_app(settings, fake_backend(clock), OffPolicy(), clock, CollectorRegistry())

    async def start_up():
        messages = iter([{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}])

        async def receive():
            return next(messages)

        async def send(message):
            pass

        await app({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send)

    asyncio.run(start_up())
    # FastAPI's constructor looks at these two itself. create_app overrides the first, so
    # start-up doesn't go on to read the OTEL_* exporter variables. The second only names
    # the HTTP methods that telemetry recognizes.
    assert {name for name in environ.read if not name.startswith("PYTHON")} <= {
        "FASTAPI_OTEL_AUTO_CONFIGURE",
        "OTEL_INSTRUMENTATION_HTTP_KNOWN_METHODS",
    }
