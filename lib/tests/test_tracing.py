import asyncio
import inspect
import io
import json
import logging
import os
import re
import threading
import time

import labkit
import pytest
from labkit import log, tracing
from labkit.tracing import (
    TraceIdFilter,
    configure_tracing,
    current_trace_id,
    shutdown_tracing,
    start_span,
)
from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

TRACE_ID = re.compile(r"^[0-9a-f]{32}$")
SECRET = "fictitious secret detail"


@pytest.fixture(autouse=True)
def clean_env_and_logging(monkeypatch):
    for name in list(os.environ):
        if name.startswith("OTEL_"):
            monkeypatch.delenv(name)
    monkeypatch.setattr(log, "_handler_filters", [])
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    for handler in list(root.handlers):
        if handler not in handlers:
            root.removeHandler(handler)
    root.setLevel(level)


@pytest.fixture
def no_otlp_exporter(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("OTLPSpanExporter must not be created")

    monkeypatch.setattr(tracing, "OTLPSpanExporter", refuse)


@pytest.fixture
def fake_otlp_exporter(monkeypatch):
    """Replace OTLPSpanExporter with in-memory exporters; return the ones created."""
    created = []

    def build(*args, **kwargs):
        exporter = InMemorySpanExporter()
        created.append(exporter)
        return exporter

    monkeypatch.setattr(tracing, "OTLPSpanExporter", build)
    return created


def test_off_without_env_or_exporter(no_otlp_exporter):
    before = trace.get_tracer_provider()

    assert configure_tracing("svc") is None

    assert trace.get_tracer_provider() is before
    assert log._handler_filters == []


def test_exporter_argument_exports_span_with_service_name():
    exporter = InMemorySpanExporter()
    provider = configure_tracing("svc", exporter=exporter, set_global=False)
    assert provider is not None

    with provider.get_tracer("test").start_as_current_span("handle-job"):
        pass

    [span] = exporter.get_finished_spans()
    assert span.name == "handle-job"
    assert span.resource.attributes["service.name"] == "svc"
    provider.shutdown()


def test_otel_service_name_overrides_argument(monkeypatch):
    monkeypatch.setenv("OTEL_SERVICE_NAME", "from-env")
    exporter = InMemorySpanExporter()
    provider = configure_tracing("svc", exporter=exporter, set_global=False)

    with provider.get_tracer("test").start_as_current_span("step"):
        pass

    [span] = exporter.get_finished_spans()
    assert span.resource.attributes["service.name"] == "from-env"
    provider.shutdown()


@pytest.mark.parametrize(
    "var", ["OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"]
)
def test_endpoint_env_exports_through_otlp_exporter(monkeypatch, fake_otlp_exporter, var):
    monkeypatch.setenv(var, "http://127.0.0.1:4318")

    provider = configure_tracing("svc", set_global=False)

    assert provider is not None
    with provider.get_tracer("test").start_as_current_span("handle-job"):
        pass
    assert provider.force_flush()
    [exporter] = fake_otlp_exporter
    [span] = exporter.get_finished_spans()
    assert span.name == "handle-job"
    provider.shutdown()


@pytest.mark.parametrize("value", ["true", "TRUE", " True "])
def test_sdk_disabled_turns_tracing_off_with_endpoint(monkeypatch, no_otlp_exporter, value):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    monkeypatch.setenv("OTEL_SDK_DISABLED", value)
    before = trace.get_tracer_provider()

    assert configure_tracing("svc") is None

    assert trace.get_tracer_provider() is before
    assert log._handler_filters == []


def test_sdk_disabled_overrides_exporter_argument(monkeypatch):
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    before = trace.get_tracer_provider()

    assert configure_tracing("svc", exporter=InMemorySpanExporter()) is None

    assert trace.get_tracer_provider() is before
    assert log._handler_filters == []


def test_sdk_disabled_false_keeps_tracing_on(monkeypatch, fake_otlp_exporter):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "false")

    provider = configure_tracing("svc", set_global=False)

    assert provider is not None
    assert len(fake_otlp_exporter) == 1
    provider.shutdown()


@pytest.mark.parametrize("value", ["none", " none "])
def test_traces_exporter_none_skips_otlp(monkeypatch, no_otlp_exporter, value):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    monkeypatch.setenv("OTEL_TRACES_EXPORTER", value)
    before = trace.get_tracer_provider()

    assert configure_tracing("svc") is None

    assert trace.get_tracer_provider() is before
    assert log._handler_filters == []


def test_traces_exporter_none_keeps_exporter_argument(monkeypatch, no_otlp_exporter):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    monkeypatch.setenv("OTEL_TRACES_EXPORTER", "none")
    exporter = InMemorySpanExporter()

    provider = configure_tracing("svc", exporter=exporter, set_global=False)

    assert provider is not None
    with provider.get_tracer("test").start_as_current_span("step"):
        pass
    [span] = exporter.get_finished_spans()
    assert span.name == "step"
    provider.shutdown()


def test_set_global_false_leaves_global_provider_alone():
    before = trace.get_tracer_provider()

    provider = configure_tracing("svc", exporter=InMemorySpanExporter(), set_global=False)

    assert trace.get_tracer_provider() is before
    provider.shutdown()


def test_trace_id_inside_span_matches_log_line():
    stream = io.StringIO()
    labkit.configure_logging("svc", stream=stream)
    provider = configure_tracing("svc", exporter=InMemorySpanExporter(), set_global=False)

    with labkit.bind("req-1"), provider.get_tracer("test").start_as_current_span("step"):
        trace_id = current_trace_id()
        logging.getLogger("demo").info("inside")

    assert trace_id is not None and TRACE_ID.match(trace_id)
    record = json.loads(stream.getvalue().splitlines()[0])
    assert record["trace_id"] == trace_id
    assert record["request_id"] == "req-1"
    provider.shutdown()


def test_no_trace_id_outside_span():
    stream = io.StringIO()
    labkit.configure_logging("svc", stream=stream)
    provider = configure_tracing("svc", exporter=InMemorySpanExporter(), set_global=False)

    assert current_trace_id() is None
    logging.getLogger("demo").info("outside")

    record = json.loads(stream.getvalue().splitlines()[0])
    assert "trace_id" not in record
    provider.shutdown()


def test_logging_configured_after_tracing_still_carries_trace_id():
    provider = configure_tracing("svc", exporter=InMemorySpanExporter(), set_global=False)
    stream = io.StringIO()
    labkit.configure_logging("svc", stream=stream)

    with provider.get_tracer("test").start_as_current_span("step"):
        trace_id = current_trace_id()
        logging.getLogger("demo").info("inside")

    assert json.loads(stream.getvalue().splitlines()[0])["trace_id"] == trace_id
    provider.shutdown()


def test_repeat_configure_does_not_stack_filters():
    labkit.configure_logging("svc", stream=io.StringIO())
    providers = [
        configure_tracing("svc", exporter=InMemorySpanExporter(), set_global=False)
        for _ in range(2)
    ]

    [handler] = [h for h in logging.getLogger().handlers if isinstance(h, log._LabkitHandler)]
    assert sum(isinstance(f, TraceIdFilter) for f in handler.filters) == 1
    for provider in providers:
        provider.shutdown()


def test_public_exports():
    from labkit import configure_tracing as ct
    from labkit import current_trace_id as cti

    assert ct is configure_tracing and cti is current_trace_id
    for name in [
        "HealthChecks",
        "HealthServer",
        "LabSettings",
        "RequestIdMiddleware",
        "SettingsError",
        "__version__",
        "bind",
        "configure_from_settings",
        "configure_logging",
        "current",
        "load_settings",
        "serve_from_settings",
    ]:
        assert hasattr(labkit, name), name


# --- shutdown_tracing ---


class StubProvider:
    """Runs a function as its shutdown() and keeps the thread it ran on."""

    def __init__(self, shutdown):
        self._shutdown = shutdown
        self.thread = None

    def shutdown(self):
        self.thread = threading.current_thread()
        self._shutdown()


def test_shutdown_sends_the_queued_spans():
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(BatchSpanProcessor(exporter))
    with provider.get_tracer("test").start_as_current_span("last"):
        pass

    shutdown_tracing(provider)

    assert [span.name for span in exporter.get_finished_spans()] == ["last"]


def test_shutdown_returns_once_its_timeout_has_passed(caplog):
    release = threading.Event()
    # The wait's own timeout only stops a broken test from hanging.
    provider = StubProvider(lambda: release.wait(5))
    started = time.monotonic()
    try:
        shutdown_tracing(provider, timeout_s=0.02)
        elapsed = time.monotonic() - started
        assert provider.thread.is_alive()
        assert provider.thread.daemon  # So it can't keep the process alive.
    finally:
        release.set()
    assert 0.01 < elapsed < 2
    assert [record.getMessage() for record in caplog.records] == ["tracing shutdown timed out"]


def test_shutdown_waits_5_seconds_by_default():
    assert inspect.signature(shutdown_tracing).parameters["timeout_s"].default == 5.0


def test_shutdown_swallows_an_exception_and_logs_only_its_type(caplog):
    def fail():
        raise RuntimeError(SECRET)

    provider = StubProvider(fail)
    shutdown_tracing(provider)
    assert provider.thread is not None
    [record] = caplog.records
    assert record.error_type == "RuntimeError"
    assert SECRET not in f"{vars(record)}"


def test_shutdown_does_not_raise_if_no_thread_can_start(monkeypatch):
    def refuse(thread):
        raise RuntimeError("can't start new thread")

    provider = StubProvider(lambda: None)
    monkeypatch.setattr(threading.Thread, "start", refuse)
    shutdown_tracing(provider)
    assert provider.thread is None


def test_shutdown_accepts_none_and_starts_no_thread(monkeypatch):
    started = []
    monkeypatch.setattr(threading.Thread, "start", started.append)
    shutdown_tracing(None)
    assert started == []


def test_shutdown_tracing_is_public():
    assert labkit.shutdown_tracing is shutdown_tracing
    assert "shutdown_tracing" in labkit.__all__


# --- start_span ---


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (ValueError(SECRET), (StatusCode.ERROR, "ValueError")),
        (KeyboardInterrupt(SECRET), (StatusCode.ERROR, "KeyboardInterrupt")),
        (asyncio.CancelledError(SECRET), (StatusCode.UNSET, None)),
    ],
)
def test_start_span_keeps_an_exceptions_type_and_never_its_message(error, status):
    exporter = InMemorySpanExporter()
    provider = configure_tracing("svc", exporter=exporter, set_global=False)

    with pytest.raises(type(error)), start_span(provider.get_tracer("test"), "step"):
        raise error

    [span] = exporter.get_finished_spans()
    assert (span.status.status_code, span.status.description) == status
    assert span.events == ()
    assert SECRET not in span.to_json()
    provider.shutdown()


def test_start_span_nests_unless_it_gets_an_empty_context():
    exporter = InMemorySpanExporter()
    provider = configure_tracing("svc", exporter=exporter, set_global=False)
    tracer = provider.get_tracer("test")

    with start_span(tracer, "outer", start_time=123) as outer:
        with start_span(tracer, "child"):
            pass
        with start_span(tracer, "root", context=Context()):
            pass

    spans = {span.name: span for span in exporter.get_finished_spans()}
    assert spans["child"].parent == outer.get_span_context()
    assert spans["root"].parent is None
    assert spans["outer"].start_time == 123
    provider.shutdown()
