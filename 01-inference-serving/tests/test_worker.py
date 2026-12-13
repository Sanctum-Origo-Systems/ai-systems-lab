"""The worker over labkit's in-memory queue and object store, on one virtual clock."""

import asyncio
import json
import logging
import threading

import anyio
import httpx
import pytest
from lab_serving.admission.app import create_app
from lab_serving.admission.policy import TokenBudgetPolicy
from lab_serving.backends.base import (
    BackendError,
    BackendThrottled,
    GenerateRequest,
    StreamEvent,
)
from lab_serving.backends.fake import FakeBackend
from lab_serving.clock import VirtualClock
from lab_serving.jobs.api import Jobs
from lab_serving.jobs.store import JobStore, TerminalRecord
from lab_serving.settings import ServingSettings
from lab_serving.sim.engine import SimConfig
from lab_serving.worker import worker as worker_module
from lab_serving.worker.worker import Worker
from labkit import request_id
from labkit.objectstore import InMemoryObjectStore
from labkit.queue import InMemoryQueue, InvalidReceiptError
from prometheus_client import CollectorRegistry

pytestmark = pytest.mark.anyio

START = 1_700_000_000.0
VISIBILITY = 30
PROMPT = "fictitious zebra prompt"
LEAK = "fictitious secret detail"
REQUEST_ID = "req-demo-1"
JOB_ID = f"{1:032x}"
TERMINAL_KEY = f"jobs/{JOB_ID}/terminal.json"

TOKEN = StreamEvent(kind="token", text="fictitious")
USAGE = StreamEvent(kind="usage", prompt_tokens=6, output_tokens=2)
DONE = StreamEvent(kind="done", finish_reason="stop")
OTHER = TerminalRecord(status="done", attempt=9, text="the other attempt's")


class HookedStore(InMemoryObjectStore):
    """Runs the hook set for an operation, if any, before the operation."""

    def __init__(self, called):
        super().__init__()
        self._called = called

    def put(self, key, data, if_none_match=False):
        self._called("put")
        super().put(key, data, if_none_match)

    def get(self, key):
        self._called("get")
        return super().get(key)


class HookedQueue(InMemoryQueue):
    def __init__(self, called, clock, dead_letter):
        super().__init__(clock=clock.now, max_receive_count=3, dead_letter=dead_letter)
        self._called = called

    def receive(self, max_messages=1, visibility_timeout=None):
        self._called("receive", max_messages, visibility_timeout)
        return super().receive(max_messages, visibility_timeout)

    def delete(self, receipt):
        self._called("delete")
        super().delete(receipt)

    def change_visibility(self, receipt, timeout):
        self._called("change_visibility", timeout)
        super().change_visibility(receipt, timeout)


class RecordingBackend(FakeBackend):
    """The fake backend at one token a second, keeping the requests it is given."""

    def __init__(self, clock):
        config = SimConfig(
            kv_bytes_per_token=1, kv_budget_bytes=16 * 1024, block_size=16, max_num_seqs=8
        )
        super().__init__(config, clock, step_seconds=1.0)
        self.requests = []

    def stream(self, request):
        self.requests.append(request)
        return super().stream(request)


class ScriptedBackend:
    """Plays its script: events are yielded, exceptions raised and functions awaited."""

    name = "scripted"

    def __init__(self, *script):
        self.script = script
        self.requests = []
        self.closed = 0

    async def stream(self, request):
        self.requests.append(request)
        try:
            for step in self.script:
                if isinstance(step, Exception):
                    raise step
                if callable(step):
                    await step()
                else:
                    yield step
        finally:
            self.closed += 1


class RefusingBackend(ScriptedBackend):
    """Raises from stream() itself, before there is an iterator."""

    def stream(self, request):
        self.requests.append(request)
        raise self.script[0]


class Lab:
    """A queue, a store and a clock that any number of workers can share."""

    def __init__(self):
        self.clock = VirtualClock(start=START)
        self.calls = []
        self.hooks = {}
        self.deleted_with = []
        """For each delete, the terminal record in the store just before it."""
        self.objects = HookedStore(self._called)
        self.store = JobStore(self.objects)
        self.dead_letters = InMemoryQueue(clock=self.clock.now)
        self.queue = HookedQueue(self._called, self.clock, self.dead_letters)
        self.backend = RecordingBackend(self.clock)
        self.registries = []
        self._blocking = False
        self.direct_calls = []
        """The calls that didn't go through run_blocking."""

    def _called(self, operation, *args):
        if not self._blocking:
            self.direct_calls.append(operation)
        self.calls.append((operation, self.clock.now() - START, *args))
        if operation == "delete":
            self.deleted_with.append(self.terminal)
        if operation in self.hooks:
            self.hooks[operation]()

    async def run_blocking(self, function, *args):
        """Calls directly, because real threads and a VirtualClock don't mix."""
        self._blocking = True
        try:
            return function(*args)
        finally:
            self._blocking = False

    def worker(self, backend=None, queue=None, **kwargs):
        self.registries.append(CollectorRegistry())
        kwargs.setdefault("run_blocking", self.run_blocking)
        return Worker(
            queue or self.queue,
            self.store,
            backend or self.backend,
            self.clock,
            self.registries[-1],
            **kwargs,
        )

    def submit(self, *, max_tokens=2, deadline=None, attributes=None):
        request = GenerateRequest(
            request_id=REQUEST_ID,
            prompt=PROMPT,
            max_tokens=max_tokens,
            prompt_tokens=6,
            deadline=deadline,
        )
        self.store.create(JOB_ID, request)
        self.queue.send(
            json.dumps({"job_id": JOB_ID}),
            {"request_id": REQUEST_ID} if attributes is None else attributes,
        )
        self.calls.clear()
        self.direct_calls.clear()

    @property
    def terminal(self):
        """The terminal record, read without a recorded call."""
        data = self.objects._objects.get(TERMINAL_KEY)
        return None if data is None else TerminalRecord(**json.loads(data))

    @property
    def duplicates(self):
        name = "lab_worker_duplicate_executions_total"
        return sum(registry.get_sample_value(name) for registry in self.registries)

    @property
    def messages(self):
        """How many messages the queue holds, visible or not."""
        return len(self.queue._entries)

    def beats(self):
        """When the lease was extended, in seconds since START."""
        return [call[1] for call in self.calls if call[0] == "change_visibility"]

    def skip_deliveries(self, count):
        for _ in range(count):
            assert self.queue.receive(visibility_timeout=0)


def fail():
    raise RuntimeError(f"{LEAK}: {PROMPT}")


def lose_lease():
    raise InvalidReceiptError(LEAK)


@pytest.fixture
def lab():
    return Lab()


@pytest.fixture
def logs(caplog):
    """Every log record, with the bound request id, as a service's handler would see it."""
    caplog.set_level(logging.DEBUG)
    stamp = request_id.RequestIdFilter()
    caplog.handler.addFilter(stamp)
    yield caplog
    caplog.handler.removeFilter(stamp)


def worker_records(logs):
    """The level and the added fields of each lab_serving.worker record."""
    plain = vars(logging.makeLogRecord({})).keys() | {"message", "asctime"}
    return [
        (record.levelname, {k: v for k, v in vars(record).items() if k not in plain})
        for record in logs.records
        if record.name == "lab_serving.worker"
    ]


# --- the lease ---


async def test_a_job_longer_than_its_lease_is_not_delivered_again(lab):
    lab.submit(max_tokens=100)
    other = lab.worker()

    running = asyncio.create_task(lab.worker().run_once())
    polls = []
    while not running.done():
        await lab.clock.sleep(1)
        polls.append(await other.run_once())

    assert await running == "done"
    assert len(polls) >= 100 > VISIBILITY
    assert set(polls) == {None}
    assert len(lab.backend.requests) == 1
    assert lab.messages == 0


async def test_the_heartbeat_extends_the_lease_until_the_generation_ends(lab):
    lab.submit(max_tokens=35)
    assert await lab.worker(visibility_s=20, heartbeat_s=7.5).run_once() == "done"
    await lab.clock.sleep(100)
    assert lab.calls[0] == ("receive", 0, 1, 20)
    assert [call for call in lab.calls if call[0] == "change_visibility"] == [
        ("change_visibility", at, 20) for at in (7.5, 15, 22.5, 30)
    ]


async def test_a_failed_generation_stops_the_heartbeat(lab):
    lab.submit()
    backend = ScriptedBackend(lambda: lab.clock.sleep(15), BackendError(LEAK))
    assert await lab.worker(backend).run_once() == "retry"
    await lab.clock.sleep(100)
    assert lab.beats() == [10]


async def test_a_worker_that_loses_its_lease_causes_one_duplicate_and_one_result(lab):
    """The kill test."""
    lab.submit(max_tokens=50)

    class DyingLease:
        """Worker A's view of the queue. Its heartbeat works once and then stops."""

        receive = lab.queue.receive
        delete = lab.queue.delete

        def change_visibility(self, receipt, timeout):
            if lab.beats():
                lose_lease()
            lab.queue.change_visibility(receipt, timeout)

    first = asyncio.create_task(lab.worker(queue=DyingLease()).run_once())
    await lab.clock.sleep(39)
    second = lab.worker()
    assert await second.run_once() is None  # The one heartbeat holds the lease until 40.
    await lab.clock.sleep(1)
    assert not first.done()

    outcomes = await asyncio.gather(first, second.run_once())

    assert outcomes == ["done", "duplicate"]
    assert [r.request_id for r in lab.backend.requests] == [f"{JOB_ID}-1", f"{JOB_ID}-2"]
    assert lab.duplicates == 1
    assert lab.messages == 0
    assert [key for key in lab.objects.list_keys() if "terminal" in key] == [TERMINAL_KEY]
    assert lab.terminal.attempt == 1
    assert all(record is not None for record in lab.deleted_with)

    app = create_app(
        ServingSettings(),
        lab.backend,
        TokenBudgetPolicy(10_000, 32, lab.clock, retry_after_s=3),
        lab.clock,
        CollectorRegistry(),
        jobs=Jobs(lab.store, lab.queue),
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://serving.test") as client:
        reply = await client.get(f"/v1/jobs/{JOB_ID}")
    assert reply.status_code == 200
    assert reply.json() == {
        "job_id": JOB_ID,
        "status": "done",
        "text": "".join(f" tok{n}" for n in range(50)),
        "finish_reason": "length",
        "usage": {"prompt_tokens": 6, "output_tokens": 50},
    }


async def test_a_heartbeat_that_raises_is_tried_again_at_the_next_beat(lab, logs):
    lab.submit(max_tokens=35)
    lab.hooks["change_visibility"] = fail
    assert await lab.worker().run_once() == "done"
    assert lab.beats() == [10, 20, 30]
    warnings = [fields for level, fields in worker_records(logs) if level == "WARNING"]
    assert warnings == [{"error_type": "RuntimeError", "request_id": REQUEST_ID}] * 3


async def test_a_lost_lease_stops_the_heartbeat_and_not_the_generation(lab):
    lab.submit(max_tokens=35)
    lab.hooks["change_visibility"] = lose_lease
    assert await lab.worker().run_once() == "done"
    assert lab.beats() == [10]
    assert lab.terminal.output_tokens == 35


# --- how a job ends ---


async def test_a_finished_job_stores_its_text_usage_and_finish_reason(lab):
    lab.submit()
    second = StreamEvent(kind="token", text=" façade 🦓")
    backend = ScriptedBackend(TOKEN, second, USAGE, DONE)
    assert await lab.worker(backend).run_once() == "done"
    assert lab.terminal == TerminalRecord(
        status="done",
        attempt=1,
        text="fictitious façade 🦓",
        prompt_tokens=6,
        output_tokens=2,
        finish_reason="stop",
    )
    assert lab.deleted_with == [lab.terminal]
    assert lab.messages == 0
    assert lab.duplicates == 0


async def test_the_backend_gets_the_stored_request_under_the_attempts_own_id(lab):
    lab.submit(max_tokens=3, deadline=START + 60)
    lab.skip_deliveries(1)
    assert await lab.worker().run_once() == "done"
    assert lab.backend.requests == [
        GenerateRequest(
            request_id=f"{JOB_ID}-2",
            prompt=PROMPT,
            max_tokens=3,
            prompt_tokens=6,
            deadline=START + 60,
        )
    ]
    assert lab.terminal.attempt == 2


async def test_a_stream_is_not_read_past_done(lab):
    lab.submit()
    backend = ScriptedBackend(TOKEN, USAGE, DONE, BackendError(LEAK))
    assert await lab.worker(backend).run_once() == "done"
    assert backend.closed == 1


async def test_an_empty_queue_gives_none(lab, logs):
    assert await lab.worker().run_once() is None
    assert worker_records(logs) == []


async def test_one_call_handles_one_message(lab):
    lab.submit()
    lab.queue.send("not a job")
    assert await lab.worker().run_once() == "done"
    assert lab.messages == 1


@pytest.mark.parametrize("late_by", [0, 5])
async def test_an_expired_job_never_reaches_the_backend(lab, late_by):
    lab.submit(deadline=START - late_by)
    assert await lab.worker().run_once() == "expired"
    assert lab.backend.requests == []
    assert lab.terminal == TerminalRecord(status="expired", attempt=1)
    assert lab.deleted_with == [lab.terminal]
    assert lab.messages == 0


async def test_a_job_that_passes_its_deadline_while_generating_is_still_done(lab):
    lab.submit(max_tokens=20, deadline=START + 0.5)
    assert await lab.worker().run_once() == "done"
    assert lab.clock.now() >= START + 20


@pytest.mark.parametrize("status", ["done", "failed", "expired"])
async def test_a_job_that_already_ended_is_only_deleted(lab, status):
    # Its deadline has passed too: the record is checked first.
    lab.submit(deadline=START - 1)
    record = TerminalRecord(status=status, attempt=9)
    lab.store.commit_terminal(JOB_ID, record)
    assert await lab.worker().run_once() == "already_finished"
    assert lab.backend.requests == []
    assert lab.terminal == record
    assert lab.messages == 0
    assert lab.duplicates == 0


async def test_the_attempt_that_commits_second_is_a_duplicate(lab):
    lab.submit()

    async def other_attempt_commits():
        lab.store.commit_terminal(JOB_ID, OTHER)

    backend = ScriptedBackend(TOKEN, other_attempt_commits, USAGE, DONE)
    assert await lab.worker(backend).run_once() == "duplicate"
    assert lab.terminal == OTHER
    assert lab.deleted_with == [OTHER]
    assert lab.messages == 0
    assert lab.duplicates == 1


async def test_a_last_attempt_that_fails_does_not_replace_another_attempts_result(lab):
    lab.submit()

    async def other_attempt_commits():
        lab.store.commit_terminal(JOB_ID, OTHER)

    backend = ScriptedBackend(other_attempt_commits, BackendError(LEAK))
    assert await lab.worker(backend, max_attempts=1).run_once() == "failed"
    assert lab.terminal == OTHER
    assert lab.messages == 0
    assert lab.duplicates == 0


async def test_a_delete_with_a_stale_receipt_is_ignored(lab):
    lab.submit()
    lab.hooks["delete"] = lose_lease
    assert await lab.worker().run_once() == "done"
    assert lab.terminal.status == "done"


# --- failures ---

FAILURES = {
    "stream() raises": (RefusingBackend(RuntimeError(LEAK)), "backend_error"),
    "stream() throttles": (RefusingBackend(BackendThrottled(LEAK)), "throttled"),
    "raises first": (ScriptedBackend(BackendError(LEAK)), "backend_error"),
    "throttles first": (ScriptedBackend(BackendThrottled(LEAK)), "throttled"),
    "raises after a token": (ScriptedBackend(TOKEN, ValueError(LEAK)), "backend_error"),
    "throttles after a token": (ScriptedBackend(TOKEN, BackendThrottled(LEAK)), "throttled"),
    "error event": (
        ScriptedBackend(TOKEN, StreamEvent(kind="error", text=LEAK), USAGE, DONE),
        "backend_error",
    ),
    "empty": (ScriptedBackend(), "backend_error"),
    "ends after a token": (ScriptedBackend(TOKEN), "backend_error"),
    "ends after usage": (ScriptedBackend(TOKEN, USAGE), "backend_error"),
}


@pytest.mark.parametrize(("backend", "code"), FAILURES.values(), ids=FAILURES.keys())
async def test_a_job_that_always_fails_is_retried_twice_then_failed(lab, logs, backend, code):
    backend = type(backend)(*backend.script)
    lab.submit()
    worker = lab.worker(backend)

    for attempt in (1, 2):
        assert await worker.run_once() == "retry"
        assert len(backend.requests) == attempt
        assert lab.terminal is None
        assert lab.messages == 1
        assert await worker.run_once() is None  # Not before the lease runs out.
        await lab.clock.sleep(VISIBILITY)
    assert lab.deleted_with == []

    assert await worker.run_once() == "failed"
    assert lab.terminal == TerminalRecord(status="failed", attempt=3, error=code)
    assert lab.deleted_with == [lab.terminal]
    assert lab.messages == 0
    assert lab.dead_letters.approximate_depth() == 0
    assert lab.duplicates == 0
    if not isinstance(backend, RefusingBackend):
        assert backend.closed == 3
    assert [fields["outcome"] for _, fields in worker_records(logs)] == ["retry", "retry", "failed"]


async def test_a_retry_can_succeed(lab):
    lab.submit()
    assert await lab.worker(ScriptedBackend(BackendError(LEAK))).run_once() == "retry"
    await lab.clock.sleep(VISIBILITY)
    assert await lab.worker().run_once() == "done"
    assert lab.terminal.attempt == 2


async def test_an_attempt_above_the_maximum_fails_too(lab):
    lab.submit()
    lab.skip_deliveries(2)
    backend = ScriptedBackend(BackendError(LEAK))
    assert await lab.worker(backend, max_attempts=2).run_once() == "failed"
    assert lab.terminal.attempt == 3


@pytest.mark.parametrize("operation", ["get", "put"])
async def test_a_store_that_raises_leaves_the_message(lab, operation):
    lab.submit()
    lab.hooks[operation] = fail
    with pytest.raises(RuntimeError, match=LEAK):
        await lab.worker().run_once()
    assert lab.terminal is None
    assert lab.deleted_with == []

    lab.hooks.clear()
    await lab.clock.sleep(VISIBILITY)
    assert await lab.worker().run_once() == "done"


async def test_a_failure_between_the_result_and_the_delete_leaves_one_result(lab):
    lab.submit()
    lab.hooks["delete"] = fail
    with pytest.raises(RuntimeError, match=LEAK):
        await lab.worker().run_once()
    first = lab.terminal
    assert first.status == "done"
    assert lab.messages == 1

    lab.hooks.clear()
    await lab.clock.sleep(VISIBILITY)
    assert await lab.worker().run_once() == "already_finished"
    assert len(lab.backend.requests) == 1
    assert lab.terminal == first
    assert lab.messages == 0
    assert lab.duplicates == 0


# --- messages that aren't a job ---

MALFORMED = {
    "empty": "",
    "not JSON": PROMPT,
    "deeply nested": "[" * 200_000,
    "null": "null",
    "a list": json.dumps([JOB_ID]),
    "a string": json.dumps("job_id"),
    "no id": "{}",
    "another key": json.dumps({"id": JOB_ID}),
    "an extra key": json.dumps({"job_id": JOB_ID, "prompt": PROMPT}),
    "a number": json.dumps({"job_id": 1}),
    "null id": json.dumps({"job_id": None}),
    "a list id": json.dumps({"job_id": [JOB_ID]}),
    "too short": json.dumps({"job_id": JOB_ID[:-1]}),
    "too long": json.dumps({"job_id": JOB_ID + "0"}),
    "uppercase": json.dumps({"job_id": "A" * 32}),
    "not hex": json.dumps({"job_id": "g" * 32}),
    "a newline": json.dumps({"job_id": JOB_ID + "\n"}),
    "a path": json.dumps({"job_id": f"../{JOB_ID}"}),
}


@pytest.mark.parametrize("body", MALFORMED.values(), ids=MALFORMED.keys())
async def test_a_malformed_message_is_left_for_the_dead_letter_queue(lab, logs, body):
    lab.queue.send(body)
    worker = lab.worker()
    for _ in range(3):
        assert await worker.run_once() == "invalid"
        assert lab.messages == 1
        await lab.clock.sleep(VISIBILITY)
    assert await worker.run_once() is None
    assert lab.dead_letters.approximate_depth() == 1
    assert {call[0] for call in lab.calls} == {"receive"}  # The store was never asked.
    records = worker_records(logs)
    assert [fields["attempt"] for _, fields in records] == [1, 2, 3]
    assert all(fields["job_id"] is None for _, fields in records)


async def test_a_message_for_an_unknown_job_is_left_too(lab, logs):
    lab.queue.send(json.dumps({"job_id": JOB_ID}))
    assert await lab.worker().run_once() == "invalid"
    assert lab.messages == 1
    assert lab.terminal is None
    assert lab.backend.requests == []
    [(_, fields)] = worker_records(logs)
    assert (fields["outcome"], fields["job_id"]) == ("invalid", JOB_ID)


# --- cancellation and closing the stream ---


async def stop_task(lab, worker):
    task = asyncio.create_task(worker.run_once())
    await lab.clock.sleep(15)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def stop_scope(lab, worker):
    """As an anyio task group cancels: every await is cancelled until the scope ends."""
    with anyio.CancelScope() as scope:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(worker.run_once)
            await lab.clock.sleep(15)
            scope.cancel()
    assert scope.cancelled_caught


async def assert_nothing_happened_but_a_delivery(lab):
    assert lab.beats() == [10]
    await lab.clock.sleep(100)
    assert lab.beats() == [10]
    assert lab.terminal is None
    assert lab.deleted_with == []
    [message] = lab.queue.receive()
    assert message.receive_count == 2


@pytest.mark.parametrize("stop", [stop_task, stop_scope])
async def test_cancelling_leaves_the_job_for_another_worker(lab, logs, stop):
    lab.submit(max_tokens=50)
    await stop(lab, lab.worker(max_attempts=1))
    snapshot = lab.backend.sim.snapshot()
    assert (snapshot.running, snapshot.waiting) == (0, 0)
    assert worker_records(logs) == []
    await assert_nothing_happened_but_a_delivery(lab)


@pytest.mark.parametrize("lease", ["held", "lost"])
@pytest.mark.parametrize("stop", [stop_task, stop_scope])
async def test_a_backend_that_fails_while_cancelled_is_not_a_failed_job(lab, stop, lease):
    async def replace_the_cancellation():
        try:
            await asyncio.Event().wait()
        finally:
            raise BackendError(LEAK)

    if lease == "lost":
        # Then no heartbeat is left whose own cancellation would bring this one back.
        lab.hooks["change_visibility"] = lose_lease
    lab.submit()
    backend = ScriptedBackend(TOKEN, replace_the_cancellation)
    await stop(lab, lab.worker(backend, max_attempts=1))
    assert backend.closed == 1
    await assert_nothing_happened_but_a_delivery(lab)


class Stream:
    """An iterator that isn't a generator, so only aclose() closes it."""

    def __init__(self, *events, close):
        self._events = iter(events)
        self._close = close

    def __aiter__(self):
        return self

    async def __anext__(self):
        if (event := next(self._events, None)) is None:
            await asyncio.Event().wait()
        return event

    async def aclose(self):
        await self._close()


class StreamBackend:
    def __init__(self, *events, close):
        self._stream = Stream(*events, close=close)

    def stream(self, request):
        return self._stream


@pytest.mark.parametrize("stop", [stop_task, stop_scope])
async def test_cancelling_waits_for_the_stream_to_close(lab, stop):
    closed = []

    async def close():
        await asyncio.sleep(0)
        closed.append(True)

    lab.submit()
    await stop(lab, lab.worker(StreamBackend(TOKEN, close=close)))
    assert closed == [True]
    await assert_nothing_happened_but_a_delivery(lab)


@pytest.mark.parametrize("lease", ["held", "lost"])
async def test_cancelling_while_the_stream_closes_stores_nothing(lab, monkeypatch, lease):
    # So that only the cancellation ends the close.
    monkeypatch.setattr(worker_module, "CLOSE_TIMEOUT_S", 1000)
    if lease == "lost":
        lab.hooks["change_visibility"] = lose_lease

    async def close():
        try:
            await asyncio.Event().wait()
        finally:
            raise BackendError(LEAK)

    lab.submit()
    await stop_task(lab, lab.worker(StreamBackend(TOKEN, USAGE, DONE, close=close)))
    await assert_nothing_happened_but_a_delivery(lab)


async def test_a_close_that_raises_or_hangs_does_not_change_the_outcome(monkeypatch):
    async def broken():
        raise BackendError(LEAK)

    async def hang():
        await asyncio.Event().wait()

    async def hang_then_raise():
        try:
            await hang()
        finally:
            raise BackendError(LEAK)

    monkeypatch.setattr(worker_module, "CLOSE_TIMEOUT_S", 0)
    for close in (broken, hang, hang_then_raise):
        lab = Lab()
        lab.submit()
        backend = StreamBackend(TOKEN, USAGE, DONE, close=close)
        assert await lab.worker(backend).run_once() == "done"
        assert lab.terminal.text == "fictitious"


# --- logs and the request id ---


async def test_each_message_logs_one_info_record(lab, logs):
    lab.submit()
    worker = lab.worker(ScriptedBackend(TOKEN, USAGE, DONE))
    assert await worker.run_once() == "done"
    lab.queue.send(json.dumps({"job_id": JOB_ID}), {"request_id": "req-demo-2"})
    assert await worker.run_once() == "already_finished"
    fields = {"job_id": JOB_ID, "attempt": 1}
    assert worker_records(logs) == [
        ("INFO", {**fields, "outcome": "done", "output_tokens": 2, "request_id": REQUEST_ID}),
        (
            "INFO",
            {
                **fields,
                "outcome": "already_finished",
                "output_tokens": None,
                "request_id": "req-demo-2",
            },
        ),
    ]


@pytest.mark.parametrize("attributes", [{}, {"request_id": "forged\nline"}])
async def test_an_unsafe_or_missing_request_id_is_replaced(lab, logs, attributes):
    lab.submit(attributes=attributes)
    bound = []
    lab.hooks["delete"] = lambda: bound.append(request_id.current())
    assert await lab.worker().run_once() == "done"
    [(_, fields)] = worker_records(logs)
    assert bound == [fields["request_id"]]
    assert len(bound[0]) == 32
    assert request_id.current() is None


async def test_the_prompt_the_text_and_exception_messages_are_never_logged(logs):
    generated = "fictitious generated walrus"
    token = StreamEvent(kind="token", text=generated)
    outcomes = []
    for script in (
        [token, USAGE, DONE],
        [token, BackendThrottled(f"{LEAK}: {PROMPT}")],
        [token, StreamEvent(kind="error", text=f"{LEAK}: {PROMPT}")],
    ):
        lab = Lab()
        lab.hooks["change_visibility"] = fail
        lab.submit()
        lab.queue.send(json.dumps({"prompt": PROMPT}))

        # Bound now, because the next turn of the loop replaces lab.
        async def wait(clock=lab.clock):
            await clock.sleep(15)

        worker = lab.worker(ScriptedBackend(wait, *script), max_attempts=1)
        outcomes += [await worker.run_once(), await worker.run_once()]

    assert outcomes == ["done", "invalid", "failed", "invalid", "failed", "invalid"]
    assert len(worker_records(logs)) == 9  # The six messages and three failed heartbeats.
    for record in logs.records:
        text = f"{vars(record)} {record.getMessage()}"
        assert record.exc_info is None
        for secret in (PROMPT, generated, LEAK):
            assert secret not in text


# --- construction and blocking calls ---


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_attempts": 0},
        {"max_attempts": -1},
        {"heartbeat_s": 0},
        {"heartbeat_s": -1},
        {"heartbeat_s": 30},
        {"heartbeat_s": 31},
        {"heartbeat_s": float("nan")},
        {"visibility_s": 10},
    ],
)
def test_bad_settings_are_refused(lab, kwargs):
    with pytest.raises(ValueError, match=r"max_attempts|heartbeat_s"):
        lab.worker(**kwargs)


def test_the_limits_of_the_settings_are_accepted(lab):
    lab.worker(max_attempts=1, visibility_s=1, heartbeat_s=0.5)


async def test_every_queue_and_store_call_goes_through_run_blocking(lab):
    lab.submit(max_tokens=15)
    assert await lab.worker().run_once() == "done"
    operations = [call[0] for call in lab.calls]
    assert operations == ["receive", "get", "get", "change_visibility", "put", "delete"]
    assert lab.direct_calls == []


async def test_queue_and_store_calls_run_in_worker_threads_by_default(lab):
    # An expired job needs no clock, which real threads can't share.
    lab.submit(deadline=START)
    threads = []
    for operation in ("receive", "get", "put", "delete"):
        lab.hooks[operation] = lambda: threads.append(threading.current_thread())
    worker = Worker(lab.queue, lab.store, lab.backend, lab.clock, CollectorRegistry())
    assert await worker.run_once() == "expired"
    assert [call[0] for call in lab.calls] == ["receive", "get", "get", "put", "delete"]
    assert len(threads) == 5
    assert threading.main_thread() not in threads
