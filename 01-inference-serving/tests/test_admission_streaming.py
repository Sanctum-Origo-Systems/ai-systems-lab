import asyncio
import json
import logging
from types import SimpleNamespace

import anyio
import httpx
import pytest
from lab_serving.admission import streaming
from lab_serving.admission.estimate import estimate_tokens
from lab_serving.admission.policy import EngineMetricsPolicy, OffPolicy, TokenBudgetPolicy
from lab_serving.admission.streaming import (
    AdmittedStreamResponse,
    StreamOutcome,
    encode_event,
)
from lab_serving.backends.base import (
    BackendError,
    BackendThrottled,
    EngineMetrics,
    GenerateRequest,
    StreamEvent,
    check_stream_contract,
)
from lab_serving.backends.fake import FakeBackend
from lab_serving.clock import VirtualClock
from lab_serving.sim.engine import SimConfig

START = 100.0
PROMPT = "fictitious secret prompt"
REQUEST = GenerateRequest(request_id="r1", prompt=PROMPT, max_tokens=8, prompt_tokens=6)

USAGE = StreamEvent(kind="usage", prompt_tokens=6, output_tokens=2)
DONE = StreamEvent(kind="done", finish_reason="stop")
CLEANUP = ["aclose", "release", "on_finish"]
HANG = object()

both_spec_versions = pytest.mark.parametrize("spec_version", ["2.3", "2.4"])


def token(text):
    return StreamEvent(kind="token", text=text)


class ScriptedStream:
    """Plays a script: a number sleeps, HANG waits forever, an exception is raised."""

    def __init__(self, lab, script):
        self._lab = lab
        self._script = iter(script)

    def __aiter__(self):
        return self

    async def __anext__(self):
        for step in self._script:
            if step is HANG:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError as cancelled:
                    if self._lab.error_on_cancel is not None:
                        raise self._lab.error_on_cancel from cancelled
                    raise
            elif isinstance(step, int | float):
                await self._lab.clock.sleep(step)
            elif isinstance(step, Exception):
                raise step
            else:
                self._lab.events_read += 1
                return step
        raise StopAsyncIteration

    async def aclose(self):
        # A real close awaits I/O. Cancellation must not cut it short.
        await asyncio.sleep(0)
        self._lab.journal.append("aclose")
        if self._lab.close_error is not None:
            raise self._lab.close_error
        if self._lab.close_hangs:
            await asyncio.Event().wait()


class JournalPolicy:
    inflight_tokens = 0

    def __init__(self, journal):
        self._journal = journal
        self.first_tokens_at = []
        """How many messages had been sent at each on_first_token call."""
        self.lab = None

    def on_first_token(self, request):
        assert request is REQUEST
        self.first_tokens_at.append(len(self.lab.messages) if self.lab else None)

    def release(self, request):
        assert request is REQUEST
        self._journal.append("release")


class ThrottlePolicy(JournalPolicy):
    def on_throttled(self):
        self._journal.append("on_throttled")


class Lab:
    """One response over a scripted backend, with a journal of the calls it makes."""

    def __init__(self, *script, policy_type=ThrottlePolicy):
        self.clock = VirtualClock(start=START)
        self.journal = []
        self.outcomes = []
        self.messages = []
        self.events_read = 0
        self.close_error = None
        self.close_hangs = False
        self.error_on_cancel = None
        self.before_send = None
        self._script = script
        self.policy = policy_type(self.journal)
        if isinstance(self.policy, JournalPolicy):
            self.policy.lab = self
        self.response = AdmittedStreamResponse(
            SimpleNamespace(stream=self._stream),
            self.policy,
            REQUEST,
            self.clock,
            self._on_finish,
        )

    def _stream(self, request):
        assert request is REQUEST
        return ScriptedStream(self, self._script)

    def _on_finish(self, outcome):
        self.journal.append("on_finish")
        self.outcomes.append(outcome)

    async def send(self, message):
        if self.before_send is not None:
            await self.before_send(message)
        self.messages.append(message)

    async def call(self, spec_version="2.3", disconnect_after=None):
        requests = iter([{"type": "http.request", "body": b"", "more_body": False}])

        async def receive():
            if (message := next(requests, None)) is not None:
                return message
            if disconnect_after is None:
                await asyncio.Event().wait()
            await self.clock.sleep(disconnect_after)
            return {"type": "http.disconnect"}

        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": spec_version}}
        await asyncio.wait_for(self.response(scope, receive, self.send), 5)

    def run(self, **kwargs):
        asyncio.run(self.call(**kwargs))
        return self.outcome

    @property
    def outcome(self):
        (outcome,) = self.outcomes
        return outcome

    @property
    def body(self):
        return b"".join(m["body"] for m in self.messages if m["type"] == "http.response.body")

    @property
    def payloads(self):
        return decode(self.body)


def decode(body):
    *chunks, rest = body.decode().split("\n\n")
    assert rest == ""
    assert all(chunk.startswith("data: ") for chunk in chunks)
    return [json.loads(chunk.removeprefix("data: ")) for chunk in chunks]


def to_event(payload):
    fields = dict(payload)
    return StreamEvent(kind=fields.pop("type"), **fields)


def noteworthy(caplog):
    """Log records above DEBUG: asyncio's debug mode notes its selector at DEBUG."""
    return [record for record in caplog.records if record.levelno > logging.DEBUG]


# encode_event

FULL = {"text": "x", "prompt_tokens": 3, "output_tokens": 4, "finish_reason": "length"}


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("token", b'data: {"type": "token", "text": "x"}\n\n'),
        ("usage", b'data: {"type": "usage", "prompt_tokens": 3, "output_tokens": 4}\n\n'),
        ("done", b'data: {"type": "done", "finish_reason": "length"}\n\n'),
        ("error", b'data: {"type": "error", "text": "x"}\n\n'),
    ],
)
def test_each_event_type_encodes_only_its_own_fields(kind, expected):
    assert encode_event(StreamEvent(kind=kind, **FULL)) == expected


def test_text_with_newlines_and_non_ascii_stays_on_one_data_line():
    text = 'line one\n\ndata: "two"\r  café \U0001f600'
    encoded = encode_event(token(text))
    assert encoded.startswith(b"data: ")
    assert encoded.endswith(b"\n\n")
    assert len(encoded.decode().splitlines()) == 2
    assert json.loads(encoded.removeprefix(b"data: ")) == {"type": "token", "text": text}


# Completion


def fake_backend_response(clock, policy, on_finish, request=REQUEST):
    backend = FakeBackend(
        SimConfig(kv_bytes_per_token=1, kv_budget_bytes=16 * 1024, block_size=16),
        clock,
        step_seconds=0.5,
    )
    return backend, AdmittedStreamResponse(backend, policy, request, clock, on_finish)


def get(app):
    async def main():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get("/")

    return asyncio.run(main())


def test_fake_backend_stream_follows_the_contract_and_returns_the_reservation():
    clock = VirtualClock(start=START)
    policy = TokenBudgetPolicy(1000, 4, clock, retry_after_s=1)
    outcomes = []
    _, response = fake_backend_response(clock, policy, outcomes.append)

    async def app(scope, receive, send):
        assert (await policy.decide(REQUEST)).admit
        assert policy.inflight_tokens == estimate_tokens(REQUEST)
        await response(scope, receive, send)

    reply = get(app)
    events = [to_event(payload) for payload in decode(reply.content)]
    check_stream_contract(events)
    assert [e.text for e in events if e.kind == "token"] == [f" tok{n}" for n in range(8)]
    assert events[-2:] == [
        StreamEvent(kind="usage", prompt_tokens=6, output_tokens=8),
        StreamEvent(kind="done", finish_reason="length"),
    ]
    # One engine step of 0.5 s per token: the first at 100.5, the eighth at 104.
    assert outcomes == [StreamOutcome("ok", 8, START + 0.5, START + 4.0, None)]
    assert policy.inflight_tokens == 0
    assert policy.inflight_count == 0


@both_spec_versions
def test_normal_completion_sends_every_event_then_cleans_up_in_order(spec_version):
    lab = Lab(1.5, token("a"), 0.25, token("b"), 3, USAGE, DONE)
    outcome = lab.run(spec_version=spec_version)
    assert lab.journal == CLEANUP
    assert outcome == StreamOutcome("ok", 2, START + 1.5, START + 1.75, None)
    assert [m["type"] for m in lab.messages] == ["http.response.start"] + ["http.response.body"] * 5
    assert [m["more_body"] for m in lab.messages[1:]] == [True] * 4 + [False]
    assert [m["body"] for m in lab.messages[1:]] == [
        encode_event(token("a")),
        encode_event(token("b")),
        encode_event(USAGE),
        encode_event(DONE),
        b"",
    ]


def test_a_single_token_is_both_the_first_and_the_last():
    outcome = Lab(2, token("a"), USAGE, DONE).run()
    assert outcome == StreamOutcome("ok", 1, START + 2, START + 2, None)


def test_stream_without_tokens_reports_no_token_times():
    assert Lab(1, USAGE, DONE).run() == StreamOutcome("ok", 0, None, None, None)


@pytest.mark.parametrize("script", [(token("a"), USAGE, DONE), (BackendError("down"),)])
def test_status_and_headers_are_the_same_when_the_backend_fails_first(script):
    reply = get(Lab(*script).response)
    assert reply.status_code == 200
    assert reply.headers["cache-control"] == "no-store"
    assert reply.headers["content-type"].split(";")[0] == "text/event-stream"
    # The body is a stream, so its length isn't known up front.
    assert "content-length" not in reply.headers


@pytest.mark.parametrize("terminal", [DONE, StreamEvent(kind="error", text="x")])
def test_nothing_is_read_after_a_terminal_event(terminal):
    lab = Lab(terminal, token("late"), token("later"))
    lab.run()
    assert lab.events_read == 1
    assert len(lab.payloads) == 1


# Backend failures


def test_throttled_backend_sends_the_throttled_code_and_tells_the_policy_once():
    lab = Lab(BackendThrottled("upstream said slow down", retry_after_s=3))
    outcome = lab.run()
    assert lab.messages[0]["status"] == 200
    assert lab.payloads == [{"type": "error", "text": "throttled"}]
    assert lab.messages[-1] == {"type": "http.response.body", "body": b"", "more_body": False}
    assert lab.journal == ["on_throttled", *CLEANUP]
    assert outcome == StreamOutcome("error", 0, None, None, "BackendThrottled")


def test_throttling_works_with_a_policy_without_on_throttled():
    lab = Lab(BackendThrottled(), policy_type=JournalPolicy)
    assert lab.run().status == "error"
    assert lab.payloads == [{"type": "error", "text": "throttled"}]
    assert lab.journal == CLEANUP
    assert not hasattr(OffPolicy(), "on_throttled")


@pytest.mark.parametrize("sent", [0, 1])
@pytest.mark.parametrize(
    ("ending", "error_type"),
    [
        ([BackendError("upstream text")], "BackendError"),
        ([ValueError("upstream text")], "ValueError"),
        # An OSError from the backend is a backend failure, not a client disconnect.
        ([ConnectionResetError("upstream text")], "ConnectionResetError"),
        ([StreamEvent(kind="error", text="upstream text")], None),
        ([], None),
    ],
)
def test_other_failures_send_only_the_backend_error_code(ending, error_type, sent):
    lab = Lab(*[token("a")] * sent, *ending)
    outcome = lab.run()
    assert lab.messages[0]["status"] == 200
    assert lab.payloads == [{"type": "token", "text": "a"}] * sent + [
        {"type": "error", "text": "backend_error"}
    ]
    assert b"upstream" not in lab.body
    assert lab.journal == CLEANUP
    at = START if sent else None
    assert outcome == StreamOutcome("error", sent, at, at, error_type)


def test_stream_that_raises_before_returning_an_iterator_is_a_backend_error():
    journal, outcomes = [], []

    def stream(request):
        raise BackendError("upstream text")

    response = AdmittedStreamResponse(
        SimpleNamespace(stream=stream),
        ThrottlePolicy(journal),
        REQUEST,
        VirtualClock(start=START),
        outcomes.append,
    )
    reply = get(response)
    assert reply.status_code == 200
    assert decode(reply.content) == [{"type": "error", "text": "backend_error"}]
    assert journal == ["release"]
    assert outcomes == [StreamOutcome("error", 0, None, None, "BackendError")]


@pytest.mark.parametrize("error_type", [BackendError, BackendThrottled, RuntimeError])
def test_prompt_in_a_backend_exception_reaches_neither_the_client_nor_the_logs(caplog, error_type):
    caplog.set_level(logging.DEBUG)
    lab = Lab(token("a"), error_type(f"cannot serve {PROMPT}"))
    lab.close_error = RuntimeError(f"cannot close {PROMPT}")
    lab.run()
    assert len(lab.payloads) == 2
    assert PROMPT.encode() not in lab.body
    # caplog.text holds the formatted records, tracebacks included.
    assert PROMPT not in caplog.text
    assert noteworthy(caplog) == []


def test_exception_that_leaves_the_response_does_not_carry_the_backends_message():
    lab = Lab(BackendError(f"cannot serve {PROMPT}"))

    async def broken_server(message):
        if message["type"] == "http.response.body":
            raise RuntimeError("server bug")

    lab.before_send = broken_server
    with pytest.raises(ExceptionGroup) as caught:
        lab.run()
    (error,) = caught.value.exceptions
    assert str(error) == "server bug"
    assert error.__context__ is None
    assert lab.journal == CLEANUP


# Clients that leave


@both_spec_versions
def test_disconnect_while_the_backend_is_silent_cancels_the_stream(spec_version, caplog):
    caplog.set_level(logging.DEBUG)
    lab = Lab(1, token("a"), HANG)
    outcome = lab.run(spec_version=spec_version, disconnect_after=5)
    assert lab.payloads == [{"type": "token", "text": "a"}]
    assert lab.messages[-1]["more_body"] is True
    assert lab.journal == CLEANUP
    assert outcome == StreamOutcome("cancelled", 1, START + 1, START + 1, None)
    assert noteworthy(caplog) == []


def test_disconnect_frees_the_fake_engines_slot():
    clock = VirtualClock(start=START)
    outcomes = []
    backend, response = fake_backend_response(clock, OffPolicy(), outcomes.append)

    async def receive():
        await clock.sleep(1.2)
        return {"type": "http.disconnect"}

    async def send(message):
        pass

    asyncio.run(response({"type": "http"}, receive, send))
    assert outcomes == [StreamOutcome("cancelled", 2, START + 0.5, START + 1.0, None)]
    snapshot = backend.sim.snapshot()
    assert (snapshot.running, snapshot.waiting, snapshot.used_blocks) == (0, 0, 0)


def fail_send_on(number, error):
    """A before_send hook that raises on the number-th message, counting from 1."""
    sent = 0

    async def before_send(message):
        nonlocal sent
        sent += 1
        if sent == number:
            raise error

    return before_send


@both_spec_versions
@pytest.mark.parametrize(
    ("failing_message", "output_tokens"), [(1, 0), (2, 0), (3, 1), (4, 2), (5, 2)]
)
def test_send_failure_before_done_is_sent_is_a_cancellation(
    spec_version, failing_message, output_tokens, caplog
):
    caplog.set_level(logging.DEBUG)
    lab = Lab(token("a"), token("b"), USAGE, DONE)
    lab.before_send = fail_send_on(failing_message, OSError("client gone"))
    outcome = lab.run(spec_version=spec_version)
    assert lab.journal == CLEANUP
    assert outcome.status == "cancelled"
    assert outcome.output_tokens == output_tokens
    assert outcome.error_type is None
    # Nothing is sent after the failed send.
    assert len(lab.messages) == failing_message - 1
    assert noteworthy(caplog) == []


def test_client_that_leaves_after_done_was_sent_still_counts_as_ok():
    lab = Lab(token("a"), USAGE, DONE)
    lab.before_send = fail_send_on(5, OSError("client gone"))
    assert lab.run().status == "ok"
    assert lab.journal == CLEANUP


def test_client_that_leaves_before_the_error_event_is_a_cancellation():
    lab = Lab(BackendThrottled())
    lab.before_send = fail_send_on(2, OSError("client gone"))
    outcome = lab.run()
    assert outcome == StreamOutcome("cancelled", 0, None, None, "BackendThrottled")
    # The throttle still happened, so the policy still hears about it.
    assert lab.journal == ["on_throttled", *CLEANUP]


def test_backend_that_fails_while_a_disconnect_cancels_it_is_still_a_cancellation():
    lab = Lab(token("a"), HANG)
    lab.error_on_cancel = BackendThrottled("failed to close the connection")
    outcome = lab.run(disconnect_after=5)
    assert outcome == StreamOutcome("cancelled", 1, START, START, None)
    assert lab.payloads == [{"type": "token", "text": "a"}]
    assert lab.journal == CLEANUP


# Cancelled handler task


async def start_and_cancel(lab, sleep_first=1):
    scope = {"type": "http", "asgi": {"spec_version": "2.3"}}
    task = asyncio.create_task(lab.response(scope, asyncio.Event().wait, lab.send))
    await lab.clock.sleep(sleep_first)
    assert lab.journal == []
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)


@pytest.mark.parametrize("error_on_cancel", [None, BackendError("failed to close")])
def test_cancelling_the_handler_task_cleans_up_and_reraises(error_on_cancel, caplog):
    caplog.set_level(logging.DEBUG)
    lab = Lab(token("a"), HANG)
    lab.error_on_cancel = error_on_cancel
    asyncio.run(start_and_cancel(lab))
    assert lab.journal == CLEANUP
    assert lab.outcome == StreamOutcome("cancelled", 1, START, START, None)
    assert lab.payloads == [{"type": "token", "text": "a"}]
    assert noteworthy(caplog) == []


def test_cancellation_after_done_was_sent_reports_ok_and_still_reraises():
    lab = Lab(token("a"), USAGE, DONE)

    async def stall_on_the_last_message(message):
        if message.get("more_body") is False:
            await asyncio.Event().wait()

    lab.before_send = stall_on_the_last_message
    asyncio.run(start_and_cancel(lab))
    assert lab.journal == CLEANUP
    assert lab.outcome.status == "ok"


def test_enclosing_cancel_scope_does_not_interrupt_the_close():
    # Unlike Task.cancel(), a cancelled anyio scope cancels every later await too.
    lab = Lab(token("a"), HANG)

    async def main():
        with anyio.CancelScope() as outer:

            async def receive():
                await lab.clock.sleep(1)
                outer.cancel()
                await asyncio.Event().wait()

            await lab.response({"type": "http"}, receive, lab.send)
        assert outer.cancelled_caught

    asyncio.run(main())
    assert lab.journal == CLEANUP
    assert lab.outcome.status == "cancelled"


# Closing the backend stream


@pytest.mark.parametrize("script", [(token("a"), USAGE, DONE), (BackendError("down"),)])
def test_release_still_runs_when_aclose_raises(script):
    lab = Lab(*script)
    lab.close_error = RuntimeError("close failed")
    lab.run()
    assert lab.journal == CLEANUP


def test_release_still_runs_when_aclose_raises_during_cancellation():
    lab = Lab(token("a"), HANG)
    lab.close_error = RuntimeError("close failed")
    asyncio.run(start_and_cancel(lab))
    assert lab.journal == CLEANUP
    assert lab.outcome.status == "cancelled"


def test_release_still_runs_when_the_task_is_cancelled_during_aclose():
    lab = Lab(token("a"), USAGE, DONE)
    lab.close_hangs = True

    async def main():
        task = asyncio.create_task(lab.call())
        while lab.journal != ["aclose"]:
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert lab.journal == CLEANUP
    assert lab.outcome.status == "ok"


def test_a_close_that_hangs_is_given_up_after_five_seconds(monkeypatch):
    asked_for = []

    class ImpatientAnyio:
        """anyio, except that move_on_after expires at once instead of after the delay."""

        create_task_group = staticmethod(anyio.create_task_group)

        @staticmethod
        def move_on_after(delay, shield=False):
            asked_for.append((delay, shield))
            return anyio.move_on_after(0, shield=shield)

    monkeypatch.setattr(streaming, "anyio", ImpatientAnyio)
    lab = Lab(token("a"), USAGE, DONE)
    closing = []

    async def hang():
        closing.append("aclose")
        await asyncio.Event().wait()

    monkeypatch.setattr(ScriptedStream, "aclose", lambda self: hang())
    outcome = lab.run()
    assert asked_for == [(5, True)]
    assert closing == ["aclose"]
    assert lab.journal == ["release", "on_finish"]
    assert outcome.status == "ok"


def test_on_finish_still_runs_when_release_raises():
    class BrokenPolicy(JournalPolicy):
        def release(self, request):
            super().release(request)
            raise ValueError("release() without a matching admitted request")

    lab = Lab(token("a"), USAGE, DONE, policy_type=BrokenPolicy)
    with pytest.raises(ValueError, match="without a matching"):
        lab.run()
    assert lab.journal == CLEANUP


# The first token


def test_the_policy_hears_of_the_first_token_once_before_it_is_sent():
    lab = Lab(1, token("a"), token("b"), token("c"), USAGE, DONE)
    lab.run()
    # Only the status line had been sent.
    assert lab.policy.first_tokens_at == [1]


@pytest.mark.parametrize(
    "script",
    [(USAGE, DONE), (BackendError("down"),), (BackendThrottled(),), (StreamEvent(kind="error"),)],
    ids=["no-tokens", "fails", "throttled", "error-event"],
)
def test_a_stream_without_tokens_never_reports_a_first_token(script):
    lab = Lab(*script)
    lab.run()
    assert lab.policy.first_tokens_at == []
    assert lab.journal[-2:] == ["release", "on_finish"]


# One place back for an engine_metrics request, however it ends

ONE_PLACE_LEFT = EngineMetrics(
    num_requests_running=8, num_requests_waiting=3, kv_cache_usage=0.0, num_preemptions=0
)
OTHER = GenerateRequest(request_id="r2", prompt="fictitious other", max_tokens=8, prompt_tokens=3)
THIRD = GenerateRequest(request_id="r3", prompt="fictitious third", max_tokens=8, prompt_tokens=3)


class MetricsBackend:
    async def engine_metrics(self):
        return ONE_PLACE_LEFT


def engine_lab(*script):
    """A Lab whose policy is engine_metrics with room for one more request, which it took."""
    policy = EngineMetricsPolicy(
        MetricsBackend(), max_num_seqs=8, max_waiting=4, max_kv_usage=0.9, retry_after_s=1
    )
    lab = Lab(*script, policy_type=lambda journal: policy)
    assert asyncio.run(policy.decide(REQUEST)).admit
    assert asyncio.run(policy.decide(OTHER)).reason == "engine_queue_full"
    assert policy.pending == 1
    return lab


def assert_one_place_came_back(policy):
    assert policy.pending == 0
    assert asyncio.run(policy.decide(OTHER)).admit
    assert asyncio.run(policy.decide(THIRD)).reason == "engine_queue_full"


def test_the_first_token_gives_back_the_place_before_the_stream_ends():
    lab = engine_lab(token("a"), HANG)
    pending_when_sent = []

    async def note_tokens(message):
        if message.get("body", b"").startswith(b"data: "):
            pending_when_sent.append(lab.policy.pending)

    lab.before_send = note_tokens
    lab.run(disconnect_after=1)
    assert pending_when_sent == [0]
    assert_one_place_came_back(lab.policy)


@pytest.mark.parametrize(
    ("script", "run", "status"),
    [
        ((token("a"), token("b"), USAGE, DONE), {}, "ok"),
        ((USAGE, DONE), {}, "ok"),
        ((BackendError("down"),), {}, "error"),
        ((token("a"), BackendError("down")), {}, "error"),
        ((HANG,), {"disconnect_after": 1}, "cancelled"),
        ((token("a"), HANG), {"disconnect_after": 1}, "cancelled"),
    ],
    ids=["done", "done-without-tokens", "fails", "fails-after-a-token", "leaves", "leaves-late"],
)
def test_however_a_request_ends_exactly_one_place_comes_back(script, run, status):
    lab = engine_lab(*script)
    assert lab.run(**run).status == status
    assert_one_place_came_back(lab.policy)


@pytest.mark.parametrize("script", [(HANG,), (token("a"), HANG)], ids=["before", "after-a-token"])
def test_a_cancelled_handler_gives_back_exactly_one_place(script):
    lab = engine_lab(*script)
    asyncio.run(start_and_cancel(lab))
    assert lab.outcome.status == "cancelled"
    assert_one_place_came_back(lab.policy)
