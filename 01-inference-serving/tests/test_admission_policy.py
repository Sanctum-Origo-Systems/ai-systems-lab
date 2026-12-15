import asyncio
import dataclasses
import inspect
import math
import os

import pytest
from lab_serving.admission.estimate import estimate_prompt_tokens, estimate_tokens
from lab_serving.admission.policy import (
    AdmissionPolicy,
    Decision,
    EngineMetricsPolicy,
    OffPolicy,
    TokenBudgetPolicy,
    policy_from_settings,
)
from lab_serving.backends.base import EngineMetrics, GenerateRequest
from lab_serving.backends.fake import FakeBackend
from lab_serving.clock import VirtualClock
from lab_serving.settings import ServingSettings
from lab_serving.sim.engine import SimConfig
from labkit.settings import SettingsError, load_settings

# 1 byte per token and 16-token blocks: 10 blocks in all, so each block is 0.1 of the cache.
# One sequence runs at a time, so every other added sequence waits.
ONE_AT_A_TIME = SimConfig(kv_bytes_per_token=1, kv_budget_bytes=160, block_size=16, max_num_seqs=1)

MAX_NUM_SEQS = 8
MAX_WAITING = 4
MAX_KV = 0.9
RETRY_AFTER = 3


def req(request_id="r1", prompt="hello", max_tokens=8):
    return GenerateRequest(
        request_id=request_id, prompt=prompt, max_tokens=max_tokens, prompt_tokens=2
    )


def fake_backend():
    return FakeBackend(ONE_AT_A_TIME, VirtualClock(start=0.0))


def engine_policy(backend, max_waiting=MAX_WAITING, max_kv_usage=MAX_KV, max_num_seqs=None):
    return EngineMetricsPolicy(
        backend,
        max_num_seqs=MAX_NUM_SEQS if max_num_seqs is None else max_num_seqs,
        max_waiting=max_waiting,
        max_kv_usage=max_kv_usage,
        retry_after_s=RETRY_AFTER,
    )


class StubBackend:
    """Reports whatever engine metrics the test sets, for exact boundary values."""

    def __init__(self, metrics):
        self.metrics = metrics

    async def engine_metrics(self):
        return self.metrics


class GatedBackend(StubBackend):
    """Answers no metrics request until `count` have been asked, so they are decided together."""

    def __init__(self, metrics, count):
        super().__init__(metrics)
        self._count = count
        self.asked = 0
        self._all_asked = asyncio.Event()

    async def engine_metrics(self):
        self.asked += 1
        if self.asked % self._count == 0:
            self._all_asked.set()
        await self._all_asked.wait()
        return self.metrics


def metrics(waiting=0, kv=0.0, running=1):
    return EngineMetrics(
        num_requests_running=running,
        num_requests_waiting=waiting,
        kv_cache_usage=kv,
        num_preemptions=0,
    )


def decide(policy, request=None):
    return asyncio.run(policy.decide(request or req()))


def fill_queue(backend, waiting):
    """One small running sequence (1 block, kv 0.1) and `waiting` sequences behind it."""
    for i in range(waiting + 1):
        backend.sim.add(f"s{i}", prompt_tokens=0, max_tokens=8)
    backend.sim.step()


# --- token estimation ---


@pytest.mark.parametrize(
    "text, expected, chars_estimate",
    [
        ("hello world", 3, 3),  # 11 ASCII bytes
        ("", 0, 0),
        ("日本語のテキスト", 6, 2),  # 8 CJK characters, 3 bytes each
        ("🙂🙂🙂", 3, 1),  # 3 emoji, 4 bytes each
    ],
)
def test_estimate_prompt_tokens_counts_utf8_bytes(text, expected, chars_estimate):
    assert estimate_prompt_tokens(text) == math.ceil(len(text.encode()) / 4) == expected
    assert math.ceil(len(text) / 4) == chars_estimate
    if text and not text.isascii():
        assert estimate_prompt_tokens(text) != chars_estimate


def test_estimate_tokens_is_prompt_estimate_plus_max_tokens():
    request = req(prompt="サンプルの質問です", max_tokens=37)
    assert estimate_tokens(request) == estimate_prompt_tokens(request.prompt) + 37
    assert estimate_tokens(request) == 7 + 37


# --- OffPolicy ---


def test_off_policy_admits_every_request():
    policy = OffPolicy()
    requests = [
        req("a"),
        req("b", prompt="", max_tokens=1),
        req("c", prompt="x" * 100_000),
        req("huge", max_tokens=10**12),
    ]
    for request in requests:
        assert decide(policy, request) == Decision(admit=True)


# --- EngineMetricsPolicy on the fake backend ---


def test_engine_metrics_policy_admits_below_both_thresholds():
    backend = fake_backend()
    fill_queue(backend, waiting=MAX_WAITING - 1)
    seen = asyncio.run(backend.engine_metrics())
    assert seen.num_requests_waiting == MAX_WAITING - 1
    assert seen.kv_cache_usage < MAX_KV

    decision = decide(engine_policy(backend))

    assert decision.admit is True
    assert decision.status is None
    assert decision.retry_after_s is None


@pytest.mark.parametrize("waiting", [MAX_WAITING, MAX_WAITING + 3])
def test_engine_metrics_policy_rejects_when_waiting_reaches_max(waiting):
    backend = fake_backend()
    fill_queue(backend, waiting=waiting)
    assert asyncio.run(backend.engine_metrics()).num_requests_waiting == waiting

    decision = decide(engine_policy(backend))

    assert decision.admit is False
    assert decision.status == 503
    assert decision.retry_after_s == RETRY_AFTER
    assert decision.reason == "engine_queue_full"


def test_engine_metrics_policy_rejects_on_kv_usage_alone():
    backend = fake_backend()
    # A 143-token prompt plus its first generated token takes 9 of the 10 blocks.
    backend.sim.add("big", prompt_tokens=143, max_tokens=2)
    backend.sim.step()
    seen = asyncio.run(backend.engine_metrics())
    assert seen.num_requests_waiting == 0
    assert seen.kv_cache_usage == pytest.approx(0.9)

    decision = decide(engine_policy(backend, max_kv_usage=0.9))
    assert decision.admit is False
    assert decision.status == 503
    assert decision.retry_after_s == RETRY_AFTER
    assert decision.reason == "kv_cache_full"

    assert decide(engine_policy(backend, max_kv_usage=0.95)).admit is True


# --- EngineMetricsPolicy boundaries on a stub ---


@pytest.mark.parametrize(
    "waiting, kv, admit",
    [
        (MAX_WAITING - 1, 0.89, True),
        (MAX_WAITING, 0.0, False),
        (MAX_WAITING - 1, MAX_KV, False),
        (0, 1.0, False),
    ],
)
def test_engine_metrics_policy_thresholds_are_inclusive(waiting, kv, admit):
    decision = decide(engine_policy(StubBackend(metrics(waiting=waiting, kv=kv))))
    assert decision.admit is admit


def test_engine_metrics_policy_fails_closed_when_metrics_are_unavailable():
    decision = decide(engine_policy(StubBackend(None)))
    assert decision == Decision(
        admit=False, status=503, reason="engine_metrics_unavailable", retry_after_s=RETRY_AFTER
    )


@pytest.mark.parametrize(
    "engine",
    [None, metrics(waiting=MAX_WAITING), metrics(kv=MAX_KV), metrics(waiting=99, kv=1.0)],
)
def test_capacity_rejections_use_503_never_429(engine):
    decision = decide(engine_policy(StubBackend(engine)))
    assert decision.admit is False
    assert decision.status != 429
    assert decision.status == 503


ENGINE_ARGS = {
    "max_num_seqs": MAX_NUM_SEQS,
    "max_waiting": MAX_WAITING,
    "max_kv_usage": MAX_KV,
    "retry_after_s": RETRY_AFTER,
}


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_num_seqs": 0},
        {"max_waiting": 0},
        {"max_kv_usage": 0.0},
        {"max_kv_usage": 1.5},
        {"retry_after_s": -1},
    ],
)
def test_engine_metrics_policy_rejects_bad_config(kwargs):
    with pytest.raises(ValueError):
        EngineMetricsPolicy(StubBackend(metrics()), **(ENGINE_ARGS | kwargs))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_num_seqs": 1},
        {"max_waiting": 1},
        {"max_kv_usage": 1.0},
        {"retry_after_s": 0},
    ],
)
def test_engine_metrics_policy_accepts_edge_config(kwargs):
    # The same edges ServingSettings allows: max_num_seqs >= 1, max_waiting >= 1,
    # 0 < max_kv_usage <= 1, retry_after_s >= 0.
    EngineMetricsPolicy(StubBackend(metrics()), **(ENGINE_ARGS | kwargs))


# --- EngineMetricsPolicy: requests decided together ---


def decide_together(policy, requests):
    """Decide every request concurrently, as simultaneous HTTP requests are."""

    async def main():
        return await asyncio.gather(*(policy.decide(r) for r in requests))

    return asyncio.run(main())


def burst(size, prefix="b"):
    return [req(f"{prefix}{i}") for i in range(size)]


IDLE = metrics(running=0, waiting=0)
QUEUE_FULL = Decision(
    admit=False, status=503, reason="engine_queue_full", retry_after_s=RETRY_AFTER
)


@pytest.mark.parametrize(("max_num_seqs", "admitted"), [(8, 12), (16, 20)])
def test_a_burst_on_an_idle_engine_admits_what_it_runs_plus_the_waiting_limit(
    max_num_seqs, admitted
):
    backend = GatedBackend(IDLE, count=64)
    policy = engine_policy(backend, max_num_seqs=max_num_seqs)

    decisions = decide_together(policy, burst(64))

    # Every decision read the same idle metrics.
    assert backend.asked == 64
    assert [d.admit for d in decisions].count(True) == admitted
    assert all(d == QUEUE_FULL for d in decisions if not d.admit)
    assert policy.pending == admitted


def test_two_bursts_before_the_metrics_change_admit_no_more_than_one():
    backend = GatedBackend(IDLE, count=32)
    policy = engine_policy(backend)

    first = decide_together(policy, burst(32, "a"))
    # The second burst comes after the first was decided, but the engine still reports idle.
    second = decide_together(policy, burst(32, "b"))

    assert backend.asked == 64
    assert [d.admit for d in first].count(True) == MAX_NUM_SEQS + MAX_WAITING
    assert not any(d.admit for d in second)
    assert policy.pending == MAX_NUM_SEQS + MAX_WAITING


def test_a_busy_engine_admits_only_what_is_left_of_its_room():
    backend = GatedBackend(metrics(running=8, waiting=2), count=5)
    policy = engine_policy(backend)

    decisions = decide_together(policy, burst(5))

    assert [d.admit for d in decisions].count(True) == 2
    assert policy.pending == 2


def test_the_waiting_check_comes_before_the_room_check_and_kv_after_it():
    # Room is full and the waiting limit is hit: the waiting check answers first.
    policy = engine_policy(StubBackend(metrics(running=8, waiting=MAX_WAITING, kv=1.0)))
    assert decide(policy) == QUEUE_FULL
    # Room is full and the cache is full: the room check answers before the cache.
    policy = engine_policy(StubBackend(metrics(running=9, waiting=3, kv=1.0)))
    assert decide(policy) == QUEUE_FULL
    # Room is left and the cache is full: the cache check rejects, and nothing is counted.
    policy = engine_policy(StubBackend(metrics(running=0, waiting=0, kv=1.0)))
    assert decide(policy).reason == "kv_cache_full"
    assert policy.pending == 0


@pytest.mark.parametrize("ends", ["first_token", "release", "first_token_then_release"])
def test_each_admitted_request_gives_back_exactly_one_place(ends):
    policy = engine_policy(StubBackend(metrics(running=8, waiting=3)))
    first, second, third = req("x1"), req("x2"), req("x3")
    assert decide(policy, first).admit
    assert decide(policy, second) == QUEUE_FULL

    for step in ends.split("_then_"):
        getattr(policy, f"on_{step}" if step == "first_token" else step)(first)

    assert policy.pending == 0
    assert decide(policy, second).admit
    assert decide(policy, third) == QUEUE_FULL


def test_ending_a_request_that_was_never_admitted_gives_back_nothing():
    policy = engine_policy(StubBackend(metrics(running=8, waiting=3)))
    admitted, rejected = req("y1"), req("y2")
    assert decide(policy, admitted).admit
    assert not decide(policy, rejected).admit

    policy.on_first_token(rejected)
    policy.release(rejected)

    assert policy.pending == 1


def test_equal_requests_are_counted_apart():
    policy = engine_policy(StubBackend(IDLE))
    one, two = req("same"), req("same")
    assert one == two
    assert decide(policy, one).admit and decide(policy, two).admit

    policy.release(one)
    policy.release(one)

    assert policy.pending == 1


@pytest.mark.parametrize(
    "engine",
    [
        metrics(running=0, waiting=0),
        metrics(running=8, waiting=0),
        metrics(running=8, waiting=3),
        metrics(running=8, waiting=MAX_WAITING),
        metrics(running=5, waiting=3, kv=0.5),
        metrics(running=8, waiting=1, kv=MAX_KV),
        None,
    ],
)
def test_one_request_at_a_time_decides_as_the_engine_metrics_alone(engine):
    """With each first token before the next decision, pending is 0 at every decision."""
    policy = engine_policy(StubBackend(engine))
    for i in range(3):
        request = req(f"one-{i}")
        decision = decide(policy, request)
        if engine is None:
            assert decision.reason == "engine_metrics_unavailable"
        elif engine.num_requests_waiting >= MAX_WAITING:
            assert decision == QUEUE_FULL
        elif engine.kv_cache_usage >= MAX_KV:
            assert decision.reason == "kv_cache_full"
        else:
            assert decision == Decision(admit=True)
        policy.on_first_token(request)
        assert policy.pending == 0


@pytest.mark.parametrize("name", ["off", "token_budget"])
def test_on_first_token_changes_nothing_in_the_other_policies(name):
    # budget_policy: a budget of 100 tokens and 3 at once, so the fourth is refused.
    policy = OffPolicy() if name == "off" else budget_policy()
    requests = [sized(30, f"f{i}") for i in range(5)]
    decisions = []
    for request in requests:
        decisions.append(decide(policy, request))
        before = (policy.inflight_tokens, getattr(policy, "inflight_count", 0))
        policy.on_first_token(request)
        assert (policy.inflight_tokens, getattr(policy, "inflight_count", 0)) == before
    expected = [True] * 5 if isinstance(policy, OffPolicy) else [True, True, True, False, False]
    assert [d.admit for d in decisions] == expected


# --- the protocol and inflight_tokens ---


def _policies():
    return [
        OffPolicy(),
        engine_policy(StubBackend(metrics())),
        TokenBudgetPolicy(10_000, 8, VirtualClock(start=0.0), RETRY_AFTER),
    ]


POLICY_IDS = ["off", "engine_metrics", "token_budget"]


@pytest.mark.parametrize("policy", _policies(), ids=POLICY_IDS)
def test_policies_satisfy_the_protocol(policy):
    typed: AdmissionPolicy = policy
    assert isinstance(typed, AdmissionPolicy)
    assert inspect.iscoroutinefunction(type(policy).decide)


@pytest.mark.parametrize("policy", _policies(), ids=POLICY_IDS)
def test_inflight_tokens_is_zero_after_every_admitted_request_is_released(policy):
    assert policy.inflight_tokens == 0
    requests = [req(f"r{i}", prompt="日本語" * i, max_tokens=10 * (i + 1)) for i in range(5)]

    async def main():
        admitted = [r for r in requests if (await policy.decide(r)).admit]
        for r in admitted:
            policy.release(r)
        return admitted

    admitted = asyncio.run(main())
    assert len(admitted) == len(requests)
    assert policy.inflight_tokens == 0


# --- TokenBudgetPolicy ---

BUDGET = 100
CONCURRENCY = 3
FACTOR = 0.5
COOLDOWN = 10.0


def sized(tokens, request_id="t"):
    """A request whose estimate_tokens is exactly `tokens`: empty prompt, all max_tokens."""
    request = req(request_id, prompt="", max_tokens=tokens)
    assert estimate_tokens(request) == tokens
    return request


def budget_policy(clock=None, budget=BUDGET, concurrency=CONCURRENCY, **kwargs):
    return TokenBudgetPolicy(
        budget,
        concurrency,
        clock or VirtualClock(start=0.0),
        RETRY_AFTER,
        **({"throttle_factor": FACTOR, "throttle_cooldown_s": COOLDOWN} | kwargs),
    )


def rejected(reason):
    return Decision(admit=False, status=503, reason=reason, retry_after_s=RETRY_AFTER)


def test_token_budget_admits_a_request_that_fits_below_max_concurrency():
    policy = budget_policy()
    assert decide(policy, sized(30, "a")).admit is True
    request = req("b", prompt="サンプルの質問です", max_tokens=20)
    assert policy.inflight_tokens + estimate_tokens(request) < BUDGET

    assert decide(policy, request) == Decision(admit=True)
    assert policy.inflight_tokens == 30 + estimate_tokens(request)
    assert policy.inflight_count == 2


def test_token_budget_admits_a_request_that_exactly_fills_the_budget():
    policy = budget_policy()
    assert decide(policy, sized(60, "a")).admit is True
    assert decide(policy, sized(40, "b")) == Decision(admit=True)
    assert policy.inflight_tokens == BUDGET


def test_token_budget_rejects_when_the_request_does_not_fit_the_budget():
    policy = budget_policy()
    assert decide(policy, sized(60, "a")).admit is True

    decision = decide(policy, sized(41, "b"))

    assert decision.admit is False
    assert decision.status == 503
    assert decision.retry_after_s == RETRY_AFTER
    assert decision == rejected("token_budget_full")
    assert policy.inflight_tokens == 60
    assert policy.inflight_count == 1


def test_token_budget_rejects_at_max_concurrency_with_tokens_to_spare():
    policy = budget_policy()
    for i in range(CONCURRENCY):
        assert decide(policy, sized(1, f"a{i}")).admit is True
    assert policy.inflight_tokens + 1 <= BUDGET

    decision = decide(policy, sized(1, "b"))

    assert decision.admit is False
    assert decision.status == 503
    assert decision == rejected("concurrency_full")


def test_token_budget_admits_a_rejected_request_after_a_release():
    policy = budget_policy()
    first = req("a", prompt="hello world", max_tokens=57)
    assert estimate_tokens(first) == 60
    assert decide(policy, first).admit is True
    waiting = sized(50, "b")
    assert decide(policy, waiting) == rejected("token_budget_full")

    before = policy.inflight_tokens
    policy.release(first)
    assert before - policy.inflight_tokens == estimate_tokens(first)
    assert policy.inflight_count == 0

    assert decide(policy, waiting) == Decision(admit=True)
    assert policy.inflight_tokens == 50


def test_token_budget_check_order():
    policy = budget_policy(concurrency=1)
    assert decide(policy, sized(90, "a")).admit is True
    # Concurrency is full and the token budget has no room, but the request could
    # never fit at all, so that is what is reported.
    assert decide(policy, sized(BUDGET + 1, "huge")) == rejected("request_exceeds_budget")
    # Concurrency full wins over a request that doesn't fit right now.
    assert decide(policy, sized(20, "b")) == rejected("concurrency_full")

    roomy = budget_policy(concurrency=2)
    assert decide(roomy, sized(90, "a")).admit is True
    assert decide(roomy, sized(20, "b")) == rejected("token_budget_full")


def test_token_budget_double_release_raises():
    policy = budget_policy()
    request = sized(10, "a")
    assert decide(policy, request).admit is True
    policy.release(request)

    with pytest.raises(ValueError):
        policy.release(request)
    assert policy.inflight_tokens == 0
    assert policy.inflight_count == 0


def test_token_budget_double_release_of_a_zero_cost_request_raises():
    # An empty prompt with max_tokens=0 costs 0 tokens, so only the in-flight count
    # can catch its double release.
    policy = budget_policy()
    request = req(prompt="", max_tokens=0)
    assert decide(policy, request).admit is True
    assert policy.inflight_count == 1
    policy.release(request)

    with pytest.raises(ValueError):
        policy.release(request)
    assert policy.inflight_tokens == 0
    assert policy.inflight_count == 0


def test_token_budget_release_larger_than_inflight_tokens_raises():
    policy = budget_policy()
    assert decide(policy, sized(10, "a")).admit is True

    with pytest.raises(ValueError):
        policy.release(sized(11, "never-admitted"))
    assert policy.inflight_tokens == 10
    assert policy.inflight_count == 1


def test_on_throttled_shrinks_the_budget_until_the_cooldown_elapses():
    clock = VirtualClock(start=0.0)
    policy = budget_policy(clock)
    assert policy.effective_budget_tokens == BUDGET

    policy.on_throttled()
    assert policy.effective_budget_tokens == BUDGET * FACTOR

    clock.advance(COOLDOWN - 0.5)
    assert policy.effective_budget_tokens == BUDGET * FACTOR

    clock.advance(0.5)
    assert clock.now() == COOLDOWN
    assert policy.effective_budget_tokens == BUDGET


def test_throttled_budget_rejects_during_cooldown_and_admits_after():
    clock = VirtualClock(start=0.0)
    policy = budget_policy(clock)
    request = sized(70, "a")
    assert estimate_tokens(request) <= BUDGET
    assert estimate_tokens(request) > BUDGET * FACTOR

    policy.on_throttled()
    assert decide(policy, request) == rejected("token_budget_full")
    clock.advance(COOLDOWN - 0.5)
    assert decide(policy, request) == rejected("token_budget_full")
    assert policy.inflight_tokens == 0

    clock.advance(0.5)
    assert decide(policy, request) == Decision(admit=True)
    assert policy.inflight_tokens == 70


def test_throttling_keeps_admitted_work_in_flight():
    clock = VirtualClock(start=0.0)
    policy = budget_policy(clock)
    held = sized(80, "a")
    assert decide(policy, held).admit is True

    policy.on_throttled()
    assert policy.inflight_tokens == 80
    assert policy.inflight_count == 1
    assert decide(policy, sized(1, "b")) == rejected("token_budget_full")

    policy.release(held)
    assert decide(policy, sized(50, "c")) == Decision(admit=True)


def test_request_exceeds_budget_is_judged_against_the_configured_budget_while_throttled():
    policy = budget_policy()
    policy.on_throttled()
    # Over the throttled budget but within the configured one: it will fit later.
    assert decide(policy, sized(BUDGET, "a")) == rejected("token_budget_full")
    assert decide(policy, sized(BUDGET + 1, "b")) == rejected("request_exceeds_budget")


def test_repeated_on_throttled_restarts_the_cooldown_without_compounding():
    clock = VirtualClock(start=0.0)
    policy = budget_policy(clock)

    policy.on_throttled()
    clock.advance(6.0)
    policy.on_throttled()
    assert policy.effective_budget_tokens == BUDGET * FACTOR

    # The first cooldown would have ended at 10. The second ends at 16.
    clock.advance(COOLDOWN - 6.0)
    assert policy.effective_budget_tokens == BUDGET * FACTOR
    clock.advance(5.5)
    assert policy.effective_budget_tokens == BUDGET * FACTOR
    clock.advance(0.5)
    assert clock.now() == 16.0
    assert policy.effective_budget_tokens == BUDGET


@pytest.mark.parametrize(
    "budget, factor, expected",
    [(100, 0.5, 50), (7, 0.5, 3), (1, 0.5, 1), (3, 0.1, 1), (64, 1.0, 64)],
)
def test_throttled_budget_is_floored_and_at_least_one(budget, factor, expected):
    policy = budget_policy(budget=budget, throttle_factor=factor)
    policy.on_throttled()
    assert policy.effective_budget_tokens == expected


def test_zero_cooldown_restores_the_budget_at_once():
    policy = budget_policy(throttle_cooldown_s=0)
    policy.on_throttled()
    assert policy.effective_budget_tokens == BUDGET


@pytest.mark.parametrize(
    "kwargs",
    [
        {"budget": 0},
        {"concurrency": 0},
        {"throttle_factor": 0.0},
        {"throttle_factor": -0.5},
        {"throttle_factor": 1.5},
        {"throttle_cooldown_s": -1},
    ],
)
def test_token_budget_rejects_bad_config(kwargs):
    with pytest.raises(ValueError):
        budget_policy(**kwargs)


def test_token_budget_rejects_negative_retry_after():
    with pytest.raises(ValueError):
        TokenBudgetPolicy(BUDGET, CONCURRENCY, VirtualClock(start=0.0), retry_after_s=-1)


def test_token_budget_defaults():
    policy = TokenBudgetPolicy(BUDGET, CONCURRENCY, VirtualClock(start=0.0), retry_after_s=0)
    assert policy.throttle_factor == 0.5
    assert policy.throttle_cooldown_s == 10
    assert policy.inflight_tokens == 0
    assert policy.inflight_count == 0


# --- policy_from_settings ---


@pytest.fixture
def settings_env(monkeypatch):
    for name in list(os.environ):
        if name.startswith("LAB_"):
            monkeypatch.delenv(name)

    def load(**env):
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        return load_settings(ServingSettings)

    return load


@pytest.mark.parametrize(
    "value, expected",
    [
        ("token_budget", TokenBudgetPolicy),
        ("off", OffPolicy),
        ("engine_metrics", EngineMetricsPolicy),
    ],
)
def test_policy_from_settings_picks_the_configured_policy(settings_env, value, expected):
    settings = settings_env(LAB_ADMISSION_POLICY=value)
    backend = fake_backend()
    assert backend.capabilities.engine_metrics is True

    policy = policy_from_settings(settings, backend, VirtualClock(start=0.0))

    assert type(policy) is expected


def test_policy_from_settings_passes_token_budget_settings_through(settings_env):
    settings = settings_env(
        LAB_ADMISSION_POLICY="token_budget",
        LAB_TOKEN_BUDGET_TOKENS="500",
        LAB_TOKEN_BUDGET_CONCURRENCY="2",
        LAB_ADMISSION_RETRY_AFTER_S="7",
    )
    clock = VirtualClock(start=0.0)

    policy = policy_from_settings(settings, fake_backend(), clock)

    assert isinstance(policy, TokenBudgetPolicy)
    assert policy.budget_tokens == 500
    assert policy.max_concurrency == 2
    assert policy.throttle_factor == 0.5
    assert policy.throttle_cooldown_s == 10
    assert decide(policy, sized(501, "a")).retry_after_s == 7
    # The injected clock drives the cooldown.
    policy.on_throttled()
    assert policy.effective_budget_tokens == 250
    clock.advance(10)
    assert policy.effective_budget_tokens == 500


def test_policy_from_settings_passes_engine_metrics_settings_through(settings_env):
    settings = settings_env(
        LAB_ADMISSION_POLICY="engine_metrics",
        LAB_ADMISSION_MAX_WAITING="2",
        LAB_ADMISSION_RETRY_AFTER_S="7",
    )
    backend = fake_backend()
    policy = policy_from_settings(settings, backend, VirtualClock(start=0.0))

    fill_queue(backend, waiting=1)
    assert decide(policy).admit is True
    backend.sim.add("one-more", prompt_tokens=0, max_tokens=8)
    assert decide(policy) == Decision(
        admit=False, status=503, reason="engine_queue_full", retry_after_s=7
    )


@pytest.mark.parametrize(("env", "admitted"), [({}, 12), ({"LAB_ENGINE_MAX_NUM_SEQS": "16"}, 20)])
def test_policy_from_settings_admits_what_the_engine_runs_plus_the_waiting_limit(
    settings_env, env, admitted
):
    settings = settings_env(LAB_ADMISSION_POLICY="engine_metrics", **env)
    backend = GatedBackend(IDLE, count=64)
    backend.name = "stub"
    backend.capabilities = fake_backend().capabilities
    policy = policy_from_settings(settings, backend, VirtualClock(start=0.0))

    decisions = decide_together(policy, burst(64))

    assert [d.admit for d in decisions].count(True) == admitted


def test_policy_from_settings_refuses_engine_metrics_without_backend_support(settings_env):
    settings = settings_env(LAB_ADMISSION_POLICY="engine_metrics")
    backend = fake_backend()
    backend.capabilities = dataclasses.replace(backend.capabilities, engine_metrics=False)

    with pytest.raises(SettingsError) as raised:
        policy_from_settings(settings, backend, VirtualClock(start=0.0))

    message = str(raised.value)
    assert "LAB_ADMISSION_POLICY" in message
    assert "LAB_INFERENCE_BACKEND" in message
    assert backend.name in message


@pytest.mark.parametrize("value", ["token_budget", "off"])
def test_policy_from_settings_needs_no_engine_metrics_for_other_policies(settings_env, value):
    settings = settings_env(LAB_ADMISSION_POLICY=value)
    backend = fake_backend()
    backend.capabilities = dataclasses.replace(backend.capabilities, engine_metrics=False)

    policy = policy_from_settings(settings, backend, VirtualClock(start=0.0))

    assert isinstance(policy, AdmissionPolicy)
