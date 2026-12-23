"""The Bedrock backend after a quiet spell: a pooled connection that died while idle.

A NAT gateway drops a connection after 350 s without traffic and answers the next packet
on it with a reset. botocore keeps its connections for reuse, and the backend's client
makes one attempt per call, so the first calls after the pause fail in milliseconds: with
ConnectionClosedError when the connection is reset, with SSLError when it is closed during
the TLS handshake. The backend makes such a call again, at most POOL_CONNECTIONS times, and
retries nothing else.
"""

import logging
import socket
import struct
import threading
import time

import anyio
import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import (
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
    SSLError,
)
from lab_serving.backends import bedrock
from lab_serving.backends.base import (
    BackendError,
    BackendThrottled,
    GenerateRequest,
    StreamEvent,
    check_stream_contract,
    error_code_of,
    safe_error_code,
)
from lab_serving.backends.bedrock import POOL_CONNECTIONS, BedrockBackend, bedrock_client

pytestmark = pytest.mark.anyio

MODEL_ID = "example.fictional-model-v1"
PROMPT = "Name a fictitious lighthouse on Quillen Point."
REQUEST = GenerateRequest(request_id="req-0c41", prompt=PROMPT, max_tokens=16, prompt_tokens=9)
AWS_MESSAGE = f"rejected input: {PROMPT}"

EVENTS = [
    {"contentBlockDelta": {"delta": {"text": "Gullstone"}, "contentBlockIndex": 0}},
    {"messageStop": {"stopReason": "end_turn"}},
    {"metadata": {"usage": {"inputTokens": 9, "outputTokens": 1, "totalTokens": 10}}},
]


ENDPOINT = "https://bedrock-runtime.example.invalid"


def dead_connection():
    """What botocore raises for a request sent on a connection the network has reset."""
    return ConnectionClosedError(endpoint_url=ENDPOINT)


def closed_in_handshake():
    """What botocore raises when the peer closes the connection during the TLS handshake."""
    return SSLError(endpoint_url=ENDPOINT, error="EOF occurred in violation of protocol")


# Both ways a connection that died while idle fails, by the error_code they log.
DEAD = pytest.mark.parametrize(
    "dead",
    [dead_connection, closed_in_handshake],
    ids=["ConnectionClosedError", "SSLError"],
)


def call_error(code):
    return ClientError({"Error": {"Code": code, "Message": AWS_MESSAGE}}, "ConverseStream")


class Events:
    """A stand-in event stream: yields its events, then optionally raises."""

    def __init__(self, events=EVENTS, fail_with=None):
        self._events = iter(events)
        self._fail_with = fail_with

    def __iter__(self):
        return self

    def __next__(self):
        for event in self._events:
            return event
        if self._fail_with is not None:
            raise self._fail_with
        raise StopIteration

    def close(self):
        pass


class SequenceClient:
    """converse_stream raises or returns the next item of its script, one per call."""

    def __init__(self, *script):
        self._script = list(script)
        self.calls = []

    def converse_stream(self, **kwargs):
        self.calls.append(kwargs)
        step = self._script.pop(0)
        if isinstance(step, Exception):
            raise step
        return {"stream": step}


def code_of(dead):
    """The error_code a dead-connection error logs: its exception type."""
    return type(dead()).__name__


async def collect(client):
    events = [event async for event in BedrockBackend(MODEL_ID, client).stream(REQUEST)]
    check_stream_contract(events)
    return events


# --- what is retried ---


@DEAD
async def test_a_dead_pooled_connection_is_retried_and_the_answer_streams(caplog, dead):
    client = SequenceClient(dead(), Events())
    caplog.set_level(logging.INFO, logger="lab_serving.backends.bedrock")

    events = await collect(client)

    assert [event.kind for event in events] == ["token", "usage", "done"]
    assert len(client.calls) == 2
    assert client.calls[0] == client.calls[1]
    [record] = [r for r in caplog.records if r.getMessage() == "backend call retried"]
    assert (record.backend, record.error_code) == ("bedrock", code_of(dead))
    assert PROMPT not in caplog.text


@DEAD
async def test_dead_connections_are_retried_until_the_pool_is_used_up(dead):
    """There can't be more dead connections than the pool holds, so a call after
    POOL_CONNECTIONS of them goes out on a new connection."""
    client = SequenceClient(*[dead() for _ in range(POOL_CONNECTIONS)], Events())

    events = await collect(client)

    assert [event.kind for event in events] == ["token", "usage", "done"]
    assert len(client.calls) == POOL_CONNECTIONS + 1


@DEAD
async def test_a_dead_connection_beyond_the_pool_size_is_a_backend_error(dead):
    """Failures on new connections too: the network is down, not just the pooled
    connections. So is a certificate that fails validation, which also raises SSLError."""
    client = SequenceClient(*[dead() for _ in range(POOL_CONNECTIONS + 1)], Events())

    with pytest.raises(BackendError) as excinfo:
        await collect(client)

    assert len(client.calls) == POOL_CONNECTIONS + 1
    assert not isinstance(excinfo.value, BackendThrottled)
    assert excinfo.value.code == code_of(dead)


async def test_both_dead_connection_errors_share_one_retry_bound():
    """Mixed failures count against the same bound: they are all dead connections."""
    script = [dead_connection(), closed_in_handshake()] * (POOL_CONNECTIONS // 2 + 1)
    client = SequenceClient(*script[: POOL_CONNECTIONS + 1], Events())

    with pytest.raises(BackendError):
        await collect(client)

    assert len(client.calls) == POOL_CONNECTIONS + 1


@pytest.mark.parametrize("pool", [POOL_CONNECTIONS, 3])
def test_the_retry_bound_is_the_clients_pool_size(monkeypatch, pool):
    """The client must hold exactly POOL_CONNECTIONS connections, whatever botocore's
    default is, or more dead connections could wait in it than the backend retries."""
    monkeypatch.setattr(bedrock, "POOL_CONNECTIONS", pool)
    # Dummy keys, so boto3 doesn't look for an instance role on the network.
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAEXAMPLEEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "example-secret")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    client = bedrock_client("us-east-1")
    assert client.meta.config.max_pool_connections == pool
    assert client.meta.config.retries["total_max_attempts"] == 1


@DEAD
async def test_a_throttle_after_a_dead_connection_is_still_throttling(dead):
    client = SequenceClient(dead(), call_error("ThrottlingException"))

    with pytest.raises(BackendThrottled) as excinfo:
        await collect(client)

    assert len(client.calls) == 2
    assert excinfo.value.code == "ThrottlingException"


# --- what is not retried ---


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (call_error("ThrottlingException"), "ThrottlingException"),
        (call_error("ValidationException"), "ValidationException"),
        (call_error("ServiceUnavailableException"), "ServiceUnavailableException"),
        (
            EndpointConnectionError(endpoint_url="https://example.invalid"),
            "EndpointConnectionError",
        ),
        (ConnectTimeoutError(endpoint_url="https://example.invalid"), "ConnectTimeoutError"),
        (ReadTimeoutError(endpoint_url="https://example.invalid"), "ReadTimeoutError"),
    ],
    ids=[
        "throttle",
        "validation",
        "unavailable",
        "no-connection",
        "connect-timeout",
        "read-timeout",
    ],
)
async def test_other_call_failures_are_not_retried(failure, code):
    client = SequenceClient(failure, Events())

    with pytest.raises(BackendError) as excinfo:
        await collect(client)

    assert len(client.calls) == 1
    assert excinfo.value.code == code
    assert isinstance(excinfo.value, BackendThrottled) == (code == "ThrottlingException")


@DEAD
@pytest.mark.parametrize("tokens_first", [0, 1], ids=["before-the-first-token", "mid-stream"])
async def test_a_connection_that_breaks_after_the_stream_opened_is_not_retried(tokens_first, dead):
    """The request reached Bedrock, so a second call could generate twice."""
    source = Events(EVENTS[:tokens_first], fail_with=dead())
    client = SequenceClient(source, Events())

    events = await collect(client)

    assert len(client.calls) == 1
    assert [event.kind for event in events] == ["token"] * tokens_first + ["error"]


# --- the error code ---


@pytest.mark.parametrize(
    ("code", "kept"),
    [
        ("ConnectionClosedError", "ConnectionClosedError"),
        ("ThrottlingException", "ThrottlingException"),
        ("http_503", "http_503"),
        (None, None),
        ("", None),
        (AWS_MESSAGE, None),
        ("Bad Code", None),
        ("x" * 65, None),
        ("9Lives", None),
        ("Code\n", None),
    ],
)
def test_only_a_short_identifier_is_kept_as_an_error_code(code, kept):
    assert safe_error_code(code) == kept
    assert BackendError("failed", code=code).code == kept
    assert BackendThrottled("throttled", code=code).code == kept


def test_only_backend_errors_carry_an_error_code():
    assert error_code_of(BackendError("x", code="ValidationException")) == "ValidationException"
    assert error_code_of(RuntimeError("ValidationException")) is None


# --- the live shape, on a real socket ---


class ResettingServer:
    """Answers the first request on each connection, then resets that connection when the
    next request arrives on it: what a NAT gateway does to a connection idle for 350 s.

    Every answer is a 400 ValidationException, which is enough to show that a call reached
    the server. connections counts the TCP connections it accepted.
    """

    BODY = b'{"message":"example"}'
    ANSWER = (
        b"HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\n"
        b"x-amzn-ErrorType: ValidationException\r\nContent-Length: %d\r\n\r\n" % len(BODY)
    ) + BODY

    def __init__(self, answer_delay_s=0.0):
        self._delay = answer_delay_s
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self.connections = 0
        self.resets = 0
        self._lock = threading.Lock()
        self._threads = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self._listener.accept()
            except OSError:
                return
            with self._lock:
                self.connections += 1
            thread = threading.Thread(target=self._serve, args=(conn,), daemon=True)
            thread.start()
            self._threads.append(thread)

    def _read_request(self, conn):
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(65536)
            if not chunk:
                return False
            data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        length = next(
            (
                int(line.split(b":")[1])
                for line in head.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            ),
            0,
        )
        while len(body) < length:
            body += conn.recv(65536)
        return True

    def _serve(self, conn):
        with conn:
            if not self._read_request(conn):
                return
            time.sleep(self._delay)
            conn.sendall(self.ANSWER)
            if conn.recv(1):  # The next request on the idle connection gets a reset.
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                with self._lock:
                    self.resets += 1

    def close(self):
        self._listener.close()


@pytest.fixture
def server():
    server = ResettingServer()
    yield server
    server.close()


def real_client(port, pool=POOL_CONNECTIONS):
    """A boto3 client configured as bedrock_client() configures it, against the server."""
    return boto3.client(
        "bedrock-runtime",
        region_name="us-east-1",
        endpoint_url=f"http://127.0.0.1:{port}",
        aws_access_key_id="AKIAEXAMPLEEXAMPLE",
        aws_secret_access_key="example-secret",
        config=Config(
            connect_timeout=5,
            read_timeout=60,
            retries={"total_max_attempts": 1},
            max_pool_connections=pool,
        ),
    )


def test_the_live_shape_is_a_fast_connection_closed_error(server):
    """Without the backend: what botocore itself raises on the reused, reset connection."""
    client = real_client(server.port)
    call = {
        "modelId": MODEL_ID,
        "messages": [{"role": "user", "content": [{"text": PROMPT}]}],
        "inferenceConfig": {"maxTokens": 16},
    }
    with pytest.raises(ClientError):
        client.converse_stream(**call)  # Opens the connection the pool keeps.

    started = time.perf_counter()
    with pytest.raises(ConnectionClosedError):
        client.converse_stream(**call)
    assert time.perf_counter() - started < 1.0
    assert (server.connections, server.resets) == (1, 1)


async def test_the_backend_retries_the_reset_connection_on_a_new_one(server):
    backend = BedrockBackend(MODEL_ID, real_client(server.port))

    for _ in range(2):  # The first call opens the connection; the second meets the reset.
        with pytest.raises(BackendError) as excinfo:
            [event async for event in backend.stream(REQUEST)]
        # The call reached the server, which refused it: not a ConnectionClosedError.
        assert excinfo.value.code == "ValidationException"

    assert (server.connections, server.resets) == (2, 1)


@pytest.mark.parametrize(
    ("pooled", "after_the_pause"),
    [(4, 6), (POOL_CONNECTIONS, 2 * POOL_CONNECTIONS)],
    ids=["as-seen-live", "a-full-pool"],
)
async def test_concurrent_calls_after_a_pause_all_reach_the_server(pooled, after_the_pause):
    """The live trigger: connections pooled by concurrent calls, then more concurrent calls
    after the pause. Each dead connection costs a retry, and no request fails."""
    server = ResettingServer(answer_delay_s=0.2)  # Keeps the first calls in flight together.
    try:
        backend = BedrockBackend(MODEL_ID, real_client(server.port))
        codes = []

        async def one():
            try:
                [event async for event in backend.stream(REQUEST)]
            except BackendError as exc:
                codes.append(exc.code)

        async with anyio.create_task_group() as tasks:
            for _ in range(pooled):
                tasks.start_soon(one)
        assert server.connections == pooled

        codes.clear()
        async with anyio.create_task_group() as tasks:
            for _ in range(after_the_pause):
                tasks.start_soon(one)

        assert codes == ["ValidationException"] * after_the_pause
        assert server.resets == pooled
    finally:
        server.close()


@DEAD
async def test_events_are_unchanged_by_a_retry(dead):
    plain = await collect(SequenceClient(Events()))
    retried = await collect(SequenceClient(dead(), Events()))
    assert retried == plain
    assert retried[0] == StreamEvent(kind="token", text="Gullstone")


class HandshakeClosingServer:
    """Completes TCP, reads the TLS ClientHello, then closes the connection without an
    answer: the peer side of a connection closed during the TLS handshake.

    connections counts the TCP connections it accepted.
    """

    def __init__(self):
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self.connections = 0
        self._lock = threading.Lock()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self._listener.accept()
            except OSError:
                return
            with self._lock:
                self.connections += 1
            with conn:
                conn.recv(65536)

    def close(self):
        self._listener.close()


@pytest.fixture
def handshake_server():
    server = HandshakeClosingServer()
    yield server
    server.close()


def tls_client(port):
    """As real_client(), but over TLS. Nothing gets as far as checking a certificate."""
    return boto3.client(
        "bedrock-runtime",
        region_name="us-east-1",
        endpoint_url=f"https://127.0.0.1:{port}",
        aws_access_key_id="AKIAEXAMPLEEXAMPLE",
        aws_secret_access_key="example-secret",
        config=Config(
            connect_timeout=5,
            read_timeout=60,
            retries={"total_max_attempts": 1},
            max_pool_connections=POOL_CONNECTIONS,
        ),
    )


def test_a_close_during_the_tls_handshake_is_a_fast_ssl_error(handshake_server):
    """Without the backend: what botocore itself raises, in its own exception branch."""
    client = tls_client(handshake_server.port)

    started = time.perf_counter()
    with pytest.raises(SSLError) as excinfo:
        client.converse_stream(
            modelId=MODEL_ID,
            messages=[{"role": "user", "content": [{"text": PROMPT}]}],
            inferenceConfig={"maxTokens": 16},
        )
    assert time.perf_counter() - started < 1.0
    assert not isinstance(excinfo.value, ConnectionClosedError)
    assert handshake_server.connections == 1


async def test_the_backend_retries_a_tls_handshake_close_up_to_the_bound(handshake_server, caplog):
    caplog.set_level(logging.INFO, logger="lab_serving.backends.bedrock")
    backend = BedrockBackend(MODEL_ID, tls_client(handshake_server.port))

    with pytest.raises(BackendError) as excinfo:
        [event async for event in backend.stream(REQUEST)]

    assert excinfo.value.code == "SSLError"
    assert handshake_server.connections == POOL_CONNECTIONS + 1
    retried = [r for r in caplog.records if r.getMessage() == "backend call retried"]
    assert [r.error_code for r in retried] == ["SSLError"] * POOL_CONNECTIONS
    assert PROMPT not in caplog.text
