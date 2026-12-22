"""The spans of a /v1/generate request: admission.request and its three children.

The provider is always passed in through tracer and never global. The exporters are in memory,
so nothing needs a collector. Requests go over the ASGI app on a VirtualClock.
"""

import asyncio
import json
import logging
import os
import signal
import threading
import time

import httpx
import pytest
import uvicorn
from lab_serving.admission import __main__ as admission_main
from lab_serving.admission import app as app_module
from lab_serving.admission.app import create_app
from lab_serving.admission.dispatch import Dispatcher
from lab_serving.admission.fairness import FairScheduler
from lab_serving.admission.policy import Decision, TokenBudgetPolicy
from lab_serving.admission.quotas import Quota, QuotaBook
from lab_serving.backends.base import (
    BackendError,
    BackendThrottled,
    GenerateRequest,
    StreamEvent,
)
from lab_serving.backends.fake import FakeBackend
from lab_serving.clock import VirtualClock
from lab_serving.jobs.api import Jobs
from lab_serving.jobs.store import JobStore
from lab_serving.settings import ServingSettings
from lab_serving.sim.engine import SimConfig
from labkit import log, tracing
from labkit.objectstore import InMemoryObjectStore
from labkit.queue import InMemoryQueue
from labkit.tracing import TraceIdFilter, shutdown_tracing
from opentelemetry import trace
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SimpleSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from prometheus_client import CollectorRegistry

pytestmark = pytest.mark.anyio

START = 1_700_000_000.0
PROMPT = "fictitious zebra prompt"
# 23 bytes of prompt are ceil(23 / 4) = 6 tokens.
PROMPT_TOKENS = 6
GENERATED = "fictitious generated walrus"
CALLER = "fictitious-caller-heron"
REQUEST_ID = "req-fictitious-otter"
LEAK = "fictitious secret detail"
SECRETS = (PROMPT, GENERATED, CALLER, REQUEST_ID, LEAK)
CLIENT_TRACE_ID = "0af7651916cd43dd8448eb211c80319c"
TRACEPARENT = {"traceparent": f"00-{CLIENT_TRACE_ID}-b7ad6b7169203331-01"}

TOKEN = StreamEvent(kind="token", text=GENERATED)
USAGE = StreamEvent(kind="usage", prompt_tokens=6, output_tokens=7)
DONE = StreamEvent(kind="done", finish_reason="stop")

UNSET = (StatusCode.UNSET, None)
RAISED = (StatusCode.ERROR, "RuntimeError")
ADMITTED = ({"lab.admitted": True}, UNSET)
WAITED = ({}, UNSET)


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    for name in list(os.environ):
        if name.startswith(("LAB_", "AWS_", "OTEL_")):
            monkeypatch.delenv(name)
    monkeypatch.setattr(log, "_handler_filters", [])


async def wait_forever():
    await asyncio.Event().wait()


async def replace_the_cancellation():
    """As a backend does whose cleanup fails while it is cancelled."""
    try:
        await wait_forever()
    finally:
        raise BackendError(LEAK)


class ScriptedBackend:
    """Plays its script: events are yielded, exceptions raised and functions awaited."""

    name = "scripted"

    def __init__(self, *script):
        self.script = script
        self.requests = []
        self.closed_at = None

    async def stream(self, request):
        self.requests.append(request)
        try:
            for step in self.script:
                if isinstance(step, Exception):
                    raise step
                if callable(step):
                    await step()
                else:
                    yield step
        finally:
            self.closed_at = time.time_ns()

    async def health(self):
        return True


class RefusingBackend(ScriptedBackend):
    """Raises from stream() itself, before there is an iterator."""

    def stream(self, request):
        raise self.script[0]


class StubPolicy:
    """Returns its answer, raises it, or awaits it."""

    inflight_tokens = 0

    def __init__(self, answer):
        self._answer = answer

    async def decide(self, request):
        if isinstance(self._answer, Exception):
            raise self._answer
        if callable(self._answer):
            await self._answer()
        return self._answer

    def on_first_token(self, request):
        pass

    def release(self, request):
        pass


class Counter(SpanProcessor):
    """Counts how often each span starts and ends."""

    def __init__(self):
        self.started = []
        self.ended = []

    def on_start(self, span, parent_context=None):
        self.started.append(span.context.span_id)

    def on_end(self, span):
        self.ended.append(span.context.span_id)


def status_of(span):
    return span.status.status_code, span.status.description


class Lab:
    """One app with a single dispatch slot on a virtual clock, traced into memory."""

    def __init__(
        self, *script, backend=None, policy=None, quotas=None, clock=None, tracer="in memory"
    ):
        self.clock = clock or VirtualClock(start=START)
        self.backend = backend or ScriptedBackend(*script)
        self.dispatcher = Dispatcher(FairScheduler(), 1)
        self.registry = CollectorRegistry()
        self.exporter = InMemorySpanExporter()
        self.counter = Counter()
        self.provider = TracerProvider(shutdown_on_exit=False)
        self.provider.add_span_processor(self.counter)
        self.provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.sent = []
        self.before_send = None
        self.app = create_app(
            ServingSettings(max_request_bytes=4096),
            self.backend,
            policy or TokenBudgetPolicy(1000, 4, self.clock, retry_after_s=1),
            self.clock,
            self.registry,
            quotas=QuotaBook(quotas, {}, self.clock) if quotas else None,
            dispatcher=self.dispatcher,
            jobs=Jobs(JobStore(InMemoryObjectStore()), InMemoryQueue(clock=self.clock.now)),
            tracer=self.provider.get_tracer("test") if tracer == "in memory" else tracer,
        )

    async def call(
        self,
        *,
        method="POST",
        path="/v1/generate",
        query=b"",
        deadline=None,
        leaves_after=None,
        upload=None,
        headers=None,
        **body,
    ):
        """Send one request to the ASGI app and return the HTTP status it got."""
        content = json.dumps({"prompt": PROMPT, "max_tokens": 8, **body}).encode()
        uploads = iter([{"type": "http.request", "body": content, "more_body": False}])
        headers = {
            "content-type": "application/json",
            "x-request-id": REQUEST_ID,
            "x-lab-caller": CALLER,
            **(headers or {}),
        }
        if deadline is not None:
            headers["x-lab-deadline"] = deadline

        async def receive():
            if (message := next(uploads, None)) is not None:
                if upload is not None:
                    upload()
                return message
            if leaves_after is None:
                await wait_forever()
            await self.clock.sleep(leaves_after)
            return {"type": "http.disconnect"}

        async def send(message):
            if self.before_send is not None:
                self.before_send(len(self.sent))
            self.sent.append((message, time.time_ns()))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "root_path": "",
            "query_string": query,
            "headers": [(name.encode(), value.encode()) for name, value in headers.items()],
            "client": ("127.0.0.1", 50000),
            "server": ("test", 80),
        }
        first = len(self.sent)
        # The timeout only stops a broken test from hanging. Nothing waits for it.
        await asyncio.wait_for(self.app(scope, receive, send), 5)
        return self.sent[first][0]["status"]

    async def occupy_the_slot(self):
        request = GenerateRequest(request_id="other", prompt="x", max_tokens=1, prompt_tokens=1)
        await self.dispatcher.acquire(request)

    @property
    def statuses(self):
        """lab_requests_total by status."""
        return {
            sample.labels["status"]: sample.value
            for family in self.registry.collect()
            for sample in family.samples
            if sample.name == "lab_requests_total"
        }

    def spans(self):
        """The finished spans by name. Each started span ended exactly once."""
        assert sorted(self.counter.started) == sorted(self.counter.ended)
        finished = self.exporter.get_finished_spans()
        by_name = {span.name: span for span in finished}
        assert len(by_name) == len(finished)
        for span in finished:
            if span.name in ("admission.request", "jobs.submit"):
                assert span.parent is None
            else:
                assert span.parent.span_id == by_name["admission.request"].context.span_id
                assert span.context.trace_id == by_name["admission.request"].context.trace_id
        return by_name

    def described(self):
        """Each finished span's attributes and status, by name."""
        return {
            name: (dict(span.attributes), status_of(span)) for name, span in self.spans().items()
        }


@pytest.fixture
def make_lab(caplog):
    yield Lab
    # The SDK only warns about a second end() or an attribute it can't hold.
    records = caplog.get_records("call")
    assert [r.getMessage() for r in records if r.name.startswith("opentelemetry")] == []


def request_attributes(status=None, output_tokens=0, *, backend="scripted", priority="interactive"):
    attributes = {
        "lab.backend": backend,
        "lab.priority": priority,
        "lab.prompt_tokens": PROMPT_TOKENS,
    }
    if status is not None:
        attributes |= {"lab.status": status, "lab.output_tokens": output_tokens}
    return attributes


def stream(output_tokens, backend="scripted"):
    return {"lab.backend": backend, "lab.output_tokens": output_tokens}


def finished_records(caplog):
    return [r for r in caplog.records if r.getMessage() == "request finished"]


# --- a whole request ---


async def test_a_streamed_request_gives_four_spans(make_lab, caplog):
    caplog.set_level(logging.INFO)
    config = SimConfig(kv_bytes_per_token=1, kv_budget_bytes=1024)
    clock = VirtualClock(start=START)
    lab = make_lab(backend=FakeBackend(config, clock, step_seconds=1.0), clock=clock)

    # An enclosing span is never the parent: a request has a trace of its own.
    other = TracerProvider(shutdown_on_exit=False).get_tracer("other")
    with other.start_as_current_span("enclosing"):
        assert await lab.call(max_tokens=3, priority="batch", headers=TRACEPARENT) == 200

    assert lab.described() == {
        "admission.request": (
            request_attributes("ok", 3, backend="fake", priority="batch"),
            UNSET,
        ),
        "admission.decide": ADMITTED,
        "admission.queue_wait": WAITED,
        "backend.stream": (stream(3, backend="fake"), UNSET),
    }
    spans = lab.spans()
    [event] = spans.pop("backend.stream").events
    assert event.name == "first_token"
    assert not event.attributes
    assert all(span.events == () for span in spans.values())
    # The client's traceparent doesn't decide the trace.
    trace_id = spans["admission.request"].context.trace_id
    assert trace.format_trace_id(trace_id) != CLIENT_TRACE_ID
    assert lab.statuses == {"ok": 1}
    assert [record.status for record in finished_records(caplog)] == ["ok"]


async def test_the_spans_follow_each_other_within_the_request(make_lab):
    lab = make_lab(TOKEN, USAGE, DONE)
    times = [time.time_ns()]
    assert await lab.call(upload=lambda: times.append(time.time_ns())) == 200

    spans = lab.spans()
    request, decide = spans["admission.request"], spans["admission.decide"]
    wait, generate = spans["admission.queue_wait"], spans["backend.stream"]
    # It starts before the body has arrived, though it is created only after that.
    assert times[0] < request.start_time < times[1] < decide.start_time
    assert decide.end_time <= wait.start_time <= wait.end_time <= generate.start_time
    assert lab.backend.closed_at <= generate.end_time <= request.end_time
    # The request ends after its last message.
    assert lab.sent[-1][1] <= request.end_time


# --- requests that don't stream ---


async def test_a_rejected_request_has_no_spans_after_the_decision(make_lab):
    decision = Decision(admit=False, status=503, reason=LEAK, retry_after_s=1)
    lab = make_lab(policy=StubPolicy(decision))
    assert await lab.call() == 503
    assert lab.described() == {
        "admission.request": (request_attributes("rejected_capacity"), UNSET),
        "admission.decide": ({"lab.admitted": False}, UNSET),
    }
    assert lab.statuses == {"rejected_capacity": 1}


async def test_a_request_over_its_quota_has_no_child_spans(make_lab):
    # The request needs 6 + 8 tokens.
    quota = Quota(tokens_per_minute=10, max_concurrency=1, max_priority="interactive")
    lab = make_lab(quotas=quota)
    assert await lab.call() == 429
    assert lab.described() == {"admission.request": (request_attributes("rejected_quota"), UNSET)}
    assert lab.statuses == {"rejected_quota": 1}


async def test_a_request_past_its_deadline_has_no_child_spans(make_lab):
    lab = make_lab()
    assert await lab.call(deadline="1700000000") == 504
    expected = request_attributes("deadline_exceeded")
    assert lab.described() == {"admission.request": (expected, UNSET)}
    assert lab.statuses == {"deadline_exceeded": 1}


async def test_a_policy_that_raises(make_lab):
    lab = make_lab(policy=StubPolicy(RuntimeError(LEAK)))
    assert await lab.call() == 500
    assert lab.described() == {
        "admission.request": (request_attributes("error"), RAISED),
        "admission.decide": ({}, RAISED),
    }
    assert lab.statuses == {"error": 1}


async def test_a_response_that_cannot_be_built(make_lab, monkeypatch):
    def fail(*args):
        raise RuntimeError(LEAK)

    monkeypatch.setattr(app_module, "AdmittedStreamResponse", fail)
    lab = make_lab()
    assert await lab.call() == 500
    assert lab.described() == {
        "admission.request": (request_attributes("error"), RAISED),
        "admission.decide": ADMITTED,
    }


async def test_a_request_that_is_not_valid_and_the_other_routes_give_no_span(make_lab):
    lab = make_lab()
    assert await lab.call(deadline="soon") == 400
    assert await lab.call(prompt="x" * 5000) == 413
    assert await lab.call(max_tokens=0) == 422
    for path in ("/healthz", "/readyz", "/metrics"):
        assert await lab.call(method="GET", path=path) == 200
    assert await lab.call(method="GET", path=f"/v1/jobs/{1:032x}") == 404
    assert lab.counter.started == []


async def test_the_app_gives_the_job_routes_its_tracer(make_lab):
    lab = make_lab()
    assert await lab.call(path="/v1/jobs") == 202
    assert list(lab.spans()) == ["jobs.submit"]


# --- clients that leave, deadlines and cancellations ---

ENDINGS = {
    "the client leaves": ({"leaves_after": 5}, "cancelled"),
    "the deadline passes": ({"deadline": "1700000005"}, "deadline_exceeded"),
}


@pytest.mark.parametrize(("kwargs", "status"), ENDINGS.values(), ids=ENDINGS.keys())
async def test_a_request_that_ends_while_it_is_queued(make_lab, kwargs, status):
    lab = make_lab(TOKEN, USAGE, DONE)
    await lab.occupy_the_slot()
    assert await lab.call(**kwargs) == 200
    assert lab.described() == {
        "admission.request": (request_attributes(status), UNSET),
        "admission.decide": ADMITTED,
        "admission.queue_wait": WAITED,
    }
    assert lab.statuses == {status: 1}
    assert lab.backend.requests == []


@pytest.mark.parametrize("wait", [wait_forever, replace_the_cancellation])
@pytest.mark.parametrize(("kwargs", "status"), ENDINGS.values(), ids=ENDINGS.keys())
async def test_a_request_that_ends_mid_stream(make_lab, kwargs, status, wait):
    lab = make_lab(TOKEN, TOKEN, wait)
    assert await lab.call(**kwargs) == 200
    assert lab.described() == {
        "admission.request": (request_attributes(status, 2), UNSET),
        "admission.decide": ADMITTED,
        "admission.queue_wait": WAITED,
        "backend.stream": (stream(2), UNSET),
    }
    assert lab.statuses == {status: 1}
    assert len(lab.spans()["backend.stream"].events) == 1


async def test_a_passed_deadline_ends_the_stream_span_before_the_client_is_told(make_lab):
    lab = make_lab(TOKEN, wait_forever)
    assert await lab.call(deadline="1700000005") == 200
    [told_at] = [at for message, at in lab.sent if b"deadline_exceeded" in message.get("body", b"")]
    spans = lab.spans()
    assert spans["backend.stream"].end_time <= told_at <= spans["admission.request"].end_time


async def test_a_send_that_fails_is_a_client_that_left(make_lab):
    lab = make_lab(TOKEN, TOKEN, USAGE, DONE)

    def before_send(already_sent):
        if already_sent == 2:  # The status line and the first token.
            raise OSError(LEAK)

    lab.before_send = before_send
    assert await lab.call() == 200
    described = lab.described()
    assert described["admission.request"] == (request_attributes("cancelled", 1), UNSET)
    assert described["backend.stream"] == (stream(1), UNSET)


@pytest.mark.parametrize("wait", [wait_forever, replace_the_cancellation])
@pytest.mark.parametrize("where", ["deciding", "queued", "streaming"])
async def test_a_cancelled_handler_is_not_a_failure(make_lab, where, wait):
    if where == "deciding":
        lab = make_lab(policy=StubPolicy(wait_forever))
    else:
        lab = make_lab(TOKEN, wait)
    if where == "queued":
        await lab.occupy_the_slot()

    task = asyncio.create_task(lab.call())
    await lab.clock.sleep(5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    expected = {
        "admission.request": (request_attributes("cancelled"), UNSET),
        "admission.decide": ADMITTED,
        "admission.queue_wait": WAITED,
    }
    if where == "deciding":
        # It is counted under no status, so the span has none either.
        expected = {
            "admission.request": (request_attributes(), UNSET),
            "admission.decide": ({}, UNSET),
        }
        assert lab.statuses == {}
    elif where == "streaming":
        expected["admission.request"] = (request_attributes("cancelled", 1), UNSET)
        expected["backend.stream"] = (stream(1), UNSET)
    assert lab.described() == expected


async def test_a_cancellation_while_the_response_is_built(make_lab, monkeypatch):
    def cancelled(*args):
        raise asyncio.CancelledError

    monkeypatch.setattr(app_module, "AdmittedStreamResponse", cancelled)
    lab = make_lab()
    with pytest.raises(asyncio.CancelledError):
        await lab.call()
    assert lab.described() == {
        "admission.request": (request_attributes("cancelled"), UNSET),
        "admission.decide": ADMITTED,
    }


# --- failures ---

FAILURES = {
    "stream() raises": (RefusingBackend(BackendError(LEAK)), 0, "BackendError"),
    "raises first": (ScriptedBackend(BackendError(LEAK)), 0, "BackendError"),
    "throttles": (ScriptedBackend(TOKEN, BackendThrottled(LEAK)), 1, "BackendThrottled"),
    "error event": (ScriptedBackend(TOKEN, StreamEvent(kind="error", text=LEAK)), 1, None),
    "empty": (ScriptedBackend(), 0, None),
    "ends early": (ScriptedBackend(TOKEN, TOKEN, USAGE), 2, None),
}


@pytest.mark.parametrize(
    ("backend", "tokens", "description"), FAILURES.values(), ids=FAILURES.keys()
)
async def test_a_backend_that_fails(make_lab, backend, tokens, description):
    lab = make_lab(backend=backend)
    assert await lab.call() == 200
    failed = (StatusCode.ERROR, description)
    assert lab.described() == {
        "admission.request": (request_attributes("error", tokens), failed),
        "admission.decide": ADMITTED,
        "admission.queue_wait": WAITED,
        "backend.stream": (stream(tokens), failed),
    }
    assert lab.statuses == {"error": 1}
    events = [event.name for event in lab.spans()["backend.stream"].events]
    assert events == (["first_token"] if tokens else [])


CODED = {"lab.error_code": "ConnectionClosedError"}


@pytest.mark.parametrize("where", ["stream() raises", "raises first"])
async def test_a_backend_error_code_reaches_both_spans_and_the_log(make_lab, caplog, where):
    failure = BackendError(LEAK, code="ConnectionClosedError")
    backend = RefusingBackend(failure) if where == "stream() raises" else ScriptedBackend(failure)
    caplog.set_level(logging.INFO)
    lab = make_lab(backend=backend)
    assert await lab.call() == 200
    failed = (StatusCode.ERROR, "BackendError")
    assert lab.described() == {
        "admission.request": (request_attributes("error") | CODED, failed),
        "admission.decide": ADMITTED,
        "admission.queue_wait": WAITED,
        "backend.stream": (stream(0) | CODED, failed),
    }
    [record] = finished_records(caplog)
    assert (record.error_type, record.error_code) == ("BackendError", "ConnectionClosedError")
    assert LEAK not in caplog.text


async def test_a_backend_error_without_a_code_logs_no_error_code(make_lab, caplog):
    caplog.set_level(logging.INFO)
    lab = make_lab(backend=ScriptedBackend(BackendError(LEAK)))
    assert await lab.call() == 200
    [record] = finished_records(caplog)
    assert record.error_type == "BackendError"
    assert not hasattr(record, "error_code")


async def test_a_client_that_leaves_before_it_hears_of_the_failure(make_lab):
    """The backend failed, but the request's one status is cancelled."""
    lab = make_lab(BackendError(LEAK))

    def before_send(already_sent):
        if already_sent == 1:
            raise OSError(LEAK)

    lab.before_send = before_send
    assert await lab.call() == 200
    described = lab.described()
    assert described["admission.request"] == (request_attributes("cancelled"), UNSET)
    assert described["backend.stream"] == (stream(0), (StatusCode.ERROR, "BackendError"))


@pytest.mark.parametrize("admit", [True, False])
async def test_the_request_span_ends_even_if_its_status_cannot_be_logged(
    make_lab, monkeypatch, admit
):
    def fail(*args, **kwargs):
        raise RuntimeError(LEAK)

    monkeypatch.setattr(app_module, "log_request", fail)
    lab = make_lab(TOKEN, USAGE, DONE, policy=StubPolicy(Decision(admit=admit)))
    with pytest.raises(RuntimeError, match=LEAK):
        await lab.call()
    assert status_of(lab.spans()["admission.request"]) == RAISED


# --- what a span never holds, and the log line ---


async def test_no_span_holds_anything_the_client_the_model_or_an_exception_said():
    message = f"{LEAK}: {PROMPT}"
    rejection = Decision(admit=False, status=503, reason=message, retry_after_s=1)
    labs = [
        Lab(TOKEN, USAGE, DONE),
        Lab(TOKEN, BackendError(message)),
        Lab(TOKEN, StreamEvent(kind="error", text=message)),
        Lab(policy=StubPolicy(RuntimeError(message))),
        Lab(policy=StubPolicy(rejection)),
    ]
    exported = []
    for lab in labs:
        await lab.call(query=f"note={LEAK}".encode())
        exported += lab.spans().values()
    [request] = labs[0].backend.requests
    assert (request.prompt, request.caller, request.request_id) == (PROMPT, CALLER, REQUEST_ID)
    assert len(exported) == 3 * 4 + 2 * 2

    for span in exported:
        events = [(event.name, dict(event.attributes)) for event in span.events]
        text = f"{span.name} {dict(span.attributes)} {events} {status_of(span)} {span.to_json()}"
        for secret in SECRETS:
            assert secret not in text


@pytest.mark.parametrize(
    ("kwargs", "status"), [({}, "ok"), ({"deadline": "1700000000"}, "deadline_exceeded")]
)
async def test_the_log_line_has_the_trace_id_of_its_span(make_lab, caplog, kwargs, status):
    caplog.set_level(logging.INFO)
    stamp = TraceIdFilter()
    caplog.handler.addFilter(stamp)
    lab = make_lab(TOKEN, USAGE, DONE)
    try:
        await lab.call(**kwargs)
    finally:
        caplog.handler.removeFilter(stamp)
    [record] = finished_records(caplog)
    assert record.status == status
    span = lab.spans()["admission.request"]
    assert record.trace_id == trace.format_trace_id(span.context.trace_id)


# --- a global provider ---


@pytest.mark.parametrize("tracer", ["in memory", None])
async def test_nothing_reaches_a_global_provider(make_lab, monkeypatch, tracer):
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "_TRACER_PROVIDER", provider)
    with trace.get_tracer("control").start_as_current_span("control"):
        pass
    lab = make_lab(TOKEN, USAGE, DONE, tracer=tracer)

    query = b"note=fictitious"
    assert await lab.call(query=query, headers=TRACEPARENT) == 200
    assert await lab.call(path="/v1/jobs", query=query, headers=TRACEPARENT) == 202
    assert await lab.call(method="GET", path="/healthz", headers=TRACEPARENT) == 200
    assert await lab.call(method="GET", path="/fictitious", query=query, headers=TRACEPARENT) == 404

    assert [span.name for span in exporter.get_finished_spans()] == ["control"]
    assert len(lab.counter.started) == (0 if tracer is None else 5)


# --- a collector that doesn't work ---


class BrokenExporter(SpanExporter):
    """Blocks until released, raises or returns a failure."""

    def __init__(self, problem):
        self._problem = problem
        self.called = threading.Event()
        self.release = threading.Event()

    def export(self, spans):
        self.called.set()
        if self._problem == "blocks":
            # The timeout only stops a broken test from hanging.
            self.release.wait(5)
        if self._problem == "raises":
            raise ConnectionError(LEAK)
        return SpanExportResult.FAILURE


@pytest.mark.parametrize("problem", ["blocks", "raises", "fails"])
@pytest.mark.parametrize(
    ("script", "status"),
    [((TOKEN, USAGE, DONE), "ok"), ((TOKEN, BackendError(LEAK)), "error")],
    ids=["ok", "error"],
)
async def test_a_broken_collector_changes_nothing_for_a_request(problem, script, status):
    async def run(tracer):
        lab = Lab(*script, tracer=tracer)
        assert await lab.call() == 200
        assert lab.statuses == {status: 1}
        return [message for message, _ in lab.sent]

    untraced = await run(None)

    exporter = BrokenExporter(problem)
    provider = TracerProvider(shutdown_on_exit=False)
    # Each span is exported at once, and the queue is full after two.
    provider.add_span_processor(
        BatchSpanProcessor(exporter, max_queue_size=2, max_export_batch_size=1)
    )
    tracer = provider.get_tracer("test")
    try:
        tracer.start_span("first").end()
        assert exporter.called.wait(5)

        assert await run(tracer) == untraced

        assert not exporter.release.is_set()  # So a blocked exporter is still blocked.
    finally:
        exporter.release.set()
        shutdown_tracing(provider)


# --- the admission service's main() ---


@pytest.fixture
def main(monkeypatch):
    """Run main() with a uvicorn that sends the app one request whose deadline has passed.

    There is no server, so any thread that tracing starts would stand out. It returns the exit
    code, and main.seen holds what happened. SIGTERM is ignored unless main() handles it, so a
    missing handler fails the test instead of killing pytest.
    """
    on_sigterm = signal.signal(signal.SIGTERM, signal.SIG_IGN)
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    seen = {"shut_down": [], "threads": [], "served": 0}

    def record_shutdown(*args, **kwargs):
        seen["shut_down"].append((args, kwargs))
        shutdown_tracing(*args, **kwargs)

    monkeypatch.setattr(admission_main, "shutdown_tracing", record_shutdown)

    async def send_one_request(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://serving.test") as client:
            body = {"prompt": PROMPT, "max_tokens": 8}
            return await client.post("/v1/generate", json=body, headers={"X-Lab-Deadline": "1"})

    def run(error=None, signum=None):
        before = set(threading.enumerate())

        def serve(app, **kwargs):
            seen["threads"] = [t.name for t in set(threading.enumerate()) - before]
            assert asyncio.run(send_one_request(app)).status_code == 504
            seen["served"] += 1
            assert seen["shut_down"] == []
            if error is not None:
                raise error
            if signum is not None:
                signal.raise_signal(signum)  # As uvicorn does once it has stopped.

        monkeypatch.setattr(uvicorn, "run", serve)
        return admission_main.main()

    run.seen = seen
    yield run
    signal.signal(signal.SIGTERM, on_sigterm)
    root.handlers[:] = handlers
    root.setLevel(level)


def finished_line(capsys):
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    [line] = [line for line in lines if line["msg"] == "request finished"]
    return line


def test_main_without_an_endpoint_creates_nothing(monkeypatch, main, capsys):
    def refuse(*args, **kwargs):
        raise AssertionError("tracing is off")

    for name in ("OTLPSpanExporter", "BatchSpanProcessor", "SimpleSpanProcessor", "TracerProvider"):
        monkeypatch.setattr(tracing, name, refuse)
    tracers = []
    build = admission_main.build_app

    def record_build(*args, tracer=None, **kwargs):
        tracers.append(tracer)
        return build(*args, tracer=tracer, **kwargs)

    monkeypatch.setattr(admission_main, "build_app", record_build)

    assert main() == 0

    assert main.seen["served"] == 1
    assert tracers == [None]
    assert main.seen["threads"] == []
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_IGN  # Left as it was.
    assert "trace_id" not in finished_line(capsys)


@pytest.fixture
def exporters(monkeypatch):
    """Set an endpoint, and replace the OTLP exporter with one that keeps what it gets."""
    created = []

    def build(*args, **kwargs):
        created.append(InMemorySpanExporter())
        return created[-1]

    monkeypatch.setattr(tracing, "OTLPSpanExporter", build)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    monkeypatch.setenv("LAB_SERVICE_NAME", "demo-admission")
    return created


def test_main_with_an_endpoint_exports_the_spans_and_stays_private(main, exporters, capsys):
    before = trace.get_tracer_provider()

    assert main() == 0

    assert trace.get_tracer_provider() is before
    [((provider,), options)] = main.seen["shut_down"]
    assert isinstance(provider, TracerProvider)
    assert options == {}  # The default timeout.
    [exporter] = exporters
    [span] = exporter.get_finished_spans()
    assert span.name == "admission.request"
    assert span.resource.attributes["service.name"] == "demo-admission"
    assert span.instrumentation_scope.name == "lab_serving"
    assert finished_line(capsys)["trace_id"] == trace.format_trace_id(span.context.trace_id)


def test_main_sends_the_last_spans_when_sigterm_ends_the_service(main, exporters):
    with pytest.raises(SystemExit) as exit_info:
        main(signum=signal.SIGTERM)
    assert exit_info.value.code == 128 + signal.SIGTERM
    assert len(main.seen["shut_down"]) == 1
    assert [span.name for span in exporters[0].get_finished_spans()] == ["admission.request"]


def test_main_shuts_tracing_down_when_the_service_raises(main, exporters):
    with pytest.raises(RuntimeError, match=LEAK):
        main(RuntimeError(LEAK))
    assert len(main.seen["shut_down"]) == 1
    assert [span.name for span in exporters[0].get_finished_spans()] == ["admission.request"]


def test_main_shuts_tracing_down_when_the_app_cannot_be_built(
    monkeypatch, main, exporters, tmp_path
):
    monkeypatch.setenv("LAB_QUOTA_FILE", str(tmp_path / "missing.toml"))
    assert main() == 2
    assert main.seen["served"] == 0
    [((provider,), _)] = main.seen["shut_down"]
    assert provider is not None
