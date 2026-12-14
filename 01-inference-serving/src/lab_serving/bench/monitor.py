"""Samples the engine and the GPU while a load runs, so a result can be explained.

The engine is sampled from vLLM's ``/metrics``: running and waiting requests and cache use
twice a second, and the change of its counters (preemptions, prefix-cache tokens) over the
load. The GPU is sampled once a second by ``nvidia-smi``. summarize_gpu() reports whether
the card was held back by heat or power, which would make two runs incomparable.
"""

import asyncio
import contextlib
import statistics
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager

import httpx
from prometheus_client.parser import text_string_to_metric_families

GAUGES = {
    "vllm:num_requests_running": "running",
    "vllm:num_requests_waiting": "waiting",
    "vllm:kv_cache_usage_perc": "kv_usage",
}
COUNTERS = {
    "vllm:num_preemptions_total": "preemptions",
    "vllm:prefix_cache_queries_total": "prefix_query_tokens",
    "vllm:prefix_cache_hits_total": "prefix_hit_tokens",
    "vllm:generation_tokens_total": "generated_tokens",
}
GPU_FIELDS = ("power_w", "temp_c", "sm_mhz", "mem_mhz", "util_pct")
GPU_QUERY = (
    "power.draw,temperature.gpu,clocks.sm,clocks.mem,utilization.gpu,clocks_event_reasons.active"
)
# Bits of clocks_event_reasons.active (nvml.h).
THROTTLE = {0x4: "power_cap", 0x8: "hw_slowdown", 0x20: "sw_thermal", 0x40: "hw_thermal"}


def parse_engine(text: str) -> dict[str, float]:
    """The gauges and counters above, summed over label sets."""
    names = GAUGES | COUNTERS
    values = dict.fromkeys(names.values(), 0.0)
    for family in text_string_to_metric_families(text):
        for sample in family.samples:
            if sample.name in names:
                values[names[sample.name]] += sample.value
    return values


def summarize_engine(samples: Sequence[dict[str, float]]) -> dict[str, float]:
    """Mean and highest value of each gauge, and how much each counter grew."""
    if not samples:
        return {}
    summary: dict[str, float] = {"samples": len(samples)}
    for name in GAUGES.values():
        values = [s[name] for s in samples]
        summary[f"{name}_mean"] = round(statistics.fmean(values), 4)
        summary[f"{name}_max"] = round(max(values), 4)
    for name in COUNTERS.values():
        summary[name] = samples[-1][name] - samples[0][name]
    return summary


def parse_gpu_line(line: str) -> tuple[list[float], int] | None:
    """One CSV line of nvidia-smi as its numbers and throttle bits, or None if unusable."""
    cells = [c.strip() for c in line.split(",")]
    try:
        return [float(c) for c in cells[:-1]], int(cells[-1], 16)
    except (ValueError, IndexError):
        return None


def summarize_gpu(lines: Sequence[str]) -> dict[str, object]:
    samples = [s for s in map(parse_gpu_line, lines) if s and len(s[0]) == len(GPU_FIELDS)]
    if not samples:
        return {}
    columns = dict(zip(GPU_FIELDS, zip(*(s[0] for s in samples), strict=True), strict=True))
    throttled = sorted({n for _, bits in samples for bit, n in THROTTLE.items() if bits & bit})
    return {
        "samples": len(samples),
        "power_w_mean": round(statistics.fmean(columns["power_w"]), 1),
        "temp_c_max": max(columns["temp_c"]),
        "sm_mhz_min": min(columns["sm_mhz"]),
        "sm_mhz_median": statistics.median(columns["sm_mhz"]),
        "util_pct_mean": round(statistics.fmean(columns["util_pct"]), 1),
        "throttle": throttled,
    }


@asynccontextmanager
async def watch(engine_url: str, interval_s: float = 0.5) -> AsyncIterator[dict[str, object]]:
    """Sample until the block ends. The dict it yields is filled in on the way out."""
    result: dict[str, object] = {}
    engine: list[dict[str, float]] = []
    async with httpx.AsyncClient(trust_env=False, timeout=5.0) as client:

        async def sample() -> None:
            with contextlib.suppress(httpx.HTTPError):
                response = await client.get(f"{engine_url}/metrics")
                engine.append(parse_engine(response.text))

        async def poll() -> None:
            while True:
                await asyncio.sleep(interval_s)
                await sample()

        gpu = await asyncio.create_subprocess_exec(
            "nvidia-smi",
            f"--query-gpu={GPU_QUERY}",
            "--format=csv,noheader,nounits",
            "-lms",
            "1000",
            stdout=asyncio.subprocess.PIPE,
        )
        await sample()
        poller = asyncio.create_task(poll())
        try:
            yield result
        finally:
            poller.cancel()
            await asyncio.gather(poller, return_exceptions=True)
            await sample()
            gpu.terminate()
            out, _ = await gpu.communicate()
            result["engine"] = summarize_engine(engine)
            result["gpu"] = summarize_gpu(out.decode(errors="replace").splitlines())
