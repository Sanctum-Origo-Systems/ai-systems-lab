import json
from pathlib import Path

import httpx
import pytest
from lab_serving.backends.base import (
    BackendError,
    BackendThrottled,
    EngineMetrics,
    GenerateRequest,
    InferenceBackend,
    StreamEvent,
    check_stream_contract,
)
from lab_serving.backends.vllm import VllmBackend, parse_retry_after
from lab_serving.backends.vllm_metrics import parse_engine_metrics

pytestmark = pytest.mark.anyio

FIXTURES = Path(__file__).parent / "fixtures"
BASE_URL = "http://vllm.test:8000"
MODEL = "lab-test-model"

# What fixtures/vllm_chat_stream.txt holds.
FIXTURE_TEXT = "The lighthouse on Quillen Point blinks green."
FIXTURE_PROMPT_TOKENS = 14
FIXTURE_OUTPUT_TOKENS = 9
FIXTURE_FINISH_REASON = "stop"

REQUEST = GenerateRequest(
    request_id="req-7f3a", prompt="Describe the lighthouse.", max_tokens=32, prompt_tokens=5
)


def make(handler, base_url=BASE_URL, max_context_tokens=4096):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return VllmBackend(base_url, MODEL, client, max_context_tokens=max_context_tokens)


def chunk(content=None, role=None, finish_reason=None):
    delta = {}
    if role is not None:
        delta["role"] = role
    if content is not None:
        delta["content"] = content
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "model": MODEL,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }


def usage_chunk(prompt_tokens=3, completion_tokens=2):
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "model": MODEL,
        "choices": [],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


def sse(*items) -> bytes:
    """Encode chunks as SSE; str items (like "[DONE]") are sent verbatim."""
    out = []
    for item in items:
        data = item if isinstance(item, str) else json.dumps(item)
        out.append(f"data: {data}\n\n")
    return "".join(out).encode()


def streaming(body: bytes):
    def handler(request):
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    return handler


class RecordingStream(httpx.AsyncByteStream):
    """A response body that yields parts, optionally then fails, and records aclose()."""

    def __init__(self, parts, fail_with=None):
        self.parts = parts
        self.fail_with = fail_with
        self.closed = False

    async def __aiter__(self):
        for part in self.parts:
            yield part
        if self.fail_with is not None:
            raise self.fail_with

    async def aclose(self):
        self.closed = True


async def collect(backend, request=REQUEST):
    return [event async for event in backend.stream(request)]


async def test_replaying_the_recorded_stream_follows_the_contract_and_matches_the_fixture():
    body = (FIXTURES / "vllm_chat_stream.txt").read_bytes()
    events = await collect(make(streaming(body)))

    check_stream_contract(events)
    tokens = [e for e in events if e.kind == "token"]
    assert "".join(e.text for e in tokens) == FIXTURE_TEXT
    assert all(e.text for e in tokens)
    (usage,) = [e for e in events if e.kind == "usage"]
    assert usage.prompt_tokens == FIXTURE_PROMPT_TOKENS
    assert usage.output_tokens == FIXTURE_OUTPUT_TOKENS
    assert events[-1] == StreamEvent(kind="done", finish_reason=FIXTURE_FINISH_REASON)


async def test_role_only_and_empty_content_deltas_yield_no_token():
    body = sse(
        chunk(role="assistant"),
        chunk(role="assistant", content=""),
        chunk(content=""),
        chunk(content="Hi"),
        chunk(content="", finish_reason="length"),
        usage_chunk(),
        "[DONE]",
    )
    events = await collect(make(streaming(body)))

    check_stream_contract(events)
    assert [e for e in events if e.kind == "token"] == [StreamEvent(kind="token", text="Hi")]
    assert events[-1] == StreamEvent(kind="done", finish_reason="length")


async def test_done_carries_the_last_finish_reason_and_usage_comes_just_before_it():
    body = sse(
        chunk(content="a"), chunk(content="b", finish_reason="stop"), usage_chunk(), "[DONE]"
    )
    events = await collect(make(streaming(body)))

    assert events == [
        StreamEvent(kind="token", text="a"),
        StreamEvent(kind="token", text="b"),
        StreamEvent(kind="usage", prompt_tokens=3, output_tokens=2),
        StreamEvent(kind="done", finish_reason="stop"),
    ]


@pytest.mark.parametrize("base_url", [BASE_URL, BASE_URL + "/"])
async def test_request_is_a_streaming_chat_completion_tagged_with_the_request_id(base_url):
    captured = []

    def handler(request):
        captured.append(request)
        return httpx.Response(200, content=sse(usage_chunk(), "[DONE]"))

    await collect(make(handler, base_url=base_url))

    (request,) = captured
    assert request.method == "POST"
    assert str(request.url) == f"{BASE_URL}/v1/chat/completions"
    assert request.headers["X-Request-Id"] == REQUEST.request_id
    assert json.loads(request.content) == {
        "model": MODEL,
        "messages": [{"role": "user", "content": REQUEST.prompt}],
        "max_tokens": REQUEST.max_tokens,
        "stream": True,
        "stream_options": {"include_usage": True},
    }


@pytest.mark.parametrize("status", [429, 503])
async def test_throttle_statuses_raise_backend_throttled_with_retry_after(status):
    def handler(request):
        return httpx.Response(status, headers={"Retry-After": "2"}, content=b"slow down")

    stream = make(handler).stream(REQUEST)
    with pytest.raises(BackendThrottled) as excinfo:
        await anext(stream)
    assert excinfo.value.retry_after_s == 2
    assert str(status) in str(excinfo.value)
    assert excinfo.value.code == f"http_{status}"


@pytest.mark.parametrize(
    "headers",
    [{}, {"Retry-After": "Wed, 09 Dec 2026 07:28:00 GMT"}],
    ids=["no-header", "http-date"],
)
async def test_throttle_without_a_numeric_retry_after_has_none(headers):
    def handler(request):
        return httpx.Response(429, headers=headers)

    with pytest.raises(BackendThrottled) as excinfo:
        await anext(make(handler).stream(REQUEST))
    assert excinfo.value.retry_after_s is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [("2", 2.0), (" 1.5 ", 1.5), ("0", 0.0), ("-1", None), ("inf", None), ("nan", None)],
)
def test_parse_retry_after(value, expected):
    assert parse_retry_after(value) == expected


@pytest.mark.parametrize("status", [400, 404, 500, 502])
async def test_other_error_statuses_raise_backend_error_naming_the_status_not_the_body(status):
    secret = "upstream-body-must-not-leak"

    def handler(request):
        return httpx.Response(status, content=secret.encode())

    with pytest.raises(BackendError) as excinfo:
        await anext(make(handler).stream(REQUEST))
    assert not isinstance(excinfo.value, BackendThrottled)
    assert str(status) in str(excinfo.value)
    assert secret not in str(excinfo.value)
    assert excinfo.value.code == f"http_{status}"


def _refuse(request):
    raise httpx.ConnectError("connection refused", request=request)


async def test_connection_failure_raises_backend_error_with_the_type_as_code():
    with pytest.raises(BackendError) as excinfo:
        await anext(make(_refuse).stream(REQUEST))
    assert excinfo.value.code == "ConnectError"


@pytest.mark.parametrize(
    "respond", [lambda request: httpx.Response(503), _refuse], ids=["503", "connect-error"]
)
async def test_failures_are_not_retried(respond):
    calls = []

    def handler(request):
        calls.append(request)
        return respond(request)

    with pytest.raises(BackendError):
        await collect(make(handler))
    assert len(calls) == 1


async def test_transport_failure_mid_stream_ends_with_an_error_event():
    body = RecordingStream(
        [sse(chunk(content="Hel")), sse(chunk(content="lo"))],
        fail_with=httpx.ReadError("connection reset"),
    )
    events = await collect(make(lambda request: httpx.Response(200, stream=body)))

    check_stream_contract(events)
    assert [e.text for e in events if e.kind == "token"] == ["Hel", "lo"]
    assert events[-1].kind == "error"
    assert body.closed


async def test_stream_ending_without_done_ends_with_an_error_event():
    # The usage chunk arrived, but [DONE] did not: no usage event may be emitted.
    body = sse(chunk(content="a", finish_reason="stop"), usage_chunk())
    events = await collect(make(streaming(body)))

    check_stream_contract(events)
    assert [e.kind for e in events] == ["token", "error"]


async def test_done_without_a_usage_chunk_ends_with_error_not_done():
    body = sse(chunk(content="a", finish_reason="stop"), "[DONE]")
    events = await collect(make(streaming(body)))

    check_stream_contract(events)
    assert [e.kind for e in events] == ["token", "error"]


@pytest.mark.parametrize(
    "bad",
    [
        "{not json",
        "[1, 2]",
        {"choices": "nope"},
        {"choices": [], "usage": {"prompt_tokens": 3}},
    ],
    ids=["invalid-json", "not-an-object", "choices-not-a-list", "usage-missing-completion"],
)
async def test_malformed_chunk_ends_with_an_error_event(bad):
    body = sse(chunk(content="a"), bad, usage_chunk(), "[DONE]")
    events = await collect(make(streaming(body)))

    check_stream_contract(events)
    assert [e.kind for e in events] == ["token", "error"]


async def test_closing_the_stream_early_closes_the_http_response():
    body = RecordingStream(
        [sse(chunk(content="one")), sse(chunk(content="two")), sse(usage_chunk(), "[DONE]")]
    )
    stream = make(lambda request: httpx.Response(200, stream=body)).stream(REQUEST)

    first = await anext(stream)
    assert first == StreamEvent(kind="token", text="one")
    assert not body.closed
    await stream.aclose()
    assert body.closed


async def test_engine_metrics_parses_the_metrics_page():
    text = (FIXTURES / "vllm_metrics_current.txt").read_text()
    captured = []

    def handler(request):
        captured.append(request)
        return httpx.Response(200, text=text)

    metrics = await make(handler).engine_metrics()

    assert metrics == parse_engine_metrics(text)
    assert isinstance(metrics, EngineMetrics)
    (request,) = captured
    assert request.method == "GET"
    assert str(request.url) == f"{BASE_URL}/metrics"


def _metrics_without_waiting():
    lines = (FIXTURES / "vllm_metrics_current.txt").read_text().splitlines()
    return "\n".join(line for line in lines if "num_requests_waiting" not in line) + "\n"


@pytest.mark.parametrize(
    "handler",
    [
        lambda request: httpx.Response(
            500, text=(FIXTURES / "vllm_metrics_current.txt").read_text()
        ),
        _refuse,
        lambda request: httpx.Response(200, text="this is { not exposition text"),
        lambda request: httpx.Response(200, text=_metrics_without_waiting()),
    ],
    ids=["status-500", "connect-error", "unparseable", "missing-required-metric"],
)
async def test_engine_metrics_returns_none_instead_of_raising(handler):
    assert await make(handler).engine_metrics() is None


async def test_health_is_true_for_200_and_gets_the_health_path():
    captured = []

    def handler(request):
        captured.append(request)
        return httpx.Response(200)

    assert await make(handler).health() is True
    (request,) = captured
    assert request.method == "GET"
    assert str(request.url) == f"{BASE_URL}/health"


@pytest.mark.parametrize(
    "handler",
    [
        lambda request: httpx.Response(204),
        lambda request: httpx.Response(500),
        lambda request: httpx.Response(503),
        _refuse,
    ],
    ids=["204", "500", "503", "connect-error"],
)
async def test_health_is_false_otherwise(handler):
    assert await make(handler).health() is False


def test_identity_and_capabilities():
    backend = make(streaming(b""), max_context_tokens=16384)
    as_protocol: InferenceBackend = backend
    assert as_protocol.name == "vllm"
    assert backend.capabilities.engine_metrics is True
    assert backend.capabilities.prefix_caching is True
    assert backend.capabilities.max_context_tokens == 16384
