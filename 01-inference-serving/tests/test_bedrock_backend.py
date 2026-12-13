import asyncio
import os
import threading
import traceback
from types import SimpleNamespace

import anyio
import boto3
import pytest
from anyio import to_thread
from botocore.eventstream import ChecksumMismatch, EventStream
from botocore.exceptions import ClientError, EndpointConnectionError, EventStreamError
from botocore.loaders import Loader
from botocore.model import ServiceModel
from botocore.parsers import ResponseParserError
from botocore.validate import ParamValidator
from lab_serving.admission import streaming
from lab_serving.admission.policy import policy_from_settings
from lab_serving.backends import bedrock
from lab_serving.backends.base import (
    BackendError,
    BackendThrottled,
    GenerateRequest,
    InferenceBackend,
    StreamEvent,
    check_stream_contract,
)
from lab_serving.backends.bedrock import BedrockBackend
from lab_serving.clock import VirtualClock
from lab_serving.composition import build_backend
from lab_serving.settings import ServingSettings
from labkit.settings import SettingsError, load_settings
from urllib3.exceptions import ProtocolError, ReadTimeoutError

pytestmark = pytest.mark.anyio

MODEL_ID = "example.fictional-model-v1"
PROMPT = "Describe the lighthouse on Quillen Point."
REQUEST = GenerateRequest(request_id="req-7f3a", prompt=PROMPT, max_tokens=32, prompt_tokens=11)

# AWS validation messages can quote the request, so every stubbed one does.
AWS_MESSAGE = f"rejected input: {PROMPT}"


def join_threads_started_since(before):
    for thread in set(threading.enumerate()) - before:
        thread.join(timeout=5)
        assert not thread.is_alive(), f"{thread} is still running"


@pytest.fixture(autouse=True)
def no_thread_outlives_its_test():
    """anyio stops its idle workers when the test's event loop ends, so a worker that is
    still alive after that is stuck in a blocking call."""
    before = set(threading.enumerate())
    yield
    join_threads_started_since(before)


async def until(condition):
    """Let other tasks run until a worker thread has made the condition true."""
    with anyio.fail_after(5):
        while not condition():
            await asyncio.sleep(0)


class Gate:
    """Holds a worker thread in a blocking call until the test opens it."""

    def __init__(self):
        self.reached = threading.Event()
        self.passed = threading.Event()
        self._open = threading.Event()

    def wait(self):
        self.reached.set()
        # The timeout only bounds a failing run, where nothing opens the gate.
        self._open.wait(timeout=10)
        self.passed.set()

    def open(self):
        self._open.set()


class StubEventStream:
    """Stands in for botocore's EventStream: yields events, then optionally raises.

    Records the thread of every read and close, so tests can check that none of them
    ran on the event loop. It has no _raw_stream, as if botocore had renamed it.
    """

    def __init__(self, events=(), fail_with=None, close_error=None, close_gate=None):
        self._events = iter(events)
        self._fail_with = fail_with
        self._close_error = close_error
        self._close_gate = close_gate
        self.read_threads = []
        self.close_threads = []

    def __iter__(self):
        return self

    def __next__(self):
        self.read_threads.append(threading.get_ident())
        for event in self._events:
            return event
        if self._fail_with is not None:
            raise self._fail_with
        raise StopIteration

    def close(self):
        self.close_threads.append(threading.get_ident())
        if self._close_gate is not None:
            self._close_gate.wait()
        if self._close_error is not None:
            raise self._close_error


class StubClient:
    """A bedrock-runtime client whose converse_stream returns a stream or raises."""

    def __init__(self, stream=None, fail_with=None, gate=None):
        self._stream = stream
        self._fail_with = fail_with
        self._gate = gate
        self.calls = []
        self.call_threads = []

    def converse_stream(self, **kwargs):
        self.calls.append(kwargs)
        self.call_threads.append(threading.get_ident())
        if self._gate is not None:
            self._gate.wait()
        if self._fail_with is not None:
            raise self._fail_with
        return {"stream": self._stream}


def text(value):
    return {"contentBlockDelta": {"delta": {"text": value}, "contentBlockIndex": 0}}


def delta(value):
    return {"contentBlockDelta": {"delta": value, "contentBlockIndex": 0}}


def stop(reason="end_turn"):
    return {"messageStop": {"stopReason": reason}}


def metadata(**usage):
    return {"metadata": {"usage": usage, "metrics": {"latencyMs": 12}}}


USAGE = metadata(inputTokens=11, outputTokens=2, totalTokens=13)


def call_error(code):
    return ClientError({"Error": {"Code": code, "Message": AWS_MESSAGE}}, "ConverseStream")


def stream_error(code):
    return EventStreamError({"Error": {"Code": code, "Message": AWS_MESSAGE}}, "ConverseStream")


def read_timeout():
    return ReadTimeoutError(None, None, AWS_MESSAGE)


async def collect(client):
    return [event async for event in BedrockBackend(MODEL_ID, client).stream(REQUEST)]


async def replay(*events, fail_with=None):
    """Stream the stubbed events, check the contract, and return the StreamEvents."""
    out = await collect(StubClient(StubEventStream(events, fail_with=fail_with)))
    check_stream_contract(out)
    return out


# --- request and event mapping ---


async def test_text_deltas_become_tokens_then_usage_then_done():
    events = await replay(
        {"messageStart": {"role": "assistant"}}, text("It "), text("blinks."), stop(), USAGE
    )

    assert events == [
        StreamEvent(kind="token", text="It "),
        StreamEvent(kind="token", text="blinks."),
        StreamEvent(kind="usage", prompt_tokens=11, output_tokens=2),
        StreamEvent(kind="done", finish_reason="stop"),
    ]


@pytest.mark.parametrize(
    "silent",
    [
        text(""),
        delta({"reasoningContent": {"text": "thinking"}}),
        delta({"toolUse": {"input": "{}"}}),
        {"messageStart": {"role": "assistant"}},
        {"contentBlockStart": {"start": {}, "contentBlockIndex": 0}},
        {"contentBlockStop": {"contentBlockIndex": 0}},
        {"somethingNew": {"text": "not a token"}},
    ],
    ids=lambda event: "-".join([*event, *event.get("contentBlockDelta", {}).get("delta", {})]),
)
async def test_events_without_answer_text_yield_nothing(silent):
    events = await replay(silent, text("Hi"), silent, stop(), USAGE)

    assert [e.kind for e in events] == ["token", "usage", "done"]
    assert events[0].text == "Hi"


@pytest.mark.parametrize(
    ("stop_reason", "finish_reason"),
    [
        ("max_tokens", "length"),
        ("end_turn", "stop"),
        ("stop_sequence", "stop"),
        ("guardrail_intervened", "guardrail_intervened"),
    ],
)
async def test_stop_reason_maps_to_finish_reason(stop_reason, finish_reason):
    events = await replay(text("Hi"), stop(stop_reason), USAGE)

    assert events[-1] == StreamEvent(kind="done", finish_reason=finish_reason)


@pytest.mark.parametrize(
    "tail",
    [
        [USAGE],
        [stop()],
        [stop(), {"metadata": {"metrics": {"latencyMs": 12}}}],
        [stop(), metadata(inputTokens=11)],
        [stop(), metadata(outputTokens=2)],
        [stop(), metadata(inputTokens="11", outputTokens=2)],
        [stop(), metadata(inputTokens=11, outputTokens=2.5)],
    ],
    ids=[
        "no-message-stop",
        "no-metadata",
        "no-usage",
        "no-output-count",
        "no-input-count",
        "string-input-count",
        "float-output-count",
    ],
)
async def test_incomplete_stream_ends_in_an_error_event(tail):
    events = await replay(text("Hi"), *tail)

    assert [e.kind for e in events] == ["token", "error"]


async def test_request_arguments_are_exact_and_valid_for_the_service_model():
    client = StubClient(StubEventStream([stop(), USAGE]))
    await collect(client)

    (sent,) = client.calls
    assert sent == {
        "modelId": MODEL_ID,
        "messages": [{"role": "user", "content": [{"text": PROMPT}]}],
        "inferenceConfig": {"maxTokens": 32},
    }
    # botocore ships the service model as a data file, so this needs no client or network.
    service = ServiceModel(Loader().load_service_model("bedrock-runtime", "service-2"))
    shape = service.operation_model("ConverseStream").input_shape
    report = ParamValidator().validate(sent, shape)
    assert not report.has_errors(), report.generate_report()


# --- failures of the converse_stream call ---


async def test_throttled_call_raises_backend_throttled():
    with pytest.raises(BackendThrottled) as excinfo:
        await collect(StubClient(fail_with=call_error("ThrottlingException")))

    assert excinfo.value.retry_after_s is None
    assert "ThrottlingException" in str(excinfo.value)


@pytest.mark.parametrize(
    ("failure", "named"),
    [
        (call_error("ValidationException"), "ValidationException"),
        (call_error("AccessDeniedException"), "AccessDeniedException"),
        (ClientError({}, "ConverseStream"), "ClientError"),
        (EndpointConnectionError(endpoint_url=AWS_MESSAGE), "EndpointConnectionError"),
    ],
    ids=["validation", "access-denied", "no-code", "botocore-error"],
)
async def test_other_call_failures_raise_backend_error_naming_the_cause(failure, named):
    with pytest.raises(BackendError) as excinfo:
        await collect(StubClient(fail_with=failure))

    assert not isinstance(excinfo.value, BackendThrottled)
    assert named in str(excinfo.value)


# --- failures while reading the stream ---


async def test_stream_throttled_before_the_first_token_raises_backend_throttled():
    # An empty delta is not a token, so nothing has reached the caller yet.
    source = StubEventStream([text("")], fail_with=stream_error("throttlingException"))

    with pytest.raises(BackendThrottled) as excinfo:
        await collect(StubClient(source))

    assert excinfo.value.retry_after_s is None
    assert "throttlingException" in str(excinfo.value)
    assert len(source.close_threads) == 1


async def test_stream_throttled_after_the_first_token_ends_in_an_error_event():
    events = await replay(text("Hi"), fail_with=stream_error("throttlingException"))

    assert [e.kind for e in events] == ["token", "error"]
    assert "throttlingException" in events[-1].text


@pytest.mark.parametrize("before", [[], [text("Hi")]], ids=["first-read", "after-a-token"])
@pytest.mark.parametrize(
    ("failure", "named"),
    [
        (stream_error("modelStreamErrorException"), "modelStreamErrorException"),
        (read_timeout(), "ReadTimeoutError"),
        (ProtocolError(AWS_MESSAGE), "ProtocolError"),
        (EndpointConnectionError(endpoint_url=AWS_MESSAGE), "EndpointConnectionError"),
        (ChecksumMismatch(1, 2), "ChecksumMismatch"),
        (ResponseParserError(AWS_MESSAGE), "ResponseParserError"),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
async def test_other_stream_failures_end_in_an_error_event(before, failure, named):
    events = await replay(*before, fail_with=failure)

    assert [e.kind for e in events] == ["token"] * len(before) + ["error"]
    assert named in events[-1].text


async def test_failure_after_usage_arrived_ends_in_error_without_a_usage_event():
    events = await replay(text("Hi"), stop(), USAGE, fail_with=read_timeout())

    assert [e.kind for e in events] == ["token", "error"]


# --- the prompt never leaks ---


@pytest.mark.parametrize(
    "client",
    [
        StubClient(fail_with=call_error("ThrottlingException")),
        StubClient(fail_with=call_error("ValidationException")),
        StubClient(fail_with=EndpointConnectionError(endpoint_url=AWS_MESSAGE)),
        StubClient(StubEventStream(fail_with=stream_error("throttlingException"))),
    ],
    ids=["throttled-call", "rejected-call", "botocore-error", "throttled-stream"],
)
async def test_raised_errors_never_contain_the_aws_message(client):
    with pytest.raises(BackendError) as excinfo:
        await collect(client)

    assert PROMPT not in str(excinfo.value)
    # A logged traceback must not show it through the chained AWS exception either.
    assert PROMPT not in "".join(traceback.format_exception(excinfo.value))


@pytest.mark.parametrize(
    "failure",
    [stream_error("validationException"), stream_error("throttlingException"), read_timeout()],
    ids=["validation", "throttling", "read-timeout"],
)
async def test_error_events_never_contain_the_aws_message(failure):
    events = await replay(text("Hi"), fail_with=failure)

    assert events[-1].kind == "error"
    assert PROMPT not in events[-1].text


# --- threads and closing ---


async def test_client_calls_never_run_on_the_event_loop_thread():
    source = StubEventStream([text("Hi"), stop(), USAGE])
    client = StubClient(source)
    await collect(client)

    assert len(client.call_threads) == 1
    assert len(source.read_threads) == 4  # three events and the end of the stream
    assert len(source.close_threads) == 1
    threads = {*client.call_threads, *source.read_threads, *source.close_threads}
    assert threading.get_ident() not in threads


async def test_other_tasks_progress_while_a_read_is_blocked():
    reading = threading.Event()
    release = threading.Event()

    def blocking_events():
        reading.set()
        # The timeout only bounds a failing run, where the loop is stuck in this wait.
        assert release.wait(timeout=5), "the event loop was blocked by the read"
        yield from [text("Hi"), stop(), USAGE]

    async def other_task():
        while not reading.is_set():
            await asyncio.sleep(0)
        release.set()

    client = StubClient(StubEventStream(blocking_events()))
    events, _ = await asyncio.gather(collect(client), other_task())

    assert [e.kind for e in events] == ["token", "usage", "done"]


CLOSE_ERRORS = pytest.mark.parametrize(
    "close_error", [None, OSError("already closed")], ids=["closes", "close-fails"]
)


@CLOSE_ERRORS
async def test_event_stream_is_closed_once_after_completion(close_error):
    source = StubEventStream([text("Hi"), stop(), USAGE], close_error=close_error)
    events = await collect(StubClient(source))

    assert [e.kind for e in events] == ["token", "usage", "done"]
    assert len(source.close_threads) == 1


@CLOSE_ERRORS
async def test_event_stream_is_closed_once_after_a_stream_failure(close_error):
    source = StubEventStream([text("Hi")], fail_with=read_timeout(), close_error=close_error)
    events = await collect(StubClient(source))

    assert [e.kind for e in events] == ["token", "error"]
    assert len(source.close_threads) == 1


@CLOSE_ERRORS
async def test_event_stream_is_closed_once_when_the_iterator_is_closed_early(close_error):
    source = StubEventStream([text("one"), text("two"), stop(), USAGE], close_error=close_error)
    stream = BedrockBackend(MODEL_ID, StubClient(source)).stream(REQUEST)

    assert await anext(stream) == StreamEvent(kind="token", text="one")
    assert source.close_threads == []
    await stream.aclose()

    assert len(source.close_threads) == 1
    assert len(source.read_threads) == 1


class StubRawStream:
    """Stands in for the urllib3 response under an EventStream; records what closes it."""

    def __init__(self, shutdown_error=None):
        self._shutdown_error = shutdown_error
        self.gate = Gate()
        self.calls = []

    def stream(self):
        """Like a socket read on a silent stream: only shutdown() ends it."""
        self.gate.wait()
        yield from ()

    def shutdown(self):
        self.calls.append("shutdown")
        if self._shutdown_error is not None:
            raise self._shutdown_error
        self.gate.open()

    def close(self):
        self.calls.append("close")


async def cancel_at(gate, client, how):
    """Consume stream() until a thread reaches the gate, cancel it, and wait for it to end.

    Returns the text of the events the consumer received.
    """
    received = []
    scope = anyio.CancelScope()

    async def consume():
        with scope:
            async for event in BedrockBackend(MODEL_ID, client).stream(REQUEST):
                received.append(event.text)

    task = asyncio.create_task(consume())
    await until(gate.reached.is_set)
    if how == "scope":
        scope.cancel()
    else:
        task.cancel()
    await asyncio.wait([task])
    assert scope.cancelled_caught == (how == "scope")
    assert task.cancelled() == (how == "task")
    return received


# A cancelled anyio scope, which is how Starlette ends a response whose client left,
# cancels every later await as well, including the ones in cleanup code. Task.cancel()
# cancels only the current one.
CANCELLED_BY = pytest.mark.parametrize("how", ["scope", "task"])


@CLOSE_ERRORS
async def test_event_stream_is_closed_once_when_a_cancel_scope_ends_a_blocked_read(close_error):
    gate = Gate()

    def blocking_events():
        yield text("one")
        gate.wait()
        yield text("two")
        yield text("three")

    source = StubEventStream(blocking_events(), close_error=close_error)
    received = await cancel_at(gate, StubClient(source), "scope")

    assert not gate.passed.is_set(), "stream() waited for the blocked read"
    assert len(source.close_threads) == 1

    gate.open()
    await until(gate.passed.is_set)
    # The abandoned read's event is dropped, and nothing is read after it.
    assert received == ["one"]
    assert len(source.read_threads) == 2
    assert len(source.close_threads) == 1


@CANCELLED_BY
async def test_cancelling_shuts_down_a_real_event_stream_to_end_its_blocked_read(how):
    raw = StubRawStream()
    source = EventStream(raw, output_shape=None, parser=None, operation_name="ConverseStream")

    received = await cancel_at(raw.gate, StubClient(source), how)

    assert received == []
    assert raw.calls == ["shutdown", "close"]
    # Only shutdown() opens this gate. The autouse fixture checks that the thread ended.
    await until(raw.gate.passed.is_set)


async def test_event_stream_is_closed_once_when_its_shutdown_fails():
    raw = StubRawStream(shutdown_error=RuntimeError("connection already released"))
    source = EventStream(raw, output_shape=None, parser=None, operation_name="ConverseStream")

    await cancel_at(raw.gate, StubClient(source), "scope")
    raw.gate.open()

    assert raw.calls == ["shutdown", "close"]


@CANCELLED_BY
async def test_stream_returned_after_a_cancellation_is_closed_by_the_calling_thread(how):
    gate = Gate()
    source = StubEventStream([text("Hi"), stop(), USAGE])
    client = StubClient(source, gate=gate)

    received = await cancel_at(gate, client, how)

    assert not gate.passed.is_set(), "stream() waited for the converse_stream call"
    assert source.close_threads == []

    gate.open()
    await until(lambda: source.close_threads)
    assert source.close_threads == client.call_threads
    assert source.read_threads == []
    assert received == []


async def test_stream_returned_just_before_a_cancellation_is_closed_by_the_request(monkeypatch):
    source = StubEventStream([text("Hi"), stop(), USAGE])
    client = StubClient(source)
    scope = anyio.CancelScope()

    async def run_sync(func, *args, **kwargs):
        result = await to_thread.run_sync(func, *args, **kwargs)
        if not scope.cancel_called:
            # The worker thread is done, but stream() never gets to see its result.
            scope.cancel()
            await asyncio.sleep(0)
        return result

    monkeypatch.setattr(bedrock, "to_thread", SimpleNamespace(run_sync=run_sync))
    with scope:
        await collect(client)

    assert scope.cancelled_caught
    assert len(client.calls) == 1
    assert source.read_threads == []
    assert len(source.close_threads) == 1


async def test_cancelling_before_the_call_starts_makes_no_call():
    client = StubClient(StubEventStream([stop(), USAGE]))

    with anyio.CancelScope() as scope:
        scope.cancel()
        await collect(client)

    assert scope.cancelled_caught
    assert client.calls == []


@pytest.mark.parametrize("blocked", ["call", "read"])
def test_a_failure_after_the_cancellation_is_ignored_and_not_logged(blocked, caplog):
    gate = Gate()

    def failing_read():
        gate.wait()
        raise read_timeout()
        yield  # Makes this a generator.

    if blocked == "call":
        client = StubClient(fail_with=call_error("ThrottlingException"), gate=gate)
    else:
        client = StubClient(StubEventStream(failing_read()))

    before = set(threading.enumerate())
    assert asyncio.run(cancel_at(gate, client, "scope")) == []
    gate.open()
    join_threads_started_since(before)

    assert gate.passed.is_set()
    assert caplog.records == []


async def test_a_close_that_hangs_is_abandoned(monkeypatch):
    monkeypatch.setattr(bedrock, "CLOSE_TIMEOUT_S", 0.05)
    gate = Gate()
    source = StubEventStream([text("Hi"), stop(), USAGE], close_gate=gate)

    events = await collect(StubClient(source))

    assert not gate.passed.is_set(), "stream() waited for close() to return"
    assert [e.kind for e in events] == ["token", "usage", "done"]
    gate.open()


def test_the_close_bound_is_two_seconds_and_fits_in_the_responses_own_bound():
    assert bedrock.CLOSE_TIMEOUT_S == 2
    assert bedrock.CLOSE_TIMEOUT_S < streaming.CLOSE_TIMEOUT_S


async def test_event_stream_is_closed_when_the_default_thread_pool_is_full():
    source = StubEventStream([text("one"), stop(), USAGE])
    stream = BedrockBackend(MODEL_ID, StubClient(source)).stream(REQUEST)
    await anext(stream)

    limiter = to_thread.current_default_thread_limiter()
    other_streams = [object() for _ in range(int(limiter.total_tokens))]
    for other in other_streams:
        limiter.acquire_on_behalf_of_nowait(other)
    closing = asyncio.create_task(stream.aclose())
    try:
        await until(lambda: source.close_threads)
    finally:
        # The close is shielded, so if it did wait for the pool, only a free thread ends it.
        for other in other_streams:
            limiter.release_on_behalf_of(other)
        await closing

    assert len(source.close_threads) == 1


# --- identity, capabilities and composition ---


async def test_identity_capabilities_metrics_and_health():
    backend: InferenceBackend = BedrockBackend(MODEL_ID, StubClient(), max_context_tokens=16384)

    assert backend.name == "bedrock"
    assert backend.capabilities.engine_metrics is False
    assert backend.capabilities.prefix_caching is False
    assert backend.capabilities.max_context_tokens == 16384
    assert await backend.engine_metrics() is None
    assert await backend.health() is True


def test_max_context_tokens_defaults_to_8192():
    assert BedrockBackend(MODEL_ID, StubClient()).capabilities.max_context_tokens == 8192


@pytest.fixture
def bedrock_env(monkeypatch):
    for name in list(os.environ):
        if name.startswith("LAB_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("LAB_INFERENCE_BACKEND", "bedrock")
    monkeypatch.setenv("LAB_BEDROCK_MODEL_ID", MODEL_ID)
    monkeypatch.setenv("LAB_AWS_REGION", "eu-west-1")


@pytest.fixture
def patched_boto3(monkeypatch):
    """Replace boto3.client; returns the stub it hands out and the calls it received."""
    client = StubClient(StubEventStream([text("Hi"), stop(), USAGE]))
    calls = []

    def fake_client(*args, **kwargs):
        calls.append((args, kwargs))
        return client

    monkeypatch.setattr(boto3, "client", fake_client)
    return client, calls


async def test_builder_configures_the_client_and_backend_from_settings(
    monkeypatch, bedrock_env, patched_boto3
):
    monkeypatch.setenv("LAB_BEDROCK_MAX_CONTEXT_TOKENS", "200000")
    client, calls = patched_boto3

    backend = build_backend(load_settings(ServingSettings), VirtualClock(start=0.0))

    ((args, kwargs),) = calls
    config = kwargs.pop("config")
    assert args == ("bedrock-runtime",)
    assert kwargs == {"region_name": "eu-west-1"}
    assert config.connect_timeout == 5
    assert config.read_timeout == 60
    assert config.retries == {"total_max_attempts": 1}
    assert isinstance(backend, BedrockBackend)
    assert backend.capabilities.max_context_tokens == 200000

    events = [event async for event in backend.stream(REQUEST)]
    assert [e.kind for e in events] == ["token", "usage", "done"]
    assert client.calls[0]["modelId"] == MODEL_ID


def test_builder_without_a_model_id_names_the_variable(patched_boto3):
    # model_construct skips the settings validator that normally catches this first.
    settings = ServingSettings.model_construct(inference_backend="bedrock", bedrock_model_id=None)

    with pytest.raises(SettingsError, match="LAB_BEDROCK_MODEL_ID"):
        build_backend(settings, VirtualClock(start=0.0))


def test_engine_metrics_policy_is_refused_on_bedrock(monkeypatch, bedrock_env, patched_boto3):
    monkeypatch.setenv("LAB_ADMISSION_POLICY", "engine_metrics")
    settings = load_settings(ServingSettings)
    clock = VirtualClock(start=0.0)

    with pytest.raises(SettingsError) as excinfo:
        policy_from_settings(settings, build_backend(settings, clock), clock)

    message = str(excinfo.value)
    assert "LAB_ADMISSION_POLICY" in message
    assert "LAB_INFERENCE_BACKEND" in message
    assert "'bedrock'" in message
