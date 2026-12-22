"""``run``: ask every question of a split through the admission service and write one run file.

The service doesn't say which model or sampling it uses, so the person running it states both.
Everything that can be refused is checked before the first question is asked, and nothing is
written unless every question got an answer. Failed answers are data: they are in the file.
"""

import argparse
import asyncio
import ipaddress
import random
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from lab_evals.cases import CASES_ROOT, CATEGORIES, SPLITS, CaseError, dataset_sha256, load_cases
from lab_evals.client import GenerateClient, ServiceError
from lab_evals.runfile import RUN_ID, FileSink
from lab_evals.runner import answer_all
from lab_evals.scorers import load_scorers
from lab_evals.types import Answer, Run, RunInfo

DEFAULT_URL = "http://127.0.0.1:8080"
RESULTS_ROOT = CASES_ROOT.parent / "results"
"""This workstream's run files: ``02-evals/results``."""
WORKSTREAM = CASES_ROOT.parent

TIMEOUT = httpx.Timeout(None, connect=5.0, write=10.0, read=300.0)
RESERVED_SETTINGS = ("backend", "categories")
"""Settings the command fills in itself, so ``--setting`` can't give them."""
_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_LOOPBACK_V4 = ipaddress.ip_network("127.0.0.0/8")
_LOOPBACK_V6 = ipaddress.ip_address("::1")
_GIT_TIMEOUT_S = 30


class UsageError(Exception):
    """An option is refused. str() is the reason. The command exits 2 and asks nothing."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _git(*args: str) -> str:
    """stdout of ``git <args>`` in this workstream. Raises OSError or SubprocessError."""
    result = subprocess.run(
        ["git", *args],
        cwd=WORKSTREAM,
        capture_output=True,
        text=True,
        check=True,
        timeout=_GIT_TIMEOUT_S,
    )
    return result.stdout


@dataclass(frozen=True)
class Environment:
    """What the command takes from the world. Tests replace each part."""

    now: Callable[[], datetime] = _utc_now
    git: Callable[..., str] = _git
    transport: httpx.AsyncBaseTransport | None = None
    """None for a real network connection."""
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    rng: random.Random = field(default_factory=random.Random)


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "run", help="ask every question of a split and write one run file"
    )
    parser.add_argument(
        "--url",
        default=DEFAULT_URL,
        help=f"the admission service, on this machine or through a tunnel (default: {DEFAULT_URL})",
    )
    parser.add_argument("--split", required=True, choices=SPLITS)
    parser.add_argument("--label", required=True, help="ends the run id, such as small-model-16bit")
    for name in ("model", "model-revision", "quantization", "engine", "engine-version"):
        parser.add_argument(f"--{name}", required=True, help="recorded as given")
    parser.add_argument(
        "--sampling",
        action="append",
        required=True,
        metavar="KEY=VALUE",
        help="a sampling setting of the service, such as temperature=0. At least one",
    )
    parser.add_argument(
        "--setting",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="anything else worth recording, such as where=aws",
    )
    parser.add_argument(
        "--category",
        action="append",
        choices=CATEGORIES,
        help="ask only this category. Repeatable (default: all)",
    )
    parser.add_argument("--samples", type=int, default=1, help="times each question is asked")
    parser.add_argument("--concurrency", type=int, default=4, help="questions in flight")
    parser.add_argument("--cases", type=Path, default=CASES_ROOT, help="the questions")
    parser.add_argument("--out", type=Path, default=RESULTS_ROOT, help="where the file goes")
    parser.add_argument(
        "--allow-remote", action="store_true", help="allow a URL that isn't this machine"
    )
    parser.set_defaults(func=run)


def run(args: argparse.Namespace, env: Environment | None = None) -> int:
    env = env or Environment()
    try:
        return _run(args, env)
    except UsageError as exc:
        print(exc, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        # asyncio.run has cancelled every request still running. Nothing was written.
        print("interrupted: nothing written", file=sys.stderr)
        return 130


def _run(args: argparse.Namespace, env: Environment) -> int:
    sampling = parse_pairs(args.sampling, "--sampling")
    settings = parse_pairs(args.setting, "--setting")
    for key in RESERVED_SETTINGS:
        if key in settings:
            raise UsageError(f"--setting {key} is filled in by the command, so it can't be given")
    if args.samples < 1:
        raise UsageError(f"--samples must be at least 1, not {args.samples}")
    if args.concurrency < 1:
        raise UsageError(f"--concurrency must be at least 1, not {args.concurrency}")
    check_url(args.url, allow_remote=args.allow_remote)

    started = env.now().astimezone(UTC)
    run_id = f"{started:%Y%m%dT%H%M%SZ}-{args.label}"
    if RUN_ID.fullmatch(run_id) is None:
        raise UsageError(
            "--label must be 1 to 64 of a-z, 0-9, '.', '_' and '-', starting with a letter or digit"
        )
    path = args.out / f"{run_id}.json"
    if path.exists():
        raise UsageError(f"{path} exists already")

    try:
        everything = load_cases(args.cases, args.split, load_scorers())
    except (CaseError, FileNotFoundError) as exc:
        raise UsageError(str(exc)) from exc
    cases = everything
    if args.category:
        chosen = sorted(set(args.category))
        settings["categories"] = ",".join(chosen)
        cases = tuple(case for case in everything if case.category in chosen)
    if not cases:
        raise UsageError(f"split {args.split} has no questions to ask")

    commit = commit_of(env.git)
    total = len(cases) * args.samples
    progress = _Progress(total)

    async def ask_everything() -> tuple[str, tuple[Answer, ...]]:
        async with http_client(env.transport) as http:
            client = GenerateClient(args.url, http, sleep=env.sleep, rng=env.rng)
            if not await client.ready():
                raise UsageError("the service is not ready: GET /readyz did not answer 200")
            try:
                backend = await client.backend()
            except ServiceError as exc:
                raise UsageError(f"can't tell which backend answers: {exc}") from exc
            answers = await answer_all(
                cases,
                client.ask,
                samples=args.samples,
                concurrency=args.concurrency,
                on_done=progress,
            )
            return backend, answers

    backend, answers = asyncio.run(ask_everything())
    settings["backend"] = backend
    info = RunInfo(
        run_id=run_id,
        started_at=f"{started:%Y-%m-%dT%H:%M:%SZ}",
        split=args.split,
        dataset_sha256=dataset_sha256(everything),
        model=args.model,
        model_revision=args.model_revision,
        quantization=args.quantization,
        engine=args.engine,
        engine_version=args.engine_version,
        sampling=sampling,
        samples=args.samples,
        commit=commit,
        settings=settings,
    )
    FileSink(args.out).write(Run(info=info, answers=answers, scores=()))
    print(path)

    failed = Counter(answer.status for answer in answers if answer.status != "ok")
    by_status = ", ".join(f"{status}: {count}" for status, count in sorted(failed.items()))
    print(
        f"{failed.total()} of {len(answers)} answers failed"
        + (f" ({by_status})" if by_status else ""),
        file=sys.stderr,
    )
    return 1 if failed.total() == len(answers) else 0


def http_client(transport: httpx.AsyncBaseTransport | None) -> httpx.AsyncClient:
    """The client for the service. It ignores proxy variables, so the questions go only to
    the URL that was checked."""
    return httpx.AsyncClient(transport=transport, timeout=TIMEOUT, trust_env=False)


def parse_pairs(pairs: Sequence[str], option: str) -> dict[str, str]:
    """``KEY=VALUE`` options as a dict. A malformed or repeated key is a UsageError."""
    parsed: dict[str, str] = {}
    for pair in pairs:
        key, equals, value = pair.partition("=")
        if not equals or not _KEY.fullmatch(key) or not value:
            raise UsageError(
                f"{option} {pair!r} must be KEY=VALUE, with a KEY of letters, digits, '.', '_' "
                "and '-', and a VALUE that isn't empty"
            )
        if key in parsed:
            raise UsageError(f"{option} {key} is given more than once")
        parsed[key] = value
    return parsed


def check_url(url: str, *, allow_remote: bool) -> None:
    """UsageError unless url is an http(s) URL of this machine, or allow_remote is set.

    A user name or password is always refused. The reasons never quote the URL.
    """
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises ValueError for a port that isn't a number
    except ValueError as exc:
        raise UsageError("--url is not a valid URL") from exc
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise UsageError("--url must be an http or https URL with a host")
    if parts.username is not None or parts.password is not None:
        raise UsageError("--url must not hold a user name or password")
    if not allow_remote and not is_loopback(parts.hostname):
        raise UsageError(
            "--url is not this machine (127.0.0.0/8, ::1 or localhost); "
            "add --allow-remote to send the questions there"
        )


def is_loopback(host: str) -> bool:
    """Whether host is ``localhost``, in ``127.0.0.0/8`` or ``::1``."""
    if host.lower() == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if address.version == 4:
        return address in _LOOPBACK_V4
    return address == _LOOPBACK_V6


DATA_DIRS = ("results", "grading")
"""Directories of this workstream that hold what the commands write, not code: a change there
doesn't make the commit dirty, so a run asked next to earlier, uncommitted run files still
records a clean commit."""

STATUS = ("status", "--porcelain", "--", ":/", *(f":(exclude){d}" for d in DATA_DIRS))
"""``git status`` of the whole repository but ``DATA_DIRS``, relative to this workstream."""


def commit_of(git: Callable[..., str]) -> str:
    """``git rev-parse HEAD``, with ``-dirty`` if anything is uncommitted, or ``unknown``.

    Changes under ``DATA_DIRS``, such as run files not committed yet, don't count.
    """
    try:
        head = git("rev-parse", "HEAD").strip()
        dirty = bool(git(*STATUS).strip())
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    if not head:
        return "unknown"
    return f"{head}-dirty" if dirty else head


class _Progress:
    """Prints ``answered N/M`` to stderr about every tenth of the run."""

    def __init__(self, total: int) -> None:
        self._total = total
        self._step = max(1, total // 10)
        self._done = 0

    def __call__(self, answer: Answer) -> None:
        self._done += 1
        if self._done % self._step == 0 or self._done == self._total:
            print(f"answered {self._done}/{self._total}", file=sys.stderr)
