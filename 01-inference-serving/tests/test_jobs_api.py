"""The jobs API over the ASGI app, and JobStore on labkit's in-memory object store."""

import asyncio
import itertools
import json
import logging
import threading

import pytest
from lab_serving.admission.app import create_app
from lab_serving.admission.policy import TokenBudgetPolicy
from lab_serving.admission.quotas import Quota, QuotaBook
from lab_serving.backends.base import GenerateRequest
from lab_serving.backends.fake import FakeBackend
from lab_serving.clock import VirtualClock
from lab_serving.jobs.api import Jobs
from lab_serving.jobs.store import JobStore, TerminalRecord
from lab_serving.settings import ServingSettings
from lab_serving.sim.engine import SimConfig
from labkit.metrics import render
from labkit.objectstore import InMemoryObjectStore, PreconditionFailedError
from labkit.queue import InMemoryQueue
from prometheus_client import CollectorRegistry

START = 1_700_000_000.0
PROMPT = "fictitious zebra prompt"
BODY = {"prompt": PROMPT, "max_tokens": 8}
# 23 bytes of prompt are ceil(23 / 4) = 6 tokens, plus 8 of output.
COST = 14
REQUEST_ID = "req-demo-1"
LEAK = "fictitious secret detail"

JOB_ID = f"{1:032x}"
REQUEST_KEY = f"jobs/{JOB_ID}/request.json"
TERMINAL_KEY = f"jobs/{JOB_ID}/terminal.json"
REQUEST = GenerateRequest(request_id=REQUEST_ID, prompt=PROMPT, max_tokens=8, prompt_tokens=6)
DONE = TerminalRecord(
    status="done",
    attempt=1,
    text="a fictitious façade 🦓",
    prompt_tokens=6,
    output_tokens=3,
    finish_reason="stop",
)
UNAVAILABLE = (503, {"error": "unavailable"}, b"1")
NOT_FOUND = (404, {"error": "not_found"})


class HookedStore(InMemoryObjectStore):
    """Records each call, then runs the hook set for that operation, if any."""

    def __init__(self):
        super().__init__()
        self.calls = []
        self.hooks = {}

    def _called(self, operation, key):
        self.calls.append((operation, key))
        if operation in self.hooks:
            self.hooks[operation]()

    def put(self, key, data, if_none_match=False):
        self._called("put", key)
        super().put(key, data, if_none_match)

    def get(self, key):
        self._called("get", key)
        return super().get(key)

    def exists(self, key):
        self._called("exists", key)
        return super().exists(key)


class HookedQueue(InMemoryQueue):
    def __init__(self):
        super().__init__(clock=lambda: START)
        self.hook = None

    def send(self, body, attributes=None):
        if self.hook is not None:
            self.hook()
        return super().send(body, attributes)


def fail():
    raise RuntimeError(f"{LEAK}: {PROMPT}")


class Gate:
    """A hook that holds its thread until the test opens it."""

    def __init__(self):
        self._loop = asyncio.get_running_loop()
        self._open = threading.Event()
        self.entered = asyncio.Event()

    def __call__(self):
        self._loop.call_soon_threadsafe(self.entered.set)
        # The timeout only stops a broken test from hanging.
        if not self._open.wait(5):
            raise TimeoutError("nothing opened the gate")

    def open(self):
        self._open.set()


class Reply:
    def __init__(self, messages):
        self.status = messages[0]["status"]
        self.headers = dict(messages[0]["headers"])
        self.body = b"".join(message.get("body", b"") for message in messages[1:])

    @property
    def json(self):
        return json.loads(self.body)

    @property
    def answer(self):
        """Status, JSON body and Retry-After."""
        return self.status, self.json, self.headers.get(b"retry-after")


class Lab:
    """One app with jobs on a virtual clock, its ids counting up from JOB_ID."""

    def __init__(self, *, max_request_bytes=4096, with_jobs=True, with_quotas=True, **callers):
        self.clock = VirtualClock(start=START)
        self.objects = HookedStore()
        self.store = JobStore(self.objects)
        self.queue = HookedQueue()
        self.registry = CollectorRegistry()
        self.policy = TokenBudgetPolicy(10_000, 32, self.clock, retry_after_s=3)
        default = Quota(tokens_per_minute=10_000, max_concurrency=10, max_priority="interactive")
        self.quotas = QuotaBook(default, callers, self.clock) if with_quotas else None
        ids = itertools.count(1)
        config = SimConfig(
            kv_bytes_per_token=1, kv_budget_bytes=16 * 1024, block_size=16, max_num_seqs=8
        )
        self.app = create_app(
            ServingSettings(max_request_bytes=max_request_bytes),
            FakeBackend(config, self.clock, step_seconds=0.5),
            self.policy,
            self.clock,
            self.registry,
            self.quotas,
            jobs=Jobs(self.store, self.queue, lambda: f"{next(ids):032x}") if with_jobs else None,
        )

    async def call(self, method, path, content=b"", **headers):
        """Send one request. A header deadline="5" goes out as X-Lab-Deadline: 5."""
        uploads = iter([{"type": "http.request", "body": content, "more_body": False}])
        messages = []

        async def receive():
            if (message := next(uploads, None)) is not None:
                return message
            await asyncio.Event().wait()

        async def send(message):
            messages.append(message)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            # As uvicorn does it: path is decoded, raw_path is not.
            "path": path.replace("%2F", "/").replace("%0A", "\n"),
            "raw_path": path.encode(),
            "root_path": "",
            "query_string": b"",
            "headers": [
                (b"content-type", b"application/json"),
                (b"x-request-id", REQUEST_ID.encode()),
                *((f"x-lab-{name}".encode(), value.encode()) for name, value in headers.items()),
            ],
            "client": ("127.0.0.1", 50000),
            "server": ("test", 80),
        }
        # The timeout only stops a broken test from hanging. Nothing waits for it.
        await asyncio.wait_for(self.app(scope, receive, send), 10)
        return Reply(messages)

    async def post(self, body=BODY, path="/v1/jobs", **headers):
        content = body if isinstance(body, bytes) else json.dumps(body).encode()
        return await self.call("POST", path, content, **headers)

    def submit(self, body=BODY, **kwargs):
        return asyncio.run(self.post(body, **kwargs))

    def poll(self, job_id=JOB_ID):
        return asyncio.run(self.call("GET", f"/v1/jobs/{job_id}"))

    def assert_nothing_stored_or_queued(self):
        assert self.objects.list_keys() == []
        assert self.queue.approximate_depth() == 0

    def assert_no_slot_held(self, caller):
        """A release would have nothing to free."""
        with pytest.raises(ValueError, match="release"):
            self.quotas.release(caller)

    def tokens_left(self, caller, tokens):
        """Whether the caller's bucket still holds this many. Nothing refills it here."""
        assert self.clock.now() == START
        return self.quotas.check(caller, tokens, "batch").admit


def quota(tokens=COST, concurrency=1, priority="interactive"):
    return Quota(tokens_per_minute=tokens, max_concurrency=concurrency, max_priority=priority)


@pytest.fixture(autouse=True)
def no_lab_variables(monkeypatch):
    monkeypatch.delenv("LAB_MAX_REQUEST_BYTES", raising=False)


@pytest.fixture
def logs(caplog):
    caplog.set_level(logging.DEBUG)
    return caplog


def job_records(logs):
    """The fields each lab_serving.jobs record adds to a plain log record."""
    plain = vars(logging.makeLogRecord({})).keys() | {"message", "asctime"}
    return [
        {key: value for key, value in vars(record).items() if key not in plain}
        for record in logs.records
        if record.name == "lab_serving.jobs"
    ]


# --- the store ---


@pytest.fixture
def objects():
    return HookedStore()


@pytest.fixture
def store(objects):
    return JobStore(objects)


@pytest.mark.parametrize(
    "request_",
    [
        REQUEST,
        GenerateRequest(
            request_id=REQUEST_ID,
            prompt="une façade fictive 🦓   日本\x00",
            max_tokens=4096,
            prompt_tokens=11,
            priority="batch",
            caller="demo-nightly-batch",
            deadline=1_700_000_000.123456,
        ),
    ],
)
def test_load_returns_the_stored_request(store, request_):
    store.create(JOB_ID, request_)
    assert store.load(JOB_ID) == request_


def test_creating_an_id_that_exists_raises_and_keeps_the_first_request(store):
    store.create(JOB_ID, REQUEST)
    with pytest.raises(PreconditionFailedError):
        store.create(JOB_ID, GenerateRequest("other", "another", 1, 2))
    assert store.load(JOB_ID) == REQUEST


def test_a_job_has_exactly_one_terminal_state(store, objects):
    assert store.commit_terminal(JOB_ID, DONE) is True
    before = objects.get(TERMINAL_KEY)
    assert store.commit_terminal(JOB_ID, TerminalRecord(status="failed", attempt=2)) is False
    assert objects.get(TERMINAL_KEY) == before
    assert store.terminal(JOB_ID) == DONE


def test_the_objects_are_json_under_the_jobs_prefix(store, objects):
    store.create(JOB_ID, REQUEST)
    store.commit_terminal(JOB_ID, TerminalRecord(status="expired", attempt=3))
    assert objects.list_keys() == [REQUEST_KEY, TERMINAL_KEY]
    assert json.loads(objects.get(REQUEST_KEY)) == {
        "request_id": REQUEST_ID,
        "prompt": PROMPT,
        "max_tokens": 8,
        "prompt_tokens": 6,
        "priority": "interactive",
        "caller": "anonymous",
        "deadline": None,
    }
    assert json.loads(objects.get(TERMINAL_KEY)) == {
        "status": "expired",
        "attempt": 3,
        "text": "",
        "prompt_tokens": None,
        "output_tokens": None,
        "finish_reason": None,
        "error": None,
    }


def test_a_missing_job_is_unknown(store):
    assert store.load(JOB_ID) is None
    assert store.terminal(JOB_ID) is None
    assert store.status(JOB_ID) == "unknown"


@pytest.mark.parametrize("status", ["done", "failed", "expired"])
@pytest.mark.parametrize("with_request", [True, False])
def test_the_terminal_record_decides_the_status(store, status, with_request):
    if with_request:
        store.create(JOB_ID, REQUEST)
        assert store.status(JOB_ID) == "queued"
    store.commit_terminal(JOB_ID, TerminalRecord(status=status, attempt=1))
    assert store.status(JOB_ID) == status


@pytest.mark.parametrize(
    ("operation", "call"),
    [
        ("put", lambda store: store.create(JOB_ID, REQUEST)),
        ("put", lambda store: store.commit_terminal(JOB_ID, DONE)),
        ("get", lambda store: store.load(JOB_ID)),
        ("get", lambda store: store.terminal(JOB_ID)),
        ("get", lambda store: store.status(JOB_ID)),
        ("exists", lambda store: store.status(JOB_ID)),
    ],
)
def test_an_error_other_than_not_found_propagates(store, objects, operation, call):
    objects.hooks[operation] = fail
    with pytest.raises(RuntimeError, match=LEAK):
        call(store)


# --- submitting ---


def test_a_submission_is_stored_and_queued_then_accepted(logs):
    lab = Lab()

    reply = lab.submit()

    assert (reply.status, reply.json) == (202, {"job_id": JOB_ID})
    [message] = lab.queue.receive(max_messages=10)
    assert json.loads(message.body) == {"job_id": JOB_ID}
    assert message.attributes == {"request_id": REQUEST_ID}
    assert lab.poll().json == {"job_id": JOB_ID, "status": "queued"}
    assert job_records(logs) == [
        {"status": "accepted", "priority": "interactive", "prompt_tokens": 6, "job_id": JOB_ID}
    ]


def test_the_stored_request_carries_the_headers_and_the_body():
    lab = Lab(demo=quota(tokens=1000))
    prompt = "une façade fictive 🦓"
    deadline = f"{int(START) + 60}.5"
    body = {"prompt": prompt, "max_tokens": 9, "priority": "batch"}
    assert lab.submit(body, deadline=deadline, caller="demo").status == 202
    assert lab.store.load(JOB_ID) == GenerateRequest(
        request_id=REQUEST_ID,
        prompt=prompt,
        max_tokens=9,
        prompt_tokens=6,  # 24 bytes.
        priority="batch",
        caller="demo",
        deadline=START + 60.5,
    )


def test_each_submission_gets_its_own_job():
    lab = Lab()
    assert [lab.submit().json["job_id"] for _ in range(2)] == [JOB_ID, f"{2:032x}"]
    assert lab.queue.approximate_depth() == 2


def test_the_default_ids_can_be_polled():
    lab = Lab()
    assert lab.poll(Jobs(lab.store, lab.queue).id_factory()).status == 404
    assert lab.objects.calls != []  # It passed the id check and was looked up.


def test_a_job_uses_no_admission_capacity_and_no_metric():
    lab = Lab()
    before = render(lab.registry)
    assert lab.submit().status == 202
    assert lab.poll().status == 200
    assert lab.submit(deadline="1").status == 504
    assert lab.policy.inflight_tokens == 0
    assert render(lab.registry) == before


REFUSALS = {
    "malformed deadline": (400, {"deadline": "soon"}, None),
    "oversized body": (413, {"body": {**BODY, "prompt": "x" * 5000}}, None),
    "invalid body": (422, {"body": {**BODY, "max_tokens": 0}}, None),
    "not JSON": (422, {"body": b"{"}, None),
    "expired deadline": (504, {"deadline": str(int(START))}, "deadline_exceeded"),
    "priority": (403, {"caller": "nightly"}, "rejected_quota"),
    "larger than the quota": (429, {"caller": "small"}, "rejected_quota"),
    "spent quota": (429, {"caller": "spent"}, "rejected_quota"),
    # Two problems at once: the order of the checks decides.
    "deadline before body": (400, {"deadline": "soon", "body": b"{"}, None),
    "body before expiry": (422, {"deadline": "1", "body": b"{"}, None),
    "expiry before quota": (504, {"deadline": "1", "caller": "nightly"}, "deadline_exceeded"),
}


@pytest.mark.parametrize(("status", "kwargs", "logged"), REFUSALS.values(), ids=REFUSALS.keys())
def test_a_refused_submission_is_answered_like_generate_and_leaves_nothing(
    status, kwargs, logged, logs
):
    def send(path):
        lab = Lab(
            nightly=quota(priority="batch"),
            small=quota(tokens=COST - 1),
            spent=quota(tokens=COST, concurrency=2),
        )
        assert lab.quotas.check("spent", COST, "interactive").admit
        return lab, lab.submit(path=path, **kwargs)

    _, generate = send("/v1/generate")
    lab, reply = send("/v1/jobs")

    assert reply.status == status
    assert (reply.status, reply.headers, reply.body) == (
        generate.status,
        generate.headers,
        generate.body,
    )
    lab.assert_nothing_stored_or_queued()
    assert lab.objects.calls == []
    assert [record["status"] for record in job_records(logs)] == ([logged] if logged else [])
    assert all("job_id" not in record for record in job_records(logs))


@pytest.mark.parametrize("with_quotas", [True, False])
def test_a_queue_that_raises_is_a_503(logs, with_quotas):
    lab = Lab(with_quotas=with_quotas)
    lab.queue.hook = fail
    assert lab.submit().answer == UNAVAILABLE
    assert lab.queue.approximate_depth() == 0
    assert lab.objects.list_keys() == [REQUEST_KEY]  # Left for the bucket's expiry.
    assert [record["status"] for record in job_records(logs)] == ["error"]


def test_a_store_that_raises_is_a_503_and_nothing_is_queued(logs):
    lab = Lab()
    lab.objects.hooks["put"] = fail
    assert lab.submit().answer == UNAVAILABLE
    lab.assert_nothing_stored_or_queued()
    assert [record["status"] for record in job_records(logs)] == ["error"]


def test_an_id_that_is_taken_is_a_503_and_keeps_the_first_job():
    lab = Lab()
    lab.store.create(JOB_ID, GenerateRequest("other", "another", 1, 2))
    assert lab.submit().answer == UNAVAILABLE
    assert lab.store.load(JOB_ID).prompt == "another"
    assert lab.queue.approximate_depth() == 0


# --- polling ---


def test_a_done_job_returns_its_text_and_usage():
    lab = Lab()
    lab.submit()
    lab.store.commit_terminal(JOB_ID, DONE)

    reply = lab.poll()

    assert reply.status == 200
    assert reply.headers[b"cache-control"] == b"no-store"
    assert reply.json == {
        "job_id": JOB_ID,
        "status": "done",
        "text": "a fictitious façade 🦓",
        "finish_reason": "stop",
        "usage": {"prompt_tokens": 6, "output_tokens": 3},
    }


@pytest.mark.parametrize(
    ("record", "extra"),
    [
        (None, {"status": "queued"}),
        (
            TerminalRecord(status="failed", attempt=3, text="partial", error="backend_error"),
            {"status": "failed", "error": "backend_error"},
        ),
        (TerminalRecord(status="expired", attempt=1, text="partial"), {"status": "expired"}),
    ],
)
def test_any_other_state_returns_only_its_own_fields(record, extra):
    lab = Lab()
    lab.submit()
    if record is not None:
        lab.store.commit_terminal(JOB_ID, record)
    reply = lab.poll()
    assert (reply.status, reply.json) == (200, {"job_id": JOB_ID, **extra})
    assert reply.headers[b"cache-control"] == b"no-store"


def test_an_unknown_id_is_a_404():
    reply = Lab().poll()
    assert (reply.status, reply.json) == NOT_FOUND


@pytest.mark.parametrize(
    "job_id",
    [
        "..%2Frequest",
        f"{JOB_ID}%2Frequest.json",
        f"{JOB_ID}%0A",
        "a" * 31,
        "a" * 33,
        "A" * 32,
        "g" * 32,
        "",
    ],
)
def test_a_malformed_id_is_a_404_that_never_reaches_the_store(job_id):
    lab = Lab()
    reply = lab.poll(job_id)
    assert (reply.status, reply.json) == NOT_FOUND
    assert lab.objects.calls == []


@pytest.mark.parametrize("operation", ["get", "exists"])
def test_a_store_that_raises_on_a_poll_is_a_503(operation):
    lab = Lab()
    lab.submit()
    lab.objects.hooks[operation] = fail
    assert lab.poll().answer == UNAVAILABLE


def test_a_result_that_expires_between_the_two_reads_is_a_404():
    lab = Lab()
    lab.store.commit_terminal(JOB_ID, DONE)
    reads = itertools.count(1)
    lab.objects.hooks["get"] = lambda: next(reads) == 2 and lab.objects.delete(TERMINAL_KEY)
    reply = lab.poll()
    assert (reply.status, reply.json) == NOT_FOUND


# --- quotas ---


def test_an_accepted_job_frees_its_slot_and_keeps_its_tokens_spent():
    lab = Lab(demo=quota(tokens=COST + 1))
    assert lab.submit(caller="demo").status == 202
    lab.assert_no_slot_held("demo")
    assert not lab.tokens_left("demo", 2)
    assert lab.tokens_left("demo", 1)


@pytest.mark.parametrize("broken", ["store", "queue"])
def test_a_503_frees_the_slot_and_refunds_the_tokens(broken):
    lab = Lab(demo=quota())
    if broken == "store":
        lab.objects.hooks["put"] = fail
    else:
        lab.queue.hook = fail
    assert lab.submit(caller="demo").status == 503
    lab.assert_no_slot_held("demo")
    assert lab.tokens_left("demo", COST)


def test_a_cancelled_submission_gives_the_quota_back_and_queues_nothing(logs):
    lab = Lab(demo=quota())

    async def main():
        gate = lab.objects.hooks["put"] = Gate()
        task = asyncio.create_task(lab.post(caller="demo"))
        await gate.entered.wait()
        task.cancel()
        gate.open()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    lab.assert_no_slot_held("demo")
    assert lab.tokens_left("demo", COST)
    assert lab.queue.approximate_depth() == 0
    assert [record["status"] for record in job_records(logs)] == ["error"]


# --- blocking calls, leaks and the switch ---


@pytest.mark.parametrize("slow", ["put", "send", "get"])
def test_a_slow_store_or_queue_does_not_block_healthz(slow):
    lab = Lab()

    async def main():
        gate = Gate()
        if slow == "send":
            lab.queue.hook = gate
        else:
            lab.objects.hooks[slow] = gate
        if slow == "get":
            lab.store.create(JOB_ID, REQUEST)
            call = lab.call("GET", f"/v1/jobs/{JOB_ID}")
        else:
            call = lab.post()
        task = asyncio.create_task(call)
        await gate.entered.wait()
        health = await lab.call("GET", "/healthz")
        still_waiting = not task.done()
        gate.open()
        return health.status, still_waiting, (await task).status

    assert asyncio.run(main()) == (200, True, 200 if slow == "get" else 202)


def test_the_prompt_and_the_exceptions_message_never_leak(logs):
    replies = []
    for operation in ("put", "send", "get"):
        lab = Lab(small=quota(tokens=1))
        if operation == "send":
            lab.queue.hook = fail
        else:
            lab.objects.hooks[operation] = fail
        replies += [lab.submit(), lab.poll()]
        replies += [
            lab.submit(caller="small"),
            lab.submit(deadline="1"),
            lab.submit({"prompt": PROMPT, "max_tokens": PROMPT}),
        ]

    errors = [reply for reply in replies if reply.status >= 400]
    assert {reply.status for reply in errors} == {404, 422, 429, 503, 504}
    sent = [f"{reply.body} {reply.headers}" for reply in errors]
    logged = [f"{vars(record)} {record.getMessage()}" for record in logs.records]
    assert job_records(logs)
    for text in sent + logged:
        assert PROMPT not in text
        assert LEAK not in text


def test_without_jobs_the_routes_do_not_exist():
    lab = Lab(with_jobs=False)
    assert lab.submit().status == 404
    assert lab.poll().status == 404
