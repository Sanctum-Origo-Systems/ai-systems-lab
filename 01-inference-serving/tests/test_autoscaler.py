import dataclasses
import inspect
import io
import json

import pytest
from lab_serving.autoscaler.actuator import DryRunActuator, ScaleActuator
from lab_serving.autoscaler.policy import ScaleDecision, ScalePolicy, Signals
from lab_serving.clock import VirtualClock

START = 1_700_000_000.0
COOLDOWN = 60.0


def make_policy(clock, **overrides):
    params = dict(
        target_backlog_per_replica=4,
        kv_high=0.8,
        kv_low=0.3,
        max_replicas=10,
        scale_down_cooldown_s=COOLDOWN,
        clock=clock,
    )
    params.update(overrides)
    return ScalePolicy(**params)


def sig(queue_depth=0, waiting=0, kv=0.0, current=1):
    return Signals(
        queue_depth=queue_depth, waiting=waiting, kv_cache_usage=kv, current_replicas=current
    )


# Scale up


def test_queue_depth_alone_drives_scale_up_to_the_target_ratio():
    policy = make_policy(VirtualClock())
    decision = policy.decide(sig(queue_depth=20, waiting=0, current=2))
    assert decision.desired == 5  # ceil(20 / 4)
    assert decision.desired > 2
    assert "backlog" in decision.reason


def test_waiting_counts_toward_backlog():
    policy = make_policy(VirtualClock())
    assert policy.decide(sig(queue_depth=5, waiting=5, current=2)).desired == 3  # ceil(10 / 4)


def test_backlog_exactly_at_target_holds():
    policy = make_policy(VirtualClock())
    decision = policy.decide(sig(queue_depth=8, current=2, kv=0.5))
    assert decision.desired == 2


def test_backlog_just_over_target_scales_up_by_one():
    policy = make_policy(VirtualClock())
    assert policy.decide(sig(queue_depth=9, current=2, kv=0.5)).desired == 3


def test_kv_above_high_with_low_backlog_scales_up_by_one():
    policy = make_policy(VirtualClock())
    decision = policy.decide(sig(queue_depth=1, current=3, kv=0.9))
    assert decision.desired == 4
    assert "kv_cache_usage" in decision.reason


def test_kv_exactly_at_high_holds():
    policy = make_policy(VirtualClock())
    assert policy.decide(sig(queue_depth=1, current=3, kv=0.8)).desired == 3


def test_backlog_and_kv_both_high_takes_the_larger_count():
    policy = make_policy(VirtualClock())
    # Backlog asks for ceil(17 / 4) = 5, KV asks for 2 + 1 = 3.
    decision = policy.decide(sig(queue_depth=17, current=2, kv=0.95))
    assert decision.desired == 5
    assert "backlog" in decision.reason
    assert "kv_cache_usage" in decision.reason


# Scale from zero


@pytest.mark.parametrize(("queue_depth", "waiting"), [(1, 0), (0, 1)])
def test_first_backlog_at_zero_replicas_asks_for_one(queue_depth, waiting):
    policy = make_policy(VirtualClock())
    decision = policy.decide(sig(queue_depth=queue_depth, waiting=waiting, current=0))
    assert decision == ScaleDecision(1, decision.reason)
    assert decision.desired == 1


def test_large_backlog_at_zero_replicas_still_asks_for_one():
    policy = make_policy(VirtualClock())
    assert policy.decide(sig(queue_depth=100, current=0)).desired == 1


def test_no_backlog_at_zero_replicas_stays_at_zero():
    policy = make_policy(VirtualClock())
    assert policy.decide(sig(current=0)).desired == 0


# Scale down


def test_low_signals_hold_until_cooldown_then_drop_exactly_one():
    clock = VirtualClock(start=START)
    policy = make_policy(clock)
    low = sig(queue_depth=1, kv=0.1, current=4)
    assert policy.decide(low).desired == 4
    clock.advance(COOLDOWN - 0.001)
    assert policy.decide(low).desired == 4
    clock.advance(0.001)
    decision = policy.decide(low)
    assert decision.desired == 3
    assert "scale down" in decision.reason


def test_cooldown_restarts_after_each_scale_down():
    clock = VirtualClock()
    policy = make_policy(clock)
    policy.decide(sig(kv=0.1, current=4))
    clock.advance(COOLDOWN)
    assert policy.decide(sig(kv=0.1, current=4)).desired == 3
    clock.advance(COOLDOWN - 1)
    assert policy.decide(sig(kv=0.1, current=3)).desired == 3
    clock.advance(1)
    assert policy.decide(sig(kv=0.1, current=3)).desired == 2


def test_kv_not_below_low_mark_blocks_scale_down():
    clock = VirtualClock()
    policy = make_policy(clock)
    policy.decide(sig(kv=0.3, current=4))
    clock.advance(COOLDOWN * 10)
    assert policy.decide(sig(kv=0.3, current=4)).desired == 4


def test_backlog_one_fewer_replica_cannot_hold_blocks_scale_down():
    clock = VirtualClock()
    policy = make_policy(clock)
    # 3 replicas at target 4 hold 12; 2 replicas hold 8. Backlog 9 must not shrink the pool.
    policy.decide(sig(queue_depth=9, kv=0.1, current=3))
    clock.advance(COOLDOWN * 10)
    assert policy.decide(sig(queue_depth=9, kv=0.1, current=3)).desired == 3


def test_backlog_one_fewer_replica_can_hold_exactly_allows_scale_down():
    clock = VirtualClock()
    policy = make_policy(clock)
    policy.decide(sig(queue_depth=8, kv=0.1, current=3))
    clock.advance(COOLDOWN)
    assert policy.decide(sig(queue_depth=8, kv=0.1, current=3)).desired == 2


def test_last_replica_needs_zero_backlog_to_scale_down():
    clock = VirtualClock()
    policy = make_policy(clock)
    policy.decide(sig(queue_depth=1, kv=0.0, current=1))
    clock.advance(COOLDOWN)
    assert policy.decide(sig(queue_depth=1, kv=0.0, current=1)).desired == 1
    policy.decide(sig(kv=0.0, current=1))
    clock.advance(COOLDOWN)
    assert policy.decide(sig(kv=0.0, current=1)).desired == 0


def test_a_signal_rising_above_its_low_mark_resets_the_cooldown():
    clock = VirtualClock()
    policy = make_policy(clock)
    policy.decide(sig(kv=0.1, current=4))
    clock.advance(COOLDOWN - 1)
    assert policy.decide(sig(kv=0.5, current=4)).desired == 4
    clock.advance(1)
    assert policy.decide(sig(kv=0.1, current=4)).desired == 4
    clock.advance(COOLDOWN - 1)
    assert policy.decide(sig(kv=0.1, current=4)).desired == 4
    clock.advance(1)
    assert policy.decide(sig(kv=0.1, current=4)).desired == 3


def test_a_scale_up_resets_the_cooldown():
    clock = VirtualClock()
    policy = make_policy(clock)
    policy.decide(sig(kv=0.1, current=4))
    clock.advance(COOLDOWN - 1)
    assert policy.decide(sig(kv=0.9, current=4)).desired == 5
    clock.advance(1)
    assert policy.decide(sig(kv=0.1, current=4)).desired == 4


def test_a_stop_at_zero_replicas_resets_the_cooldown():
    clock = VirtualClock()
    policy = make_policy(clock)
    policy.decide(sig(kv=0.1, current=2))
    clock.advance(COOLDOWN - 1)
    policy.decide(sig(current=0))
    clock.advance(1)
    assert policy.decide(sig(kv=0.1, current=2)).desired == 2


# Clamping


def test_demand_above_max_is_clamped_to_max():
    policy = make_policy(VirtualClock(), max_replicas=6)
    decision = policy.decide(sig(queue_depth=1000, current=3))
    assert decision.desired == 6
    assert "clamped" in decision.reason


def test_kv_scale_up_at_max_stays_at_max():
    policy = make_policy(VirtualClock(), max_replicas=6)
    assert policy.decide(sig(kv=0.95, current=6)).desired == 6


def test_scale_down_never_goes_below_min():
    clock = VirtualClock()
    policy = make_policy(clock, min_replicas=2)
    policy.decide(sig(current=2))
    clock.advance(COOLDOWN)
    assert policy.decide(sig(current=2)).desired == 2


def test_zero_replicas_with_min_above_zero_is_raised_to_min():
    policy = make_policy(VirtualClock(), min_replicas=2)
    assert policy.decide(sig(current=0)).desired == 2


def test_scale_from_zero_respects_min():
    policy = make_policy(VirtualClock(), min_replicas=3)
    assert policy.decide(sig(queue_depth=1, current=0)).desired == 3


def test_current_above_max_is_brought_down_to_max():
    policy = make_policy(VirtualClock(), max_replicas=4)
    assert policy.decide(sig(queue_depth=16, kv=0.5, current=8)).desired == 4


def test_min_replicas_defaults_to_zero():
    assert inspect.signature(ScalePolicy).parameters["min_replicas"].default == 0


@pytest.mark.parametrize(
    "overrides",
    [
        {"target_backlog_per_replica": 0},
        {"kv_low": 0.9, "kv_high": 0.8},
        {"kv_low": -0.1},
        {"min_replicas": 5, "max_replicas": 4},
        {"min_replicas": -1},
        {"scale_down_cooldown_s": -1},
    ],
)
def test_invalid_configuration_is_rejected(overrides):
    with pytest.raises(ValueError):
        make_policy(VirtualClock(), **overrides)


# Inputs are leading signals only


def test_signals_has_no_utilization_field():
    names = {f.name for f in dataclasses.fields(Signals)}
    assert names == {"queue_depth", "waiting", "kv_cache_usage", "current_replicas"}
    assert not any("gpu" in n or "cpu" in n or "util" in n for n in names)


def test_decide_takes_only_signals():
    params = list(inspect.signature(ScalePolicy.decide).parameters.values())
    assert [p.name for p in params] == ["self", "signals"]
    assert params[1].annotation in (Signals, "Signals")


# Dry-run actuator


def test_dry_run_actuator_writes_one_json_line_per_call():
    clock = VirtualClock(start=START)
    stream = io.StringIO()
    actuator = DryRunActuator(stream, clock=clock)
    actuator.set_desired(3, "scale up: backlog")
    clock.advance(15.0)
    actuator.set_desired(2, "scale down")

    lines = stream.getvalue().splitlines()
    assert len(lines) == 2
    assert stream.getvalue().endswith("\n")
    assert [json.loads(line) for line in lines] == [
        {"ts": START, "desired": 3, "reason": "scale up: backlog"},
        {"ts": START + 15.0, "desired": 2, "reason": "scale down"},
    ]


def test_dry_run_actuator_defaults_to_wall_clock(monkeypatch):
    import time

    monkeypatch.setattr(time, "time", lambda: 42.5)
    stream = io.StringIO()
    DryRunActuator(stream).set_desired(1, "r")
    assert json.loads(stream.getvalue()) == {"ts": 42.5, "desired": 1, "reason": "r"}


def test_dry_run_actuator_satisfies_the_protocol():
    actuator: ScaleActuator = DryRunActuator(io.StringIO())
    assert callable(actuator.set_desired)


def test_dry_run_actuator_logs_policy_decisions_end_to_end():
    clock = VirtualClock()
    policy = make_policy(clock)
    stream = io.StringIO()
    actuator = DryRunActuator(stream, clock=clock)
    decision = policy.decide(sig(queue_depth=12, current=1))
    actuator.set_desired(decision.desired, decision.reason)
    record = json.loads(stream.getvalue())
    assert record["desired"] == 3
    assert record["reason"] == decision.reason


def test_dry_run_actuator_logs_a_scale_to_zero_as_desired_0():
    stream = io.StringIO()
    DryRunActuator(stream, clock=VirtualClock(start=START)).set_desired(0, "scale down")
    assert json.loads(stream.getvalue()) == {"ts": START, "desired": 0, "reason": "scale down"}


def test_dry_run_path_makes_no_aws_or_network_calls(monkeypatch):
    import socket
    import sys

    # The dry-run path must work with no AWS SDK and no network at all.
    for name in ("boto3", "botocore"):
        monkeypatch.setitem(sys.modules, name, None)

    def no_network(*args, **kwargs):
        raise AssertionError("dry run opened a network connection")

    monkeypatch.setattr(socket, "socket", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)

    clock = VirtualClock(start=START)
    policy = make_policy(clock)
    stream = io.StringIO()
    actuator = DryRunActuator(stream, clock=clock)
    for queue_depth, current in [(12, 1), (0, 3), (0, 3)]:
        decision = policy.decide(sig(queue_depth=queue_depth, current=current))
        actuator.set_desired(decision.desired, decision.reason)
        clock.advance(COOLDOWN)
    assert [json.loads(line)["desired"] for line in stream.getvalue().splitlines()] == [3, 3, 2]


def test_policy_and_dry_run_modules_import_without_the_aws_sdk():
    import subprocess
    import sys

    code = (
        "import sys\n"
        "sys.modules['boto3'] = None\n"
        "sys.modules['botocore'] = None\n"
        "import lab_serving.autoscaler.actuator, lab_serving.autoscaler.policy\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)
