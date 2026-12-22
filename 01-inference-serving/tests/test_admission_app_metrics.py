import logging
import math

import pytest
from lab_serving.admission.app_metrics import AdmissionMetrics, log_request
from lab_serving.backends.base import BackendError, GenerateRequest
from lab_serving.backends.fake import FakeBackend
from lab_serving.clock import VirtualClock
from lab_serving.sim.engine import SimConfig
from prometheus_client import CollectorRegistry

BACKEND = "demo-backend"
LOGGER = "lab_serving.admission"
PROMPT = "zebra-prompt-text"
OUTPUT = "walrus-generated-text"

# Attributes every LogRecord has, plus those a formatter adds. The rest are extras.
STANDARD_ATTRIBUTES = set(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {
    "message",
    "asctime",
}


@pytest.fixture
def registry():
    return CollectorRegistry()


@pytest.fixture
def metrics(registry):
    return AdmissionMetrics(registry, BACKEND)


def req():
    return GenerateRequest(
        request_id="req-777",
        prompt=PROMPT,
        max_tokens=8,
        prompt_tokens=5,
        priority="batch",
        caller="caller-888",
    )


def counts(registry, name, label):
    """{label value: count} for every series of a counter."""
    return {
        sample.labels[label]: sample.value
        for family in registry.collect()
        for sample in family.samples
        if sample.name == name
    }


def observed(registry, name, backend=BACKEND):
    """(count, sum) of a histogram for one backend."""
    labels = {"backend": backend}
    return (
        registry.get_sample_value(f"{name}_count", labels),
        registry.get_sample_value(f"{name}_sum", labels),
    )


def inflight(registry):
    return registry.get_sample_value("lab_inflight_tokens")


def extras(record):
    return {k: v for k, v in vars(record).items() if k not in STANDARD_ATTRIBUTES}


def finish_stream(metrics, status, gaps, start=1_000.0):
    """Finish a request whose tokens arrive after the given gaps on a VirtualClock."""
    clock = VirtualClock(start=start)
    started_at = clock.now()
    first = last = None
    for gap in gaps:
        clock.advance(gap)
        last = clock.now()
        first = last if first is None else first
    metrics.finished(status, started_at, first, last, len(gaps))


# --- metrics ---


def test_two_registries_are_independent():
    one, two = CollectorRegistry(), CollectorRegistry()
    first = AdmissionMetrics(one, BACKEND)
    AdmissionMetrics(two, BACKEND)

    first.admitted(10)
    finish_stream(first, "ok", [0.5, 0.5])

    assert counts(one, "lab_admission_decisions_total", "decision") == {"admitted": 1}
    assert counts(two, "lab_admission_decisions_total", "decision") == {}
    assert counts(two, "lab_requests_total", "status") == {}
    assert inflight(two) == 0
    assert observed(two, "lab_ttft_seconds") == (0, 0)
    assert observed(two, "lab_tpot_seconds") == (0, 0)


def test_decisions_and_statuses_are_counted_once_per_request(registry, metrics):
    outcomes = ["ok", "ok", "ok", "cancelled", "cancelled", "error"]
    for status in outcomes:
        metrics.admitted(1)
        finish_stream(metrics, status, [0.1])
        metrics.released(1)
    for _ in range(4):
        metrics.rejected()
    metrics.failed()

    assert counts(registry, "lab_admission_decisions_total", "decision") == {
        "admitted": 6,
        "rejected": 4,
    }
    statuses = counts(registry, "lab_requests_total", "status")
    # 1 error after admission and 1 from failed().
    assert statuses == {"ok": 3, "cancelled": 2, "error": 2, "rejected_capacity": 4}
    assert sum(statuses.values()) == len(outcomes) + 4 + 1


@pytest.mark.parametrize(
    ("name", "bounds"),
    [
        ("lab_ttft_seconds", [0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60]),
        ("lab_tpot_seconds", [0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1]),
    ],
)
def test_histogram_buckets_and_label(registry, metrics, name, bounds):
    [family] = [f for f in registry.collect() if f.name == name]
    buckets = [s for s in family.samples if s.name == f"{name}_bucket"]

    assert [float(s.labels["le"]) for s in buckets] == [*bounds, math.inf]
    assert all(set(s.labels) == {"backend", "le"} for s in buckets)


def test_inflight_tokens_follow_interleaved_admits_and_releases(registry, metrics):
    seen = []
    for step, tokens in [
        (metrics.admitted, 100),
        (metrics.admitted, 30),
        (metrics.released, 100),
        (metrics.admitted, 7),
        (metrics.released, 7),
        (metrics.released, 30),
    ]:
        step(tokens)
        seen.append(inflight(registry))

    assert seen == [100, 130, 30, 37, 30, 0]


def test_only_admit_and_release_move_the_gauge(registry, metrics):
    metrics.admitted(50)

    metrics.rejected()
    metrics.failed()
    finish_stream(metrics, "ok", [0.1, 0.1])

    assert inflight(registry) == 50


def test_ttft_is_the_time_from_start_to_first_token(registry, metrics):
    finish_stream(metrics, "ok", [0.75])

    assert observed(registry, "lab_ttft_seconds") == (1, 0.75)


@pytest.mark.parametrize("status", ["ok", "cancelled", "error"])
def test_ttft_is_observed_whatever_the_status(registry, metrics, status):
    finish_stream(metrics, status, [0.25, 1.0])

    assert observed(registry, "lab_ttft_seconds") == (1, 0.25)


def test_a_first_token_at_time_zero_still_counts(registry, metrics):
    finish_stream(metrics, "ok", [0.0, 0.5], start=0.0)

    assert observed(registry, "lab_ttft_seconds") == (1, 0)
    assert observed(registry, "lab_tpot_seconds") == (1, 0.5)


def test_tpot_is_the_mean_gap_after_the_first_token(registry, metrics):
    # Offsets 2.0, 2.25, 2.5 and 3.5: (3.5 - 2.0) / 3.
    finish_stream(metrics, "ok", [2.0, 0.25, 0.25, 1.0])

    assert observed(registry, "lab_tpot_seconds") == (1, 0.5)


def test_tpot_is_observed_for_exactly_two_tokens(registry, metrics):
    finish_stream(metrics, "ok", [2.0, 0.25])

    assert observed(registry, "lab_tpot_seconds") == (1, 0.25)


@pytest.mark.parametrize(
    ("status", "gaps"),
    [("ok", []), ("ok", [0.5]), ("error", [0.5, 0.5, 0.5]), ("cancelled", [0.5, 0.5, 0.5])],
)
def test_tpot_needs_a_done_stream_with_two_tokens(registry, metrics, status, gaps):
    finish_stream(metrics, status, gaps)

    assert observed(registry, "lab_tpot_seconds") == (0, 0)


@pytest.mark.parametrize(
    ("first_token_at", "ttft"), [(None, (0, 0)), (11.0, (1, 1.0))], ids=["neither", "first-only"]
)
def test_missing_token_times_add_no_tpot(registry, metrics, first_token_at, ttft):
    metrics.finished("ok", 10.0, first_token_at, None, 5)

    assert counts(registry, "lab_requests_total", "status") == {"ok": 1}
    assert observed(registry, "lab_ttft_seconds") == ttft
    assert observed(registry, "lab_tpot_seconds") == (0, 0)


def test_labels_are_the_backend_name_and_fixed_values_only(registry):
    sim = SimConfig(kv_bytes_per_token=1, kv_budget_bytes=160, block_size=16, max_num_seqs=1)
    backend = FakeBackend(sim, VirtualClock())
    metrics = AdmissionMetrics(registry, backend.name)
    metrics.admitted(5)
    finish_stream(metrics, "ok", [0.5, 0.5])
    metrics.released(5)
    metrics.rejected()
    metrics.failed()

    assert observed(registry, "lab_ttft_seconds", backend.name) == (1, 0.5)
    assert observed(registry, "lab_tpot_seconds", backend.name) == (1, 0.5)
    pairs = {
        (label, value)
        for family in registry.collect()
        for sample in family.samples
        for label, value in sample.labels.items()
        if label != "le"
    }
    assert pairs == {
        ("decision", "admitted"),
        ("decision", "rejected"),
        ("status", "ok"),
        ("status", "error"),
        ("status", "rejected_capacity"),
        ("backend", backend.name),
    }


# --- logging ---


@pytest.fixture(autouse=True)
def capture_info(caplog):
    caplog.set_level(logging.INFO)


def test_a_finished_request_logs_one_info_record(caplog):
    log_request(req(), status="ok", backend=BACKEND, output_tokens=3)

    [record] = caplog.records
    assert (record.name, record.levelno) == (LOGGER, logging.INFO)
    assert record.getMessage() == "request finished"
    # Exact, so reason, error_type and prompt are absent.
    assert extras(record) == {
        "status": "ok",
        "backend": BACKEND,
        "priority": "batch",
        "prompt_tokens": 5,
        "output_tokens": 3,
    }


def test_a_rejection_logs_its_reason(caplog):
    log_request(req(), status="rejected_capacity", backend=BACKEND, reason="token_budget_full")

    [record] = caplog.records
    assert extras(record) == {
        "status": "rejected_capacity",
        "backend": BACKEND,
        "priority": "batch",
        "prompt_tokens": 5,
        "output_tokens": 0,
        "reason": "token_budget_full",
    }


@pytest.mark.parametrize(
    ("code", "logged"),
    [("ConnectionClosedError", "ConnectionClosedError"), (f"could not serve {PROMPT}", None)],
    ids=["identifier", "free-text"],
)
def test_a_failure_logs_an_error_code_only_if_it_is_a_short_identifier(caplog, code, logged):
    log_request(req(), status="error", backend=BACKEND, error_type="BackendError", error_code=code)

    [record] = caplog.records
    assert getattr(record, "error_code", None) == logged
    assert PROMPT not in caplog.text
    assert PROMPT not in repr(vars(record))


def test_a_failure_logs_the_exception_type_name_only(caplog):
    try:
        raise BackendError(f"could not serve {PROMPT} after {OUTPUT}")
    except BackendError as exc:
        # Logged inside the handler, where exc_info=True would pick the exception up.
        log_request(req(), status="error", backend=BACKEND, error_type=type(exc).__name__)

    [record] = caplog.records
    assert record.error_type == "BackendError"
    assert record.exc_info is None
    assert record.exc_text is None
    for text in (PROMPT, OUTPUT, "could not serve"):
        assert text not in caplog.text
        assert text not in record.getMessage()
        assert text not in repr(vars(record))


def test_the_prompt_is_not_logged_when_payload_logging_is_off(caplog):
    log_request(req(), status="ok", backend=BACKEND, output_tokens=3, log_payloads=False)

    [record] = caplog.records
    assert not hasattr(record, "prompt")
    assert PROMPT not in repr(vars(record))
    assert PROMPT not in caplog.text


def test_the_prompt_is_an_extra_when_payload_logging_is_on(caplog):
    log_request(req(), status="ok", backend=BACKEND, output_tokens=3, log_payloads=True)

    [record] = caplog.records
    assert extras(record) == {
        "status": "ok",
        "backend": BACKEND,
        "priority": "batch",
        "prompt_tokens": 5,
        "output_tokens": 3,
        "prompt": PROMPT,
    }


@pytest.mark.parametrize("log_payloads", [False, True])
def test_the_log_helper_does_not_accept_generated_text(caplog, log_payloads):
    with pytest.raises(TypeError):
        log_request(
            req(), status="ok", backend=BACKEND, output_text=OUTPUT, log_payloads=log_payloads
        )

    assert caplog.records == []
