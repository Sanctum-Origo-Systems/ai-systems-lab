"""A Markdown report of one or more runs over the same questions, one column per run.

The report says how good each run was, how sure we can be, where it failed and, when the
questions have noisy twins, how much careless typing costs. It never adds
code-graded and judge-graded questions into one number, and it never prints a prompt or an
answer. The output depends only on its inputs: the runs stay in the order given.
"""

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import get_args

from lab_evals.cases import CATEGORIES, dataset_sha256
from lab_evals.stats import mcnemar_exact, paired_difference, wilson
from lab_evals.types import JUDGE, Answer, AnswerStatus, Case, Category, Run, Score

MIN_FOR_THIRDS = 15
"""Fewer judged open answers than this are too few to cut into thirds."""
MAX_FAILURES = 20
"""Failed ids listed per category and run. The rest are only counted."""
PRECISE_FROM = 1000
"""From this many questions on, percentages have one decimal. Below it they have none."""
HASH_CHARS = 12

FAILED_STATUSES: tuple[AnswerStatus, ...] = tuple(
    status for status in get_args(AnswerStatus) if status != "ok"
)
_THIRDS = ("shortest third", "middle third", "longest third")
_LINE_BREAKS = re.compile("[\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029]+")


class ReportError(ValueError):
    """The runs can't be reported, or not side by side. str() says why."""


def escape(value: str) -> str:
    """value as the text of one Markdown table cell: line breaks become one space, and
    backslashes, pipes and backticks are escaped, so it can't end the cell or the row."""
    flat = _LINE_BREAKS.sub(" ", value)
    return flat.replace("\\", "\\\\").replace("|", "\\|").replace("`", "\\`")


def check_comparable(runs: Sequence[Run]) -> None:
    """ReportError unless the runs asked the same questions of the same split, on the same
    backend. A run without a backend is never beside one that has one."""
    if not runs:
        raise ReportError("there is no run to report")
    first = runs[0].info
    for run in runs[1:]:
        info = run.info
        if info.split != first.split:
            raise ReportError(
                f"runs over different splits can't share a table: {first.run_id} is "
                f"{first.split}, {info.run_id} is {info.split}"
            )
        if info.dataset_sha256 != first.dataset_sha256:
            raise ReportError(
                f"runs over different questions can't share a table: {first.run_id} asked "
                f"{first.dataset_sha256[:HASH_CHARS]}, {info.run_id} asked "
                f"{info.dataset_sha256[:HASH_CHARS]}"
            )
        mine, theirs = first.settings.get("backend"), info.settings.get("backend")
        if mine != theirs:
            raise ReportError(
                f"runs from different backends can't share a table: {first.run_id} has "
                f"{_backend_name(mine)}, {info.run_id} has {_backend_name(theirs)}"
            )


def _backend_name(backend: str | None) -> str:
    return "no backend" if backend is None else f"backend {backend[:64]!r}"


@dataclass(frozen=True)
class _Graded:
    """One answer of a run, with its case and how it was graded."""

    answer: Answer
    case: Case
    passed: bool | None
    """None for an open answer the judge hasn't graded."""


def _grade(run: Run, cases: Mapping[str, Case]) -> list[_Graded]:
    scores: dict[tuple[str, int], Score] = {
        (score.case_id, score.sample): score for score in run.scores
    }
    graded: list[_Graded] = []
    for answer in run.answers:
        case = cases.get(answer.case_id)
        if case is None:
            raise ReportError(
                f"run {run.info.run_id} has an answer for case {answer.case_id[:80]!r}, "
                "which isn't one of the questions"
            )
        score = scores.get((answer.case_id, answer.sample))
        if answer.status != "ok":
            passed: bool | None = False  # a failed request is a failed answer
        elif score is not None:
            passed = score.passed
        elif case.scorer == JUDGE:
            passed = None
        else:
            raise ReportError(
                f"run {run.info.run_id} isn't scored: case {case.id} sample {answer.sample} "
                "has no score. Run python -m lab_evals score on it first"
            )
        graded.append(_Graded(answer, case, passed))
    return graded


@dataclass(frozen=True)
class _Column:
    run: Run
    graded: list[_Graded]
    thirds: tuple[list[_Graded], ...] | None
    """The judged open answers by length, or None if there are too few."""

    @property
    def with_range(self) -> bool:
        return self.run.info.samples == 1


def _rate(column: _Column, graded: Sequence[_Graded]) -> str:
    """``passed/total, rate (low to high)`` over the graded answers, or ``-`` without any."""
    counted = [item for item in graded if item.passed is not None]
    total = len(counted)
    if total == 0:
        return "-"
    passed = sum(1 for item in counted if item.passed)
    questions = len({item.case.id for item in counted})
    places = 0 if questions < PRECISE_FROM else 1

    def percent(value: float) -> str:
        return f"{value * 100:.{places}f}%"

    text = f"{passed}/{total}, {percent(passed / total)}"
    if column.with_range:
        interval = wilson(passed, total)
        text += f" ({percent(interval.low)} to {percent(interval.high)})"
    return text


def _table(
    columns: Sequence[_Column], rows: Sequence[tuple[str, Callable[[_Column], str]]]
) -> list[str]:
    """A Markdown table with one column per run. Every cell is escaped."""
    lines = [
        "| | " + " | ".join(escape(column.run.info.run_id) for column in columns) + " |",
        "|---|" + "---|" * len(columns),
    ]
    for label, cell in rows:
        cells = [escape(label), *(escape(cell(column)) for column in columns)]
        lines.append("| " + " | ".join(cells) + " |")
    return lines


def _setup(columns: Sequence[_Column]) -> list[str]:
    def info(get: Callable[[Run], str]) -> Callable[[_Column], str]:
        return lambda column: get(column.run)

    rows = [
        ("model", info(lambda run: run.info.model)),
        ("revision", info(lambda run: run.info.model_revision)),
        ("quantization", info(lambda run: run.info.quantization)),
        ("engine", info(lambda run: f"{run.info.engine} {run.info.engine_version}")),
        ("backend", info(lambda run: run.info.settings.get("backend", "-"))),
        (
            "sampling",
            info(lambda run: ", ".join(f"{k}={v}" for k, v in sorted(run.info.sampling.items()))),
        ),
        ("split", info(lambda run: run.info.split)),
        ("samples", info(lambda run: str(run.info.samples))),
        ("commit", info(lambda run: run.info.commit)),
        ("questions", info(lambda run: run.info.dataset_sha256[:HASH_CHARS])),
    ]
    return ["## Setup", "", *_table(columns, rows)]


def _pass_rate(columns: Sequence[_Column], cases: Sequence[Case]) -> list[str]:
    code_categories = _categories(case for case in cases if case.scorer != JUDGE)
    has_judged = any(case.scorer == JUDGE for case in cases)

    def where(keep: Callable[[_Graded], bool]) -> Callable[[_Column], str]:
        return lambda column: _rate(column, [item for item in column.graded if keep(item)])

    def not_judged(column: _Column) -> str:
        return str(sum(1 for item in column.graded if item.passed is None))

    def code_graded(item: _Graded) -> bool:
        return item.case.scorer != JUDGE

    rows: list[tuple[str, Callable[[_Column], str]]] = [
        (category, where(lambda item, c=category: code_graded(item) and item.case.category == c))
        for category in code_categories
    ]
    if code_categories:
        rows.append(("all code-graded", where(code_graded)))
    if has_judged:
        rows.append(("open, graded by the AI judge", where(lambda item: not code_graded(item))))
        rows.append(("open, not judged yet (not in the rate)", not_judged))

    lines = [
        "## Pass rate",
        "",
        "Each cell is passed/total, the pass rate and its 95% range (Wilson). Code-graded and "
        "judge-graded questions are never added together. A failed request counts as a failed "
        "answer.",
        "",
        *_table(columns, rows),
    ]
    repeated = [column.run.info for column in columns if not column.with_range]
    if repeated:
        lines.append("")
        lines.extend(
            f"{info.run_id} asked each question {info.samples} times. Its rates are over every "
            "answer and have no range, because repeated answers to one question aren't "
            "independent."
            for info in repeated
        )
    return lines


def _never_came(columns: Sequence[_Column]) -> list[str]:
    def count(keep: Callable[[Answer], bool]) -> Callable[[_Column], str]:
        return lambda column: str(sum(1 for item in column.graded if keep(item.answer)))

    rows: list[tuple[str, Callable[[_Column], str]]] = [
        ("answers asked", count(lambda answer: True)),
        ("failed requests", count(lambda answer: answer.status != "ok")),
        *(
            (f"status {status}", count(lambda answer, s=status: answer.status == s))
            for status in FAILED_STATUSES
        ),
        (
            "cut off at max_tokens",
            count(lambda answer: answer.cut_off),
        ),
    ]
    return ["## Answers that never came", "", *_table(columns, rows)]


def _thirds(graded: Sequence[_Graded]) -> tuple[list[_Graded], ...] | None:
    """The judged open answers cut by length into thirds, or None if there are too few.

    Answers are ranked by characters, then case id, then sample. When the count doesn't divide
    by three, the first thirds get the extra one.
    """
    judged = sorted(
        (
            item
            for item in graded
            if item.case.scorer == JUDGE and item.answer.status == "ok" and item.passed is not None
        ),
        key=lambda item: (len(item.answer.text), item.case.id, item.answer.sample),
    )
    if len(judged) < MIN_FOR_THIRDS:
        return None
    size, extra = divmod(len(judged), 3)
    parts: list[list[_Graded]] = []
    start = 0
    for index in range(3):
        end = start + size + (1 if index < extra else 0)
        parts.append(judged[start:end])
        start = end
    return tuple(parts)


def _by_length(columns: Sequence[_Column]) -> list[str]:
    def third(index: int) -> Callable[[_Column], str]:
        def cell(column: _Column) -> str:
            parts = column.thirds
            return "too few" if parts is None else _rate(column, parts[index])

        return cell

    rows = [(label, third(index)) for index, label in enumerate(_THIRDS)]
    lines = [
        "## Pass rate by answer length",
        "",
        "The open questions the judge graded, cut by rank into thirds by characters. A judge "
        "that likes long answers passes more of the longest third.",
        "",
        *_table(columns, rows),
    ]
    if any(column.thirds is None for column in columns):
        lines.extend(
            ["", f"A run with fewer than {MIN_FOR_THIRDS} judged open answers has too few to cut."]
        )
    return lines


def _failures(columns: Sequence[_Column], cases: Sequence[Case]) -> list[str]:
    def failed(category: Category) -> Callable[[_Column], str]:
        def cell(column: _Column) -> str:
            mine = [item for item in column.graded if item.case.category == category]
            if not mine:
                return "-"
            ids = sorted({item.case.id for item in mine if item.passed is False})
            if not ids:
                return "none"
            text = ", ".join(ids[:MAX_FAILURES])
            if len(ids) > MAX_FAILURES:
                text += f" and {len(ids) - MAX_FAILURES} more"
            return text

        return cell

    rows = [(category, failed(category)) for category in _categories(cases)]
    return [
        "## Failures",
        "",
        f"The questions with a failed answer, at most {MAX_FAILURES} per category.",
        "",
        *_table(columns, rows),
    ]


def _twins(columns: Sequence[_Column], cases: Sequence[Case]) -> list[str]:
    """Each run's noisy twins against their clean questions, by category."""
    by_id = {case.id: case for case in cases}
    pairs = [(by_id[case.twin], case) for case in cases if case.twin in by_id]
    code = [pair for pair in pairs if pair[0].scorer != JUDGE]
    judged = [pair for pair in pairs if pair[0].scorer == JUDGE]

    def cell(chosen: Sequence[tuple[Case, Case]]) -> Callable[[_Column], str]:
        def text(column: _Column) -> str:
            if not column.with_range:
                return "-"
            passed = {item.case.id: item.passed for item in column.graded}
            graded = [
                (passed[clean.id], passed[noisy.id])
                for clean, noisy in chosen
                if passed.get(clean.id) is not None and passed.get(noisy.id) is not None
            ]
            if not graded:
                return "-"
            total = len(graded)
            clean_only = sum(1 for clean, noisy in graded if clean and not noisy)
            noisy_only = sum(1 for clean, noisy in graded if noisy and not clean)
            interval = paired_difference(noisy_only, clean_only, total)
            clean_passed = sum(1 for clean, _ in graded if clean)
            noisy_passed = sum(1 for _, noisy in graded if noisy)
            return (
                f"clean {clean_passed}/{total}, noisy {noisy_passed}/{total}: "
                f"{interval.estimate * 100:+.1f} points ({interval.low * 100:+.1f} to "
                f"{interval.high * 100:+.1f}), {clean_only} clean only, {noisy_only} noisy only, "
                f"p {mcnemar_exact(noisy_only, clean_only):.2g}"
            )

        return text

    rows: list[tuple[str, Callable[[_Column], str]]] = [
        (category, cell([pair for pair in code if pair[0].category == category]))
        for category in _categories(clean for clean, _ in code)
    ]
    if code:
        rows.append(("all code-graded", cell(code)))
    if judged:
        rows.append(("open, graded by the AI judge", cell(judged)))
    lines = [
        "## Clean and noisy",
        "",
        "Every question has a noisy twin: the same task, typed carelessly, with the same right "
        "answer. Each cell pairs them within one run: passed/total of the clean questions and of "
        "their twins, the noisy pass rate minus the clean one with its 95% interval "
        "(Bonett-Price), how many pairs passed only clean or only noisy, and the McNemar exact "
        "p-value. A drop says careless typing costs answers. Only pairs with both answers "
        "graded count.",
        "",
        *_table(columns, rows),
    ]
    if any(not column.with_range for column in columns):
        lines.extend(["", "A run that asked each question more than once has no pairs: `-`."])
    return lines


def _categories(cases: Iterable[Case]) -> list[Category]:
    """The categories of cases, in the order of ``Category``."""
    present = {case.category for case in cases}
    return [category for category in CATEGORIES if category in present]


def render(runs: Sequence[Run], cases: Sequence[Case]) -> str:
    """The Markdown report of runs over cases, the questions they asked.

    Raises ReportError if the runs can't share a table, if cases aren't the questions they
    asked, or if a code-graded answer that came has no score.
    """
    check_comparable(runs)
    if dataset_sha256(cases) != runs[0].info.dataset_sha256:
        raise ReportError(
            f"the questions given aren't the ones {runs[0].info.run_id} asked: their hash is "
            f"{dataset_sha256(cases)[:HASH_CHARS]}, not "
            f"{runs[0].info.dataset_sha256[:HASH_CHARS]}"
        )
    by_id = {case.id: case for case in cases}
    columns = []
    for run in runs:
        graded = _grade(run, by_id)
        columns.append(_Column(run, graded, _thirds(graded)))
    sections = [
        ["# Eval report"],
        _setup(columns),
        _pass_rate(columns, cases),
        *([_twins(columns, cases)] if any(case.noisy for case in cases) else []),
        _never_came(columns),
        _by_length(columns),
        _failures(columns, cases),
    ]
    return "\n\n".join("\n".join(section) for section in sections) + "\n"
