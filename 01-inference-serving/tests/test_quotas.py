"""Per-caller quotas: the book on its own, the quota file, and both over the ASGI app."""

import asyncio
import json
import logging
import math
import os
from pathlib import Path

import pytest
from lab_serving.admission import app as app_module
from lab_serving.admission.app import create_app
from lab_serving.admission.app_metrics import AdmissionMetrics
from lab_serving.admission.policy import Decision, TokenBudgetPolicy
from lab_serving.admission.quotas import CALLER_HEADER, Quota, QuotaBook, read_caller
from lab_serving.backends.fake import FakeBackend
from lab_serving.clock import VirtualClock
from lab_serving.settings import ServingSettings
from lab_serving.sim.engine import SimConfig
from labkit.metrics import render
from labkit.settings import SettingsError
from prometheus_client import CollectorRegistry

START = 1_700_000_000.0
EXAMPLE = Path(__file__).parents[1] / "config" / "quotas.example.toml"

BODY = {"prompt": "fictitious zebra prompt", "max_tokens": 8}
# 23 bytes of prompt are ceil(23 / 4) = 6 tokens, plus 8 of output.
COST = 14

ADMITTED = Decision(admit=True)
CONCURRENCY_FULL = Decision(
    admit=False, status=429, reason="quota_concurrency_full", retry_after_s=1
)


def tokens_exhausted(retry_after_s):
    return Decision(
        admit=False, status=429, reason="quota_tokens_exhausted", retry_after_s=retry_after_s
    )


class SettableClock(VirtualClock):
    """A clock that can also go back, as a wall clock does when it is corrected."""

    def set(self, now):
        self._now = now


def quota(tokens=600, concurrency=10, priority="interactive"):
    return Quota(tokens, concurrency, priority)


def book(clock, default=None, **callers):
    return QuotaBook(default or quota(), callers, clock)


@pytest.fixture(autouse=True)
def no_lab_variables(monkeypatch):
    """ServingSettings reads LAB_*, and these tests want its defaults."""
    for name in list(os.environ):
        if name.startswith("LAB_"):
            monkeypatch.delenv(name)


@pytest.fixture
def clock():
    return SettableClock(start=START)


# --- the caller's name ---


@pytest.mark.parametrize("name", ["a", "demo-chat", "team.a_1", "A" * 64, "anonymous"])
def test_a_valid_caller_name_is_kept(name):
    assert read_caller([name]) == name


BAD_CALLERS = [
    [],
    [""],
    ["a" * 65],
    ["demo chat"],
    ["demo\n"],
    ["demo/chat"],
    ["démo"],
    ["demo,other"],
    ["demo", "other"],
    ["demo", "demo"],
]


@pytest.mark.parametrize("values", BAD_CALLERS)
def test_any_other_header_is_anonymous(values):
    assert read_caller(values) == "anonymous"


# --- checks ---


def test_a_request_within_its_limits_is_admitted(clock):
    quotas = book(clock, demo=quota(tokens=100, concurrency=2))
    assert quotas.check("demo", 60, "interactive") == ADMITTED
    # An exact fit, in both tokens and slots.
    assert quotas.check("demo", 40, "batch") == ADMITTED


def test_over_tokens_per_minute_is_a_429_until_enough_refills(clock):
    # 600 a minute is 10 a second.
    quotas = book(clock, demo=quota(tokens=600))
    assert quotas.check("demo", 600, "interactive").admit

    assert quotas.check("demo", 95, "interactive") == tokens_exhausted(10)
    clock.advance(4)
    assert quotas.check("demo", 95, "interactive") == tokens_exhausted(6)
    clock.advance(5)
    assert quotas.check("demo", 95, "interactive") == tokens_exhausted(1)
    clock.advance(1)
    assert quotas.check("demo", 95, "interactive") == ADMITTED
    # 5 of the 100 refilled tokens are left.
    assert quotas.check("demo", 15, "interactive") == tokens_exhausted(1)
    assert quotas.check("demo", 5, "interactive") == ADMITTED


def test_the_bucket_never_holds_more_than_a_minutes_tokens(clock):
    quotas = book(clock, demo=quota(tokens=600))
    clock.advance(3600)
    assert quotas.check("demo", 600, "interactive").admit
    assert quotas.check("demo", 1, "interactive") == tokens_exhausted(1)


def after_draining(drained, estimate, limit, start):
    """Take drained tokens from a full bucket, then ask for estimate more."""
    clock = VirtualClock(start=start)
    quotas = book(clock, demo=quota(tokens=limit))
    assert quotas.check("demo", drained, "interactive").admit
    return clock, quotas, quotas.check("demo", estimate, "interactive")


@pytest.mark.parametrize("limit", [1, 7, 60, 999, 1000, 20_000, 60_000, 90_001])
@pytest.mark.parametrize("start", [START, START + 0.1, START + 0.7654321])
def test_waiting_retry_after_is_enough_and_a_second_less_is_not(limit, start):
    # For each amount drained: all of it back, half of it, and what 1.5 s refills.
    cases = {
        (drained, limit - drained + missing)
        for drained in (limit // 3, limit // 2, limit - 1, limit)
        for missing in (drained, drained // 2, limit // 40)
        if 0 < missing <= drained
    }
    assert cases
    for drained, estimate in cases:
        clock, quotas, decision = after_draining(drained, estimate, limit, start)
        wait = decision.retry_after_s
        assert decision == tokens_exhausted(wait)
        assert isinstance(wait, int) and 1 <= wait <= 60
        clock.advance(wait)
        assert quotas.check("demo", estimate, "interactive").admit

        clock, quotas, _ = after_draining(drained, estimate, limit, start)
        clock.advance(wait - 1)
        assert not quotas.check("demo", estimate, "interactive").admit

        # Steps of 0.1 s add float error to the clock, and each check refills a little.
        clock, quotas, _ = after_draining(drained, estimate, limit, start)
        for _ in range(wait * 10):
            clock.advance(0.1)
            assert not quotas.check("demo", limit + 1, "interactive").admit
        assert quotas.check("demo", estimate, "interactive").admit


@pytest.mark.parametrize(("early_s", "admitted"), [(0.0005, True), (0.002, False)])
def test_a_millisecond_of_missing_refill_is_forgiven(clock, early_s, admitted):
    quotas = book(clock, demo=quota(tokens=600))
    quotas.check("demo", 600, "interactive")
    clock.advance(3 - early_s)
    assert quotas.check("demo", 30, "interactive").admit is admitted


def test_a_clock_that_goes_back_neither_adds_nor_removes_tokens(clock):
    quotas = book(clock, demo=quota(tokens=600))
    assert quotas.check("demo", 600, "interactive").admit
    clock.advance(10)
    assert quotas.check("demo", 600, "interactive") == tokens_exhausted(50)

    clock.set(START - 1000)
    assert quotas.check("demo", 600, "interactive") == tokens_exhausted(50)
    clock.advance(10)
    assert quotas.check("demo", 600, "interactive") == tokens_exhausted(40)
    assert quotas.check("demo", 200, "interactive") == ADMITTED


def test_over_max_concurrency_is_a_429_until_a_release(clock):
    quotas = book(clock, demo=quota(concurrency=2))
    for _ in range(2):
        assert quotas.check("demo", 1, "interactive").admit
    assert quotas.check("demo", 1, "interactive") == CONCURRENCY_FULL
    # Time doesn't free a slot.
    clock.advance(3600)
    assert quotas.check("demo", 1, "interactive") == CONCURRENCY_FULL

    quotas.release("demo")
    assert quotas.check("demo", 1, "interactive") == ADMITTED
    assert quotas.check("demo", 1, "interactive") == CONCURRENCY_FULL


def test_a_batch_only_caller_may_not_send_interactive_requests(clock):
    quotas = book(clock, nightly=quota(priority="batch"))
    assert quotas.check("nightly", 1, "interactive") == Decision(
        admit=False, status=403, reason="priority_not_allowed", retry_after_s=None
    )
    assert quotas.check("nightly", 1, "batch") == ADMITTED


def test_the_first_matching_check_is_the_reason(clock):
    quotas = book(clock, nightly=quota(tokens=10, concurrency=1, priority="batch"))
    assert quotas.check("nightly", 10, "batch").admit
    # Each of these also fails every check after the one it reports.
    assert quotas.check("nightly", 11, "interactive").reason == "priority_not_allowed"
    assert quotas.check("nightly", 11, "batch") == Decision(
        admit=False, status=429, reason="request_exceeds_quota", retry_after_s=None
    )
    assert quotas.check("nightly", 10, "batch") == CONCURRENCY_FULL
    quotas.release("nightly")
    assert quotas.check("nightly", 10, "batch") == tokens_exhausted(60)


def test_a_rejection_takes_nothing(clock):
    quotas = book(clock, nightly=quota(tokens=10, concurrency=2, priority="batch"))
    assert quotas.check("nightly", 4, "batch").admit
    for estimate, priority in [(1, "interactive"), (11, "batch"), (7, "batch")] * 3:
        assert not quotas.check("nightly", estimate, priority).admit
    assert quotas.check("nightly", 6, "batch") == ADMITTED


# --- releases ---


def test_a_release_returns_only_the_tokens_it_is_given(clock):
    quotas = book(clock, demo=quota(tokens=600))
    for _ in range(2):
        assert quotas.check("demo", 300, "interactive").admit
    quotas.release("demo")
    assert quotas.check("demo", 300, "interactive") == tokens_exhausted(30)
    quotas.release("demo", 300)
    assert quotas.check("demo", 301, "interactive") == tokens_exhausted(1)
    assert quotas.check("demo", 300, "interactive") == ADMITTED


def test_a_refund_never_overfills_the_bucket(clock):
    quotas = book(clock, demo=quota(tokens=600))
    assert quotas.check("demo", 300, "interactive").admit
    clock.advance(20)
    quotas.release("demo", 300)
    assert quotas.check("demo", 600, "interactive").admit
    assert quotas.check("demo", 1, "interactive") == tokens_exhausted(1)


def test_a_release_with_no_slot_held_raises_and_changes_nothing(clock):
    quotas = book(clock, demo=quota(tokens=600, concurrency=1))
    with pytest.raises(ValueError, match="release"):
        quotas.release("demo")
    assert quotas.check("demo", 600, "interactive").admit
    quotas.release("demo")
    with pytest.raises(ValueError, match="release"):
        quotas.release("demo", 600)
    assert quotas.check("demo", 600, "interactive") == tokens_exhausted(60)


# --- who shares what ---


def test_a_thousand_unlisted_names_share_one_quota(clock):
    quotas = book(clock, default=quota(tokens=100, concurrency=2000), demo=quota())
    size = len(quotas._listed)
    admitted = [quotas.check(f"name-{n}", 1, "interactive").admit for n in range(1000)]
    assert admitted == [True] * 100 + [False] * 900
    assert not quotas.check("anonymous", 1, "interactive").admit
    assert len(quotas._listed) == size == 1


def test_unlisted_names_share_one_concurrency_count(clock):
    quotas = book(clock, default=quota(concurrency=1))
    assert quotas.check("name-1", 1, "interactive").admit
    assert quotas.check("anonymous", 1, "interactive") == CONCURRENCY_FULL
    quotas.release("name-1")
    assert quotas.check("name-2", 1, "interactive").admit


@pytest.mark.parametrize(
    ("busy", "other"), [("demo", "name-1"), ("name-1", "demo"), ("demo", "demo2")]
)
def test_one_callers_traffic_leaves_the_others_quota_alone(clock, busy, other):
    limits = quota(tokens=100, concurrency=1)
    quotas = book(clock, default=limits, demo=limits, demo2=limits)
    assert quotas.check(busy, 100, "interactive").admit
    assert not quotas.check(busy, 100, "interactive").admit
    assert quotas.check(other, 100, "interactive") == ADMITTED


# --- the quota file ---

DEFAULT = """
[default]
tokens_per_minute = 100
max_concurrency = 2
max_priority = "interactive"
"""


def test_the_example_file_loads_from_lab_quota_file(clock, monkeypatch):
    monkeypatch.setenv("LAB_QUOTA_FILE", str(EXAMPLE))
    quotas = QuotaBook.from_toml(ServingSettings().quota_file, clock)

    assert quotas.check("not-in-the-file", 20_000, "interactive") == ADMITTED
    assert quotas.check("anonymous", 1, "interactive") == tokens_exhausted(1)
    assert quotas.check("demo-chat", 120_000, "interactive") == ADMITTED
    assert quotas.check("demo.search", 30_000, "interactive") == ADMITTED
    assert quotas.check("demo-nightly-batch", 1, "interactive").status == 403
    assert quotas.check("demo-nightly-batch", 60_000, "batch") == ADMITTED


def test_a_caller_named_default_is_not_the_default_entry(clock, tmp_path):
    path = tmp_path / "quotas.toml"
    path.write_text(
        DEFAULT
        + '[callers.default]\ntokens_per_minute = 7\nmax_concurrency = 1\nmax_priority = "batch"\n'
    )
    quotas = QuotaBook.from_toml(path, clock)
    assert quotas.check("default", 8, "batch").reason == "request_exceeds_quota"
    assert quotas.check("name-1", 100, "interactive") == ADMITTED


def test_a_file_with_only_the_default_is_valid(clock, tmp_path):
    path = tmp_path / "quotas.toml"
    path.write_text(DEFAULT)
    assert QuotaBook.from_toml(path, clock).check("name-1", 100, "interactive") == ADMITTED


def caller_table(name="demo", tokens="5", concurrency="5", priority='"batch"'):
    return (
        f"[callers.{name}]\ntokens_per_minute = {tokens}\n"
        f"max_concurrency = {concurrency}\nmax_priority = {priority}\n"
    )


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        ("", "[default] is missing"),
        (caller_table(), "[default] is missing"),
        ("default = 5", "[default] must be a table"),
        (DEFAULT.replace("max_concurrency = 2", ""), "max_concurrency"),
        (DEFAULT + "burst = 5", "burst"),
        (DEFAULT + "[defaults]", "defaults"),
        ("version = 1\n" + DEFAULT, "version"),
        ("callers = 5\n" + DEFAULT, "callers must be a table"),
        (DEFAULT + "[[callers]]", "callers must be a table"),
        (DEFAULT + "[callers]\ndemo = 5", "demo"),
        (DEFAULT + "[callers.demo]", "tokens_per_minute"),
        (DEFAULT + caller_table(name="team.a"), "team"),
        (DEFAULT + caller_table(name='"demo chat"'), "demo chat"),
        (DEFAULT + caller_table(name='""'), "caller name ''"),
        (DEFAULT + caller_table(name="a" * 65), "a" * 65),
        (DEFAULT + caller_table(tokens="0"), "tokens_per_minute"),
        (DEFAULT + caller_table(tokens="-5"), "tokens_per_minute"),
        (DEFAULT + caller_table(tokens="5.0"), "tokens_per_minute"),
        (DEFAULT + caller_table(tokens='"5"'), "tokens_per_minute"),
        (DEFAULT + caller_table(tokens="true"), "tokens_per_minute"),
        (DEFAULT + caller_table(concurrency="0"), "max_concurrency"),
        (DEFAULT + caller_table(concurrency="true"), "max_concurrency"),
        (DEFAULT + caller_table(priority='"urgent"'), "max_priority"),
        (DEFAULT + caller_table(priority="1"), "max_priority"),
        (DEFAULT + caller_table(priority='["batch"]'), "max_priority"),
        (DEFAULT + "[default]", "not valid TOML"),
        ("[default", "not valid TOML"),
        (b"\xff\xfe", "not valid TOML"),
    ],
)
def test_a_bad_quota_file_is_a_settings_error(clock, tmp_path, content, problem):
    path = tmp_path / "quotas.toml"
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    with pytest.raises(SettingsError) as caught:
        QuotaBook.from_toml(path, clock)
    assert "LAB_QUOTA_FILE" in str(caught.value)
    assert problem in str(caught.value)


@pytest.mark.parametrize("name", ["missing.toml", "."])
def test_a_missing_or_unreadable_quota_file_is_a_settings_error(clock, tmp_path, name):
    with pytest.raises(SettingsError, match="LAB_QUOTA_FILE.*cannot be read"):
        QuotaBook.from_toml(tmp_path / name, clock)


# --- through the app ---


class StubPolicy(TokenBudgetPolicy):
    """Real accounting, plus a hook that runs first and the requests it was asked about."""

    def __init__(self, clock, budget_tokens, before_decide):
        super().__init__(budget_tokens, 32, clock, retry_after_s=3)
        self._before_decide = before_decide
        self.decided = []

    async def decide(self, request):
        self.decided.append(request)
        if self._before_decide is not None:
            await self._before_decide()
        return await super().decide(request)


class Reply:
    def __init__(self, messages):
        self.status = messages[0]["status"]
        self.headers = dict(messages[0]["headers"])
        self.body = b"".join(message.get("body", b"") for message in messages[1:])

    @property
    def answer(self):
        """Status, JSON body and Retry-After."""
        return self.status, json.loads(self.body), self.headers.get(b"retry-after")


class Lab:
    """One app with quotas over the fake engine, on a virtual clock."""

    def __init__(self, default=None, *, budget_tokens=10_000, before_decide=None, **callers):
        self.clock = VirtualClock(start=START)
        self.quotas = book(self.clock, default, **callers)
        self.policy = StubPolicy(self.clock, budget_tokens, before_decide)
        self.registry = CollectorRegistry()
        self.app = self.create_app(self.quotas)

    def create_app(self, *quotas):
        config = SimConfig(
            kv_bytes_per_token=1, kv_budget_bytes=16 * 1024, block_size=16, max_num_seqs=8
        )
        backend = FakeBackend(config, self.clock, step_seconds=0.5)
        return create_app(
            ServingSettings(), backend, self.policy, self.clock, self.registry, *quotas
        )

    async def call(self, *callers, body=BODY, deadline=None, disconnect_at=None):
        """Send one request with these X-Lab-Caller headers to the ASGI app."""
        content = json.dumps(body).encode()
        uploads = iter([{"type": "http.request", "body": content, "more_body": False}])
        messages = []

        async def receive():
            if (message := next(uploads, None)) is not None:
                return message
            if disconnect_at is None:
                await asyncio.Event().wait()
            await self.clock.sleep(disconnect_at - self.clock.now())
            return {"type": "http.disconnect"}

        async def send(message):
            messages.append(message)

        headers = [(b"content-type", b"application/json")]
        headers += [(CALLER_HEADER.lower().encode(), name.encode("latin-1")) for name in callers]
        if deadline is not None:
            headers.append((b"x-lab-deadline", deadline.encode()))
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
        await asyncio.wait_for(self.app(scope, receive, send), 5)
        return Reply(messages)

    def run(self, *callers, **kwargs):
        return asyncio.run(self.call(*callers, **kwargs))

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

    def assert_no_slot_held(self, caller):
        """A release would have nothing to free."""
        with pytest.raises(ValueError, match="release"):
            self.quotas.release(caller)

    def assert_quota_untouched(self, caller, tokens):
        assert self.clock.now() == START  # Nothing has refilled.
        self.assert_no_slot_held(caller)
        assert self.quotas.check(caller, tokens, "batch") == ADMITTED


@pytest.fixture
def logs(caplog):
    caplog.set_level(logging.DEBUG)
    return caplog


def app_records(logs):
    return [record for record in logs.records if record.name == "lab_serving.admission"]


def only_record(logs):
    [record] = app_records(logs)
    return record


def test_over_quota_is_a_429_that_never_reaches_the_policy(logs):
    lab = Lab(demo=quota(tokens=60))
    lab.quotas.check("demo", 60, "interactive")

    reply = lab.run("demo")

    assert reply.answer == (429, {"error": "over_quota"}, str(COST).encode())
    assert lab.policy.decided == []
    assert lab.statuses == {"rejected_quota": 1}
    assert lab.decisions == {}
    record = only_record(logs)
    assert (record.status, record.reason) == ("rejected_quota", "quota_tokens_exhausted")

    lab.clock.advance(COST)
    assert lab.run("demo").status == 200


def test_quota_and_capacity_rejections_are_distinct():
    lab = Lab(budget_tokens=COST - 1, demo=quota(tokens=COST, concurrency=1))
    over_capacity = lab.run("demo")
    lab.quotas.check("demo", COST, "interactive")
    over_quota = lab.run("demo")

    assert over_capacity.answer == (503, {"error": "over_capacity"}, b"3")
    assert over_quota.answer == (429, {"error": "over_quota"}, b"1")
    assert lab.statuses == {"rejected_capacity": 1, "rejected_quota": 1}
    assert lab.decisions == {"rejected": 1}


def test_a_request_larger_than_the_quota_gets_no_retry_after(logs):
    lab = Lab(demo=quota(tokens=COST - 1))
    assert lab.run("demo").answer == (429, {"error": "over_quota"}, None)
    assert only_record(logs).reason == "request_exceeds_quota"


def test_a_batch_only_caller_gets_a_403_for_interactive(logs):
    lab = Lab(nightly=quota(priority="batch"))

    assert lab.run("nightly").answer == (403, {"error": "priority_not_allowed"}, None)

    assert lab.policy.decided == []
    assert lab.statuses == {"rejected_quota": 1}
    assert lab.decisions == {}
    record = only_record(logs)
    assert (record.status, record.reason) == ("rejected_quota", "priority_not_allowed")
    assert lab.run("nightly", body={**BODY, "priority": "batch"}).status == 200


@pytest.mark.parametrize(
    ("headers", "caller"),
    [(["demo"], "demo"), (["name-1"], "name-1"), *((bad, "anonymous") for bad in BAD_CALLERS)],
)
@pytest.mark.parametrize("with_quotas", [True, False])
def test_the_request_carries_its_declared_caller(headers, caller, with_quotas):
    lab = Lab(demo=quota())
    if not with_quotas:
        lab.registry = CollectorRegistry()
        lab.app = lab.create_app()
    assert lab.run(*headers).status == 200
    [request] = lab.policy.decided
    assert request.caller == caller


def test_unlisted_callers_share_the_default_quota_through_the_app():
    lab = Lab(quota(tokens=COST), demo=quota())
    lab.quotas.check("name-1", COST, "interactive")
    assert [lab.run(name).status for name in ("name-2", "not valid", "demo")] == [429, 429, 200]


def test_without_quotas_nothing_is_limited():
    lab = Lab(quota(tokens=1))
    lab.registry = CollectorRegistry()
    lab.app = lab.create_app()
    assert lab.run().status == 200


@pytest.mark.parametrize(
    ("kwargs", "status"),
    [
        ({"deadline": "soon"}, 400),
        ({"body": {**BODY, "max_tokens": 0}}, 422),
        ({"deadline": str(int(START))}, 504),
    ],
)
def test_a_request_refused_before_the_quota_uses_none_of_it(kwargs, status):
    lab = Lab(demo=quota(tokens=COST, concurrency=1))
    assert lab.run("demo", **kwargs).status == status
    lab.assert_quota_untouched("demo", COST)


def test_the_callers_name_reaches_neither_metrics_nor_logs(logs):
    lab = Lab(budget_tokens=COST, **{"caller-888": quota(tokens=2 * COST)})
    lab.run("caller-888")
    lab.run("caller-888", body={**BODY, "max_tokens": 9})
    lab.run("caller-888", body={**BODY, "max_tokens": 99})
    assert lab.statuses == {"ok": 1, "rejected_capacity": 1, "rejected_quota": 1}
    page = render(lab.registry)
    assert "caller-888" not in (page if isinstance(page, str) else page.decode())
    assert len(app_records(logs)) == 3
    assert not any("caller-888" in str(vars(record)) for record in app_records(logs))


# --- released exactly once ---


def test_a_capacity_rejection_gives_the_quota_back():
    lab = Lab(budget_tokens=COST - 1, demo=quota(tokens=COST, concurrency=1))
    assert lab.run("demo").status == 503
    lab.assert_quota_untouched("demo", COST)


def test_a_policy_that_raises_gives_the_quota_back():
    async def fail():
        raise RuntimeError("fictitious failure")

    lab = Lab(before_decide=fail, demo=quota(tokens=COST, concurrency=1))
    assert lab.run("demo").status == 500
    assert lab.statuses == {"error": 1}
    lab.assert_quota_untouched("demo", COST)


def test_a_failure_before_the_stream_takes_over_gives_the_quota_back(monkeypatch):
    def fail(*args):
        raise RuntimeError("fictitious failure")

    monkeypatch.setattr(app_module, "AdmittedStreamResponse", fail)
    lab = Lab(demo=quota(tokens=COST, concurrency=1))
    assert lab.run("demo").status == 500
    assert lab.statuses == {"error": 1}
    lab.assert_quota_untouched("demo", COST)


def test_a_cancellation_before_the_stream_takes_over_gives_the_quota_back(monkeypatch):
    def cancelled(*args):
        raise asyncio.CancelledError

    monkeypatch.setattr(app_module, "AdmittedStreamResponse", cancelled)
    lab = Lab(demo=quota(tokens=COST, concurrency=1))

    async def main():
        with pytest.raises(asyncio.CancelledError):
            await asyncio.create_task(lab.call("demo"))

    asyncio.run(main())
    assert lab.statuses == {"cancelled": 1}
    lab.assert_quota_untouched("demo", COST)


def test_a_cancellation_while_the_policy_decides_gives_the_quota_back():
    deciding = asyncio.Event()

    async def hang():
        deciding.set()
        await asyncio.Event().wait()

    lab = Lab(before_decide=hang, demo=quota(tokens=COST, concurrency=1))

    async def main():
        task = asyncio.create_task(lab.call("demo"))
        await deciding.wait()
        assert lab.quotas.check("demo", COST, "interactive") == CONCURRENCY_FULL
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    lab.assert_quota_untouched("demo", COST)


def test_a_finished_stream_frees_the_slot_but_refunds_nothing():
    # A full refill takes a minute, and the stream only a few seconds.
    lab = Lab(demo=quota(tokens=COST, concurrency=1))
    assert lab.run("demo").status == 200
    elapsed = lab.clock.now() - START
    assert elapsed < 10
    lab.assert_no_slot_held("demo")
    # The whole wait is still ahead, so not even one token came back.
    full_wait = tokens_exhausted(math.ceil(60 - elapsed))
    assert lab.quotas.check("demo", COST, "interactive") == full_wait


def test_a_metric_that_fails_cannot_leak_the_slot(monkeypatch):
    def fail(self, tokens):
        raise RuntimeError("fictitious failure")

    monkeypatch.setattr(AdmissionMetrics, "released", fail)
    lab = Lab(demo=quota())
    with pytest.raises(RuntimeError, match="fictitious failure"):
        lab.run("demo")
    lab.assert_no_slot_held("demo")


def test_twenty_disconnects_leave_no_slot_held():
    lab = Lab(demo=quota(tokens=10_000, concurrency=20))
    body = {**BODY, "max_tokens": 64}
    peak = []

    async def main():
        calls = [
            asyncio.create_task(lab.call("demo", body=body, disconnect_at=START + 1.1 + n * 0.3))
            for n in range(20)
        ]
        await lab.clock.sleep(1)
        peak.append(lab.quotas.check("demo", 1, "interactive"))
        await asyncio.gather(*calls)

    asyncio.run(main())

    assert peak == [CONCURRENCY_FULL]
    assert lab.statuses == {"cancelled": 20}
    lab.assert_no_slot_held("demo")
