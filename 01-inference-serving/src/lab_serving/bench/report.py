"""Markdown tables from benchmark results JSON, so quoted numbers match the raw data.

The input is what run_sweep() writes: ``{"meta": {...}, "levels": [...]}``. For each
file the report prints one header line from ``meta`` and a markdown table with one
row per level, sorted by concurrency. With ``--compare A.json B.json`` it prints
both header lines and one table with rows matched by concurrency, plus the p99 TTFT
change from A to B.

With ``--pool`` the files are those bench/experiments.py writes. Files of one experiment
become one table, with one row per arm, load and number of clients. Repeats are pooled for
the percentiles, and a p99 is printed only from at least MIN_P99_SAMPLES requests. Rates
are computed per repeat and shown as the median with the lowest and highest. "First token"
there is what the client waited, counted from its first attempt, so rejected attempts and
backoff are in it. Goodput counts the tokens of requests whose first token came within
GOODPUT_SLO_S.

Numbers are rounded half up on the decimal string of the value (``str(float)``), not
with float formatting, so 0.00125 s is 1.3 ms everywhere. Latencies and ok % keep 1
decimal place and tok/s is a whole number. A ``null`` value renders as ``n/a``.

A missing file, invalid JSON or a file without ``levels`` prints
``error: <path>: <reason>`` to stderr and exits with status 2.
"""

import argparse
import json
import math
import statistics
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import TextIO

NA = "n/a"
ONE_DP = Decimal("0.1")
WHOLE = Decimal("1")
MS_PER_S = Decimal(1000)

COLUMNS = (
    "backend",
    "concurrency",
    "requests",
    "ok %",
    "p50 TTFT (ms)",
    "p99 TTFT (ms)",
    "p50 TPOT (ms)",
    "p99 TPOT (ms)",
    "output tok/s",
)
POOL_COLUMNS = (
    "arm",
    "load",
    "clients",
    "requests",
    "ok %",
    "first token p50 (s)",
    "first token p99 (s)",
    "TPOT p50 (ms)",
    "longest gap p50 (s)",
    "output tok/s",
    "goodput tok/s",
    "waiting in engine, max",
    "cache used, max %",
    "preemptions",
)
MIN_P99_SAMPLES = 100
GOODPUT_SLO_S = 2.0
METRICS = ("ttft_p50_s", "ttft_p99_s", "tpot_p50_s", "tpot_p99_s", "output_tokens_per_s")


class ReportError(Exception):
    """A results file that can't be reported. str() is the reason, without the path."""


@dataclass(frozen=True)
class Level:
    concurrency: int
    count: int | None
    ok: int | None
    ttft_p50_s: float | None
    ttft_p99_s: float | None
    tpot_p50_s: float | None
    tpot_p99_s: float | None
    output_tokens_per_s: float | None


@dataclass(frozen=True)
class Results:
    name: str
    meta: Mapping[str, object]
    levels: list[Level]

    @property
    def backend(self) -> str:
        return _text(self.meta.get("backend"))


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _number(raw: Mapping[str, object], key: str, where: str) -> float | None:
    value = raw.get(key)
    if value is None:
        return None
    if not _is_number(value):
        raise ReportError(f"{where}: {key} must be a number or null, got {value!r}")
    return value  # type: ignore[return-value]


def _count(raw: Mapping[str, object], key: str, where: str) -> int | None:
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ReportError(f"{where}: {key} must be a non-negative integer, got {value!r}")
    return value


def parse_level(raw: object, index: int) -> Level:
    where = f"levels[{index}]"
    if not isinstance(raw, dict):
        raise ReportError(f"{where} must be an object")
    concurrency = raw.get("concurrency")
    if not isinstance(concurrency, int) or isinstance(concurrency, bool):
        raise ReportError(f"{where}: concurrency must be an integer, got {concurrency!r}")
    statuses = raw.get("statuses")
    if statuses is not None and not isinstance(statuses, dict):
        raise ReportError(f"{where}: statuses must be an object")
    ok = _count(statuses, "ok", f"{where}.statuses") if statuses is not None else None
    numbers = {key: _number(raw, key, where) for key in METRICS}
    return Level(concurrency, _count(raw, "count", where), ok, **numbers)


def parse_results(name: str, raw: object) -> Results:
    """Validate one decoded results file. Levels come back sorted by concurrency."""
    if not isinstance(raw, dict):
        raise ReportError("expected a JSON object with 'meta' and 'levels'")
    if "levels" not in raw:
        raise ReportError("missing 'levels' key")
    levels = raw["levels"]
    if not isinstance(levels, list):
        raise ReportError("'levels' must be a list")
    meta = raw.get("meta", {})
    if not isinstance(meta, dict):
        raise ReportError("'meta' must be an object")
    parsed = [parse_level(level, i) for i, level in enumerate(levels)]
    return Results(name, meta, sorted(parsed, key=lambda level: level.concurrency))


def _read(path: Path) -> object:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ReportError(exc.strerror or type(exc).__name__) from exc
    except UnicodeDecodeError as exc:
        raise ReportError(f"not UTF-8 text: {exc.reason}") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ReportError(f"invalid JSON: {exc}") from exc


def load_results(path: Path) -> Results:
    return parse_results(path.name, _read(path))


# Formatting


def _decimal(value: float) -> Decimal:
    return Decimal(str(value))


def _round(value: Decimal, places: Decimal) -> str:
    rounded = value.quantize(places, rounding=ROUND_HALF_UP)
    # A value that rounds to zero prints without a sign.
    return str(rounded.copy_abs() if rounded == 0 else rounded)


def format_ms(seconds: float | None) -> str:
    """Seconds as milliseconds, 1 decimal place, half up."""
    if seconds is None:
        return NA
    return _round(_decimal(seconds) * MS_PER_S, ONE_DP)


def format_rate(per_s: float | None) -> str:
    """A rate as a whole number, half up."""
    if per_s is None:
        return NA
    return _round(_decimal(per_s), WHOLE)


def format_ok_pct(ok: int | None, count: int | None) -> str:
    """statuses.ok / count x 100 at 1 decimal place. n/a when either is missing or count is 0."""
    if ok is None or not count:
        return NA
    return _round(Decimal(ok) * 100 / Decimal(count), ONE_DP)


def _signed(value: Decimal, places: Decimal) -> str:
    text = _round(value, places)
    return text if text.startswith("-") else f"+{text}"


def format_delta(a_s: float | None, b_s: float | None) -> str:
    """B minus A in ms with a sign, and the change as a percentage of A.

    n/a when either side is null. The percentage alone is n/a when A is 0.
    """
    if a_s is None or b_s is None:
        return NA
    a_ms = _decimal(a_s) * MS_PER_S
    diff = _decimal(b_s) * MS_PER_S - a_ms
    pct = _signed(diff / a_ms * 100, ONE_DP) + "%" if a_ms != 0 else NA
    return f"{_signed(diff, ONE_DP)} ms ({pct})"


def _text(value: object) -> str:
    if value is None:
        return NA
    if isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True)


def _pairs(mapping: object, sep: str) -> str:
    """Key-value pairs sorted by key. An empty mapping is "none", a missing one n/a."""
    if not isinstance(mapping, dict):
        return _text(mapping)
    if not mapping:
        return "none"
    return ", ".join(f"{key}{sep}{_text(mapping[key])}" for key in sorted(mapping))


def header_line(results: Results, label: str | None = None) -> str:
    """One line naming the file and summarizing its meta."""
    meta = results.meta
    sha = meta.get("prompt_file_sha256")
    prefix = f"{label}: " if label else ""
    return (
        f"{prefix}**{results.name}**: backend {results.backend}; "
        f"settings {_pairs(meta.get('settings'), '=')}; "
        f"python {_text(meta.get('python'))}; "
        f"packages {_pairs(meta.get('packages'), ' ')}; "
        f"prompts sha256 {sha[:12] if isinstance(sha, str) else NA}"
    )


def _row(cells: Sequence[str]) -> str:
    return "| " + " | ".join(cells) + " |"


def _table(columns: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    return [_row(columns), "|" + "---|" * len(columns), *(_row(r) for r in rows)]


def render(results: Results) -> str:
    """The header line and the per-level table for one file."""
    rows = [
        (
            results.backend,
            str(level.concurrency),
            NA if level.count is None else str(level.count),
            format_ok_pct(level.ok, level.count),
            format_ms(level.ttft_p50_s),
            format_ms(level.ttft_p99_s),
            format_ms(level.tpot_p50_s),
            format_ms(level.tpot_p99_s),
            format_rate(level.output_tokens_per_s),
        )
        for level in results.levels
    ]
    return "\n".join([header_line(results), *_table(COLUMNS, rows)]) + "\n"


def _side(level: Level | None) -> list[str]:
    if level is None:
        return [NA] * 4
    return [
        format_ok_pct(level.ok, level.count),
        format_ms(level.ttft_p50_s),
        format_ms(level.ttft_p99_s),
        format_rate(level.output_tokens_per_s),
    ]


def _by_concurrency(results: Results) -> dict[int, Level]:
    levels: dict[int, Level] = {}
    for level in results.levels:
        if level.concurrency in levels:
            raise ReportError(f"concurrency {level.concurrency} appears more than once")
        levels[level.concurrency] = level
    return levels


def render_compare(a: Results, b: Results) -> str:
    """Both header lines and one table of A beside B, matched by concurrency.

    A concurrency that appears twice in one file can't be matched: ReportError.
    """
    a_by, b_by = _by_concurrency(a), _by_concurrency(b)
    side = ("ok %", "p50 TTFT (ms)", "p99 TTFT (ms)", "tok/s")
    columns = ["concurrency", *(f"A {c}" for c in side), *(f"B {c}" for c in side)]
    columns.append("Δ p99 TTFT")
    rows = []
    for concurrency in sorted(a_by.keys() | b_by.keys()):
        la, lb = a_by.get(concurrency), b_by.get(concurrency)
        delta = NA
        if la is not None and lb is not None:
            delta = format_delta(la.ttft_p99_s, lb.ttft_p99_s)
        rows.append([str(concurrency), *_side(la), *_side(lb), delta])
    lines = [header_line(a, "A"), header_line(b, "B"), *_table(columns, rows)]
    return "\n".join(lines) + "\n"


# Pooled repeats


def _rank(values: Sequence[float], p: float) -> float | None:
    ordered = sorted(values)
    return ordered[math.ceil(p / 100 * len(ordered)) - 1] if ordered else None


def _fixed(value: float | None, places: str) -> str:
    return NA if value is None else _round(_decimal(value), Decimal(places))


def _spread(values: Sequence[float]) -> str:
    """The median, and the lowest and highest when there is more than one repeat."""
    if not values:
        return NA
    text = format_rate(statistics.median(values))
    if len(values) == 1:
        return text
    return f"{text} ({format_rate(min(values))} to {format_rate(max(values))})"


def _pool_row(arm: str, load: str, clients: int, levels: Sequence[Mapping]) -> list[str]:
    requests = [r for level in levels for r in level["requests"]]
    ok = [r for r in requests if r["status"] == "ok"]

    def column(key: str) -> list[float]:
        return [r[key] for r in ok if r.get(key) is not None]

    def rate(keep: Callable[[Mapping], bool]) -> list[float]:
        return [
            sum(r["output_tokens"] for r in level["requests"] if r["status"] == "ok" and keep(r))
            / level["elapsed_s"]
            for level in levels
        ]

    first, tpot = column("first_token_s"), _rank(column("tpot_s"), 50)
    engine = [level.get("monitor", {}).get("engine") or {} for level in levels]
    cache = max((e["kv_usage_max"] for e in engine if "kv_usage_max" in e), default=None)
    p99 = _rank(first, 99) if len(first) >= MIN_P99_SAMPLES else None
    return [
        arm,
        load,
        str(clients),
        str(len(requests)),
        format_ok_pct(len(ok), len(requests)),
        _fixed(_rank(first, 50), "0.01"),
        _fixed(p99, "0.01"),
        _fixed(None if tpot is None else tpot * 1000, "0.1"),
        _fixed(_rank(column("max_gap_s"), 50), "0.01"),
        _spread(rate(lambda r: True)),
        _spread(
            rate(lambda r: r["first_token_s"] is not None and r["first_token_s"] <= GOODPUT_SLO_S)
        ),
        _fixed(max((e.get("waiting_max", 0) for e in engine), default=None), "1"),
        _fixed(None if cache is None else cache * 100, "1"),
        _fixed(sum(e.get("preemptions", 0) for e in engine), "1"),
    ]


def render_pool(files: Sequence[tuple[str, Mapping]]) -> str:
    """One table per experiment, in the order the files are given."""
    tables: dict[str, dict[tuple[str, str, int], list[Mapping]]] = {}
    for name, raw in files:
        settings = raw.get("meta", {}).get("settings", {})
        if not {"experiment", "arm", "repeat"} <= set(settings):
            raise ReportError(f"{name}: not written by bench/experiments.py")
        rows = tables.setdefault(settings["experiment"], {})
        for level in raw["levels"]:
            key = (settings["arm"], level["load"], level["concurrency"])
            rows.setdefault(key, []).append(level)
    parts = []
    for experiment, rows in tables.items():
        cells = [_pool_row(*key, levels) for key, levels in rows.items()]
        parts.append("\n".join([f"**{experiment}**", "", *_table(POOL_COLUMNS, cells)]) + "\n")
    return "\n".join(parts)


# CLI


def main(
    argv: Sequence[str] | None = None, out: TextIO | None = None, err: TextIO | None = None
) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m lab_serving.bench.report",
        description="Print benchmark results JSON as markdown tables.",
    )
    parser.add_argument("files", nargs="*", type=Path, help="results JSON files")
    parser.add_argument(
        "--compare",
        nargs=2,
        type=Path,
        metavar=("A", "B"),
        help="print A and B side by side with the p99 TTFT change from A to B",
    )
    parser.add_argument(
        "--pool", action="store_true", help="pool the repeats that bench/experiments.py wrote"
    )
    args = parser.parse_args(argv)
    if args.compare and args.pool:
        parser.error("--pool and --compare can't be combined")
    if args.compare and args.files:
        parser.error("--compare takes exactly two files; pass no other files")
    if not args.compare and not args.files:
        parser.error("pass at least one results file, or --compare A B")
    out = out if out is not None else sys.stdout
    err = err if err is not None else sys.stderr

    paths: list[Path] = args.compare or args.files
    if args.pool:
        try:
            raws = [(path.name, _read(path)) for path in paths]
            out.write(render_pool(raws))
        except ReportError as exc:
            err.write(f"error: {exc}\n")
            return 2
        return 0
    loaded: list[Results] = []
    for path in paths:
        try:
            results = load_results(path)
            if args.compare:
                _by_concurrency(results)
        except ReportError as exc:
            err.write(f"error: {path}: {exc}\n")
            return 2
        loaded.append(results)

    if args.compare:
        out.write(render_compare(loaded[0], loaded[1]))
    else:
        out.write("\n".join(render(results) for results in loaded))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
