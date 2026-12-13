"""Admitted requests wait for a dispatch slot in fair order, alone and through the ASGI app."""

import asyncio
import json
import logging
import os
from types import SimpleNamespace

import pytest
from lab_serving.admission.app import create_app
from lab_serving.admission.dispatch import Dispatcher, Slot
from lab_serving.admission.estimate import estimate_tokens
from lab_serving.admission.fairness import FairScheduler
from lab_serving.admission.policy import TokenBudgetPolicy
from lab_serving.admission.quotas import Quota, QuotaBook
from lab_serving.admission.streaming import AdmittedStreamResponse
from lab_serving.backends.base import GenerateRequest, StreamEvent
from lab_serving.backends.fake import FakeBackend
from lab_serving.clock import VirtualClock
from lab_serving.settings import ServingSettings
from lab_serving.sim.engine import SimConfig
from prometheus_client import CollectorRegistry

START = 1_700_000_000.0
PROMPT = "fictitious zebra prompt"
STEP_S = 0.5
MAX_CONTEXT = 4096
EXPIRED = {"type": "error", "text": "deadline_exceeded"}
QUANTUM = FairScheduler().quantum_tokens


def make_request(name="r1", *, caller="anonymous", priority="interactive", max_tokens=8):
    return GenerateRequest(
        request_id=name,
        prompt=PROMPT,
        max_tokens=max_tokens,
        prompt_tokens=6,
        priority=priority,
        caller=caller,
    )


async def settle():
    """Let every task run until it waits for something."""
    for _ in range(20):
        await asyncio.sleep(0)


# --- the dispatcher alone ---


def dispatcher_with(slots):
    return Dispatcher(FairScheduler(), slots)


def usage(dispatcher):
    return dispatcher.free_slots, dispatcher.waiting


@pytest.mark.parametrize("slots", [0, -1])
def test_a_dispatcher_needs_at_least_one_slot(slots):
    with pytest.raises(ValueError, match="slots"):
        dispatcher_with(slots)


def test_acquire_returns_without_suspending_while_a_slot_is_free():
    async def main():
        dispatcher = dispatcher_with(2)
        for free in (1, 0):
            with pytest.raises(StopIteration) as returned:
                dispatcher.acquire(make_request()).send(None)
            assert isinstance(returned.value.value, Slot)
            assert usage(dispatcher) == (free, 0)

    asyncio.run(main())


def test_acquire_waits_for_a_release_when_no_slot_is_free():
    async def main():
        dispatcher = dispatcher_with(1)
        held = await dispatcher.acquire(make_request())
        waiting = asyncio.create_task(dispatcher.acquire(make_request()))
        await settle()
        assert not waiting.done()
        assert usage(dispatcher) == (0, 1)

        dispatcher.release(held)

        # Granted by the release itself, so the slot is never free while someone waits.
        assert usage(dispatcher) == (0, 0)
        slot = await waiting
        dispatcher.release(slot)
        assert usage(dispatcher) == (1, 0)

    asyncio.run(main())


def test_waiting_requests_get_slots_in_the_schedulers_order():
    requests = [
        make_request("batch", caller="c", priority="batch"),
        make_request("a1", caller="a", max_tokens=QUANTUM),
        make_request("a2", caller="a", max_tokens=QUANTUM),
        make_request("b1", caller="b"),
    ]
    order = []

    async def main():
        dispatcher = dispatcher_with(1)
        held = await dispatcher.acquire(make_request())

        async def run(request):
            slot = await dispatcher.acquire(request)
            order.append(request.request_id)
            dispatcher.release(slot)

        tasks = [asyncio.create_task(run(request)) for request in requests]
        await settle()
        assert usage(dispatcher) == (0, 4)
        dispatcher.release(held)
        await asyncio.gather(*tasks)
        assert usage(dispatcher) == (1, 0)

    asyncio.run(main())
    # a's first request costs more than one turn's tokens, so b goes first.
    assert order == ["b1", "a1", "a2", "batch"]


@pytest.mark.parametrize("followed", [True, False])
@pytest.mark.parametrize(
    "moment", ["still queued", "granted but not resumed", "cancelled but not cleaned up"]
)
def test_a_cancelled_acquire_gives_its_place_to_the_next_request(moment, followed):
    async def main():
        dispatcher = dispatcher_with(1)
        held = await dispatcher.acquire(make_request())
        doomed = asyncio.create_task(dispatcher.acquire(make_request()))
        await settle()
        followers = []
        if followed:
            followers.append(asyncio.create_task(dispatcher.acquire(make_request())))
            await settle()

        if moment == "still queued":
            doomed.cancel()
            await settle()
            assert usage(dispatcher) == (0, len(followers))
            dispatcher.release(held)
        elif moment == "granted but not resumed":
            dispatcher.release(held)
            assert usage(dispatcher) == (0, len(followers))
            doomed.cancel()
        else:
            doomed.cancel()
            dispatcher.release(held)

        with pytest.raises(asyncio.CancelledError):
            await doomed
        assert usage(dispatcher) == (0 if followed else 1, 0)
        for follower in followers:
            dispatcher.release(await asyncio.wait_for(follower, 5))
        assert usage(dispatcher) == (1, 0)

    asyncio.run(main())


def test_releasing_a_slot_that_is_not_held_raises_and_changes_nothing():
    async def main():
        dispatcher = dispatcher_with(2)
        slot = await dispatcher.acquire(make_request())
        await dispatcher.acquire(make_request())
        dispatcher.release(slot)
        for not_held in (slot, Slot()):
            with pytest.raises(ValueError, match="not held"):
                dispatcher.release(not_held)
            assert usage(dispatcher) == (1, 0)

    asyncio.run(main())


def test_the_same_request_object_can_wait_twice_at_once():
    async def main():
        dispatcher = dispatcher_with(1)
        request = make_request()
        slot = await dispatcher.acquire(request)
        tasks = [asyncio.create_task(dispatcher.acquire(request)) for _ in range(2)]
        await settle()
        assert usage(dispatcher) == (0, 2)
        for task in tasks:
            dispatcher.release(slot)
            slot = await asyncio.wait_for(task, 5)
        dispatcher.release(slot)
        assert usage(dispatcher) == (1, 0)

    asyncio.run(main())


# --- through the app ---


class Engine(FakeBackend):
    """The fake engine, noting in the lab's journal which streams open and close.

    A request whose max_tokens is MAX_CONTEXT doesn't fit its context and fails.
    """

    def __init__(self, lab):
        config = SimConfig(
            kv_bytes_per_token=1, kv_budget_bytes=64 * 1024, block_size=16, max_num_seqs=8
        )
        super().__init__(config, lab.clock, step_seconds=STEP_S, max_context_tokens=MAX_CONTEXT)
        self.lab = lab
        self.open = 0
        self.peak = 0

    def stream(self, request):
        self.lab.journal.append(("opened", request.request_id))
        self.open += 1
        self.peak = max(self.peak, self.open)
        return EngineStream(self, super().stream(request))


class EngineStream:
    def __init__(self, engine, stream):
        self._engine = engine
        self._stream = stream

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await anext(self._stream)

    async def aclose(self):
        await self._stream.aclose()
        self._engine.open -= 1


class Lab:
    """One app with quotas over the fake engine, on a virtual clock."""

    def __init__(self, *, settings=None, own_dispatcher=False):
        self.clock = VirtualClock(start=START)
        self.journal = []
        self.sent = {}
        self.engine = Engine(self)
        self.policy = TokenBudgetPolicy(32_768, 32, self.clock, retry_after_s=1)
        self.quotas = QuotaBook(Quota(100_000, 32, "interactive"), {}, self.clock)
        self.registry = CollectorRegistry()
        settings = settings or ServingSettings(dispatch_concurrency=2)
        parts = [settings, self.engine, self.policy, self.clock, self.registry, self.quotas]
        if not own_dispatcher:
            self.dispatcher = dispatcher_with(settings.dispatch_concurrency)
            parts.append(self.dispatcher)
        self.app = create_app(*parts)

    def start(self, name, **kwargs):
        return asyncio.create_task(self.call(name, **kwargs))

    async def call(
        self,
        name,
        *,
        caller="demo-caller",
        priority="interactive",
        max_tokens=8,
        deadline=None,
        gone=None,
    ):
        """Send one request whose id is name. The client leaves when gone is set."""
        body = {"prompt": PROMPT, "max_tokens": max_tokens, "priority": priority}
        uploads = iter(
            [{"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}]
        )
        messages = self.sent[name] = []

        async def receive():
            if (message := next(uploads, None)) is not None:
                return message
            await (gone or asyncio.Event()).wait()
            return {"type": "http.disconnect"}

        async def send(message):
            messages.append(message)
            if b'"token"' in message.get("body", b""):
                self.journal.append(("token", name))

        headers = [
            (b"content-type", b"application/json"),
            (b"x-request-id", name.encode()),
            (b"x-lab-caller", caller.encode()),
        ]
        if deadline is not None:
            headers.append((b"x-lab-deadline", str(deadline).encode()))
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
            "headers": headers,
            "client": ("127.0.0.1", 50000),
            "server": ("test", 80),
        }
        # The timeout only stops a broken test from hanging. Nothing waits for it.
        await asyncio.wait_for(self.app(scope, receive, send), 30)

    async def hold_every_slot(self):
        return [
            await self.dispatcher.acquire(make_request()) for _ in range(self.dispatcher.free_slots)
        ]

    def status_code(self, name):
        return self.sent[name][0]["status"]

    def events(self, name):
        body = b"".join(message.get("body", b"") for message in self.sent[name])
        *chunks, rest = body.decode().split("\n\n")
        assert rest == ""
        return [json.loads(chunk.removeprefix("data: ")) for chunk in chunks]

    @property
    def opened(self):
        """The requests that reached the backend, in order."""
        return [name for what, name in self.journal if what == "opened"]

    @property
    def statuses(self):
        return {
            sample.labels["status"]: sample.value
            for family in self.registry.collect()
            for sample in family.samples
            if sample.name == "lab_requests_total"
        }

    def assert_idle(self):
        assert usage(self.dispatcher) == (2, 0)
        assert self.registry.get_sample_value("lab_inflight_tokens") == 0
        assert (self.policy.inflight_tokens, self.policy.inflight_count) == (0, 0)
        assert self.engine.open == 0
        snapshot = self.engine.sim.snapshot()
        assert (snapshot.running, snapshot.waiting, snapshot.used_blocks) == (0, 0, 0)
        # With no quota slot held there is nothing to release.
        with pytest.raises(ValueError, match="without a matching"):
            self.quotas.release("demo-caller")


def logged_statuses(caplog):
    return [r.status for r in caplog.records if r.name == "lab_serving.admission"]


@pytest.fixture(autouse=True)
def no_lab_variables(monkeypatch):
    """ServingSettings reads LAB_*; each test passes the settings it needs instead."""
    for name in list(os.environ):
        if name.startswith("LAB_"):
            monkeypatch.delenv(name)


@pytest.fixture
def logs(caplog):
    caplog.set_level(logging.INFO)
    return caplog


def test_a_light_caller_is_served_before_a_heavy_callers_backlog():
    lab = Lab()
    # With the prompt, one request costs more than a whole turn.
    large = QUANTUM
    assert estimate_tokens(make_request(max_tokens=large)) > QUANTUM

    async def main():
        calls = [lab.start("heavy-1", caller="heavy")]
        calls += [lab.start(f"heavy-{n}", caller="heavy", max_tokens=large) for n in range(2, 9)]
        calls.append(lab.start("light", caller="light"))
        await asyncio.gather(*calls)

    asyncio.run(main())

    assert lab.opened[:2] == ["heavy-1", "heavy-2"]
    assert lab.journal.index(("token", "light")) < lab.journal.index(("opened", "heavy-3"))
    assert lab.engine.peak == 2
    assert lab.statuses == {"ok": 9}
    lab.assert_idle()


def test_a_batch_request_waits_for_every_queued_interactive_one():
    lab = Lab()

    async def main():
        running = [lab.start(f"running-{n}") for n in (1, 2)]
        await lab.clock.sleep(0.1)
        batch = lab.start("batch", priority="batch")
        await lab.clock.sleep(0.1)
        interactive = [lab.start(f"interactive-{n}") for n in (1, 2, 3)]
        await asyncio.gather(*running, batch, *interactive)

    asyncio.run(main())

    assert lab.opened == [
        "running-1",
        "running-2",
        "interactive-1",
        "interactive-2",
        "interactive-3",
        "batch",
    ]
    assert lab.engine.peak == 2
    lab.assert_idle()


def test_a_deadline_that_passes_in_the_queue_ends_the_request_there(logs):
    lab = Lab()

    async def main():
        slots = await lab.hold_every_slot()
        call = lab.start("late", deadline=START + 5)
        await lab.clock.sleep(1)
        # The status line is out, and the request still holds what admission reserved.
        assert [message["type"] for message in lab.sent["late"]] == ["http.response.start"]
        assert usage(lab.dispatcher) == (0, 1)
        assert lab.policy.inflight_count == 1
        assert lab.registry.get_sample_value("lab_inflight_tokens") == 14
        await call
        assert lab.clock.now() == START + 5
        assert usage(lab.dispatcher) == (0, 0)
        for slot in slots:
            lab.dispatcher.release(slot)

    asyncio.run(main())

    assert lab.status_code("late") == 200
    assert lab.events("late") == [EXPIRED]
    assert lab.sent["late"][-1]["more_body"] is False
    assert lab.opened == []
    assert lab.statuses == {"deadline_exceeded": 1}
    assert logged_statuses(logs) == ["deadline_exceeded"]
    lab.assert_idle()


def test_a_client_that_leaves_the_queue_never_reaches_the_backend(logs):
    lab = Lab()

    async def main():
        slots = await lab.hold_every_slot()
        gone = asyncio.Event()
        call = lab.start("leaver", gone=gone)
        await settle()
        assert usage(lab.dispatcher) == (0, 1)
        gone.set()
        await call
        assert usage(lab.dispatcher) == (0, 0)
        for slot in slots:
            lab.dispatcher.release(slot)

    asyncio.run(main())

    assert [message["type"] for message in lab.sent["leaver"]] == ["http.response.start"]
    assert lab.opened == []
    assert lab.statuses == {"cancelled": 1}
    assert logged_statuses(logs) == ["cancelled"]
    lab.assert_idle()


@pytest.mark.parametrize("slot_comes", ["first", "last"])
@pytest.mark.parametrize(
    ("ending", "status", "events"),
    [
        ("deadline", "deadline_exceeded", [EXPIRED]),
        ("disconnect", "cancelled", []),
        ("handler cancelled", "cancelled", []),
    ],
)
def test_a_slot_granted_as_the_request_ends_goes_to_the_next_one(
    ending, status, events, slot_comes, logs
):
    lab = Lab()

    async def main():
        first, second = await lab.hold_every_slot()
        gone = asyncio.Event()
        doomed = lab.start(
            "doomed", gone=gone, deadline=START + 5 if ending == "deadline" else None
        )
        following = lab.start("next")
        await lab.clock.sleep(1)
        assert usage(lab.dispatcher) == (0, 2)

        # Both happen before any other task runs.
        def end():
            if ending == "deadline":
                lab.clock.advance(4)
            elif ending == "disconnect":
                gone.set()
            else:
                doomed.cancel()

        if slot_comes == "first":
            lab.dispatcher.release(first)
            end()
        else:
            end()
            lab.dispatcher.release(first)

        [result] = await asyncio.gather(doomed, return_exceptions=True)
        assert isinstance(result, asyncio.CancelledError) == (ending == "handler cancelled")
        await following
        assert usage(lab.dispatcher) == (1, 0)
        lab.dispatcher.release(second)

    asyncio.run(main())

    assert lab.events("doomed") == events
    assert lab.opened == ["next"]
    assert lab.events("next")[-1]["type"] == "done"
    assert lab.statuses == {status: 1, "ok": 1}
    assert logged_statuses(logs) == [status, "ok"]
    lab.assert_idle()


def test_nothing_is_held_after_requests_that_ended_in_every_way(logs):
    lab = Lab()

    async def main():
        gone_streaming, gone_queued = asyncio.Event(), asyncio.Event()
        # Two run at a time, in this order. One token takes 0.5 s and a whole request 4 s.
        calls = [
            lab.start("backend-error", max_tokens=MAX_CONTEXT),
            lab.start("expires-streaming", deadline=START + 1.2),
            lab.start("leaves-streaming", gone=gone_streaming),
            cancelled_streaming := lab.start("cancelled-streaming"),
            lab.start("expires-queued", deadline=START + 0.7),
            lab.start("leaves-queued", gone=gone_queued),
            cancelled_queued := lab.start("cancelled-queued"),
            lab.start("completes-1"),
            lab.start("completes-2"),
        ]
        await lab.clock.sleep(0.8)
        gone_queued.set()
        cancelled_queued.cancel()
        await lab.clock.sleep(0.2)
        gone_streaming.set()
        await lab.clock.sleep(0.5)
        cancelled_streaming.cancel()
        await asyncio.gather(*calls, return_exceptions=True)

    asyncio.run(main())

    assert lab.opened == [
        "backend-error",
        "expires-streaming",
        "leaves-streaming",
        "cancelled-streaming",
        "completes-1",
        "completes-2",
    ]
    assert lab.engine.peak == 2
    expected = {"ok": 2, "error": 1, "deadline_exceeded": 2, "cancelled": 4}
    assert lab.statuses == expected
    logged = logged_statuses(logs)
    assert {status: logged.count(status) for status in logged} == expected
    lab.assert_idle()


def test_ttft_includes_the_wait_for_a_slot():
    lab = Lab()

    async def main():
        slots = await lab.hold_every_slot()
        call = lab.start("waits")
        await lab.clock.sleep(3)
        for slot in slots:
            lab.dispatcher.release(slot)
        await call

    asyncio.run(main())

    ttft = lab.registry.get_sample_value("lab_ttft_seconds_sum", {"backend": "fake"})
    assert ttft == 3 + STEP_S


def test_without_a_dispatcher_the_app_limits_streams_to_the_setting(monkeypatch):
    monkeypatch.setenv("LAB_DISPATCH_CONCURRENCY", "3")
    lab = Lab(settings=ServingSettings(), own_dispatcher=True)

    async def main():
        await asyncio.gather(*(lab.start(f"r{n}") for n in range(7)))

    asyncio.run(main())

    assert lab.engine.peak == 3
    assert lab.statuses == {"ok": 7}


# --- the order of the cleanup ---


@pytest.mark.parametrize(
    ("broken", "error", "escapes"),
    [
        (None, None, False),
        ("close", RuntimeError("fictitious failure"), False),
        ("close", asyncio.CancelledError(), True),
        ("slot", RuntimeError("fictitious failure"), True),
        ("policy", RuntimeError("fictitious failure"), True),
    ],
    ids=["none", "close-raises", "close-cancelled", "slot-raises", "policy-raises"],
)
def test_cleanup_closes_then_frees_the_slot_then_the_reservation(broken, error, escapes):
    journal = []

    def note(step):
        journal.append((step, dispatcher.free_slots))
        if step == broken:
            raise error

    class NotingDispatcher(Dispatcher):
        def release(self, slot):
            super().release(slot)
            note("slot")

    class Stream:
        def __init__(self):
            self._events = iter(
                [
                    StreamEvent(kind="usage", prompt_tokens=6, output_tokens=0),
                    StreamEvent(kind="done", finish_reason="stop"),
                ]
            )

        async def __anext__(self):
            return next(self._events)

        async def aclose(self):
            note("close")

    dispatcher = NotingDispatcher(FairScheduler(), 1)
    response = AdmittedStreamResponse(
        SimpleNamespace(stream=lambda request: Stream()),
        SimpleNamespace(release=lambda request: note("policy")),
        make_request(),
        VirtualClock(start=START),
        lambda outcome: note(f"finished {outcome.status}"),
        dispatcher,
    )

    async def send(message):
        pass

    async def main():
        try:
            await response({"type": "http"}, asyncio.Event().wait, send)
        except (RuntimeError, asyncio.CancelledError) as raised:
            return raised
        return None

    assert asyncio.run(main()) is (error if escapes else None)
    assert journal == [("close", 0), ("slot", 1), ("policy", 1), ("finished ok", 1)]
