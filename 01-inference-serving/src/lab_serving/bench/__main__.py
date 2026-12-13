"""Run the concurrency sweep against a running admission service and save the results.

    python -m lab_serving.bench --url http://127.0.0.1:8080 --concurrency 1,4,16,64

It reads the backend's name from the service's ``/metrics``, runs run_sweep() through an
HttpTarget and writes ``<UTC timestamp>-<backend>.json`` to the output directory. On
success it prints only that path and exits 0, whatever the request statuses were: they
are the data. Bad arguments, a service that can't be identified and an output file that
can't be created exit 2 before any work is sent.

The results go into a public repository, so the file never holds the URL, the caller or
any prompt text. The client can't see how the service was configured, so the person
running it records that with ``--setting KEY=VALUE``.

Only loopback URLs are accepted unless ``--allow-remote`` is given, so a typo can't send
load to someone else's server. The HTTP client ignores proxy variables, which could
reroute loopback traffic, and has no connection cap: a cap would queue requests inside
the client, and the wait would be measured as server latency.
"""

import argparse
import asyncio
import ipaddress
import json
import random
import re
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import httpx
from prometheus_client.parser import text_string_to_metric_families

from lab_serving.bench.client import HttpTarget
from lab_serving.bench.harness import Prompt, file_sha256, load_prompts, run_sweep
from lab_serving.clock import Clock, SystemClock

WORKSTREAM_DIR = Path(__file__).resolve().parents[3]
DEFAULT_URL = "http://127.0.0.1:8080"
DEFAULT_OUT = WORKSTREAM_DIR / "results"
DEFAULT_PROMPTS = WORKSTREAM_DIR / "bench" / "prompts.jsonl"
DEFAULT_CONCURRENCY = (1, 4, 16, 64)
DEFAULT_REQUESTS = 50
MAX_RETRIES = 3

TIMEOUT = httpx.Timeout(connect=5.0, write=10.0, read=300.0, pool=None)
LIMITS = httpx.Limits(max_connections=None, max_keepalive_connections=None)

# The sample that carries the backend's name. The service exports it from startup.
BACKEND_SAMPLE = "lab_ttft_seconds_count"
# The name goes into a file name, so it can't hold a separator or start with a dot.
SAFE_BACKEND = re.compile(r"(?!\.)[A-Za-z0-9._-]{1,64}")
# What an HTTP header can carry unchanged.
SAFE_CALLER = re.compile(r"[!-~](?:[ -~]*[!-~])?")


class BenchError(Exception):
    """The run can't start. str() is the reason."""


def check_url(value: str, allow_remote: bool) -> None:
    """Raise BenchError unless value is an http(s) URL the CLI may send load to.

    The URL is parsed by httpx, which also sends the requests, so the host checked here
    is the host connected to.
    """
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL as exc:
        raise BenchError(f"--url is not a valid URL: {exc}") from exc
    if url.scheme not in ("http", "https"):
        raise BenchError("--url must start with http:// or https://")
    if url.userinfo:
        raise BenchError("--url must not contain a user name or password")
    host = url.raw_host.decode("ascii")
    if not host:
        raise BenchError("--url has no host")
    if not allow_remote and not _is_loopback(host):
        raise BenchError(f"--url host {host!r} is not loopback; pass --allow-remote to use it")


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


async def backend_name(base_url: str, client: httpx.AsyncClient) -> str:
    """The one backend the service at base_url reports in /metrics, or BenchError."""
    try:
        response = await client.get(f"{base_url.rstrip('/')}/metrics")
    except httpx.HTTPError as exc:
        raise BenchError(f"GET /metrics failed: {type(exc).__name__}: {exc}") from exc
    if response.status_code != 200:
        raise BenchError(f"GET /metrics returned HTTP {response.status_code}")
    try:
        names = {
            sample.labels["backend"]
            for family in text_string_to_metric_families(response.text)
            for sample in family.samples
            if sample.name == BACKEND_SAMPLE and "backend" in sample.labels
        }
    except (ValueError, IndexError) as exc:  # the parser raises either on malformed text
        raise BenchError("GET /metrics did not return Prometheus text") from exc
    if len(names) != 1:
        raise BenchError(f"/metrics names {len(names)} backends in {BACKEND_SAMPLE}, expected 1")
    name = names.pop()
    if not SAFE_BACKEND.fullmatch(name):
        raise BenchError(f"backend name {name!r} from /metrics is not a safe file name")
    return name


def read_prompts(path: Path) -> tuple[list[Prompt], str]:
    """The prompts in path and the file's hash."""
    try:
        prompts, sha256 = load_prompts(path), file_sha256(path)
    except (OSError, ValueError) as exc:
        raise BenchError(f"cannot read prompts: {exc}") from exc
    if not prompts:
        raise BenchError(f"no prompts in {path}")
    return prompts, sha256


async def bench(
    args: argparse.Namespace, transport: httpx.AsyncBaseTransport | None, clock: Clock
) -> Path:
    """Run the sweep args describe and return the path of the results file."""
    started = datetime.fromtimestamp(clock.now(), UTC).strftime("%Y%m%dT%H%M%SZ")
    prompts, sha256 = read_prompts(args.prompts)
    async with httpx.AsyncClient(
        transport=transport, trust_env=False, timeout=TIMEOUT, limits=LIMITS
    ) as client:
        name = await backend_name(args.url, client)
        path = args.out / f"{started}-{name}.json"
        # Created before the sweep, so a long run can't end with nowhere to write.
        try:
            args.out.mkdir(parents=True, exist_ok=True)
            file = path.open("x", encoding="utf-8")
        except OSError as exc:
            raise BenchError(f"cannot create the results file: {exc}") from exc
        try:
            with file:
                result = await run_sweep(
                    HttpTarget(args.url, client, clock, args.caller, args.priority, name=name),
                    prompts,
                    args.concurrency,
                    args.requests,
                    clock,
                    random.Random(args.seed),
                    MAX_RETRIES,
                    settings=run_settings(args),
                    prompt_file_sha256=sha256,
                )
                file.write(json.dumps(result, indent=2) + "\n")
        except BaseException:
            path.unlink()  # An interrupted run leaves no empty or partial file behind.
            raise
    return path


def run_settings(args: argparse.Namespace) -> dict[str, object]:
    """meta.settings: what the CLI controls, plus every --setting. No URL and no caller."""
    settings: dict[str, object] = {
        "priority": args.priority,
        "requests": args.requests,
        "seed": args.seed,
        "max_retries": MAX_RETRIES,
    }
    for key, value in args.setting:
        if key in settings:
            raise BenchError(f"--setting {key} is already set")
        settings[key] = value
    return settings


# CLI


def _positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        value = 0
    if value < 1:
        raise argparse.ArgumentTypeError(f"{text!r} is not an integer of at least 1")
    return value


def _concurrencies(text: str) -> tuple[int, ...]:
    return tuple(_positive_int(part) for part in text.split(","))


def _setting(text: str) -> tuple[str, str]:
    key, sep, value = text.partition("=")
    if not key or not sep:
        raise argparse.ArgumentTypeError(f"{text!r} is not KEY=VALUE")
    return key, value


def _caller(text: str) -> str:
    if not SAFE_CALLER.fullmatch(text):
        raise argparse.ArgumentTypeError("must be printable ASCII with no space at either end")
    return text


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lab_serving.bench",
        description="Benchmark a running admission service and write one results JSON file.",
    )
    parser.add_argument("--url", default=DEFAULT_URL, help="service URL (default: %(default)s)")
    parser.add_argument(
        "--concurrency",
        type=_concurrencies,
        default=DEFAULT_CONCURRENCY,
        metavar="N,N,...",
        help="concurrency levels, run in order (default: 1,4,16,64)",
    )
    parser.add_argument(
        "--requests",
        type=_positive_int,
        default=DEFAULT_REQUESTS,
        help="requests per level (default: %(default)s)",
    )
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="output directory")
    parser.add_argument("--prompts", type=Path, default=DEFAULT_PROMPTS, help="JSONL prompt file")
    parser.add_argument("--priority", choices=("interactive", "batch"), default="interactive")
    parser.add_argument("--caller", type=_caller, help="sent as X-Lab-Caller, never recorded")
    parser.add_argument("--seed", type=int, default=0, help="retry jitter seed (default: 0)")
    parser.add_argument(
        "--setting",
        type=_setting,
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="record how the service was configured, such as admission_policy=off; repeatable",
    )
    parser.add_argument(
        "--allow-remote", action="store_true", help="allow a URL that is not loopback"
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Clock | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        check_url(args.url, args.allow_remote)
        run_settings(args)
    except BenchError as exc:
        parser.error(str(exc))
    try:
        path = asyncio.run(bench(args, transport, clock if clock is not None else SystemClock()))
    except BenchError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
