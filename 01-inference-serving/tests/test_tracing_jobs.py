"""The spans of a job: jobs.submit, worker.job and backend.stream.

Every provider is passed in and never global. The exporters are in memory, so nothing needs a
collector. Submissions go over the ASGI app, and the worker runs on a VirtualClock.
"""

import asyncio
import itertools
import json
import logging
import os
import signal
import threading
import time

import anyio
import httpx
import pytest
from fastapi import FastAPI
from lab_serving import lifecycle
from lab_serving.admission.quotas import Quota, QuotaBook
from lab_serving.backends.base import (
    BackendError,
    BackendThrottled,
    GenerateRequest,
    StreamEvent,
)
from lab_serving.backends.fake import FakeBackend
from lab_serving.clock import VirtualClock
from lab_serving.jobs.api import Jobs, jobs_router
from lab_serving.jobs.store import JobStore, TerminalRecord
from lab_serving.sim.engine import SimConfig
from lab_serving.worker import __main__ as worker_main
from lab_serving.worker import service as worker_service
from lab_serving.worker.worker import Worker
from labkit import log, tracing
from labkit.objectstore import InMemoryObjectStore
from labkit.queue import InMemoryQueue
from labkit.request_id import RequestIdMiddleware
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
GENERATED = "fictitious generated walrus"
CALLER = "fictitious-caller-heron"
REQUEST_ID = "req-fictitious-otter"
LEAK = "fictitious secret detail"
SECRETS = (PROMPT, GENERATED, CALLER, REQUEST_ID, LEAK)
JOB_ID = f"{1:032x}"

TOKEN = StreamEvent(kind="token", text=GENERATED)
USAGE = StreamEvent(kind="usage", prompt_tokens=6, output_tokens=7)
DONE = StreamEvent(kind="done", finish_reason="stop")

UNSET = (StatusCode.UNSET, None)
RAISED = (StatusCode.ERROR, "RuntimeError")


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    for name in list(os.environ):
        if name.startswith(("LAB_", "AWS_", "OTEL_")):
            monkeypatch.delenv(name)
    monkeypatch.setattr(log, "_handler_filters", [])


def fail():
    raise RuntimeError(f"{LEAK}: {PROMPT}")


class HookedStore(InMemoryObjectStore):
    """Runs the hook set for an operation, if any, before the operation."""

    def __init__(self, hooks):
        super().__init__()
        self._hooks = hooks

    def put(self, key, data, if_none_match=False):
        self._hooks.get("put", lambda: None)()
        super().put(key, data, if_none_match)

    def get(self, key):
        self._hooks.get("get", lambda: None)()
        return super().get(key)


class HookedQueue(InMemoryQueue):
    def __init__(self, hooks, clock):
        super().__init__(clock=clock.now)
        self._hooks = hooks

    def send(self, body, attributes=None):
        self._hooks.get("send", lambda: None)()
        return super().send(body, attributes)

    def receive(self, max_messages=1, visibility_timeout=None):
        self._hooks.get("receive", lambda: None)()
        return super().receive(max_messages, visibility_timeout)

    def delete(self, receipt):
        self._hooks.get("delete", lambda: None)()
        super().delete(receipt)


class ScriptedBackend:
    """Plays its script: events are yielded, exceptions raised and functions awaited."""

    name = "scripted"

    def __init__(self, *script):
        self.script = script
        self.closed_at = None

    async def stream(self, request):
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


class RefusingBackend(ScriptedBackend):
    """Raises from stream() itself, before there is an iterator."""

    def stream(self, request):
        raise self.script[0]


class Counter(SpanProcessor):
    """Counts how often each span starts and ends."""

    def __init__(self):
        self.started = []
        self.ended = []

    def on_start(self, span, parent_context=None):
        self.started.append(span.context.span_id)

    def on_end(self, span):
        self.ended.append(span.context.span_id)


async def call_directly(function, *args):
    """For run_blocking, because real threads and a VirtualClock don't mix."""
    return function(*args)


def status_of(span):
    return span.status.status_code, span.status.description


class Lab:
    """The job routes and workers on one queue, store and clock, traced into memory."""

    def __init__(self, tracer="in memory"):
        self.clock = VirtualClock(start=START)
        self.hooks = {}
        self.objects = HookedStore(self.hooks)
        self.store = JobStore(self.objects)
        self.queue = HookedQueue(self.hooks, self.clock)
        self.exporter = InMemorySpanExporter()
        self.counter = Counter()
        self.provider = TracerProvider(shutdown_on_exit=False)
        self.provider.add_span_processor(self.counter)
        self.provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.tracer = self.provider.get_tracer("test") if tracer == "in memory" else tracer
        ids = itertools.count(1)
        quota = Quota(tokens_per_minute=1000, max_concurrency=1, max_priority="interactive")
        self.app = FastAPI(telemetry={"auto_configure": False})
        self.app.add_middleware(RequestIdMiddleware)
        self.app.include_router(
            jobs_router(
                Jobs(self.store, self.queue, lambda: f"{next(ids):032x}"),
                self.clock,
                QuotaBook(quota, {}, self.clock),
                4096,
                tracer=self.tracer,
            )
        )

    async def request(self, method, path, **kwargs):
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://serving.test") as client:
            return await client.request(method, path, **kwargs)

    async def submit(self, *, deadline=None, max_tokens=8, **body):
        headers = {"X-Request-ID": REQUEST_ID, "X-Lab-Caller": CALLER}
        if deadline is not None:
            headers["X-Lab-Deadline"] = deadline
        body = {"prompt": PROMPT, "max_tokens": max_tokens, **body}
        return await self.request("POST", "/v1/jobs", json=body, headers=headers)

    def enqueue(self, *, deadline=None, deliveries=0):
        """Store and queue a job without the routes, after some deliveries that failed."""
        request = GenerateRequest(
            request_id=REQUEST_ID,
            prompt=PROMPT,
            max_tokens=2,
            prompt_tokens=6,
            caller=CALLER,
            deadline=deadline,
        )
        self.store.create(JOB_ID, request)
        self.queue.send(json.dumps({"job_id": JOB_ID}), {"request_id": REQUEST_ID})
        for _ in range(deliveries):
            assert self.queue.receive(visibility_timeout=0)

    def worker(self, *script, backend=None, **kwargs):
        return Worker(
            self.queue,
            self.store,
            backend or ScriptedBackend(*script),
            self.clock,
            CollectorRegistry(),
            run_blocking=call_directly,
            tracer=self.tracer,
            **kwargs,
        )

    def spans(self):
        """The finished spans by name. Each started span ended exactly once."""
        assert sorted(self.counter.started) == sorted(self.counter.ended)
        finished = self.exporter.get_finished_spans()
        by_name = {span.name: span for span in finished}
        assert len(by_name) == len(finished)
        for span in finished:
            if span.name == "backend.stream":
                assert span.parent.span_id == by_name["worker.job"].context.span_id
                assert span.context.trace_id == by_name["worker.job"].context.trace_id
            else:
                assert span.parent is None
        return by_name

    def described(self):
        """Each finished span's attributes and status, by name."""
        return {
            name: (dict(span.attributes), status_of(span)) for name, span in self.spans().items()
        }


@pytest.fixture
def lab(caplog):
    lab = Lab()
    yield lab
    # The SDK only warns about a second end() or an attribute it can't hold.
    records = caplog.get_records("call")
    assert [r.getMessage() for r in records if r.name.startswith("opentelemetry")] == []


def job(outcome=None, attempt=1, job_id=JOB_ID):
    attributes = {"lab.attempt": attempt, "lab.job_id": job_id, "lab.outcome": outcome}
    return {key: value for key, value in attributes.items() if value is not None}


def stream(output_tokens, backend="scripted"):
    return {"lab.backend": backend, "lab.output_tokens": output_tokens}


# --- a whole job ---


async def test_a_job_gives_three_spans_joined_by_its_id(lab):
    config = SimConfig(kv_bytes_per_token=1, kv_budget_bytes=1024)
    backend = FakeBackend(config, lab.clock, step_seconds=1.0)

    # An enclosing span is never the parent: a job has traces of its own.
    other = TracerProvider(shutdown_on_exit=False).get_tracer("other")
    with other.start_as_current_span("enclosing") as enclosing:
        reply = await lab.submit(max_tokens=3)
        assert await lab.worker(backend=backend).run_once() == "done"

    assert (reply.status_code, reply.json()) == (202, {"job_id": JOB_ID})
    assert lab.described() == {
        "jobs.submit": (
            {"lab.status": "accepted", "lab.priority": "interactive", "lab.job_id": JOB_ID},
            UNSET,
        ),
        "worker.job": (job("done"), UNSET),
        "backend.stream": (stream(3, backend="fake"), UNSET),
    }
    spans = lab.spans()
    assert [event.name for event in spans["backend.stream"].events] == ["first_token"]
    assert not spans["backend.stream"].events[0].attributes
    assert spans["jobs.submit"].events == spans["worker.job"].events == ()
    traces = {spans[name].context.trace_id for name in ("jobs.submit", "worker.job")}
    assert len(traces | {enclosing.get_span_context().trace_id}) == 3


async def test_the_stream_span_ends_once_the_stream_is_closed(lab):
    lab.enqueue()
    backend = ScriptedBackend(TOKEN, USAGE, DONE)
    assert await lab.worker(backend=backend).run_once() == "done"
    spans = lab.spans()
    assert backend.closed_at <= spans["backend.stream"].end_time <= spans["worker.job"].end_time


# --- submitting ---


async def test_the_submit_span_starts_with_the_handler(lab):
    """It starts before the body has arrived, though it is created only after that."""
    body = json.dumps({"prompt": PROMPT, "max_tokens": 8, "priority": "batch"}).encode()
    times = [time.time_ns()]

    async def content():
        times.append(time.time_ns())
        yield body

    headers = {"Content-Type": "application/json"}
    reply = await lab.request("POST", "/v1/jobs", content=content(), headers=headers)

    assert reply.status_code == 202
    span = lab.spans()["jobs.submit"]
    assert times[0] < span.start_time < times[1] < span.end_time
    assert span.attributes["lab.priority"] == "batch"


@pytest.mark.parametrize(
    ("kwargs", "hook", "status", "logged", "span_status"),
    [
        ({"max_tokens": 4000}, None, 429, "rejected_quota", UNSET),
        ({"deadline": str(int(START))}, None, 504, "deadline_exceeded", UNSET),
        ({}, "put", 503, "error", RAISED),
        ({}, "send", 503, "error", RAISED),
    ],
    ids=["quota", "deadline", "store", "queue"],
)
async def test_a_submission_that_is_not_accepted(
    lab, caplog, kwargs, hook, status, logged, span_status
):
    caplog.set_level(logging.INFO)
    if hook is not None:
        lab.hooks[hook] = fail
    assert (await lab.submit(**kwargs)).status_code == status
    expected = {"lab.status": logged, "lab.priority": "interactive"}
    assert lab.described() == {"jobs.submit": (expected, span_status)}
    assert [r.status for r in caplog.records if r.name == "lab_serving.jobs"] == [logged]


async def test_a_cancelled_submission_is_not_a_failure(lab):
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()

    def hold():
        loop.call_soon_threadsafe(entered.set)
        # The timeout only stops a broken test from hanging.
        assert release.wait(5)

    lab.hooks["put"] = hold
    task = asyncio.create_task(lab.submit())
    await entered.wait()
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    expected = {"lab.status": "error", "lab.priority": "interactive"}
    assert lab.described() == {"jobs.submit": (expected, UNSET)}


async def test_an_invalid_request_and_a_poll_give_no_span(lab):
    assert (await lab.submit(deadline="soon")).status_code == 400
    assert (await lab.submit(prompt="x" * 5000)).status_code == 413
    assert (await lab.submit(max_tokens=0)).status_code == 422
    lab.store.commit_terminal(JOB_ID, TerminalRecord(status="done", attempt=1))
    assert (await lab.request("GET", f"/v1/jobs/{JOB_ID}")).status_code == 200
    assert lab.counter.started == []


# --- every outcome of run_once ---


async def test_without_a_tracer_there_is_no_span_even_with_a_global_provider(monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "_TRACER_PROVIDER", provider)
    with trace.get_tracer("control").start_as_current_span("control"):
        pass
    lab = Lab(tracer=None)

    assert (await lab.submit()).status_code == 202
    assert await lab.worker(TOKEN, USAGE, DONE).run_once() == "done"

    # The test's own FastAPI app traces by itself here, so only other names count.
    names = {span.name for span in exporter.get_finished_spans()}
    assert "control" in names
    assert not names & {"jobs.submit", "worker.job", "backend.stream"}


async def test_no_message_gives_no_span(lab):
    assert await lab.worker().run_once() is None
    assert lab.counter.started == []


@pytest.mark.parametrize(
    ("body", "job_id"), [(PROMPT, None), (json.dumps({"job_id": JOB_ID}), JOB_ID)]
)
async def test_an_invalid_message(lab, body, job_id):
    lab.queue.send(body)
    assert await lab.worker().run_once() == "invalid"
    assert lab.described() == {"worker.job": (job("invalid", job_id=job_id), UNSET)}


async def test_a_job_that_had_already_finished(lab):
    lab.enqueue(deliveries=1)
    lab.store.commit_terminal(JOB_ID, TerminalRecord(status="done", attempt=1))
    assert await lab.worker().run_once() == "already_finished"
    assert lab.described() == {"worker.job": (job("already_finished", attempt=2), UNSET)}


async def test_an_expired_job(lab):
    lab.enqueue(deadline=START)
    assert await lab.worker().run_once() == "expired"
    assert lab.described() == {"worker.job": (job("expired"), UNSET)}


async def test_a_duplicate(lab):
    async def other_attempt_commits():
        lab.store.commit_terminal(JOB_ID, TerminalRecord(status="done", attempt=9))

    lab.enqueue()
    script = (TOKEN, TOKEN, other_attempt_commits, USAGE, DONE)
    assert await lab.worker(*script).run_once() == "duplicate"
    assert lab.described() == {
        "worker.job": (job("duplicate"), UNSET),
        # The tokens it sent, not the 7 that usage claims.
        "backend.stream": (stream(2), UNSET),
    }
    assert len(lab.spans()["backend.stream"].events) == 1


FAILURES = {
    "stream() raises": (RefusingBackend(BackendError(LEAK)), 0, "BackendError"),
    "raises first": (ScriptedBackend(BackendError(LEAK)), 0, "BackendError"),
    "throttles": (ScriptedBackend(TOKEN, BackendThrottled(LEAK)), 1, "BackendThrottled"),
    "error event": (ScriptedBackend(TOKEN, StreamEvent(kind="error", text=LEAK)), 1, None),
    "empty": (ScriptedBackend(), 0, None),
    "ends early": (ScriptedBackend(TOKEN, TOKEN, USAGE), 2, None),
}


@pytest.mark.parametrize(("attempt", "outcome"), [(1, "retry"), (3, "failed")])
@pytest.mark.parametrize(
    ("backend", "tokens", "description"), FAILURES.values(), ids=FAILURES.keys()
)
async def test_a_generation_that_fails(lab, backend, tokens, description, attempt, outcome):
    lab.enqueue(deliveries=attempt - 1)
    assert await lab.worker(backend=backend).run_once() == outcome
    assert lab.described() == {
        "worker.job": (job(outcome, attempt=attempt), UNSET),
        "backend.stream": (stream(tokens), (StatusCode.ERROR, description)),
    }
    events = [event.name for event in lab.spans()["backend.stream"].events]
    assert events == (["first_token"] if tokens else [])


@pytest.mark.parametrize(("attempt", "outcome"), [(1, "retry"), (3, "failed")])
async def test_a_backend_error_code_reaches_the_span_and_the_log(lab, caplog, attempt, outcome):
    caplog.set_level(logging.INFO, logger="lab_serving.worker")
    lab.enqueue(deliveries=attempt - 1)
    backend = ScriptedBackend(BackendError(LEAK, code="ConnectionClosedError"))
    assert await lab.worker(backend=backend).run_once() == outcome
    coded = {"lab.error_code": "ConnectionClosedError"}
    assert lab.described() == {
        "worker.job": (job(outcome, attempt=attempt), UNSET),
        "backend.stream": (stream(0) | coded, (StatusCode.ERROR, "BackendError")),
    }
    [record] = [r for r in caplog.records if r.getMessage() == "job message handled"]
    assert (record.outcome, record.error_code) == (outcome, "ConnectionClosedError")
    assert LEAK not in caplog.text


async def test_a_job_without_a_backend_error_code_logs_none(lab, caplog):
    caplog.set_level(logging.INFO, logger="lab_serving.worker")
    lab.enqueue()
    assert await lab.worker(backend=ScriptedBackend(BackendError(LEAK))).run_once() == "retry"
    [record] = [r for r in caplog.records if r.getMessage() == "job message handled"]
    assert not hasattr(record, "error_code")


async def test_a_queue_that_raises_before_there_is_a_message_gives_no_span(lab):
    lab.enqueue()
    lab.hooks["receive"] = fail
    with pytest.raises(RuntimeError, match=LEAK):
        await lab.worker().run_once()
    assert lab.counter.started == []


@pytest.mark.parametrize(
    ("operation", "generated"), [("get", False), ("put", True), ("delete", True)]
)
async def test_a_store_or_queue_that_raises(lab, operation, generated):
    lab.enqueue()
    lab.hooks[operation] = fail
    with pytest.raises(RuntimeError, match=LEAK):
        await lab.worker(TOKEN, USAGE, DONE).run_once()
    expected = {"worker.job": (job(), RAISED)}
    if generated:
        expected["backend.stream"] = (stream(1), UNSET)
    assert lab.described() == expected


async def wait_forever():
    await asyncio.Event().wait()


async def replace_the_cancellation():
    """As a backend does whose cleanup fails while it is cancelled."""
    try:
        await wait_forever()
    finally:
        raise BackendError(LEAK)


@pytest.mark.parametrize("wait", [wait_forever, replace_the_cancellation])
@pytest.mark.parametrize("how", ["task", "scope"])
async def test_a_cancellation_is_not_a_failure(lab, wait, how):
    lab.enqueue()
    worker = lab.worker(TOKEN, wait)
    if how == "task":
        task = asyncio.create_task(worker.run_once())
        await lab.clock.sleep(5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(worker.run_once)
            await lab.clock.sleep(5)
            tasks.cancel_scope.cancel()
    assert lab.described() == {
        "worker.job": (job(), UNSET),
        "backend.stream": (stream(1), UNSET),
    }


# --- what a span never holds, and the log line ---


async def test_no_span_holds_anything_the_client_the_model_or_an_exception_said():
    exported = []

    async def submitted():
        lab = Lab()
        assert (await lab.submit()).status_code == 202
        stored = lab.store.load(JOB_ID)
        assert (stored.prompt, stored.caller, stored.request_id) == (PROMPT, CALLER, REQUEST_ID)
        return lab

    for script in (
        [TOKEN, USAGE, DONE],
        [TOKEN, BackendError(f"{LEAK}: {PROMPT}")],
        [TOKEN, StreamEvent(kind="error", text=f"{LEAK}: {PROMPT}")],
    ):
        lab = await submitted()
        await lab.worker(*script).run_once()
        exported += lab.exporter.get_finished_spans()
    assert len(exported) == 9

    for operation in ("get", "put", "delete"):
        lab = await submitted()
        lab.hooks[operation] = fail
        with pytest.raises(RuntimeError, match=LEAK):
            await lab.worker(TOKEN, USAGE, DONE).run_once()
        exported += lab.exporter.get_finished_spans()
    assert len(exported) == 9 + 2 + 3 + 3

    lab = Lab()
    lab.hooks["send"] = fail
    assert (await lab.submit()).status_code == 503
    lab.hooks.clear()
    lab.queue.send(f"{PROMPT} {LEAK}", {"request_id": REQUEST_ID})
    assert await lab.worker().run_once() == "invalid"
    exported += lab.exporter.get_finished_spans()
    assert len(exported) == 17 + 2

    for span in exported:
        events = [(event.name, dict(event.attributes)) for event in span.events]
        text = f"{span.name} {dict(span.attributes)} {events} {status_of(span)} {span.to_json()}"
        for secret in SECRETS:
            assert secret not in text


async def test_the_log_line_has_the_trace_id_of_its_span(lab, caplog):
    caplog.set_level(logging.INFO)
    stamp = TraceIdFilter()
    caplog.handler.addFilter(stamp)
    lab.enqueue()
    assert await lab.worker(TOKEN, USAGE, DONE).run_once() == "done"
    caplog.handler.removeFilter(stamp)
    [record] = [r for r in caplog.records if r.getMessage() == "job message handled"]
    assert record.trace_id == trace.format_trace_id(lab.spans()["worker.job"].context.trace_id)


# --- a collector that doesn't work ---


class BrokenExporter(SpanExporter):
    """Blocks until released, raises or returns a failure. Counts the calls."""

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
    ("script", "outcome"),
    [((TOKEN, USAGE, DONE), "done"), ((TOKEN, BackendError(LEAK)), "failed")],
    ids=["done", "failed"],
)
async def test_a_broken_collector_changes_nothing_for_a_job(problem, script, outcome):
    async def run(tracer):
        lab = Lab(tracer)
        assert (await lab.submit()).status_code == 202
        assert await lab.worker(*script, max_attempts=1).run_once() == outcome
        assert lab.queue.receive() == []
        return lab.store.terminal(JOB_ID)

    untraced = await run(None)
    assert untraced.status == outcome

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
        if problem == "blocks":
            shutdown_tracing(provider, timeout_s=0.02)
            provider.shutdown()  # As the SDK does when the process exits. It returns at once.
            assert not exporter.release.is_set()
    finally:
        exporter.release.set()
        shutdown_tracing(provider)


# --- the worker's main() ---


class StubHealthServer:
    def stop(self):
        pass


@pytest.fixture
def main(monkeypatch):
    """Run the worker's main() with a loop that handles one message that isn't a job.

    There is no health server, so any thread that tracing starts would stand out. It returns
    the exit code and what happened.
    """
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    signals = {signum: signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT)}
    seen = {"shut_down": [], "tracers": [], "threads": []}
    monkeypatch.setattr(lifecycle, "serve_from_settings", lambda *args: StubHealthServer())

    def record_shutdown(*args, **kwargs):
        seen["shut_down"].append((args, kwargs))
        shutdown_tracing(*args, **kwargs)

    def record_build(*args, tracer=None, **kwargs):
        seen["tracers"].append(tracer)
        return build(*args, tracer=tracer, **kwargs)

    build = worker_main.build_worker
    monkeypatch.setattr(worker_main, "shutdown_tracing", record_shutdown)
    monkeypatch.setattr(worker_main, "build_worker", record_build)

    def run(error=None):
        before = set(threading.enumerate())

        async def loop(settings, worker, *args):
            seen["threads"] = [t.name for t in set(threading.enumerate()) - before]
            worker._queue.send("not a job")
            assert await worker.run_once() == "invalid"
            assert seen["shut_down"] == []
            if error is not None:
                raise error

        monkeypatch.setattr(worker_service, "run", loop)
        return worker_main.main()

    run.seen = seen
    yield run
    for signum, handler in signals.items():
        signal.signal(signum, handler)
    root.handlers[:] = handlers
    root.setLevel(level)


def handled_line(capsys):
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    [line] = [line for line in lines if line["msg"] == "job message handled"]
    return line


def test_main_without_an_endpoint_creates_nothing(monkeypatch, main, capsys):
    def refuse(*args, **kwargs):
        raise AssertionError("tracing is off")

    for name in ("OTLPSpanExporter", "BatchSpanProcessor", "SimpleSpanProcessor", "TracerProvider"):
        monkeypatch.setattr(tracing, name, refuse)

    assert main() == 0

    assert main.seen["tracers"] == [None]
    assert main.seen["threads"] == []
    assert "trace_id" not in handled_line(capsys)


@pytest.fixture
def exporters(monkeypatch):
    """Set an endpoint, and replace the OTLP exporter with one that keeps what it gets."""
    created = []

    def build(*args, **kwargs):
        created.append(InMemorySpanExporter())
        return created[-1]

    monkeypatch.setattr(tracing, "OTLPSpanExporter", build)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    monkeypatch.setenv("LAB_SERVICE_NAME", "demo-worker")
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
    assert span.name == "worker.job"
    assert span.resource.attributes["service.name"] == "demo-worker"
    assert span.instrumentation_scope.name == "lab_serving"
    assert handled_line(capsys)["trace_id"] == trace.format_trace_id(span.context.trace_id)


def test_main_shuts_tracing_down_when_the_loop_raises(main, exporters):
    with pytest.raises(RuntimeError, match=LEAK):
        main(RuntimeError(LEAK))
    assert len(main.seen["shut_down"]) == 1
    assert [span.name for span in exporters[0].get_finished_spans()] == ["worker.job"]


def test_main_shuts_tracing_down_when_a_part_cannot_be_built(monkeypatch, main, exporters):
    monkeypatch.setenv("LAB_QUEUE_BACKEND", "sqs")
    monkeypatch.setenv("LAB_JOB_QUEUE_URL", "http://elasticmq.test:9324/000000000000/jobs")
    monkeypatch.setenv("QUEUE_ENDPOINT", "elasticmq.test:9324")
    assert main() == 2
    [((provider,), _)] = main.seen["shut_down"]
    assert provider is not None
