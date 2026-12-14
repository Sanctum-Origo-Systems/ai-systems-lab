import pytest
from lab_serving.bench.monitor import parse_engine, summarize_engine, summarize_gpu

PAGE = """# TYPE vllm:num_requests_running gauge
vllm:num_requests_running{engine="0"} 3.0
vllm:num_requests_running{engine="1"} 2.0
# TYPE vllm:num_requests_waiting gauge
vllm:num_requests_waiting{engine="0"} 4.0
# TYPE vllm:kv_cache_usage_perc gauge
vllm:kv_cache_usage_perc{engine="0"} 0.25
# TYPE vllm:num_preemptions counter
vllm:num_preemptions_total{engine="0"} 7.0
# TYPE vllm:prompt_tokens counter
vllm:prompt_tokens_total{engine="0"} 99.0
"""


def test_parse_engine_sums_label_sets_and_reads_missing_metrics_as_0():
    assert parse_engine(PAGE) == {
        "running": 5.0,
        "waiting": 4.0,
        "kv_usage": 0.25,
        "preemptions": 7.0,
        "prefix_query_tokens": 0.0,
        "prefix_hit_tokens": 0.0,
        "generated_tokens": 0.0,
    }


def test_gauges_are_averaged_and_counters_are_differences():
    first = parse_engine(PAGE)
    last = first | {"running": 1.0, "kv_usage": 0.75, "preemptions": 9.0, "generated_tokens": 50.0}
    summary = summarize_engine([first, last])
    assert summary["samples"] == 2
    assert (summary["running_mean"], summary["running_max"]) == (3.0, 5.0)
    assert (summary["kv_usage_mean"], summary["kv_usage_max"]) == (0.5, 0.75)
    assert (summary["preemptions"], summary["generated_tokens"]) == (2.0, 50.0)
    assert summarize_engine([]) == {}


def test_gpu_samples_are_summarized_and_unusable_lines_skipped():
    lines = [
        "400.0, 60, 2800, 10501, 100, 0x0000000000000004",
        "300.0, 70, 2600, 10501, 50, 0x0000000000000000",
        "[N/A], 70, 2600, 10501, 50, 0x0000000000000000",
        "half a li",
        "",
    ]
    assert summarize_gpu(lines) == {
        "samples": 2,
        "power_w_mean": 350.0,
        "temp_c_max": 70.0,
        "sm_mhz_min": 2600.0,
        "sm_mhz_median": 2700.0,
        "util_pct_mean": 75.0,
        "throttle": ["power_cap"],
    }
    assert summarize_gpu(["garbage"]) == {}


@pytest.mark.parametrize(
    ("bits", "names"),
    [
        ("0x1", []),  # idle is not a limit
        ("0x20", ["sw_thermal"]),
        ("0x48", ["hw_slowdown", "hw_thermal"]),
    ],
)
def test_throttle_reasons_are_named(bits, names):
    assert summarize_gpu([f"1, 2, 3, 4, 5, {bits}"])["throttle"] == names
