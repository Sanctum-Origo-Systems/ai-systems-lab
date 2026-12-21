"""``push``: upload a scored run file to Langfuse as a dataset and an experiment run.

Every check runs before anything is created in Langfuse, in this order: the URL is this machine
unless ``--allow-remote`` is given, both keys are set, the ``langfuse`` package is installed,
the run is fully scored with ``samples`` 1 and the questions in ``--cases`` hash to the run's,
the run wasn't pushed before unless ``--again`` is given, and the keys work (``auth_check``).
After a push in which every answer came back as an item result, the empty file
``02-evals/.pushed/<run id>`` records it.

The secret key never appears in the output: every message, an exception's from the client
included, has it replaced before it is printed.

Exit code 0 when pushed; 1 when the upload failed or some answers have no item result, and then
no marker is written; 2, before anything is created, for input or settings that are refused.
"""

import argparse
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from labkit.settings import LabSettings, SettingsError, load_settings
from pydantic import Field, SecretStr

from lab_evals.cases import CASES_ROOT, CaseError, dataset_sha256, load_cases
from lab_evals.commands.run import UsageError, is_loopback
from lab_evals.langfuse_sink import LangfuseClient, LangfuseSink
from lab_evals.runfile import load_run
from lab_evals.scorers import load_scorers
from lab_evals.types import Case, Run

DEFAULT_URL = "http://127.0.0.1:3001"
PUSHED_ROOT = CASES_ROOT.parent / ".pushed"
"""One empty file per pushed run, named after its run id: ``02-evals/.pushed``."""
REDACTED = "[redacted]"


class PushSettings(LabSettings):
    """Where Langfuse is and its project's keys, from the LANGFUSE_* variables."""

    service_name: str = "lab-evals-push"
    langfuse_base_url: str = Field(default=DEFAULT_URL, validation_alias="LANGFUSE_BASE_URL")
    langfuse_public_key: str | None = Field(default=None, validation_alias="LANGFUSE_PUBLIC_KEY")
    langfuse_secret_key: SecretStr | None = Field(
        default=None, validation_alias="LANGFUSE_SECRET_KEY"
    )


@dataclass(frozen=True)
class Sdk:
    """What the command takes from the ``langfuse`` package."""

    client: Callable[..., Any]
    """Called with ``base_url``, ``public_key`` and ``secret_key``: ``langfuse.Langfuse``."""
    evaluation: Callable[..., Any]
    """Builds one evaluator result: ``langfuse.Evaluation``."""


def import_sdk() -> Sdk:
    """The ``langfuse`` package's client and evaluation class. Raises ImportError without it."""
    import langfuse  # optional: only this command needs it, so it is imported here

    return Sdk(client=langfuse.Langfuse, evaluation=langfuse.Evaluation)


@dataclass(frozen=True)
class Environment:
    """What the command takes from the world. Tests replace each part."""

    import_sdk: Callable[[], Sdk] = import_sdk
    pushed_root: Path = PUSHED_ROOT


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "push", help="upload a scored run file to Langfuse as a dataset and an experiment run"
    )
    parser.add_argument("run_file", type=Path, metavar="RUN_FILE", help="the run to upload")
    parser.add_argument(
        "--cases",
        type=Path,
        default=CASES_ROOT,
        help="the questions the run asked (default: this workstream's cases/)",
    )
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="allow a LANGFUSE_BASE_URL that isn't this machine",
    )
    parser.add_argument("--again", action="store_true", help="upload a run that was pushed before")
    parser.set_defaults(func=run)


class _Failed(Exception):
    """The upload failed after it started. str() is the reason. The command exits 1."""


def run(args: argparse.Namespace, env: Environment | None = None) -> int:
    env = env or Environment()
    try:
        settings = load_settings(PushSettings)
    except SettingsError as exc:
        print(f"push: {exc}", file=sys.stderr)
        return 2
    secret = settings.langfuse_secret_key
    secret_value = "" if secret is None else secret.get_secret_value()

    def say(message: str, *, err: bool = False) -> None:
        print(redact(message, secret_value), file=sys.stderr if err else sys.stdout)

    try:
        _run(args, env, settings, say)
    except UsageError as exc:
        say(f"push: {exc}", err=True)
        return 2
    except _Failed as exc:
        say(f"push: {exc}", err=True)
        return 1
    return 0


def redact(text: str, secret: str) -> str:
    """``text`` with every copy of ``secret`` replaced by REDACTED."""
    return text.replace(secret, REDACTED) if secret else text


def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def _run(
    args: argparse.Namespace,
    env: Environment,
    settings: PushSettings,
    say: Callable[[str], None],
) -> None:
    url = settings.langfuse_base_url
    check_base_url(url, allow_remote=args.allow_remote)
    public_key = settings.langfuse_public_key
    if not public_key:
        raise UsageError("LANGFUSE_PUBLIC_KEY is not set: it is the Langfuse project's public key")
    secret = settings.langfuse_secret_key
    if secret is None or not secret.get_secret_value():
        raise UsageError("LANGFUSE_SECRET_KEY is not set: it is the Langfuse project's secret key")

    try:
        sdk = env.import_sdk()
    except ImportError:
        raise UsageError(
            "the langfuse package is not installed: the --extra langfuse extra is missing, "
            "so run uv run --package lab-evals --extra langfuse python -m lab_evals push ..."
        ) from None

    path: Path = args.run_file
    try:
        scored = load_run(path)
    except OSError as exc:
        raise UsageError(f"{path}: {exc.strerror or exc}") from None
    except ValueError as exc:
        raise UsageError(f"{path}: {exc}") from None
    cases = _check_run(scored, args.cases)

    marker = env.pushed_root / scored.info.run_id
    if marker.exists() and not args.again:
        raise UsageError(
            f"run {scored.info.run_id} was pushed before ({marker} exists): "
            "add --again to upload it again"
        )

    say(f"pushing run {scored.info.run_id} to {url}")
    try:
        client: LangfuseClient = sdk.client(
            base_url=url, public_key=public_key, secret_key=secret.get_secret_value()
        )
        authorized = client.auth_check()
    except Exception as exc:
        # Any SDK error, which can quote the key: say() redacts it, and no traceback is shown.
        raise UsageError(f"could not check the keys at {url}: {_describe(exc)}") from None
    if authorized is not True:
        raise UsageError(f"Langfuse at {url} refused the keys: nothing was uploaded")

    sink = LangfuseSink(client, cases, sdk.evaluation)
    try:
        sink.write(scored)
    except Exception as exc:
        raise _Failed(f"the upload failed, no marker written: {_describe(exc)}") from None

    sent = len(scored.answers)
    returned = sink.item_results or 0
    if returned < sent:
        raise _Failed(
            f"{sent - returned} of {sent} answers have no item result in Langfuse: "
            "no marker written, push again with --again"
        )
    env.pushed_root.mkdir(parents=True, exist_ok=True)
    marker.touch()
    say(f"pushed {sent} answers of run {scored.info.run_id}")


def check_base_url(url: str, *, allow_remote: bool) -> None:
    """UsageError unless url is an http(s) URL of this machine, or allow_remote is set.

    A user name or password is always refused, since the URL is printed.
    """
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises ValueError for a port that isn't a number
    except ValueError:
        raise UsageError("LANGFUSE_BASE_URL is not a valid URL") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise UsageError("LANGFUSE_BASE_URL must be an http or https URL with a host")
    if parts.username is not None or parts.password is not None:
        raise UsageError("LANGFUSE_BASE_URL must not hold a user name or password")
    if not allow_remote and not is_loopback(parts.hostname):
        raise UsageError(
            f"LANGFUSE_BASE_URL {url} is not this machine (127.0.0.0/8, ::1 or localhost); "
            "add --allow-remote to upload the run there"
        )


def _check_run(run: Run, root: Path) -> tuple[Case, ...]:
    """The run's questions, or UsageError if the run can't be uploaded as it is."""
    info = run.info
    scored = {(score.case_id, score.sample) for score in run.scores}
    missing = sum((a.case_id, a.sample) not in scored for a in run.answers)
    if missing:
        raise UsageError(
            f"{missing} of {len(run.answers)} answers have no score: run score and judge on "
            f"run {info.run_id} before pushing it"
        )
    if info.samples != 1:
        raise UsageError(
            f"run {info.run_id} has samples {info.samples}: only runs with samples 1 can be "
            "pushed, since each question is one dataset item"
        )
    try:
        cases = load_cases(root, info.split, load_scorers())
    except CaseError as exc:
        raise UsageError(
            f"{root}: {len(exc.problems)} problem(s) with the questions, see check-cases"
        ) from None
    except OSError as exc:
        raise UsageError(f"{root}: {exc.strerror or exc}") from None
    if dataset_sha256(cases) != info.dataset_sha256:
        raise UsageError(
            f"the questions in {root} are not the ones run {info.run_id} asked: "
            "their dataset_sha256 differs from the run's"
        )
    known = {case.id for case in cases}
    for answer in run.answers:
        if answer.case_id not in known:
            raise UsageError(f"the run answers {answer.case_id}, which isn't in {root}")
    return cases
