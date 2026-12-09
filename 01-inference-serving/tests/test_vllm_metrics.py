from pathlib import Path

import pytest
from lab_serving.backends.base import EngineMetrics
from lab_serving.backends.vllm_metrics import MetricsParseError, parse_engine_metrics
from lab_serving.sim.engine import EngineSim, SimConfig, SimSnapshot
from lab_serving.sim.metrics import render_vllm_metrics

FIXTURES = Path(__file__).parent / "fixtures"

HISTOGRAM = """\
# HELP vllm:num_requests_waiting_time_seconds Histogram of time spent waiting.
# TYPE vllm:num_requests_waiting_time_seconds histogram
vllm:num_requests_waiting_time_seconds_bucket{le="0.5",model_name="m"} 30.0
vllm:num_requests_waiting_time_seconds_bucket{le="+Inf",model_name="m"} 41.0
vllm:num_requests_waiting_time_seconds_count{model_name="m"} 41.0
vllm:num_requests_waiting_time_seconds_sum{model_name="m"} 9.5
"""


def _gauge(name: str, *samples: tuple[str, float]) -> str:
    lines = [f"# HELP {name} test", f"# TYPE {name} gauge"]
    lines += [f"{name}{{{labels}}} {value}" for labels, value in samples]
    return "\n".join(lines) + "\n"


def _counter(name: str, *samples: tuple[str, float]) -> str:
    lines = [f"# HELP {name} test", f"# TYPE {name} counter"]
    lines += [f"{name}{{{labels}}} {value}" for labels, value in samples]
    return "\n".join(lines) + "\n"


M = 'model_name="m"'
RUNNING = _gauge("vllm:num_requests_running", (M, 3.0))
WAITING = _gauge("vllm:num_requests_waiting", (M, 6.0))
KV = _gauge("vllm:kv_cache_usage_perc", (M, 0.25))
PREEMPTIONS = _counter("vllm:num_preemptions_total", (M, 4.0))


def test_parses_current_fixture_reading_kv_cache_usage_perc():
    text = (FIXTURES / "vllm_metrics_current.txt").read_text()
    assert "vllm:gpu_cache_usage_perc" not in text
    assert parse_engine_metrics(text) == EngineMetrics(
        num_requests_running=5,
        num_requests_waiting=2,
        kv_cache_usage=0.4375,
        num_preemptions=7,
    )


def test_parses_legacy_fixture_reading_gpu_cache_usage_perc():
    text = (FIXTURES / "vllm_metrics_legacy.txt").read_text()
    assert "vllm:kv_cache_usage_perc" not in text
    assert parse_engine_metrics(text) == EngineMetrics(
        num_requests_running=9,
        num_requests_waiting=4,
        kv_cache_usage=0.8125,
        num_preemptions=12,
    )


@pytest.mark.parametrize("legacy_first", [True, False])
def test_kv_cache_usage_perc_wins_when_both_names_are_present(legacy_first):
    legacy = _gauge("vllm:gpu_cache_usage_perc", (M, 0.9))
    kv_parts = [legacy, KV] if legacy_first else [KV, legacy]
    metrics = parse_engine_metrics(RUNNING + WAITING + "".join(kv_parts) + PREEMPTIONS)
    assert metrics.kv_cache_usage == 0.25


def test_sums_running_and_waiting_across_label_sets():
    text = (
        _gauge(
            "vllm:num_requests_running",
            ('engine="0",model_name="m"', 2.0),
            ('engine="1",model_name="m"', 5.0),
        )
        + _gauge(
            "vllm:num_requests_waiting",
            ('engine="0",model_name="m"', 1.0),
            ('engine="1",model_name="m"', 3.0),
            ('engine="2",model_name="m"', 4.0),
        )
        + _gauge(
            "vllm:kv_cache_usage_perc",
            ('engine="0",model_name="m"', 0.2),
            ('engine="1",model_name="m"', 0.7),
        )
        + _counter(
            "vllm:num_preemptions_total",
            ('engine="0",model_name="m"', 1.0),
            ('engine="1",model_name="m"', 2.0),
        )
    )
    assert parse_engine_metrics(text) == EngineMetrics(
        num_requests_running=7,
        num_requests_waiting=8,
        kv_cache_usage=0.7,
        num_preemptions=3,
    )


def test_missing_waiting_raises():
    with pytest.raises(MetricsParseError, match="vllm:num_requests_waiting"):
        parse_engine_metrics(RUNNING + KV + PREEMPTIONS)


def test_waiting_histogram_does_not_stand_in_for_the_waiting_gauge():
    with pytest.raises(MetricsParseError, match="vllm:num_requests_waiting"):
        parse_engine_metrics(RUNNING + HISTOGRAM + KV + PREEMPTIONS)


def test_missing_running_raises():
    with pytest.raises(MetricsParseError, match="vllm:num_requests_running"):
        parse_engine_metrics(WAITING + KV + PREEMPTIONS)


def test_missing_both_kv_names_raises():
    with pytest.raises(MetricsParseError, match="vllm:kv_cache_usage_perc"):
        parse_engine_metrics(RUNNING + WAITING + PREEMPTIONS)


def test_malformed_text_raises_metrics_parse_error():
    with pytest.raises(MetricsParseError):
        parse_engine_metrics(RUNNING + WAITING + KV + "vllm:num_preemptions_total{ not a sample\n")


def test_missing_preemptions_reads_as_zero():
    metrics = parse_engine_metrics(RUNNING + WAITING + KV)
    assert metrics == EngineMetrics(
        num_requests_running=3, num_requests_waiting=6, kv_cache_usage=0.25, num_preemptions=0
    )


def test_ignores_unrelated_families_including_histograms():
    process = (
        "# HELP process_cpu_seconds_total CPU time.\n"
        "# TYPE process_cpu_seconds_total counter\n"
        "process_cpu_seconds_total 12.5\n"
    )
    text = (
        HISTOGRAM
        + process
        + RUNNING
        + _gauge("vllm:num_requests_swapped", (M, 99.0))
        + WAITING
        + _gauge("vllm:cpu_cache_usage_perc", (M, 0.99))
        + KV
        + HISTOGRAM.replace("waiting_time", "queue_time")
        + PREEMPTIONS
    )
    assert parse_engine_metrics(text) == EngineMetrics(
        num_requests_running=3, num_requests_waiting=6, kv_cache_usage=0.25, num_preemptions=4
    )


def test_reads_samples_without_type_lines():
    text = (
        'vllm:num_requests_running{model_name="m"} 1\n'
        'vllm:num_requests_waiting{model_name="m"} 2\n'
        'vllm:gpu_cache_usage_perc{model_name="m"} 0.5\n'
        'vllm:num_preemptions_total{model_name="m"} 3\n'
    )
    assert parse_engine_metrics(text) == EngineMetrics(1, 2, 0.5, 3)


def test_render_uses_kv_cache_usage_perc_by_default():
    text = render_vllm_metrics(SimSnapshot(1, 2, 3, 8, 4))
    assert "vllm:kv_cache_usage_perc{" in text
    assert "vllm:gpu_cache_usage_perc" not in text
    assert "# TYPE vllm:kv_cache_usage_perc gauge" in text
    assert "# TYPE vllm:num_requests_running gauge" in text
    assert "# TYPE vllm:num_requests_waiting gauge" in text
    assert "# TYPE vllm:num_preemptions_total counter" in text
    assert 'model_name="sim"' in text


def test_render_legacy_uses_gpu_cache_usage_perc_instead():
    text = render_vllm_metrics(SimSnapshot(1, 2, 3, 8, 4), legacy=True)
    assert "vllm:gpu_cache_usage_perc{" in text
    assert "# TYPE vllm:gpu_cache_usage_perc gauge" in text
    assert "vllm:kv_cache_usage_perc" not in text


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize(
    "snapshot",
    [
        SimSnapshot(running=3, waiting=5, used_blocks=3, total_blocks=7, num_preemptions_total=2),
        SimSnapshot(running=0, waiting=0, used_blocks=0, total_blocks=64, num_preemptions_total=0),
        SimSnapshot(running=4, waiting=9, used_blocks=64, total_blocks=64, num_preemptions_total=9),
        SimSnapshot(running=0, waiting=1, used_blocks=0, total_blocks=0, num_preemptions_total=0),
    ],
)
def test_rendered_snapshot_parses_back_to_matching_metrics(snapshot, legacy):
    metrics = parse_engine_metrics(render_vllm_metrics(snapshot, legacy=legacy))
    usage = snapshot.used_blocks / snapshot.total_blocks if snapshot.total_blocks else 0.0
    assert metrics == EngineMetrics(
        num_requests_running=snapshot.running,
        num_requests_waiting=snapshot.waiting,
        kv_cache_usage=usage,
        num_preemptions=snapshot.num_preemptions_total,
    )


@pytest.mark.parametrize("legacy", [False, True])
def test_live_engine_sim_state_round_trips_every_step(legacy):
    sim = EngineSim(SimConfig(kv_bytes_per_token=1, kv_budget_bytes=16, block_size=4))
    for i in range(3):
        sim.add(f"s{i}", prompt_tokens=4, max_tokens=8)
    snapshots = [sim.snapshot()]
    for _ in range(100):
        sim.step()
        snapshots.append(sim.snapshot())
        if snapshots[-1].running == 0 and snapshots[-1].waiting == 0:
            break
    assert any(s.num_preemptions_total > 0 for s in snapshots)
    assert any(0 < s.used_blocks < s.total_blocks for s in snapshots)
    for snap in snapshots:
        metrics = parse_engine_metrics(render_vllm_metrics(snap, legacy=legacy))
        assert metrics == EngineMetrics(
            num_requests_running=snap.running,
            num_requests_waiting=snap.waiting,
            kv_cache_usage=snap.used_blocks / snap.total_blocks,
            num_preemptions=snap.num_preemptions_total,
        )


def test_model_name_label_is_escaped_and_still_parses():
    snap = SimSnapshot(running=2, waiting=1, used_blocks=1, total_blocks=4, num_preemptions_total=0)
    text = render_vllm_metrics(snap, model_name='lab "x"\\y')
    assert 'model_name="lab \\"x\\"\\\\y"' in text
    assert parse_engine_metrics(text) == EngineMetrics(2, 1, 0.25, 0)
