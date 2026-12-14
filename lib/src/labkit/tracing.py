"""Opt-in OpenTelemetry tracing, configured only by the standard OTEL_* env vars.

configure_tracing does nothing unless an exporter is passed in or one of
OTEL_EXPORTER_OTLP_ENDPOINT / OTEL_EXPORTER_OTLP_TRACES_ENDPOINT is set, so tests
and local runs never need a collector. OTEL_SDK_DISABLED=true turns tracing off
entirely, and OTEL_TRACES_EXPORTER=none turns off the env-selected exporter.
Spans go out over OTLP/HTTP. While a span is active, labkit.log lines carry its
trace_id next to request_id.

start_span keeps exception messages out of spans. shutdown_tracing sends the last spans
when a service stops, and limits how long that may take.
"""

import asyncio
import logging
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SimpleSpanProcessor,
    SpanExporter,
    SpanProcessor,
)

from labkit.log import add_handler_filter

_ENDPOINT_VARS = ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")

_logger = logging.getLogger("labkit.tracing")


def current_trace_id() -> str | None:
    """The active span's trace id as 32 lowercase hex characters, or None."""
    context = trace.get_current_span().get_span_context()
    if not context.is_valid:
        return None
    return trace.format_trace_id(context.trace_id)


class TraceIdFilter(logging.Filter):
    """Set record.trace_id from the active span; leave the record alone if none."""

    def filter(self, record: logging.LogRecord) -> bool:
        trace_id = current_trace_id()
        if trace_id is not None:
            record.trace_id = trace_id
        return True


def configure_tracing(
    service_name: str,
    exporter: SpanExporter | None = None,
    set_global: bool = True,
) -> TracerProvider | None:
    """Build a TracerProvider if tracing is asked for; otherwise return None.

    A passed exporter is wrapped in a SimpleSpanProcessor. Without one, an OTLP/HTTP
    exporter in a BatchSpanProcessor is used when an OTLP endpoint env var is set.
    OTEL_SERVICE_NAME, when set, overrides service_name.

    OTEL_SDK_DISABLED=true returns None, even with a passed exporter.
    OTEL_TRACES_EXPORTER=none skips the env-selected OTLP exporter but still honors a
    passed exporter, since the caller asked for it directly.
    """
    sdk_disabled = os.environ.get("OTEL_SDK_DISABLED", "").strip().lower() == "true"
    traces_exporter = os.environ.get("OTEL_TRACES_EXPORTER", "").strip().lower()
    if sdk_disabled:
        return None

    processor: SpanProcessor
    if exporter is not None:
        processor = SimpleSpanProcessor(exporter)
    elif traces_exporter != "none" and any(os.environ.get(var) for var in _ENDPOINT_VARS):
        processor = BatchSpanProcessor(OTLPSpanExporter())
    else:
        return None

    name = os.environ.get("OTEL_SERVICE_NAME") or service_name
    provider = TracerProvider(resource=Resource.create({SERVICE_NAME: name}))
    provider.add_span_processor(processor)
    if set_global:
        trace.set_tracer_provider(provider)
    add_handler_filter(TraceIdFilter())
    return provider


def shutdown_tracing(provider: TracerProvider | None, timeout_s: float = 5.0) -> None:
    """Send the spans that are still queued, but wait at most timeout_s. Never raises.

    The SDK's own shutdown waits up to 30 seconds for a collector that doesn't answer. Here
    it runs on a daemon thread, which can't keep the process alive once the wait is over.
    """
    if provider is None:
        return

    def shut_down() -> None:
        try:
            provider.shutdown()
        except Exception as exc:
            _logger.warning("tracing shutdown failed", extra={"error_type": type(exc).__name__})

    thread = threading.Thread(target=shut_down, name="labkit-tracing-shutdown", daemon=True)
    try:
        thread.start()
    except RuntimeError as exc:  # The process can't start another thread.
        _logger.warning("tracing shutdown failed", extra={"error_type": type(exc).__name__})
        return
    thread.join(timeout_s)
    if thread.is_alive():
        _logger.warning("tracing shutdown timed out", extra={"timeout_s": timeout_s})


def set_error(span: trace.Span, exc: BaseException) -> None:
    """Give span the status ERROR with exc's type name. Its message may quote a prompt."""
    span.set_status(trace.StatusCode.ERROR, type(exc).__name__)


@contextmanager
def start_span(
    tracer: trace.Tracer,
    name: str,
    *,
    context: Context | None = None,
    start_time: int | None = None,
) -> Iterator[trace.Span]:
    """Run the block in a new current span, which ends with the block.

    An exception that leaves the block goes through set_error, unless it is a cancellation:
    that isn't a failure. The SDK's own handling is off because it records the message.
    Pass an empty Context to start a new trace. start_time is in ns since the epoch.
    """
    with tracer.start_as_current_span(
        name,
        context=context,
        start_time=start_time,
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        try:
            yield span
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            set_error(span, exc)
            raise
