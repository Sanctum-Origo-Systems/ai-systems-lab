import io
import json
from pathlib import Path

import pytest
from lab_serving.autoscaler.policy import ScalePolicy
from lab_serving.bench.replay import (
    SIGNALS,
    ReplayDecision,
    TraceRow,
    default_policy,
    lead_time_s,
    load_trace,
    main,
    parse_trace,
    replay,
)

BURST = Path(__file__).resolve().parents[1] / "bench" / "traces" / "burst.jsonl"


def make_policy(clock):
    return ScalePolicy(
        target_backlog_per_replica=4,
        kv_high=0.8,
        kv_low=0.3,
        max_replicas=10,
        scale_down_cooldown_s=60,
        clock=clock,
        min_replicas=1,
    )


def row(t, queue_depth=0, waiting=0, kv=0.0, demand=1):
    return TraceRow(
        t=t,
        queue_depth=queue_depth,
        waiting=waiting,
        kv_cache_usage=kv,
        demand_replicas=demand,
    )


# Queue depth rises at t=10, KV crosses kv_high at t=20, demand exceeds 1 replica at t=20.
QUEUE_LEADS_KV = [
    row(0, queue_depth=0, waiting=0, kv=0.1, demand=1),
    row(10, queue_depth=6, waiting=0, kv=0.5, demand=1),
    row(20, queue_depth=12, waiting=0, kv=0.9, demand=2),
    row(30, queue_depth=12, waiting=0, kv=0.95, demand=3),
]


def changes(decisions):
    return [(d.t, d.previous, d.desired) for d in decisions]


# Replay


def test_queue_depth_replay_gives_the_hand_computed_decisions():
    decisions = replay(QUEUE_LEADS_KV, make_policy, "queue_depth")
    # t=10: 6 / 1 > 4 -> ceil(6 / 4) = 2. t=20: 12 / 2 > 4 -> 3. t=30: 12 / 3 = 4 holds.
    assert changes(decisions) == [(10, 1, 2), (20, 2, 3)]
    assert all(d.reason.startswith("scale up: backlog") for d in decisions)


def test_kv_replay_gives_the_hand_computed_decisions():
    decisions = replay(QUEUE_LEADS_KV, make_policy, "kv")
    # kv 0.9 and 0.95 are above kv_high 0.8; each adds one replica.
    assert changes(decisions) == [(20, 1, 2), (30, 2, 3)]
    assert all("kv_cache_usage" in d.reason for d in decisions)


def test_waiting_replay_sees_only_waiting():
    trace = [
        row(0, queue_depth=50, waiting=0, kv=0.99, demand=1),
        row(10, queue_depth=50, waiting=9, kv=0.99, demand=2),
    ]
    decisions = replay(trace, make_policy, "waiting")
    assert changes(decisions) == [(10, 1, 3)]  # ceil(9 / 4); queue and KV are zeroed


def test_queue_depth_replay_ignores_waiting_and_kv():
    trace = [row(0, queue_depth=0, waiting=50, kv=0.99, demand=5)]
    assert replay(trace, make_policy, "queue_depth") == []


def test_replay_is_deterministic():
    trace = load_trace(BURST)
    for signal in SIGNALS:
        first = replay(trace, default_policy, signal)
        second = replay(trace, default_policy, signal)
        assert first == second
        assert first  # the burst moves every signal


def test_replay_starts_from_initial_replicas():
    decisions = replay(QUEUE_LEADS_KV, make_policy, "queue_depth", initial_replicas=2)
    # t=10: 6 / 2 holds. t=20: 12 / 2 > 4 -> 3.
    assert changes(decisions) == [(20, 2, 3)]


def test_replay_advances_the_clock_to_each_row_for_scale_down():
    low = dict(queue_depth=0, waiting=0, kv=0.1)
    trace = [row(100, **low), row(130, **low), row(160, **low), row(170, **low)]
    decisions = replay(trace, make_policy, "kv", initial_replicas=3)
    # Low since t=100; 60 s cooldown elapses at t=160; the next cooldown restarts there.
    assert changes(decisions) == [(160, 3, 2)]
    assert decisions[0].reason.startswith("scale down")


def test_replay_gives_each_run_a_fresh_policy_and_clock():
    clocks = []

    def factory(clock):
        clocks.append(clock)
        return make_policy(clock)

    replay(QUEUE_LEADS_KV, factory, "kv")
    replay(QUEUE_LEADS_KV, factory, "kv")
    assert len(clocks) == 2
    assert clocks[0] is not clocks[1]
    assert clocks[0].now() == 30


def test_unknown_signal_raises():
    with pytest.raises(ValueError, match="unknown signal"):
        replay(QUEUE_LEADS_KV, make_policy, "gpu_util")


def test_replay_rejects_rows_out_of_time_order():
    with pytest.raises(ValueError, match="before"):
        replay([row(10), row(5)], make_policy, "kv")


def test_empty_trace_replays_to_no_decisions():
    assert replay([], make_policy, "kv") == []


def test_no_demand_change_gives_no_scale_up():
    trace = [row(t, queue_depth=2, waiting=1, kv=0.4, demand=1) for t in range(0, 300, 10)]
    for signal in SIGNALS:
        decisions = replay(trace, make_policy, signal)
        assert not [d for d in decisions if d.is_scale_up]
        assert lead_time_s(trace, decisions) is None


# Lead time


def test_queue_depth_leads_kv():
    queue_lead = lead_time_s(QUEUE_LEADS_KV, replay(QUEUE_LEADS_KV, make_policy, "queue_depth"))
    kv_lead = lead_time_s(QUEUE_LEADS_KV, replay(QUEUE_LEADS_KV, make_policy, "kv"))
    assert queue_lead == 10  # need at t=20, scaled up at t=10
    assert kv_lead == 0  # scaled up at t=20, exactly when needed
    assert queue_lead > kv_lead


def test_lead_time_is_negative_when_scale_up_lags_need():
    trace = [row(0, demand=2), row(15, demand=2)]
    decisions = [ReplayDecision(t=15, previous=1, desired=2, reason="up")]
    assert lead_time_s(trace, decisions) == -15


def test_lead_time_ignores_scale_downs_before_the_first_scale_up():
    trace = [row(0), row(50, demand=2)]
    decisions = [
        ReplayDecision(t=10, previous=2, desired=1, reason="down"),
        ReplayDecision(t=40, previous=1, desired=2, reason="up"),
    ]
    assert lead_time_s(trace, decisions) == 10


def test_lead_time_is_none_without_a_scale_up():
    assert lead_time_s(QUEUE_LEADS_KV, []) is None


def test_lead_time_is_none_when_demand_never_exceeds_initial_replicas():
    trace = [row(0, demand=1), row(10, demand=2)]
    decisions = [ReplayDecision(t=0, previous=2, desired=3, reason="up")]
    assert lead_time_s(trace, decisions, initial_replicas=2) is None
    assert lead_time_s(trace, decisions, initial_replicas=1) == 10


# Trace parsing


def test_parse_trace_reads_jsonl_rows():
    lines = [
        json.dumps(
            {"t": 0, "queue_depth": 3, "waiting": 1, "kv_cache_usage": 0.5, "demand_replicas": 2}
        ),
        "",
    ]
    assert parse_trace(lines) == [row(0.0, queue_depth=3, waiting=1, kv=0.5, demand=2)]


def test_parse_trace_rejects_a_missing_field():
    line = json.dumps({"t": 0, "queue_depth": 3, "waiting": 1, "kv_cache_usage": 0.5})
    with pytest.raises(ValueError, match="trace line 1"):
        parse_trace([line])


def test_parse_trace_rejects_time_going_backwards():
    fields = {"queue_depth": 0, "waiting": 0, "kv_cache_usage": 0, "demand_replicas": 1}
    lines = [json.dumps({"t": 10, **fields}), json.dumps({"t": 5, **fields})]
    with pytest.raises(ValueError, match="trace line 2"):
        parse_trace(lines)


@pytest.mark.parametrize("signal", SIGNALS)
def test_burst_trace_replays_for_each_signal(signal):
    trace = load_trace(BURST)
    assert len(trace) > 10
    decisions = replay(trace, default_policy, signal)
    assert any(d.is_scale_up for d in decisions)
    assert lead_time_s(trace, decisions) is not None


def test_burst_trace_has_steady_burst_and_decline():
    demand = [r.demand_replicas for r in load_trace(BURST)]
    peak = demand.index(max(demand))
    assert demand[0] == 1 and demand[-1] == 1
    assert max(demand) > 1
    assert 0 < peak < len(demand) - 1


# CLI


def test_cli_prints_signal_lead_time_and_decision_count_per_signal():
    out = io.StringIO()
    assert main([str(BURST)], out=out) == 0
    lines = out.getvalue().splitlines()
    assert lines[0].split() == ["signal", "lead_time_s", "decisions"]
    table = {cells[0]: cells[1:] for cells in (line.split() for line in lines[1:])}
    assert list(table) == list(SIGNALS)

    trace = load_trace(BURST)
    for signal in SIGNALS:
        decisions = replay(trace, default_policy, signal)
        assert table[signal] == [f"{lead_time_s(trace, decisions):g}", str(len(decisions))]
    # Burst trace: demand exceeds 1 replica at t=120.
    assert table == {
        "queue_depth": ["20", "11"],
        "waiting": ["10", "8"],
        "kv": ["-10", "12"],
    }


@pytest.mark.parametrize("signal", SIGNALS)
def test_burst_trace_tail_lets_every_signal_return_to_one_replica(signal):
    decisions = replay(load_trace(BURST), default_policy, signal)
    assert decisions[-1].desired == 1
    assert max(d.desired for d in decisions) <= 8


def test_cli_prints_a_dash_when_there_is_no_lead_time(tmp_path):
    trace = tmp_path / "flat.jsonl"
    fields = {"queue_depth": 1, "waiting": 1, "kv_cache_usage": 0.4, "demand_replicas": 1}
    trace.write_text("".join(json.dumps({"t": t, **fields}) + "\n" for t in range(0, 50, 10)))
    out = io.StringIO()
    main([str(trace)], out=out)
    rows = [line.split() for line in out.getvalue().splitlines()[1:]]
    assert rows == [["queue_depth", "-", "0"], ["waiting", "-", "0"], ["kv", "-", "0"]]


def test_is_scale_up_only_when_desired_exceeds_previous():
    assert ReplayDecision(t=0, previous=1, desired=2, reason="up").is_scale_up
    assert not ReplayDecision(t=0, previous=2, desired=2, reason="same").is_scale_up
    assert not ReplayDecision(t=0, previous=2, desired=1, reason="down").is_scale_up
