"""Expose an EngineSim snapshot as vLLM-shaped Prometheus exposition text.

The admission layer reads engine state by parsing a vLLM ``/metrics`` page with
lab_serving.backends.vllm_metrics.parse_engine_metrics. Rendering the simulator's
state in the same format lets tests drive that parser exactly as production does.

Four series are emitted, each with one ``model_name`` label:

- ``vllm:num_requests_running`` (gauge): sequences in the running batch.
- ``vllm:num_requests_waiting`` (gauge): sequences in the waiting queue.
- ``vllm:kv_cache_usage_perc`` (gauge): used_blocks / total_blocks, a fraction
  from 0 to 1 despite the name. ``legacy=True`` emits the older name
  ``vllm:gpu_cache_usage_perc`` in its place.
- ``vllm:num_preemptions_total`` (counter): preemptions since the engine started.
"""

from lab_serving.sim.engine import SimSnapshot

KV_CACHE_USAGE = "vllm:kv_cache_usage_perc"
LEGACY_KV_CACHE_USAGE = "vllm:gpu_cache_usage_perc"


def _escape_label_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _family(name: str, kind: str, help_text: str, label: str, value: float) -> list[str]:
    return [
        f"# HELP {name} {help_text}",
        f"# TYPE {name} {kind}",
        f"{name}{{{label}}} {float(value)!r}",
    ]


def kv_cache_usage(snapshot: SimSnapshot) -> float:
    """Fraction of KV blocks in use, from 0 to 1. A cache with no blocks reports 0."""
    if snapshot.total_blocks == 0:
        return 0.0
    return snapshot.used_blocks / snapshot.total_blocks


def render_vllm_metrics(
    snapshot: SimSnapshot, model_name: str = "sim", legacy: bool = False
) -> str:
    """Return Prometheus text exposition for snapshot, named as vLLM names its metrics."""
    label = f'model_name="{_escape_label_value(model_name)}"'
    kv_name = LEGACY_KV_CACHE_USAGE if legacy else KV_CACHE_USAGE
    lines = [
        *_family(
            "vllm:num_requests_running",
            "gauge",
            "Number of requests in model execution batches.",
            label,
            snapshot.running,
        ),
        *_family(
            "vllm:num_requests_waiting",
            "gauge",
            "Number of requests waiting to be processed.",
            label,
            snapshot.waiting,
        ),
        *_family(
            kv_name,
            "gauge",
            "KV-cache usage. 1 means 100 percent usage.",
            label,
            kv_cache_usage(snapshot),
        ),
        *_family(
            "vllm:num_preemptions_total",
            "counter",
            "Cumulative number of preemptions from the engine.",
            label,
            snapshot.num_preemptions_total,
        ),
    ]
    return "\n".join(lines) + "\n"
