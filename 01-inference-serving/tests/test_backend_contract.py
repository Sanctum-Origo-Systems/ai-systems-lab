import dataclasses
import inspect
from typing import Protocol

import pytest
from lab_serving.backends.base import (
    BackendCapabilities,
    BackendError,
    BackendThrottled,
    EngineMetrics,
    GenerateRequest,
    InferenceBackend,
    StreamContractError,
    StreamEvent,
    check_stream_contract,
)


def tok(text="x"):
    return StreamEvent(kind="token", text=text)


USAGE = StreamEvent(kind="usage", prompt_tokens=4, output_tokens=2)
DONE = StreamEvent(kind="done", finish_reason="stop")
ERROR = StreamEvent(kind="error", text="engine failed")


@pytest.mark.parametrize(
    "events",
    [
        pytest.param([tok("a"), tok("b"), USAGE, DONE], id="tokens-usage-done"),
        pytest.param([USAGE, DONE], id="no-tokens-usage-done"),
        pytest.param([tok("a"), tok("b"), ERROR], id="tokens-error"),
        pytest.param([ERROR], id="lone-error"),
    ],
)
def test_valid_streams_pass(events):
    assert check_stream_contract(events) is None


def test_accepts_a_generator():
    assert check_stream_contract(e for e in [tok(), USAGE, DONE]) is None


@pytest.mark.parametrize(
    "events",
    [
        pytest.param([], id="empty"),
        pytest.param([tok(), USAGE, USAGE, DONE], id="two-usage"),
        pytest.param([tok(), USAGE, DONE, tok()], id="token-after-done"),
        pytest.param([tok(), USAGE], id="missing-done"),
        pytest.param([tok()], id="tokens-only"),
        pytest.param([ERROR, tok()], id="token-after-error"),
        pytest.param([ERROR, USAGE], id="usage-after-error"),
        pytest.param([ERROR, DONE], id="done-after-error"),
        pytest.param([ERROR, ERROR], id="error-after-error"),
        pytest.param([tok(), DONE], id="done-without-usage"),
        pytest.param([DONE], id="lone-done"),
        pytest.param([tok(), USAGE, tok(), DONE], id="token-between-usage-and-done"),
        pytest.param([tok(), USAGE, DONE, DONE], id="two-done"),
        pytest.param([tok(), USAGE, ERROR], id="usage-then-error"),
        pytest.param([StreamEvent(kind="bogus")], id="unknown-kind"),  # type: ignore[arg-type]
    ],
)
def test_invalid_streams_raise(events):
    with pytest.raises(StreamContractError):
        check_stream_contract(events)


@pytest.mark.parametrize(
    ("obj", "field"),
    [
        (GenerateRequest("r1", "hi", 8, 2), "prompt"),
        (StreamEvent(kind="token", text="a"), "text"),
        (
            BackendCapabilities(engine_metrics=True, prefix_caching=False, max_context_tokens=4096),
            "max_context_tokens",
        ),
        (
            EngineMetrics(
                num_requests_running=1,
                num_requests_waiting=0,
                kv_cache_usage=0.5,
                num_preemptions=0,
            ),
            "kv_cache_usage",
        ),
    ],
    ids=["GenerateRequest", "StreamEvent", "BackendCapabilities", "EngineMetrics"],
)
def test_dataclasses_are_frozen(obj, field):
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(obj, field, getattr(obj, field))


def test_generate_request_defaults():
    req = GenerateRequest(request_id="r1", prompt="hello", max_tokens=16, prompt_tokens=3)
    assert req.priority == "interactive"
    assert req.caller == "anonymous"
    assert req.deadline is None


def test_stream_event_optional_fields_have_defaults():
    event = StreamEvent(kind="done")
    assert event.text == ""
    assert event.prompt_tokens is None
    assert event.output_tokens is None
    assert event.finish_reason is None


def test_backend_throttled_is_a_backend_error():
    assert issubclass(BackendThrottled, BackendError)


@pytest.mark.parametrize("retry_after_s", [2.5, None])
def test_backend_throttled_carries_retry_after(retry_after_s):
    err = BackendThrottled(retry_after_s=retry_after_s)
    assert err.retry_after_s == retry_after_s
    with pytest.raises(BackendError):
        raise err


def test_inference_backend_is_a_protocol_with_the_documented_members():
    assert Protocol in InferenceBackend.__mro__
    annotations = inspect.get_annotations(InferenceBackend)
    assert {"name", "capabilities"} <= annotations.keys()
    assert callable(InferenceBackend.stream)
    assert inspect.iscoroutinefunction(InferenceBackend.engine_metrics)
    assert inspect.iscoroutinefunction(InferenceBackend.health)
    doc = " ".join(InferenceBackend.__doc__.split())
    assert "closing the stream iterator early" in doc.lower()
    assert "aborts the request upstream" in doc
