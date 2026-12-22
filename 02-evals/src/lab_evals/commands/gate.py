"""``gate``: compare one candidate run with the approved one and print pass, fail or can't tell.

Exit code 0 is pass, 1 fail, 3 can't tell, and 2 input that can't be compared. The command only
reads: ``baseline.json`` is changed by hand, in a reviewed commit.
"""

import argparse
import datetime
import json
import re
import sys
from pathlib import Path
from typing import Any

from lab_evals import compare as compare_module
from lab_evals.cases import CASES_ROOT, CaseError, load_cases
from lab_evals.compare import Comparison, Verdict, compare, decide
from lab_evals.runfile import load_run
from lab_evals.scorers import load_scorers

EXIT_CODES = {Verdict.PASS: 0, Verdict.FAIL: 1, Verdict.CANNOT_TELL: 3}
INVALID = 2
VERDICT_TEXT = {Verdict.PASS: "pass", Verdict.FAIL: "fail", Verdict.CANNOT_TELL: "can't tell"}
"""The verdict in the printed output. ``Verdict.value`` is the form for JSON and stays as it is."""

_BASELINE_FIELDS = ("run", "approved", "reason")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


class _InputError(Exception):
    """Input the gate can't compare. str() is the one line to print."""


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "gate", help="compare a run with the approved one: pass, fail or can't tell"
    )
    parser.add_argument("candidate", type=Path, help="the run file to judge")
    parser.add_argument(
        "--baseline",
        type=Path,
        default=None,
        help="the run file to compare with (default: the run that baseline.json names)",
    )
    parser.add_argument(
        "--judge-check",
        type=Path,
        default=None,
        help="the output of judge-check. Without a trusted one, open questions don't count",
    )
    parser.add_argument(
        "--cases",
        type=Path,
        default=CASES_ROOT,
        help="the directory with test/ (default: this workstream's cases/)",
    )
    parser.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    try:
        comparison = _compare(args)
    except _InputError as exc:
        print(f"gate: {exc}", file=sys.stderr)
        return INVALID
    verdict, reason = decide(comparison)
    print(render(comparison, verdict, reason), end="")
    return EXIT_CODES[verdict]


def _compare(args: argparse.Namespace) -> Comparison:
    baseline_path = args.baseline or _approved_run(compare_module.BASELINE_FILE)
    baseline = _load_run(baseline_path, "baseline")
    candidate = _load_run(args.candidate, "candidate")
    trusted_judge = None if args.judge_check is None else _trusted_judge(args.judge_check)
    try:
        cases = load_cases(args.cases, "test", load_scorers())
    except CaseError as exc:
        raise _InputError(
            f"{args.cases}: {len(exc.problems)} problem(s) with the questions, see check-cases"
        ) from exc
    except OSError as exc:
        raise _InputError(f"{args.cases}: {_os_error(exc)}") from exc
    try:
        return compare(baseline, candidate, cases, trusted_judge=trusted_judge)
    except ValueError as exc:
        raise _InputError(f"can't compare: {exc}") from exc


def _os_error(exc: OSError) -> str:
    return exc.strerror or str(exc)


def _load_run(path: Path, name: str):
    try:
        return load_run(path)
    except OSError as exc:
        raise _InputError(f"{name} {path}: {_os_error(exc)}") from exc
    except ValueError as exc:
        raise _InputError(f"{name} {path}: {exc}") from exc


def _read_json(path: Path) -> Any:
    try:
        text = path.read_bytes().decode("utf-8")
        return json.loads(text)
    except OSError as exc:
        raise _InputError(f"{path}: {_os_error(exc)}") from exc
    except UnicodeDecodeError as exc:
        raise _InputError(f"{path}: not UTF-8 text") from exc
    except (ValueError, RecursionError) as exc:
        raise _InputError(f"{path}: invalid JSON: {exc}") from exc


def _approved_run(path: Path) -> Path:
    """The run file that ``baseline.json`` names, relative to the directory it is in."""
    raw = _read_json(path)
    if not isinstance(raw, dict):
        raise _InputError(f"{path}: must be a JSON object")
    for name in _BASELINE_FIELDS:
        if name not in raw:
            raise _InputError(f"{path}: missing field {name}")
    for name in raw:
        if name not in _BASELINE_FIELDS:
            raise _InputError(f"{path}: unknown field {name}")
    for name in _BASELINE_FIELDS:
        if not isinstance(raw[name], str) or not raw[name].strip():
            raise _InputError(f"{path}: {name} must be a string that isn't blank")
    if not _is_date(raw["approved"]):
        raise _InputError(f"{path}: approved must be a date YYYY-MM-DD")
    run = Path(raw["run"])
    if run.is_absolute():
        raise _InputError(f"{path}: run must be a path relative to {path.parent.name}/")
    return path.parent / run


def _is_date(text: str) -> bool:
    if _DATE.fullmatch(text) is None:
        return False
    try:
        datetime.date.fromisoformat(text)
    except ValueError:
        return False
    return True


def _trusted_judge(path: Path) -> str | None:
    """The judge's name if the check trusts it, else None."""
    raw = _read_json(path)
    if not isinstance(raw, dict):
        raise _InputError(f"{path}: must be a JSON object")
    judge, trusted = raw.get("judge"), raw.get("trusted")
    if not isinstance(judge, str) or not judge:
        raise _InputError(f"{path}: judge must be a string that isn't empty")
    if not isinstance(trusted, bool):
        raise _InputError(f"{path}: trusted must be true or false")
    return judge if trusted else None


def _percent(value: float) -> str:
    return f"{value * 100:.1f}%"


def _share(passed: int, judged: int) -> str:
    if judged == 0:
        return "none judged"
    return f"{_percent(passed / judged)} ({passed} of {judged} judged)"


def _ids(ids: tuple[str, ...]) -> str:
    return ", ".join(ids) if ids else "none"


def _over_groups(c: Comparison) -> str:
    if c.groups == c.questions:
        return ""
    return f", over {c.groups} groups: a question and its noisy twin are one"


def _widened(c: Comparison) -> str:
    if c.groups == c.questions:
        return ""
    return f", widened for twins that change together (design effect {c.design_effect:.2f})"


def render(c: Comparison, verdict: Verdict, reason: str) -> str:
    """The comparison and the verdict as Markdown."""
    lines = [
        f"## Gate: {c.candidate_run} against {c.baseline_run}",
        "",
        "| | Baseline | Candidate |",
        "|---|---|---|",
        f"| Run | {c.baseline_run} | {c.candidate_run} |",
        f"| Pass rate | {_percent(c.baseline_rate)} | {_percent(c.candidate_rate)} |",
        "",
        f"- Questions compared: {c.questions}",
        f"- Gained, fail to pass: {c.gained}",
        f"- Lost, pass to fail: {c.lost}",
        f"- Answers with a different text: {c.changed_texts} of {c.answers}",
        f"- McNemar exact p-value: {c.p_value:.3g}{_over_groups(c)}",
        f"- Difference in pass rate: {c.interval.estimate * 100:+.1f} points, 95% interval "
        f"{c.interval.low * 100:+.1f} to {c.interval.high * 100:+.1f}{_widened(c)}",
        f"- Must-pass questions the candidate fails: {_ids(c.must_pass_failed)}",
    ]
    if c.judge_counted:
        lines.append(f"- Open questions: counted, judged by the trusted judge {c.judge}")
    elif c.left_out is not None:
        out = c.left_out
        lines.append(
            f"- Open questions: {out.questions} left out of every number above, must-pass "
            "included, because no trusted judge check was given. Pass rate: baseline "
            f"{_share(out.baseline_passed, out.baseline_judged)}, candidate "
            f"{_share(out.candidate_passed, out.candidate_judged)}"
        )
    lines += [
        "",
        "Gained: " + _ids(c.gained_ids),
        "",
        "Lost: " + _ids(c.lost_ids),
        "",
        f"**Verdict: {VERDICT_TEXT[verdict]}.** {reason[:1].upper()}{reason[1:]}.",
    ]
    return "\n".join(lines) + "\n"
