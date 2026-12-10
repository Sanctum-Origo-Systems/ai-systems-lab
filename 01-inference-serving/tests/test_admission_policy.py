import asyncio
import inspect
import math

import pytest
from lab_serving.admission.estimate import estimate_prompt_tokens, estimate_tokens
from lab_serving.admission.policy import (
    AdmissionPolicy,
    Decision,
    EngineMetricsPolicy,
    OffPolicy,
)
from lab_serving.backends.base import EngineMetrics, GenerateRequest
from lab_serving.backends.fake import FakeBackend
from lab_serving.clock import VirtualClock
from lab_serving.sim.engine import SimConfig

# 1 byte per token and 16-token blocks: 10 blocks in all, so each block is 0.1 of the cache.
# One sequence runs at a time, so every other added sequence waits.
ONE_AT_A_TIME = SimConfig(kv_bytes_per_token=1, kv_budget_bytes=160, block_size=16, max_num_seqs=1)

MAX_WAITING = 4
MAX_KV = 0.9
RETRY_AFTER = 3


def req(request_id="r1", prompt="hello", max_tokens=8):
    return GenerateRequest(
        request_id=request_id, prompt=prompt, max_tokens=max_tokens, prompt_tokens=2
    )


def fake_backend():
    return FakeBackend(ONE_AT_A_TIME, VirtualClock(start=0.0))


def engine_policy(backend, max_waiting=MAX_WAITING, max_kv_usage=MAX_KV):
    return EngineMetricsPolicy(
        backend, max_waiting=max_waiting, max_kv_usage=max_kv_usage, retry_after_s=RETRY_AFTER
    )


class StubBackend:
    """Reports whatever engine metrics the test sets, for exact boundary values."""

    def __init__(self, metrics):
        self.metrics = metrics

    async def engine_metrics(self):
        return self.metrics


def metrics(waiting=0, kv=0.0):
    return EngineMetrics(
        num_requests_running=1, num_requests_waiting=waiting, kv_cache_usage=kv, num_preemptions=0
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


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_waiting": 0},
        {"max_kv_usage": 0.0},
        {"max_kv_usage": 1.5},
        {"retry_after_s": -1},
    ],
)
def test_engine_metrics_policy_rejects_bad_config(kwargs):
    args = {"max_waiting": MAX_WAITING, "max_kv_usage": MAX_KV, "retry_after_s": RETRY_AFTER}
    with pytest.raises(ValueError):
        EngineMetricsPolicy(StubBackend(metrics()), **(args | kwargs))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_waiting": 1},
        {"max_kv_usage": 1.0},
        {"retry_after_s": 0},
    ],
)
def test_engine_metrics_policy_accepts_edge_config(kwargs):
    # The same edges ServingSettings allows: max_waiting >= 1, 0 < max_kv_usage <= 1,
    # retry_after_s >= 0.
    args = {"max_waiting": MAX_WAITING, "max_kv_usage": MAX_KV, "retry_after_s": RETRY_AFTER}
    EngineMetricsPolicy(StubBackend(metrics()), **(args | kwargs))


# --- the protocol and inflight_tokens ---


def _policies():
    return [OffPolicy(), engine_policy(StubBackend(metrics()))]


@pytest.mark.parametrize("policy", _policies(), ids=["off", "engine_metrics"])
def test_policies_satisfy_the_protocol(policy):
    typed: AdmissionPolicy = policy
    assert isinstance(typed, AdmissionPolicy)
    assert inspect.iscoroutinefunction(type(policy).decide)


@pytest.mark.parametrize("policy", _policies(), ids=["off", "engine_metrics"])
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
