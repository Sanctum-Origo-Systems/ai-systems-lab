"""Runs the local experiments on this machine's GPU and saves one JSON file per repeat.

    python -m lab_serving.bench.experiments --list
    python -m lab_serving.bench.experiments overhead overload --model "7B, 4-bit"

An experiment is a set of arms. An arm is one configuration of the stack (environment
variables for ``make up WS=01 BACKEND=gpu``) with one or more levels of load. Arms that
differ only in the admission service's settings take turns within each repeat, so slow
drift hits all of them alike. Arms that differ in the engine's settings need a restart of
several minutes, so all their repeats share one engine start.

After every change of configuration a warm-up runs and is thrown away. Files that exist
are kept and their runs skipped, so an interrupted session can be continued. The files
hold settings, timings and prompt ids, never a prompt, an address or a path.

It controls the Compose stack of this checkout and nothing else, and never deletes a
volume. bench/report.py turns the files into the tables in RESULTS.md.
"""

import argparse
import asyncio
import json
import os
import platform
import random
import subprocess
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx

from lab_serving.backends.vllm import VllmBackend
from lab_serving.bench.__main__ import DEFAULT_PROMPTS, DEFAULT_URL, LIMITS, TIMEOUT, WORKSTREAM_DIR
from lab_serving.bench.client import HttpTarget
from lab_serving.bench.harness import (
    BackendTarget,
    Target,
    level_stats,
    load_prompts,
    versions,
)
from lab_serving.bench.load import Load, count_prompts, run_loads, shared_prefix_prompts
from lab_serving.bench.monitor import parse_engine, watch
from lab_serving.clock import Clock, SystemClock

ROOT = WORKSTREAM_DIR.parent
RESULTS = WORKSTREAM_DIR / "results"
ENGINE_CONTAINER = "ai-systems-lab-vllm-1"
PROMETHEUS_CONTAINER = "ai-systems-lab-prometheus-1"
DASHBOARD = ROOT / "deploy" / "compose" / "grafana" / "dashboards" / "01-serving.json"
MAX_MODEL_LEN = 8192

# Baselines, written out so every results file records them.
ENGINE = {"max_num_seqs": "16", "max_num_batched_tokens": "2048", "chunked": "1", "prefix": "1"}
SEQS = int(ENGINE["max_num_seqs"])
# What the engine runs at once plus a few waiting: the admission cap of deploy/env/local-gpu.env.
CAP = SEQS + 4
# Enough slots that nothing waits in the dispatcher: the queue forms in the engine.
OPEN = {"LAB_ADMISSION_POLICY": "off", "LAB_DISPATCH_CONCURRENCY": "64"}


@dataclass(frozen=True)
class Level:
    """One load pattern. ``loads`` builds it from the targets and a seeded generator."""

    clients: int
    loads: "Callable[[Targets, random.Random], list[Load]]"
    duration_s: float | None = None
    drain: bool = False
    """Cut every request off at the end and time how long the engine keeps running them."""
    diagnose_after_s: float | None = None
    """Ask the dashboard's "Likely cause" query what it showed from then on. This needs
    ``make up WS=00 OBS=1``. The query looks back a minute, so use at least 60."""


@dataclass(frozen=True)
class Arm:
    name: str
    levels: Sequence[Level]
    admission: dict[str, str] = field(default_factory=lambda: dict(OPEN))
    engine: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Targets:
    engine: Target
    service: Callable[[str, str], Target]
    """The admission service, as seen by a caller with a priority."""


def engine_args(engine: dict[str, str], base: str) -> str:
    """vLLM's arguments for the settings that have no variable, after the model's own."""
    flag = {"1": "", "0": "no-"}
    return " ".join(
        [
            base,
            f"--{flag[engine['chunked']]}enable-chunked-prefill",
            f"--{flag[engine['prefix']]}enable-prefix-caching",
        ]
    ).strip()


def model_args() -> str:
    """LAB_ENGINE_EXTRA_ARGS as make would read it: the shell's value, then .env's."""
    if (value := os.environ.get("LAB_ENGINE_EXTRA_ARGS")) is not None:
        return value
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("LAB_ENGINE_EXTRA_ARGS="):
            return line.partition("=")[2]
    return ""


# Loads


def direct(clients: int, requests: int, max_tokens: int, filler: int = 12) -> Level:
    return Level(
        clients,
        lambda t, rng: [
            Load(
                "direct",
                t.engine,
                count_prompts(requests, max_tokens, rng, filler),
                clients,
                requests,
            )
        ],
    )


def through(clients: int, requests: int, max_tokens: int, spread: int = 0) -> Level:
    return Level(
        clients,
        lambda t, rng: [
            Load(
                "service",
                t.service("demo-a", "interactive"),
                count_prompts(requests, max_tokens, rng, spread=spread),
                clients,
                requests,
            )
        ],
    )


def prompt_set(clients: int, via_service: bool) -> Level:
    """bench/prompts.jsonl. Each prompt is shorter than one cache block, so none is reused."""

    def loads(t: Targets, rng: random.Random) -> list[Load]:
        prompts = load_prompts(DEFAULT_PROMPTS)
        target = t.service("demo-a", "interactive") if via_service else t.engine
        return [Load("prompt-set", target, prompts, clients, len(prompts))]

    return Level(clients, loads)


def light_and_heavy(heavy: int) -> Level:
    def loads(t: Targets, rng: random.Random) -> list[Load]:
        light = Load(
            "light", t.service("demo-light", "interactive"), count_prompts(12, 128, rng), 2, 12
        )
        other = Load(
            "heavy",
            t.service("demo-heavy", "interactive"),
            count_prompts(400, 128, rng, name="heavy"),
            heavy,
        )
        return [light, other]

    return Level(heavy, loads)


def interactive_over_batch(batch: int) -> Level:
    def loads(t: Targets, rng: random.Random) -> list[Load]:
        result = [
            Load(
                "interactive",
                t.service("demo-a", "interactive"),
                count_prompts(24, 128, rng),
                4,
                24,
            )
        ]
        if batch:
            prompts = count_prompts(400, 128, rng, name="batch")
            result.append(Load("batch", t.service("demo-b", "batch"), prompts, batch))
        return result

    return Level(batch, loads)


def streams_and_long_prompts(long_clients: int) -> Level:
    """4 clients that mostly decode, beside clients whose prompts are about 3,000 tokens."""

    def loads(t: Targets, rng: random.Random) -> list[Load]:
        steady = Load("steady", t.engine, count_prompts(16, 256, rng), 4, 16)
        if not long_clients:
            return [steady]
        prompts = count_prompts(200, 32, rng, filler=2950, name="long")
        return [steady, Load("long", t.engine, prompts, long_clients)]

    return Level(long_clients, loads)


def growing(total: int, clients: int = 16, prompt: int = 800) -> Level:
    """One wave of requests that all grow to ``total`` tokens together."""
    return Level(
        clients,
        lambda t, rng: [
            Load(
                f"total-{total}-prompt-{prompt}",
                t.engine,
                count_prompts(clients, total - prompt, rng, filler=max(1, prompt - 48)),
                clients,
                clients,
            )
        ],
    )


def prefix_load(prefix: int, ending: int, name: str, clients: int = 1) -> Level:
    return Level(
        clients,
        lambda t, rng: [
            Load(
                name,
                t.engine,
                shared_prefix_prompts(8, prefix, ending, 16, rng, name),
                clients,
                8,
            )
        ],
    )


def walk_away(clients: int) -> Level:
    """Clients that all leave while their long answers are being written."""
    return Level(
        clients,
        lambda t, rng: [
            Load(
                "leavers",
                t.service("demo-a", "interactive"),
                count_prompts(clients, 2000, rng),
                clients,
            )
        ],
        duration_s=8,
        drain=True,
    )


def fault(
    loads: Callable[[Targets, random.Random], list[Load]], clients: int, build_up_s: float = 60
) -> list[Level]:
    """A fault after 90 quiet seconds, so none colours the next one. Once it has built up,
    the dashboard is read for two minutes."""
    return [
        Level(0, lambda t, rng: [], duration_s=90, diagnose_after_s=60),
        Level(clients, loads, duration_s=build_up_s + 120, diagnose_after_s=build_up_s),
    ]


def faults() -> list[Arm]:
    def out_of_cache(t: Targets, rng: random.Random) -> list[Load]:
        prompts = count_prompts(64, 1500, rng, filler=5400, name="huge")
        return [Load("huge", t.engine, prompts, 16)]

    def sequence_cap(t: Targets, rng: random.Random) -> list[Load]:
        return [Load("short", t.engine, count_prompts(400, 128, rng), 32)]

    def long_prompts(t: Targets, rng: random.Random) -> list[Load]:
        return [
            Load("steady", t.engine, count_prompts(64, 512, rng), 4),
            Load("long", t.engine, count_prompts(400, 16, rng, filler=2950, name="long"), 1),
        ]

    return [
        # Long enough for an engine that reads prompts slowly to fill its cache.
        Arm("out-of-cache", fault(out_of_cache, 16, build_up_s=240)),
        Arm("sequence-cap", fault(sequence_cap, 32)),
        Arm("long-prompts", fault(long_prompts, 5)),
    ]


# Every setting an arm depends on is in the arm, because the preset fills in the rest.
CONTROL = {
    "LAB_DISPATCH_CONCURRENCY": "64",
    "LAB_ADMISSION_MAX_WAITING": "4",
    "LAB_ADMISSION_MAX_KV_USAGE": "0.9",
    "LAB_TOKEN_BUDGET_TOKENS": "32768",
}


def experiments() -> dict[str, list[Arm]]:
    # From what the engine runs at once to four times as much.
    overload = [through(c, 128, 128) for c in (SEQS, 2 * SEQS, 4 * SEQS)]
    sizes = {1: 4, 8: 32, 16: 64, 32: 96}
    waves_broken_up = [through(32, 96, 128, spread=96)]

    def budget(cap: int) -> dict[str, str]:
        return CONTROL | {
            "LAB_ADMISSION_POLICY": "token_budget",
            "LAB_TOKEN_BUDGET_CONCURRENCY": str(cap),
        }

    prefix = [
        prefix_load(2950, 8, "3000-short-ending"),
        prefix_load(2950, 330, "3000-long-ending"),
        prefix_load(40, 8, "lab-system-prompt"),
        prefix_load(2950, 8, "3000-short-ending-8", clients=8),
    ]
    return {
        "overhead": [
            Arm("direct", [direct(c, n, 256) for c, n in sizes.items()]),
            Arm("through-admission", [through(c, n, 256) for c, n in sizes.items()]),
        ],
        "prompt-set": [
            Arm("direct", [prompt_set(c, False) for c in sizes]),
            Arm("through-admission", [prompt_set(c, True) for c in sizes]),
        ],
        "overload": [
            Arm("off", overload, OPEN),
            Arm("engine-metrics", overload, CONTROL | {"LAB_ADMISSION_POLICY": "engine_metrics"}),
            # 32 is the default in settings.py. It is set here, or the preset's value would apply.
            *[Arm(f"token-budget-{cap}", overload, budget(cap)) for cap in (32, CAP)],
        ],
        "overload-mixed-lengths": [
            Arm("off", waves_broken_up, OPEN),
            Arm(
                "engine-metrics",
                waves_broken_up,
                CONTROL | {"LAB_ADMISSION_POLICY": "engine_metrics"},
            ),
            Arm(f"token-budget-{CAP}", waves_broken_up, budget(CAP)),
        ],
        "fairness": [
            Arm(
                f"slots-{SEQS}",
                [light_and_heavy(32)],
                OPEN | {"LAB_DISPATCH_CONCURRENCY": str(SEQS)},
            ),
            Arm("slots-64", [light_and_heavy(32)], OPEN),
        ],
        "batch-tier": [
            Arm(
                f"slots-{SEQS}",
                [interactive_over_batch(0), interactive_over_batch(32)],
                OPEN | {"LAB_DISPATCH_CONCURRENCY": str(SEQS)},
            ),
        ],
        "disconnect": [Arm("slots-64", [walk_away(16)])],
        "diagnosis": faults(),
        "prefix": [Arm("off", prefix, engine={"prefix": "0"}), Arm("on", prefix)],
        "max-num-seqs": [
            Arm(f"seqs-{n}", [direct(48, 96, 256)], engine={"max_num_seqs": str(n)})
            for n in (16, 8, 24, 32)
        ],
        "preemption": [
            Arm(
                f"seqs-{SEQS}",
                # Together 32,768 tokens, which is the default token budget, or 49,600. Mostly
                # answer first, then mostly prompt: long prompts take more cache.
                [
                    growing(total, clients=SEQS, prompt=prompt)
                    for total, prompt in ((2048, 1000), (3100, 1000), (2048, 1900), (3100, 2950))
                ],
            )
        ],
        "cache-per-request": [
            Arm(
                "one-request",
                [growing(total, clients=1, prompt=64) for total in (700, 1500, 2300, 3100)],
            )
        ],
        "batching": [
            Arm(
                name,
                [streams_and_long_prompts(0), streams_and_long_prompts(1)],
                engine={"max_num_batched_tokens": tokens, "chunked": chunked},
            )
            for name, tokens, chunked in (
                # No arm without chunking: with prefix caching on, vLLM 0.31.0 doesn't start
                # for a model with fixed-state layers unless prompts can be chunked.
                ("2048-chunked", "2048", "1"),
                ("512-chunked", "512", "1"),
                ("8192-chunked", "8192", "1"),
            )
        ],
    }


# Running


def stack_env(arm: Arm) -> dict[str, str]:
    engine = ENGINE | arm.engine
    return {
        "LAB_ENGINE_MAX_NUM_SEQS": engine["max_num_seqs"],
        "LAB_ENGINE_MAX_NUM_BATCHED_TOKENS": engine["max_num_batched_tokens"],
        "LAB_ENGINE_EXTRA_ARGS": engine_args(engine, model_args()),
    } | arm.admission


def start_stack(arm: Arm) -> None:
    print(f"  make up for {arm.name}", flush=True)
    command = ["make", "up", "WS=01", "BACKEND=gpu"]
    subprocess.run(command, cwd=ROOT, env=os.environ | stack_env(arm), check=True, stderr=-1)


def container_address(name: str) -> str:
    """vLLM and Prometheus publish no port, so they are reached on the Compose network."""
    template = "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}"
    command = ["docker", "inspect", name, "--format", template]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()


def engine_url() -> str:
    return f"http://{container_address(ENGINE_CONTAINER)}:8000"


async def drain_time(url: str, clock: Clock, limit_s: float = 60.0) -> float | None:
    """Seconds until the engine reports no running or waiting request, None if it never does."""
    start = clock.now()
    async with httpx.AsyncClient(trust_env=False, timeout=5.0) as client:
        while (waited := clock.now() - start) < limit_s:
            state = parse_engine((await client.get(f"{url}/metrics")).text)
            if not state["running"] and not state["waiting"]:
                return round(waited, 2)
            await clock.sleep(0.1)
    return None


def cause_query() -> tuple[str, dict[str, str]]:
    """The dashboard's own query and the names of its answers, so the panel is what is tested."""
    for panel in json.loads(DASHBOARD.read_text(encoding="utf-8"))["panels"]:
        if panel["title"] == "Likely cause":
            [mapping] = panel["fieldConfig"]["defaults"]["mappings"]
            names = {code: option["text"] for code, option in mapping["options"].items()}
            return panel["targets"][0]["expr"], names
    raise LookupError("the dashboard has no panel named Likely cause")


async def ask_dashboard(start: float, end: float) -> dict[str, int]:
    """How often each cause was shown between start and end, sampled every 15 s."""
    query, names = cause_query()
    url = f"http://{container_address(PROMETHEUS_CONTAINER)}:9090/api/v1/query_range"
    params = {"query": query, "start": start, "end": end, "step": 15}
    async with httpx.AsyncClient(trust_env=False, timeout=10.0) as client:
        response = await client.get(url, params=params)
    response.raise_for_status()
    shown = Counter(
        names[value]
        for series in response.json()["data"]["result"]
        for _, value in series["values"]
    )
    return dict(shown.most_common())


async def run_level(
    level: Level, targets: Targets, url: str, rng: random.Random
) -> list[dict[str, object]]:
    """The level's stats, one entry per load, with what the engine and GPU did meanwhile."""
    clock = SystemClock()
    started = clock.now()
    loads = level.loads(targets, rng)
    async with watch(url) as seen:
        records, elapsed = await run_loads(
            # The retries' jitter has its own generator, so every arm gets the same prompts.
            loads,
            clock,
            random.Random(0),
            duration_s=level.duration_s,
        )
        if level.drain:
            seen["drained_s"] = await drain_time(url, clock)
    if level.diagnose_after_s is not None:
        seen["likely_cause"] = await ask_dashboard(
            started + level.diagnose_after_s, started + elapsed
        )
    return [
        {"load": name, **level_stats(level.clients, found, elapsed), "monitor": seen}
        for name, found in (records or {"quiet": []}).items()
    ]


async def run_arm(
    experiment: str, arm: Arm, repeat: int, model: str, started: bool
) -> dict[str, object]:
    url = engine_url()
    # Seeded per repeat and not per arm, so every arm gets the same prompts.
    rng = random.Random(f"{experiment}-{repeat}")
    clock = SystemClock()
    async with httpx.AsyncClient(trust_env=False, timeout=TIMEOUT, limits=LIMITS) as client:
        served = (await client.get(f"{url}/v1/models")).json()["data"][0]["id"]
        version = (await client.get(f"{url}/version")).json()["version"]
        targets = Targets(
            BackendTarget(VllmBackend(url, served, client, MAX_MODEL_LEN), clock),
            lambda caller, priority: HttpTarget(DEFAULT_URL, client, clock, caller, priority),
        )
        if started:
            warm = count_prompts(16, 64, random.Random(), filler=200, name="warmup")
            await run_loads([Load("warmup", targets.engine, warm, 8, 16)], clock, rng)
        now = datetime.now(UTC).isoformat(timespec="seconds")
        levels = [r for level in arm.levels for r in await run_level(level, targets, url, rng)]
    return {
        "meta": {
            "backend": "vllm",
            "settings": {
                "experiment": experiment,
                "arm": arm.name,
                "repeat": repeat,
                "model": model,
                **{f"engine_{k}": v for k, v in (ENGINE | arm.engine).items()},
                **{k.removeprefix("LAB_").lower(): v for k, v in arm.admission.items()},
            },
            "python": platform.python_version(),
            "packages": versions() | {"vllm": version},
            "started_at": now,
        },
        "levels": levels,
    }


def schedule(arms: Sequence[Arm], repeats: int) -> list[tuple[int, Arm]]:
    """Runs in order. Arms with the same engine settings alternate, the others don't."""
    runs: list[tuple[int, Arm]] = []
    engines = list(dict.fromkeys(json.dumps(a.engine, sort_keys=True) for a in arms))
    for engine in engines:
        group = [a for a in arms if json.dumps(a.engine, sort_keys=True) == engine]
        for repeat in range(1, repeats + 1):
            shift = (repeat - 1) % len(group)
            runs += [(repeat, arm) for arm in group[shift:] + group[:shift]]
    return runs


def run(name: str, arms: Sequence[Arm], repeats: int, model: str, out: Path) -> None:
    current: dict[str, str] | None = None
    for repeat, arm in schedule(arms, repeats):
        path = out / name / f"{arm.name}-r{repeat}.json"
        if path.exists():
            print(f"  {path.name} exists, skipped", flush=True)
            continue
        changed = current != stack_env(arm)
        if changed:
            start_stack(arm)
            current = stack_env(arm)
        result = asyncio.run(run_arm(name, arm, repeat, model, changed))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
        for level in result["levels"]:
            print("   ", arm.name, f"r{repeat}", describe(level), flush=True)


def describe(level: dict) -> str:
    engine = level["monitor"].get("engine", {})
    return (
        f"{level['load']} clients={level['concurrency']} n={level['count']} "
        f"ok={level['statuses']['ok']} tok/s={level['output_tokens_per_s'] or 0:.0f} "
        f"ttft_p50={level['ttft_p50_s'] or 0:.2f}s "
        f"tpot_p50={(level['tpot_p50_s'] or 0) * 1000:.0f}ms "
        f"kv_max={engine.get('kv_usage_max')} waiting_max={engine.get('waiting_max')} "
        f"preemptions={engine.get('preemptions')} "
        + " ".join(f"{k}={v}" for k, v in level["monitor"].items() if k not in ("engine", "gpu"))
    )


def main(argv: Sequence[str] | None = None) -> int:
    known = experiments()
    parser = argparse.ArgumentParser(prog="python -m lab_serving.bench.experiments")
    parser.add_argument("names", nargs="*", choices=[[], *known], help="experiments, in order")
    parser.add_argument("--list", action="store_true", help="print the experiments and stop")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--model", help="a public description of the model, for the results")
    parser.add_argument("--out", type=Path, default=RESULTS)
    args = parser.parse_args(argv)
    if args.list:
        for name, arms in known.items():
            print(f"{name}: {', '.join(arm.name for arm in arms)}")
        return 0
    if not args.names or not args.model:
        parser.error("name at least one experiment, and describe the model with --model")
    for name in args.names:
        print(name, flush=True)
        run(name, known[name], args.repeats, args.model, args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
