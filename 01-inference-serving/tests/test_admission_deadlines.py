"""Deadlines, disconnects and the one final status of each request, over the ASGI app."""

import asyncio
import json
import logging
import os
from types import SimpleNamespace

import anyio
import pytest
from lab_serving.admission import streaming
from lab_serving.admission.app import create_app
from lab_serving.admission.policy import TokenBudgetPolicy
from lab_serving.backends.base import (
    BackendCapabilities,
    BackendError,
    BackendThrottled,
    StreamEvent,
)
from lab_serving.backends.fake import FakeBackend
from lab_serving.clock import VirtualClock
from lab_serving.settings import ServingSettings
from lab_serving.sim.engine import SimConfig
from labkit.metrics import render
from prometheus_client import CollectorRegistry

START = 1_700_000_000.0
PROMPT = "fictitious zebra prompt"
BODY = {"prompt": PROMPT, "max_tokens": 8}
# 23 bytes of prompt are ceil(23 / 4) = 6 tokens, plus 8 of output.
COST = 14

TOKEN = StreamEvent(kind="token", text="a")
USAGE = StreamEvent(kind="usage", prompt_tokens=6, output_tokens=1)
DONE = StreamEvent(kind="done", finish_reason="stop")
HANG = object()
EXPIRED = {"type": "error", "text": "deadline_exceeded"}


class CountingClock(VirtualClock):
    """A VirtualClock that knows how many sleeps are pending."""

    def __init__(self):
        super().__init__(start=START)
        self.pending = 0

    async def sleep(self, seconds):
        self.pending += 1
        try:
            await super().sleep(seconds)
        finally:
            self.pending -= 1


class EarlyClock(CountingClock):
    """Long sleeps wake 0.1 s too soon, as a timer that drifts from the wall clock can."""

    async def sleep(self, seconds):
        await super().sleep(seconds - 0.1 if seconds > 0.2 else seconds)


class RecordingPolicy(TokenBudgetPolicy):
    """Real accounting, where a second release raises, plus a journal of the calls."""

    def __init__(self, lab, *, budget_tokens, decide_takes):
        super().__init__(budget_tokens, 32, lab.clock, retry_after_s=1)
        self._lab = lab
        self._decide_takes = decide_takes
        self.decided = 0
        self.throttled = 0
        self.decide_error = None

    async def decide(self, request):
        self.decided += 1
        if self.decide_error is not None:
            raise self.decide_error
        if self._decide_takes:
            await self._lab.clock.sleep(self._decide_takes)
        return await super().decide(request)

    def release(self, request):
        super().release(request)
        self._lab.journal.append("release")

    def on_throttled(self):
        super().on_throttled()
        self.throttled += 1


class ScriptedBackend:
    """Plays a script: a number sleeps, HANG waits forever, an exception is raised, a
    callable is called and what it returns is awaited, and an event is yielded."""

    name = "scripted"
    capabilities = BackendCapabilities(
        engine_metrics=False, prefix_caching=False, max_context_tokens=8192
    )

    def __init__(self, lab, script):
        self.lab = lab
        self.script = script
        self.requests = []
        self.reads = 0
        self.error_on_cancel = None
        self.close_takes = 0

    def stream(self, request):
        self.requests.append(request)
        return ScriptedStream(self)


class ScriptedStream:
    def __init__(self, backend):
        self._backend = backend
        self._steps = iter(backend.script)

    def __aiter__(self):
        return self

    async def __anext__(self):
        self._backend.reads += 1
        for step in self._steps:
            if step is HANG:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError as cancelled:
                    if self._backend.error_on_cancel is not None:
                        raise self._backend.error_on_cancel from cancelled
                    raise
            elif isinstance(step, int | float):
                await self._backend.lab.clock.sleep(step)
            elif isinstance(step, Exception):
                raise step
            elif isinstance(step, StreamEvent):
                return step
            elif (waiter := step()) is not None:
                await waiter
        raise StopAsyncIteration

    async def aclose(self):
        self._backend.lab.journal.append("aclose")
        if self._backend.close_takes:
            await self._backend.lab.clock.sleep(self._backend.close_takes)


class RecordingFakeBackend(FakeBackend):
    """The fake engine, keeping the requests it was given."""

    def __init__(self, clock):
        config = SimConfig(
            kv_bytes_per_token=1, kv_budget_bytes=16 * 1024, block_size=16, max_num_seqs=8
        )
        super().__init__(config, clock, step_seconds=0.5)
        self.requests = []

    def stream(self, request):
        self.requests.append(request)
        return super().stream(request)


class Reply:
    """What one client was sent, and when."""

    def __init__(self):
        self.messages = []
        self.times = []

    @property
    def status(self):
        return self.messages[0]["status"]

    @property
    def headers(self):
        return dict(self.messages[0]["headers"])

    @property
    def body(self):
        return b"".join(m["body"] for m in self.messages if m["type"] == "http.response.body")

    @property
    def events(self):
        *chunks, rest = self.body.decode().split("\n\n")
        assert rest == ""
        return [json.loads(chunk.removeprefix("data: ")) for chunk in chunks]

    @property
    def complete(self):
        return self.messages[-1].get("more_body") is False


def kind_of(message):
    """start, the type of the event in the message, or end."""
    if message["type"] == "http.response.start":
        return "start"
    if not message.get("more_body"):
        return "end"
    return json.loads(message["body"].removeprefix(b"data: "))["type"]


class Lab:
    """One app on a virtual clock, over the fake engine unless given a script."""

    def __init__(self, *script, clock=None, budget_tokens=10_000, decide_takes=0):
        self.clock = clock or CountingClock()
        self.journal = []
        self.backend = ScriptedBackend(self, script) if script else RecordingFakeBackend(self.clock)
        self.policy = RecordingPolicy(self, budget_tokens=budget_tokens, decide_takes=decide_takes)
        self.registry = CollectorRegistry()
        self.before_send = None
        self.app = create_app(
            ServingSettings(), self.backend, self.policy, self.clock, self.registry
        )

    async def call(
        self, *deadlines, body=BODY, upload_takes=0, disconnect_at=None, receive=None, reply=None
    ):
        """Send one request with these X-Lab-Deadline headers to the ASGI app."""
        reply = reply or Reply()
        content = json.dumps(body).encode()
        uploads = iter([{"type": "http.request", "body": content, "more_body": False}])

        async def client_receive():
            if (message := next(uploads, None)) is not None:
                if upload_takes:
                    await self.clock.sleep(upload_takes)
                return message
            if disconnect_at is None:
                await asyncio.Event().wait()
            await self.clock.sleep(disconnect_at - self.clock.now())
            return {"type": "http.disconnect"}

        async def send(message):
            if self.before_send is not None:
                await self.before_send(message)
            reply.messages.append(message)
            reply.times.append(self.clock.now())
            if reply.status == 200:
                self.journal.append(kind_of(message))

        scope = {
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
                (b"content-type", b"application/json"),
                *((b"x-lab-deadline", str(deadline).encode()) for deadline in deadlines),
            ],
            "client": ("127.0.0.1", 50000),
            "server": ("test", 80),
        }
        # The timeout only stops a broken test from hanging. Nothing waits for it.
        await asyncio.wait_for(self.app(scope, receive or client_receive, send), 5)
        return reply

    def run(self, *deadlines, **kwargs):
        return asyncio.run(self.call(*deadlines, **kwargs))

    def stall_on(self, kind, *, seconds=None, times=1):
        """Block the send of the first messages of this kind, forever unless seconds is given."""
        stalls = iter(range(times))

        async def before_send(message):
            if message["type"].startswith("http.response") and kind_of(message) == kind:
                if next(stalls, None) is not None:
                    if seconds is None:
                        await asyncio.Event().wait()
                    await self.clock.sleep(seconds)

        self.before_send = before_send

    def counts(self, name, label):
        return {
            sample.labels[label]: sample.value
            for family in self.registry.collect()
            for sample in family.samples
            if sample.name == name
        }

    @property
    def statuses(self):
        return self.counts("lab_requests_total", "status")

    @property
    def decisions(self):
        return self.counts("lab_admission_decisions_total", "decision")

    def observed(self, histogram):
        return self.registry.get_sample_value(f"{histogram}_count", {"backend": self.backend.name})

    def assert_nothing_in_flight(self):
        assert self.registry.get_sample_value("lab_inflight_tokens") == 0
        assert self.policy.inflight_tokens == 0
        assert self.policy.inflight_count == 0

    def assert_engine_idle(self):
        snapshot = self.backend.sim.snapshot()
        assert (snapshot.running, snapshot.waiting, snapshot.used_blocks) == (0, 0, 0)

    def assert_ended_once(self, status, logs):
        """An admitted request was counted, released and logged once, with this status."""
        assert self.statuses == {status: 1}
        assert self.decisions == {"admitted": 1}
        assert self.journal.count("release") == 1
        self.assert_nothing_in_flight()
        [record] = app_records(logs)
        assert record.status == status
        return record


def app_records(logs):
    return [record for record in logs.records if record.name == "lab_serving.admission"]


@pytest.fixture(autouse=True)
def no_lab_variables(monkeypatch):
    """ServingSettings reads LAB_*, and these tests want its defaults."""
    for name in list(os.environ):
        if name.startswith("LAB_"):
            monkeypatch.delenv(name)


@pytest.fixture
def logs(caplog):
    caplog.set_level(logging.DEBUG)
    return caplog


# --- the header ---


@pytest.mark.parametrize(
    "deadlines",
    [
        [""],
        ["abc"],
        ["nan"],
        ["inf"],
        ["-1"],
        ["+1"],
        ["1e9"],
        ["1_700_000_000"],
        ["1700000000000"],
        ["170000000000"],
        ["1700000100."],
        [".5"],
        ["1700000100.1234567890"],
        ["1700000100 1"],
        ["1700000100\n"],
        ["1700000100,1700000200"],
        ["1700000100", "1700000200"],
        ["1700000100", "1700000100"],
    ],
)
def test_a_malformed_deadline_is_a_400_that_touches_nothing(deadlines, logs):
    lab = Lab(TOKEN, USAGE, DONE)
    before = render(lab.registry)

    async def body_must_not_be_read():
        raise AssertionError("the body was read")

    reply = lab.run(*deadlines, receive=body_must_not_be_read)

    assert reply.status == 400
    assert json.loads(reply.body) == {"error": "invalid_deadline"}
    assert render(lab.registry) == before
    assert [record for record in logs.records if record.levelno > logging.DEBUG] == []
    assert (lab.policy.decided, lab.backend.requests) == (0, [])


def test_a_malformed_deadline_is_reported_before_an_invalid_body():
    assert Lab().run("abc", body={}).status == 400


@pytest.mark.parametrize(
    ("header", "deadline"),
    [
        ("1700000100", 1_700_000_100.0),
        ("1700000100.5", 1_700_000_100.5),
        ("1700000100.123456789", 1_700_000_100.123456789),
        ("99999999999", 99_999_999_999.0),
    ],
)
def test_a_valid_deadline_reaches_the_backend(header, deadline):
    lab = Lab()
    reply = lab.run(header)
    assert (reply.status, reply.events[-1]["type"]) == (200, "done")
    [request] = lab.backend.requests
    assert request.deadline == deadline
    assert lab.statuses == {"ok": 1}


def test_without_the_header_there_is_no_deadline():
    lab = Lab()
    assert lab.run().events[-1]["type"] == "done"
    [request] = lab.backend.requests
    assert request.deadline is None


# --- passed before admission ---


def assert_refused_as_expired(lab, reply, logs):
    assert reply.status == 504
    assert json.loads(reply.body) == {"error": "deadline_exceeded"}
    assert b"retry-after" not in reply.headers
    assert (lab.policy.decided, lab.backend.requests) == (0, [])
    assert lab.statuses == {"deadline_exceeded": 1}
    assert lab.decisions == {}
    lab.assert_nothing_in_flight()
    [record] = app_records(logs)
    assert (record.status, record.prompt_tokens) == ("deadline_exceeded", 6)
    assert (record.output_tokens, record.priority) == (0, "interactive")


# The third is equal to clock.now(), which already counts as passed.
@pytest.mark.parametrize("deadline", ["0", "1699999999.999", "1700000000"])
def test_a_deadline_in_the_past_is_a_504_without_policy_or_backend(deadline, logs):
    lab = Lab()
    assert_refused_as_expired(lab, lab.run(deadline), logs)


def test_a_deadline_that_passes_during_the_upload_is_a_504(logs):
    lab = Lab()
    assert_refused_as_expired(lab, lab.run(START + 2, upload_takes=3), logs)


def test_an_invalid_body_is_reported_before_a_passed_deadline(logs):
    lab = Lab()
    assert lab.run("0", body={**BODY, "max_tokens": 0}).status == 422
    assert lab.statuses == {}
    assert app_records(logs) == []


# --- passed after admission ---


def test_a_deadline_that_passes_mid_stream_stops_the_engine(logs):
    lab = Lab()
    in_engine = []

    async def look_at_the_engine(message):
        in_engine.append((kind_of(message), lab.backend.sim.snapshot().running))

    lab.before_send = look_at_the_engine
    # One token per 0.5 s step: two are out when the deadline passes at 1.2 s.
    reply = lab.run(START + 1.2)

    assert reply.status == 200
    assert reply.events == [
        {"type": "token", "text": " tok0"},
        {"type": "token", "text": " tok1"},
        EXPIRED,
    ]
    assert reply.complete
    assert reply.times[-1] == START + 1.2
    # The engine's slot was free before the final event went out.
    assert in_engine == [("start", 0), ("token", 1), ("token", 1), ("error", 0), ("end", 0)]
    lab.assert_engine_idle()
    record = lab.assert_ended_once("deadline_exceeded", logs)
    assert record.output_tokens == 2
    assert not hasattr(record, "error_type")
    assert lab.observed("lab_ttft_seconds") == 1
    assert lab.observed("lab_tpot_seconds") == 0


def test_a_deadline_that_passes_before_any_token_ends_the_stream(logs):
    lab = Lab(HANG)
    reply = lab.run(START + 5)
    assert (reply.status, reply.events, reply.complete) == (200, [EXPIRED], True)
    assert reply.times[-1] == START + 5
    assert lab.journal == ["start", "aclose", "error", "end", "release"]
    assert lab.assert_ended_once("deadline_exceeded", logs).output_tokens == 0
    assert lab.observed("lab_ttft_seconds") == 0


def test_a_deadline_that_passes_while_the_policy_decides_never_reads_the_backend(logs):
    lab = Lab(TOKEN, USAGE, DONE, decide_takes=3)
    reply = lab.run(START + 2)
    assert (reply.status, reply.events, reply.complete) == (200, [EXPIRED], True)
    assert lab.backend.reads == 0
    lab.assert_ended_once("deadline_exceeded", logs)


@pytest.mark.parametrize("late", [[TOKEN], [USAGE, DONE]])
def test_events_ready_after_the_deadline_are_not_sent(late, logs):
    # Nothing here suspends, so the watcher has no chance to run before the late events.
    lab = Lab(TOKEN, lambda: lab.clock.advance(5), *late)
    reply = lab.run(START + 5)
    assert reply.events == [{"type": "token", "text": "a"}, EXPIRED]
    lab.assert_ended_once("deadline_exceeded", logs)


def test_the_deadline_interrupts_a_send_that_is_blocked(logs):
    lab = Lab(1, TOKEN, HANG)
    lab.stall_on("token")
    reply = lab.run(START + 5)
    assert reply.events == [EXPIRED]
    # Closing comes first, so the engine doesn't wait for the client to read the event.
    assert lab.journal == ["start", "aclose", "error", "end", "release"]
    assert lab.assert_ended_once("deadline_exceeded", logs).output_tokens == 0


def test_a_client_that_never_reads_cannot_hold_the_reservation(monkeypatch, logs):
    asked_for = []

    def expire_at_once(delay, shield=False):
        asked_for.append((delay, shield))
        return anyio.move_on_after(0, shield=shield)

    monkeypatch.setattr(
        streaming,
        "anyio",
        SimpleNamespace(
            create_task_group=anyio.create_task_group,
            CancelScope=anyio.CancelScope,
            move_on_after=expire_at_once,
        ),
    )
    lab = Lab(TOKEN, HANG)

    async def client_reads_only_the_status_line(message):
        if kind_of(message) != "start":
            await asyncio.Event().wait()

    lab.before_send = client_reads_only_the_status_line
    lab.run(START + 5)

    # 5 s to close, and one budget of 5 s for both of the last sends.
    assert asked_for == [(5, True), (5, False)]
    assert lab.journal == ["start", "aclose", "release"]
    lab.assert_ended_once("deadline_exceeded", logs)


def test_a_timer_that_wakes_early_does_not_expire_the_request_early():
    lab = Lab(HANG, clock=EarlyClock())
    reply = lab.run(START + 5)
    assert reply.events == [EXPIRED]
    assert reply.times[-1] == START + 5


def test_a_backend_that_fails_while_the_deadline_cancels_it_is_still_an_expiry(logs):
    lab = Lab(TOKEN, HANG)
    lab.backend.error_on_cancel = BackendThrottled("failed to close the connection")
    assert lab.run(START + 5).events == [{"type": "token", "text": "a"}, EXPIRED]
    assert lab.policy.throttled == 0
    assert not hasattr(lab.assert_ended_once("deadline_exceeded", logs), "error_type")


def test_a_backend_failure_the_client_never_heard_of_is_an_expiry_without_an_error_type(logs):
    lab = Lab(BackendError("down"))
    lab.stall_on("error")
    assert lab.run(START + 5).events == [EXPIRED]
    assert not hasattr(lab.assert_ended_once("deadline_exceeded", logs), "error_type")


@pytest.mark.parametrize(("deadlines", "timers"), [([], 0), ([START + 50], 1)])
def test_a_timer_exists_only_for_a_request_with_a_deadline(deadlines, timers):
    pending = []
    lab = Lab(1, TOKEN, lambda: pending.append(lab.clock.pending), USAGE, DONE)
    assert lab.run(*deadlines).events[-1]["type"] == "done"
    assert pending == [timers]
    assert lab.clock.pending == 0
    # The request didn't wait for its deadline.
    assert lab.clock.now() == START + 1


# --- disconnects ---


def test_a_disconnect_frees_the_engines_slot_and_blocks(logs):
    lab = Lab()
    seen = []

    async def main():
        call = asyncio.create_task(lab.call(disconnect_at=START + 1.2))
        await lab.clock.sleep(1.1)
        snapshot = lab.backend.sim.snapshot()
        metrics = await lab.backend.engine_metrics()
        seen.append((metrics.num_requests_running, snapshot.used_blocks > 0))
        reply = await call
        metrics = await lab.backend.engine_metrics()
        seen.append((metrics.num_requests_running, lab.backend.sim.snapshot().used_blocks > 0))
        return reply

    reply = asyncio.run(main())

    assert seen == [(1, True), (0, False)]
    assert [event["type"] for event in reply.events] == ["token", "token"]
    assert not reply.complete
    assert lab.assert_ended_once("cancelled", logs).output_tokens == 2


@pytest.mark.parametrize("deadlines", [[], [START + 100]])
def test_twenty_disconnects_leave_nothing_in_flight(deadlines):
    lab = Lab()
    body = {**BODY, "max_tokens": 64}
    peak = []

    async def main():
        calls = [
            asyncio.create_task(
                lab.call(*deadlines, body=body, disconnect_at=START + 1.1 + n * 0.3)
            )
            for n in range(20)
        ]
        await lab.clock.sleep(1)
        peak.append((lab.policy.inflight_tokens, lab.policy.inflight_count))
        await asyncio.gather(*calls)

    asyncio.run(main())

    assert peak == [(20 * (6 + 64), 20)]
    lab.assert_nothing_in_flight()
    lab.assert_engine_idle()
    assert lab.statuses == {"cancelled": 20}
    assert lab.clock.pending <= 1  # The fake engine's last step, which ends by itself.


# --- one final status ---


def policy_failure():
    lab = Lab(TOKEN)
    lab.policy.decide_error = RuntimeError("fictitious failure")
    return lab


@pytest.mark.parametrize(
    ("make_lab", "deadlines", "disconnect_at", "status"),
    [
        (Lab, [], None, "ok"),
        (Lab, [START + 100], None, "ok"),
        (lambda: Lab(budget_tokens=COST - 1), [], None, "rejected_capacity"),
        (lambda: Lab(budget_tokens=COST - 1), [START + 100], None, "rejected_capacity"),
        (Lab, [START], None, "deadline_exceeded"),
        (Lab, [START + 1.2], None, "deadline_exceeded"),
        (Lab, [], START + 1.2, "cancelled"),
        (lambda: Lab(TOKEN, BackendError("down")), [START + 100], None, "error"),
        (policy_failure, [], None, "error"),
    ],
    ids=[
        "ok",
        "ok-in-time",
        "rejected",
        "rejected-in-time",
        "expired-before-admission",
        "expired-mid-stream",
        "cancelled",
        "backend-failed",
        "policy-failed",
    ],
)
def test_each_outcome_is_counted_and_logged_once(make_lab, deadlines, disconnect_at, status, logs):
    lab = make_lab()
    lab.run(*deadlines, disconnect_at=disconnect_at)
    assert lab.statuses == {status: 1}
    assert [record.status for record in app_records(logs)] == [status]
    lab.assert_nothing_in_flight()


def test_a_deadline_during_the_cleanup_of_a_disconnect_is_a_cancellation(logs):
    lab = Lab(TOKEN, HANG)
    lab.backend.close_takes = 10
    reply = lab.run(START + 5, disconnect_at=START + 1)
    assert lab.clock.now() == START + 11
    assert [event["type"] for event in reply.events] == ["token"]
    assert lab.journal == ["start", "token", "aclose", "release"]
    lab.assert_ended_once("cancelled", logs)


def test_a_disconnect_just_before_the_deadline_is_a_cancellation(logs):
    async def main():
        loop = asyncio.get_running_loop()
        gone = asyncio.Event()

        def leave_then_expire():
            # In one loop turn: the backend's event is ready, so the cancellation comes
            # too late to stop the read, then the client leaves, then the deadline passes.
            ready = loop.create_future()
            loop.call_soon(ready.set_result, None)
            gone.set()
            loop.call_soon(lab.clock.advance, 10)
            return ready

        lab = Lab(1, leave_then_expire, TOKEN, HANG)
        uploads = iter([{"type": "http.request", "body": json.dumps(BODY).encode()}])

        async def receive():
            if (message := next(uploads, None)) is not None:
                return message
            await gone.wait()
            assert lab.clock.now() == START + 1
            return {"type": "http.disconnect"}

        return lab, await lab.call(START + 5, receive=receive)

    lab, reply = asyncio.run(main())

    assert lab.backend.reads == 1
    assert lab.clock.now() == START + 11
    assert reply.events == []
    assert lab.journal == ["start", "aclose", "release"]
    lab.assert_ended_once("cancelled", logs)


def test_a_disconnect_before_the_final_event_is_read_is_still_an_expiry(logs):
    lab = Lab(TOKEN, HANG)
    lab.stall_on("error")
    lab.run(START + 5, disconnect_at=START + 8)
    assert lab.clock.now() == START + 8
    assert lab.journal == ["start", "token", "aclose", "release"]
    lab.assert_ended_once("deadline_exceeded", logs)


def test_a_disconnect_while_an_expired_stream_closes_is_still_an_expiry(logs):
    lab = Lab(TOKEN, HANG)
    lab.backend.close_takes = 10
    lab.run(START + 5, disconnect_at=START + 8)
    # The close ran to its end, and only once.
    assert lab.clock.now() == START + 15
    assert lab.journal.count("aclose") == 1
    lab.assert_ended_once("deadline_exceeded", logs)


def test_a_deadline_after_done_was_sent_is_ok(logs):
    lab = Lab(TOKEN, USAGE, DONE)
    lab.stall_on("end", seconds=10)
    reply = lab.run(START + 5)
    assert lab.clock.now() == START + 10
    assert [event["type"] for event in reply.events] == ["token", "usage", "done"]
    assert reply.complete
    lab.assert_ended_once("ok", logs)


# --- a cancelled handler task ---


def cancel_handler(lab, deadline, *, after):
    """Cancel the task that runs the app and return the deadline timers pending before."""

    async def main():
        task = asyncio.create_task(lab.call(deadline))
        await lab.clock.sleep(after)
        pending = lab.clock.pending
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return pending

    return asyncio.run(main())


def test_cancelling_the_handler_cleans_up_reraises_and_stops_the_timer(logs):
    lab = Lab(TOKEN, HANG)
    assert cancel_handler(lab, START + 50, after=1) == 1
    assert lab.clock.pending == 0
    assert lab.clock.now() == START + 1
    assert lab.journal == ["start", "token", "aclose", "release"]
    lab.assert_ended_once("cancelled", logs)


def test_cancelling_the_handler_during_the_final_event_still_reraises(logs):
    lab = Lab(TOKEN, HANG)
    lab.stall_on("error")
    assert cancel_handler(lab, START + 5, after=8) == 0
    assert lab.journal == ["start", "token", "aclose", "release"]
    lab.assert_ended_once("deadline_exceeded", logs)
