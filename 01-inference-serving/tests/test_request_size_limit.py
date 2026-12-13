"""The limit on the request body, over the ASGI app and on read_limited_body itself."""

import asyncio
import json
import logging
import os

import pytest
from lab_serving.admission.app import create_app
from lab_serving.admission.body import BodyTooLarge, read_limited_body
from lab_serving.admission.policy import TokenBudgetPolicy
from lab_serving.backends.fake import FakeBackend
from lab_serving.clock import VirtualClock
from lab_serving.settings import ServingSettings
from lab_serving.sim.engine import SimConfig
from labkit.metrics import render
from labkit.settings import SettingsError, load_settings
from prometheus_client import CollectorRegistry
from starlette.requests import ClientDisconnect, Request

PROMPT = "fictitious zebra prompt"
BODY = json.dumps({"prompt": PROMPT, "max_tokens": 4}).encode()
LIMIT = len(BODY)
TOO_LARGE = BODY + b" "  # Still valid JSON, so only its size can be wrong.
DISCONNECT = object()


class RecordingPolicy(TokenBudgetPolicy):
    def __init__(self, clock):
        super().__init__(1000, 4, clock, retry_after_s=1)
        self.decided = 0

    async def decide(self, request):
        self.decided += 1
        return await super().decide(request)


class RecordingBackend(FakeBackend):
    def __init__(self, clock):
        config = SimConfig(
            kv_bytes_per_token=1, kv_budget_bytes=16 * 1024, block_size=16, max_num_seqs=8
        )
        super().__init__(config, clock, step_seconds=0.5)
        self.requests = []

    def stream(self, request):
        self.requests.append(request)
        return super().stream(request)


class Upload:
    """The client's side of one request: what it sends, and how often it was asked to."""

    def __init__(
        self, *chunks, content_length=None, content_type="application/json", deadline=None
    ):
        self.receives = 0
        self._chunks = chunks
        headers = {
            "content-type": content_type,
            "content-length": content_length,
            "x-lab-deadline": deadline,
        }
        self.scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/generate",
            "raw_path": b"/v1/generate",
            "root_path": "",
            "query_string": b"",
            "headers": [
                (name.encode(), str(value).encode())
                for name, value in headers.items()
                if value is not None
            ],
            "client": ("127.0.0.1", 50000),
            "server": ("test", 80),
        }

    async def receive(self):
        index = self.receives
        self.receives += 1
        if index >= len(self._chunks):
            await asyncio.Event().wait()
        if self._chunks[index] is DISCONNECT:
            return {"type": "http.disconnect"}
        more = index + 1 < len(self._chunks)
        return {"type": "http.request", "body": self._chunks[index], "more_body": more}

    def read(self, limit):
        request = Request(self.scope, self.receive)
        return asyncio.run(asyncio.wait_for(read_limited_body(request, limit), 5))


class Reply:
    def __init__(self, messages):
        self.status = messages[0]["status"]
        self.headers = dict(messages[0]["headers"])
        self.body = b"".join(message.get("body", b"") for message in messages[1:])


class Lab:
    """One app on a virtual clock over the fake engine, with a limit of exactly len(BODY)."""

    def __init__(self, limit=LIMIT):
        clock = VirtualClock(start=100.0)
        self.policy = RecordingPolicy(clock)
        self.backend = RecordingBackend(clock)
        self.registry = CollectorRegistry()
        settings = ServingSettings(max_request_bytes=limit)
        self.app = create_app(settings, self.backend, self.policy, clock, self.registry)

    def send(self, upload):
        messages = []

        async def send(message):
            messages.append(message)

        # The timeout only stops a broken test from hanging. Nothing waits for it.
        asyncio.run(asyncio.wait_for(self.app(upload.scope, upload.receive, send), 5))
        return Reply(messages)


@pytest.fixture(autouse=True)
def no_lab_variables(monkeypatch):
    for name in list(os.environ):
        if name.startswith("LAB_"):
            monkeypatch.delenv(name)


@pytest.fixture
def logs(caplog):
    caplog.set_level(logging.DEBUG)
    return caplog


def assert_too_large(reply):
    assert reply.status == 413
    assert json.loads(reply.body) == {"error": "request_too_large"}
    assert reply.headers[b"connection"] == b"close"


# --- the setting ---


def test_the_limit_is_one_mebibyte_by_default():
    assert load_settings(ServingSettings).max_request_bytes == 1_048_576


def test_the_environment_overrides_the_limit(monkeypatch):
    monkeypatch.setenv("LAB_MAX_REQUEST_BYTES", "1")
    assert load_settings(ServingSettings).max_request_bytes == 1


def test_a_limit_of_zero_is_refused(monkeypatch):
    monkeypatch.setenv("LAB_MAX_REQUEST_BYTES", "0")
    with pytest.raises(SettingsError, match="LAB_MAX_REQUEST_BYTES"):
        load_settings(ServingSettings)


# --- the route ---


def test_a_content_length_over_the_limit_is_refused_without_reading_the_body():
    upload = Upload(TOO_LARGE, content_length=LIMIT + 1)
    assert_too_large(Lab().send(upload))
    assert upload.receives == 0


@pytest.mark.parametrize("content_length", [None, 1, LIMIT])
def test_reading_stops_at_the_chunk_that_passes_the_limit(content_length):
    upload = Upload(BODY[:10], BODY[10:], b" ", b" ", b" ", content_length=content_length)
    assert_too_large(Lab().send(upload))
    assert upload.receives == 3


@pytest.mark.parametrize("declared", [True, False])
def test_a_body_of_exactly_the_limit_is_admitted_and_one_byte_more_is_not(declared):
    lab = Lab()

    exact = lab.send(Upload(BODY, content_length=LIMIT if declared else None))
    assert exact.status == 200
    assert b"connection" not in exact.headers
    assert [request.prompt for request in lab.backend.requests] == [PROMPT]

    assert_too_large(lab.send(Upload(TOO_LARGE, content_length=LIMIT + 1 if declared else None)))
    assert len(lab.backend.requests) == 1


def test_the_limit_counts_bytes_not_characters():
    text = json.dumps({"prompt": "é" * 50, "max_tokens": 4}, ensure_ascii=False)
    limit = len(text) + 10
    assert len(text) < limit < len(text.encode())

    assert_too_large(Lab(limit).send(Upload(text.encode())))
    assert Lab(len(text.encode())).send(Upload(text.encode())).status == 200


@pytest.mark.parametrize("content_length", [None, LIMIT + 1])
def test_a_413_touches_nothing_and_leaks_nothing(content_length, logs):
    lab = Lab()
    before = render(lab.registry)

    reply = lab.send(Upload(TOO_LARGE, content_length=content_length))

    assert_too_large(reply)
    assert (lab.policy.decided, lab.backend.requests) == (0, [])
    assert render(lab.registry) == before
    assert lab.registry.get_sample_value("lab_inflight_tokens") == 0
    assert b"fictitious" not in reply.body
    assert "fictitious" not in str(reply.headers)
    assert [record for record in logs.records if record.name == "lab_serving.admission"] == []
    assert all("fictitious" not in str(vars(record)) for record in logs.records)


def test_a_malformed_deadline_is_reported_before_a_body_that_is_too_large():
    upload = Upload(TOO_LARGE, content_length=LIMIT + 1, deadline="abc")
    assert Lab().send(upload).status == 400
    assert upload.receives == 0


def test_a_wrong_content_type_is_reported_before_a_body_that_is_too_large():
    upload = Upload(TOO_LARGE, content_length=LIMIT + 1, content_type="text/plain")
    assert Lab().send(upload).status == 422
    assert upload.receives == 0


# --- the reader ---


def test_the_reader_joins_the_chunks():
    assert Upload(b"ab", b"", b"cd", content_length=4).read(4) == b"abcd"


# The last has more digits than int() converts.
@pytest.mark.parametrize("value", ["", "abc", "-1", "+9", "9_9", "9.5", "9" * 5000])
def test_the_counted_bytes_decide_when_content_length_is_malformed(value):
    assert Upload(b"abcd", content_length=value).read(4) == b"abcd"
    with pytest.raises(BodyTooLarge):
        Upload(b"abcde", content_length=value).read(4)


@pytest.mark.parametrize("content_length", [None, 9])
def test_the_exception_names_the_limit_and_none_of_the_body(content_length):
    with pytest.raises(BodyTooLarge) as caught:
        Upload(b"fictitious", content_length=content_length).read(4)
    assert str(caught.value) == "the request body is over the limit of 4 bytes"


def test_a_disconnect_reaches_the_caller():
    with pytest.raises(ClientDisconnect):
        Upload(b"ab", DISCONNECT).read(4)
