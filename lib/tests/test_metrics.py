import pytest
from labkit.metrics import ALLOWED_LABELS, counter, gauge, histogram, render
from prometheus_client import CollectorRegistry


def test_allowed_labels_are_the_bounded_set():
    assert ALLOWED_LABELS == frozenset({"service", "backend", "priority", "decision", "status"})


def test_counter_rejects_name_without_lab_prefix():
    with pytest.raises(ValueError, match="lab_"):
        counter("requests_total", "Requests.", registry=CollectorRegistry())


def test_counter_rejects_name_without_total_suffix():
    with pytest.raises(ValueError, match="_total"):
        counter("lab_requests", "Requests.", registry=CollectorRegistry())


def test_histogram_rejects_name_without_lab_prefix():
    with pytest.raises(ValueError, match="lab_"):
        histogram("latency_seconds", "Latency.", registry=CollectorRegistry())


@pytest.mark.parametrize("name", ["lab_latency", "lab_latency_ms", "lab_latency_total"])
def test_histogram_rejects_name_without_seconds_or_tokens_suffix(name):
    with pytest.raises(ValueError, match="_seconds"):
        histogram(name, "Latency.", registry=CollectorRegistry())


def test_counter_rejects_label_outside_allowed_labels():
    with pytest.raises(ValueError, match="request_id"):
        counter(
            "lab_requests_total",
            "Requests.",
            labels=("service", "request_id"),
            registry=CollectorRegistry(),
        )


def test_histogram_rejects_label_outside_allowed_labels():
    with pytest.raises(ValueError, match="request_id"):
        histogram(
            "lab_latency_seconds",
            "Latency.",
            labels=("request_id",),
            registry=CollectorRegistry(),
        )


def test_rejected_metric_is_not_registered():
    registry = CollectorRegistry()
    with pytest.raises(ValueError):
        counter("lab_requests_total", "Requests.", labels=("request_id",), registry=registry)

    counter("lab_requests_total", "Requests.", labels=("service",), registry=registry)


def test_valid_counter_renders_name_and_label():
    registry = CollectorRegistry()
    requests = counter("lab_requests_total", "Requests.", labels=("service",), registry=registry)

    requests.labels(service="gateway").inc()

    text = render(registry).decode()
    assert isinstance(render(registry), bytes)
    assert 'lab_requests_total{service="gateway"} 1.0' in text


def test_valid_histogram_renders_bucket_count_and_sum():
    registry = CollectorRegistry()
    latency = histogram("lab_latency_seconds", "Latency.", registry=registry)

    latency.observe(0.2)

    text = render(registry).decode()
    assert "lab_latency_seconds_bucket{" in text
    assert "lab_latency_seconds_count 1.0" in text
    assert "lab_latency_seconds_sum 0.2" in text


def test_histogram_accepts_tokens_suffix_and_custom_buckets():
    registry = CollectorRegistry()
    tokens = histogram(
        "lab_prompt_tokens",
        "Prompt tokens.",
        labels=("backend",),
        buckets=(10, 100, 1000),
        registry=registry,
    )

    tokens.labels(backend="fake").observe(50)

    text = render(registry).decode()
    assert 'lab_prompt_tokens_bucket{backend="fake",le="100.0"} 1.0' in text
    assert 'lab_prompt_tokens_bucket{backend="fake",le="10.0"} 0.0' in text


def test_valid_gauge_renders_through_render():
    registry = CollectorRegistry()
    inflight = gauge("lab_inflight_tokens", "In-flight tokens.", registry=registry)

    inflight.set(0)

    text = render(registry).decode()
    assert "# TYPE lab_inflight_tokens gauge" in text
    assert "lab_inflight_tokens 0.0" in text


def test_gauge_set_inc_and_dec_change_rendered_value():
    registry = CollectorRegistry()
    running = gauge(
        "lab_running_requests", "Running requests.", labels=("backend",), registry=registry
    )
    child = running.labels(backend="fake")

    child.set(5)
    assert 'lab_running_requests{backend="fake"} 5.0' in render(registry).decode()

    child.inc()
    child.inc(2)
    assert 'lab_running_requests{backend="fake"} 8.0' in render(registry).decode()

    child.dec(3)
    assert 'lab_running_requests{backend="fake"} 5.0' in render(registry).decode()


@pytest.mark.parametrize(
    "name",
    [
        "lab_inflight_tokens",
        "lab_running_requests",
        "lab_queue_wait_seconds",
        "lab_cache_hit_ratio",
        "lab_ready_replicas",
    ],
)
def test_gauge_accepts_each_allowed_suffix(name):
    registry = CollectorRegistry()
    gauge(name, "Gauge.", registry=registry).set(1)

    assert f"{name} 1.0" in render(registry).decode()


def test_gauge_rejects_name_without_lab_prefix():
    with pytest.raises(ValueError, match="lab_"):
        gauge("inflight_tokens", "In-flight tokens.", registry=CollectorRegistry())


def test_gauge_rejects_name_ending_in_total():
    with pytest.raises(ValueError, match="must not end in '_total'"):
        gauge("lab_requests_total", "Requests.", registry=CollectorRegistry())


@pytest.mark.parametrize("name", ["lab_inflight", "lab_queue_depth", "lab_latency_ms"])
def test_gauge_rejects_name_without_allowed_suffix(name):
    with pytest.raises(ValueError, match="_replicas"):
        gauge(name, "Gauge.", registry=CollectorRegistry())


def test_gauge_rejects_label_outside_allowed_labels():
    with pytest.raises(ValueError, match="request_id"):
        gauge(
            "lab_inflight_tokens",
            "In-flight tokens.",
            labels=("service", "request_id"),
            registry=CollectorRegistry(),
        )
