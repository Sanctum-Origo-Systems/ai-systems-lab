"""Read engine state from a vLLM Prometheus ``/metrics`` page.

parse_engine_metrics turns exposition text into an EngineMetrics. It matches
samples by name, so it reads a series whether or not the page carries
``# TYPE`` lines, and it ignores every other family (histograms, process and
Python runtime metrics).

- Running and waiting requests are summed over all label sets, so a server with
  several engines (an ``engine`` label per data-parallel rank) reports its total.
- KV-cache usage is read from ``vllm:kv_cache_usage_perc``. Older vLLM versions
  name it ``vllm:gpu_cache_usage_perc``; that name is read only when the newer one
  is absent. Usage is a fraction from 0 to 1. Across several label sets the
  highest value is taken: the fullest engine is the one that preempts first.
- Preemptions are summed from ``vllm:num_preemptions_total`` and read as 0 when
  the counter is absent.

The waiting count, the running count and KV-cache usage are required. Without
them an admission decision would rest on a guess, so their absence raises
MetricsParseError rather than defaulting to an idle engine.
"""

from collections import defaultdict

from prometheus_client.parser import text_string_to_metric_families

from lab_serving.backends.base import EngineMetrics

RUNNING = "vllm:num_requests_running"
WAITING = "vllm:num_requests_waiting"
KV_CACHE_USAGE = "vllm:kv_cache_usage_perc"
LEGACY_KV_CACHE_USAGE = "vllm:gpu_cache_usage_perc"
PREEMPTIONS = "vllm:num_preemptions_total"

_WANTED = frozenset({RUNNING, WAITING, KV_CACHE_USAGE, LEGACY_KV_CACHE_USAGE, PREEMPTIONS})


class MetricsParseError(ValueError):
    """The text is not valid exposition format or lacks a required vLLM metric."""


def _collect(text: str) -> dict[str, list[float]]:
    values: dict[str, list[float]] = defaultdict(list)
    try:
        for family in text_string_to_metric_families(text):
            for sample in family.samples:
                if sample.name in _WANTED:
                    values[sample.name].append(sample.value)
    except ValueError as exc:
        raise MetricsParseError(f"invalid Prometheus exposition text: {exc}") from exc
    return values


def _require(values: dict[str, list[float]], name: str) -> list[float]:
    found = values.get(name)
    if not found:
        raise MetricsParseError(f"metrics text has no {name} sample")
    return found


def parse_engine_metrics(text: str) -> EngineMetrics:
    """Parse vLLM ``/metrics`` exposition text into an EngineMetrics."""
    values = _collect(text)
    waiting = _require(values, WAITING)
    running = _require(values, RUNNING)
    kv_usage = values.get(KV_CACHE_USAGE) or values.get(LEGACY_KV_CACHE_USAGE)
    if not kv_usage:
        raise MetricsParseError(
            f"metrics text has neither a {KV_CACHE_USAGE} nor a {LEGACY_KV_CACHE_USAGE} sample"
        )
    return EngineMetrics(
        num_requests_running=round(sum(running)),
        num_requests_waiting=round(sum(waiting)),
        kv_cache_usage=max(kv_usage),
        num_preemptions=round(sum(values.get(PREEMPTIONS, ()))),
    )
