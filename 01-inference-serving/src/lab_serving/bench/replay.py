"""Replay a load trace through the autoscaler policy, one signal at a time.

Experiment 8 asks which leading signal scales up earliest under the same load.
replay() answers that without services: it feeds each trace row to a
ScalePolicy built on a VirtualClock, with only the chosen signal non-zero, and
records every change in replica count.

A trace is JSONL, one row per observation:
{"t", "queue_depth", "waiting", "kv_cache_usage", "demand_replicas"}. t is in
seconds and must not decrease. demand_replicas is the replica count the load
actually needs at t. The policy never sees it; lead_time_s() compares against it.

The replay applies each decision at once, like a dry-run actuator with no
start-up delay, so the replica count the policy sees next is the count it last
asked for. Same trace, same signal and same policy factory give identical
decisions.

The trade-off: a signal is judged alone, so the comparison says which signal
moves first, not how the policy behaves with all three combined. Instant
actuation means lead time measures the policy's reaction, not cold-start time.

Run it with: python -m lab_serving.bench.replay bench/traces/burst.jsonl
"""

import argparse
import json
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from lab_serving.autoscaler.policy import ScalePolicy, Signals
from lab_serving.clock import Clock, VirtualClock

SIGNALS = ("queue_depth", "waiting", "kv")

PolicyFactory = Callable[[Clock], ScalePolicy]


@dataclass(frozen=True)
class TraceRow:
    t: float
    queue_depth: int
    waiting: int
    kv_cache_usage: float
    demand_replicas: int


@dataclass(frozen=True)
class ReplayDecision:
    """A row where the policy asked for a replica count different from the current one."""

    t: float
    previous: int
    desired: int
    reason: str

    @property
    def is_scale_up(self) -> bool:
        return self.desired > self.previous


def parse_trace(lines: Iterable[str]) -> list[TraceRow]:
    """Parse JSONL trace lines into rows. Blank lines are skipped."""
    rows: list[TraceRow] = []
    for lineno, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
            row = TraceRow(
                t=float(raw["t"]),
                queue_depth=int(raw["queue_depth"]),
                waiting=int(raw["waiting"]),
                kv_cache_usage=float(raw["kv_cache_usage"]),
                demand_replicas=int(raw["demand_replicas"]),
            )
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"trace line {lineno}: {exc!r}") from exc
        if rows and row.t < rows[-1].t:
            raise ValueError(f"trace line {lineno}: t {row.t:g} is before {rows[-1].t:g}")
        rows.append(row)
    return rows


def load_trace(path: str | Path) -> list[TraceRow]:
    with open(path, encoding="utf-8") as f:
        return parse_trace(f)


def _signals(row: TraceRow, signal: str, current: int) -> Signals:
    return Signals(
        queue_depth=row.queue_depth if signal == "queue_depth" else 0,
        waiting=row.waiting if signal == "waiting" else 0,
        kv_cache_usage=row.kv_cache_usage if signal == "kv" else 0.0,
        current_replicas=current,
    )


def replay(
    trace: Sequence[TraceRow],
    policy_factory: PolicyFactory,
    signal: str,
    initial_replicas: int = 1,
) -> list[ReplayDecision]:
    """Run trace through a fresh policy fed only signal; return the count changes in order."""
    if signal not in SIGNALS:
        raise ValueError(f"unknown signal {signal!r}; expected one of {', '.join(SIGNALS)}")
    clock = VirtualClock(start=trace[0].t if trace else 0.0)
    policy = policy_factory(clock)
    current = initial_replicas
    decisions: list[ReplayDecision] = []
    previous_t = clock.now()
    for row in trace:
        if row.t < previous_t:
            raise ValueError(f"trace t {row.t:g} is before {previous_t:g}")
        previous_t = row.t
        # max() absorbs float round-off from earlier advances, never real time travel.
        clock.advance(max(0.0, row.t - clock.now()))
        decision = policy.decide(_signals(row, signal, current))
        if decision.desired != current:
            decisions.append(ReplayDecision(row.t, current, decision.desired, decision.reason))
            current = decision.desired
    return decisions


def lead_time_s(
    trace: Sequence[TraceRow],
    decisions: Sequence[ReplayDecision],
    initial_replicas: int = 1,
) -> float | None:
    """Seconds from the first scale-up to the first row needing more than initial_replicas.

    Positive means the policy scaled up ahead of need. None when the trace never
    needs more replicas or the policy never scaled up.
    """
    need_t = next((r.t for r in trace if r.demand_replicas > initial_replicas), None)
    up_t = next((d.t for d in decisions if d.is_scale_up), None)
    if need_t is None or up_t is None:
        return None
    return need_t - up_t


def default_policy(clock: Clock) -> ScalePolicy:
    """The policy the CLI replays.

    min_replicas is 1 because the policy only scales from zero on backlog, so a
    kv-only replay that scaled to zero could never come back.
    """
    return ScalePolicy(
        target_backlog_per_replica=4,
        kv_high=0.8,
        kv_low=0.3,
        max_replicas=8,
        scale_down_cooldown_s=60,
        clock=clock,
        min_replicas=1,
    )


def _format_lead(lead: float | None) -> str:
    return "-" if lead is None else f"{lead:g}"


def main(argv: Sequence[str] | None = None, out: TextIO | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m lab_serving.bench.replay",
        description="Replay a load trace through the autoscaler policy, one signal at a time.",
    )
    parser.add_argument("trace", type=Path, help="JSONL trace file")
    parser.add_argument("--initial-replicas", type=int, default=1)
    args = parser.parse_args(argv)
    out = out if out is not None else sys.stdout

    trace = load_trace(args.trace)
    rows = [("signal", "lead_time_s", "decisions")]
    for signal in SIGNALS:
        decisions = replay(trace, default_policy, signal, args.initial_replicas)
        lead = lead_time_s(trace, decisions, args.initial_replicas)
        rows.append((signal, _format_lead(lead), str(len(decisions))))
    widths = [max(len(row[i]) for row in rows) for i in range(3)]
    for row in rows:
        out.write("  ".join(cell.ljust(w) for cell, w in zip(row, widths, strict=True)).rstrip())
        out.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
