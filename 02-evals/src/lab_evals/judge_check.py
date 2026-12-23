"""Check the AI judge against the grades a person gave by hand, on the same answers.

``check_judge`` pairs each item of a graded sheet with the judge's score for the same answer,
found through ``key.json`` in the runs, and counts them in a 2 by 2 table: the person in rows,
the judge in columns, pass first. Agreement alone flatters a judge that always says pass, so the
decision is on Cohen's kappa, agreement beyond luck: the judge is trusted only if kappa is at
least ``BAR``. An undefined kappa, when both put every answer in one category, is never trusted.

When round 2 is complete, the person's round 1 grades against their round 2 grades of the same
items give the same numbers. That is the ceiling: no judge can be expected to agree with the
person more than the person agrees with themselves.

An item whose answer wasn't ``ok`` or was cut off at ``max_tokens`` is refused: the judge fails
those without asking, so they would measure the rule, not the judge. ``draw_sheet`` never draws
them, so only a sheet drawn before that rule (#335) can hold one.

The result holds counts, rates and item numbers only, never an answer, a question or a note.
"""

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lab_evals.grading.grades import Grade, latest
from lab_evals.grading.sheet import Key, KeyEntry, Sheet
from lab_evals.grading.worksheet import round_items
from lab_evals.stats import cohens_kappa
from lab_evals.types import JUDGE, Run, Score, scorer_base

SCHEMA = 1
BAR = 0.6
"""The lowest kappa at which the judge is trusted."""
THIRDS = ("shortest", "middle", "longest")


class JudgeCheckError(ValueError):
    """The judge can't be checked with this input. str() is one line."""


@dataclass(frozen=True, kw_only=True)
class Agreement:
    """How two graders agree on the same items."""

    items: int
    table: tuple[tuple[int, int], tuple[int, int]]
    """Counts: the first grader in rows, the second in columns, pass first."""
    agreement: float
    kappa: float | None
    """None when both graders put every item in the same single category."""
    kappa_low: float | None
    kappa_high: float | None


@dataclass(frozen=True, kw_only=True)
class SetupAgreement:
    setup: str
    """``model model_revision quantization sampling``, as the sheet's draw groups runs."""
    items: int
    agreement: float


@dataclass(frozen=True, kw_only=True)
class Third:
    """One third of the items by the length of their answer."""

    third: str
    items: int
    judge_pass_rate: float | None
    """None for a third without items."""
    person_pass_rate: float | None


@dataclass(frozen=True, kw_only=True)
class JudgeCheck:
    sheet_id: str
    judge: str
    """The judge's full name, as the gate matches it."""
    overall: Agreement
    """The person in rows, the judge in columns."""
    trusted: bool
    self_agreement: Agreement | None
    """The person's round 1 in rows, round 2 in columns. None without round 2 grades."""
    by_model: tuple[SetupAgreement, ...]
    by_length: tuple[Third, ...]
    judge_too_kind: tuple[str, ...]
    """Items the judge passed and the person failed."""
    judge_too_strict: tuple[str, ...]
    """Items the judge failed and the person passed."""


def agreement(pairs: Iterable[tuple[bool, bool]]) -> Agreement:
    """The table, agreement and kappa of (row grader passed, column grader passed) pairs."""
    pairs = list(pairs)
    if not pairs:
        raise ValueError("no items to compare")
    counts = [[0, 0], [0, 0]]
    for row, column in pairs:
        counts[0 if row else 1][0 if column else 1] += 1
    table = ((counts[0][0], counts[0][1]), (counts[1][0], counts[1][1]))
    kappa = cohens_kappa(table)
    if kappa is None:
        # Both graders put every item in one category, so they agree on all of them.
        return Agreement(
            items=len(pairs),
            table=table,
            agreement=1.0,
            kappa=None,
            kappa_low=None,
            kappa_high=None,
        )
    return Agreement(
        items=len(pairs),
        table=table,
        agreement=kappa.agreement,
        kappa=kappa.value,
        kappa_low=kappa.low,
        kappa_high=kappa.high,
    )


def _setup_name(run: Run) -> str:
    info = run.info
    sampling = ",".join(f"{key}={value}" for key, value in sorted(info.sampling.items()))
    return f"{info.model} {info.model_revision} {info.quantization} {sampling}"


def _round_one(sheet: Sheet, grades: Sequence[Grade]) -> dict[str, bool]:
    done = latest(grades, 1)
    missing = [item.item for item in sheet.items if item.item not in done]
    if missing:
        raise JudgeCheckError(
            f"round 1 has {len(sheet.items) - len(missing)} of {len(sheet.items)} items graded, "
            f"still empty: {_ids(missing)}"
        )
    return {item: grade.passed for item, grade in done.items()}


def _round_two(sheet: Sheet, grades: Sequence[Grade]) -> dict[str, bool] | None:
    """Round 2's grades of its drawn items, or None when it has none. Raises if incomplete."""
    done = latest(grades, 2)
    if not done:
        return None
    drawn = [item.item for item in round_items(sheet, 2)]
    missing = sorted(item for item in drawn if item not in done)
    if missing:
        raise JudgeCheckError(
            f"round 2 has {len(drawn) - len(missing)} of {len(drawn)} items graded, still "
            f"empty: {_ids(missing)}. Finish it, or check without round 2 by leaving "
            "its grades out"
        )
    return {item: done[item].passed for item in drawn}


def _index_runs(runs: Sequence[Run]) -> dict[str, Run]:
    by_id: dict[str, Run] = {}
    for run in runs:
        run_id = run.info.run_id
        if run_id in by_id:
            raise JudgeCheckError(f"run {run_id} is given twice")
        by_id[run_id] = run
    return by_id


def _judge_scores(sheet: Sheet, key: Key, runs: Mapping[str, Run]) -> dict[str, Score]:
    """The judge's score of each item's answer. Raises if one is missing or two judges graded."""
    absent = sorted({entry.run_id for entry in key.items.values()} - set(runs))
    if absent:
        raise JudgeCheckError(f"the key names runs that weren't given with --run: {_ids(absent)}")
    scores = {
        (run_id, score.case_id, score.sample): score
        for run_id, run in runs.items()
        for score in run.scores
        if scorer_base(score.scorer) == JUDGE
    }
    fixed = sorted(
        item.item
        for item in sheet.items
        if _fixed_grade(runs[key.items[item.item].run_id], key.items[item.item])
    )
    if fixed:
        raise JudgeCheckError(
            f"item(s) {_ids(fixed)} have an answer that wasn't ok or was cut off at max_tokens: "
            "the judge fails those without asking, so they can't measure it. Draw the sheet again"
        )
    found: dict[str, Score] = {}
    missing: list[str] = []
    for item in sheet.items:
        entry = key.items[item.item]
        score = scores.get((entry.run_id, entry.case_id, entry.sample))
        if score is None:
            missing.append(item.item)
        else:
            found[item.item] = score
    if missing:
        raise JudgeCheckError(
            f"no score from the AI judge in the runs for item(s) {_ids(missing)}: "
            "run judge on those runs first"
        )
    names = sorted({score.scorer for score in found.values()})
    if len(names) > 1:
        raise JudgeCheckError(
            f"the items were graded by {len(names)} judges, not one: {_ids(names)}. "
            "Grade them all again with one judge"
        )
    return found


def _fixed_grade(run: Run, entry: KeyEntry) -> bool:
    """Whether the answer entry names has a grade fixed before any judging."""
    for answer in run.answers:
        if (answer.case_id, answer.sample) == (entry.case_id, entry.sample):
            return answer.status != "ok" or answer.cut_off
    return False


def _bounds(count: int) -> list[int]:
    """Where the thirds of ``count`` ranked items start and end: n*k/3, rounded."""
    return [(count * part + 1) // 3 for part in range(4)]


def _rate(passed: Iterable[bool]) -> float | None:
    passed = list(passed)
    return sum(passed) / len(passed) if passed else None


def check_judge(sheet: Sheet, key: Key, grades: Sequence[Grade], runs: Sequence[Run]) -> JudgeCheck:
    """Compare the judge's scores in ``runs`` with the person's grades of ``sheet``.

    ``key`` must belong to ``sheet``. Raises JudgeCheckError when round 1 isn't complete, round 2
    has grades but isn't complete, an item's answer wasn't ``ok`` or was cut off, an item has no
    score from the AI judge, or the items were graded under more than one judge name.
    """
    person = _round_one(sheet, grades)
    retest = _round_two(sheet, grades)
    by_id = _index_runs(runs)
    scores = _judge_scores(sheet, key, by_id)
    judge = next(iter(scores.values())).scorer
    numbers = [item.item for item in sheet.items]
    judged = {item: scores[item].passed for item in numbers}

    overall = agreement((person[item], judged[item]) for item in numbers)
    self_agreement = (
        None if retest is None else agreement((person[item], retest[item]) for item in retest)
    )

    setups: dict[str, list[str]] = {}
    for item in numbers:
        setups.setdefault(_setup_name(by_id[key.items[item].run_id]), []).append(item)
    by_model = tuple(
        SetupAgreement(
            setup=setup,
            items=len(items),
            agreement=sum(person[item] == judged[item] for item in items) / len(items),
        )
        for setup, items in sorted(setups.items())
    )

    ranked = [item.item for item in sorted(sheet.items, key=lambda i: (len(i.answer), i.item))]
    bounds = _bounds(len(ranked))
    by_length = []
    for index, name in enumerate(THIRDS):
        part = ranked[bounds[index] : bounds[index + 1]]
        by_length.append(
            Third(
                third=name,
                items=len(part),
                judge_pass_rate=_rate(judged[item] for item in part),
                person_pass_rate=_rate(person[item] for item in part),
            )
        )

    return JudgeCheck(
        sheet_id=sheet.sheet_id,
        judge=judge,
        overall=overall,
        trusted=overall.kappa is not None and overall.kappa >= BAR,
        self_agreement=self_agreement,
        by_model=by_model,
        by_length=tuple(by_length),
        judge_too_kind=tuple(item for item in numbers if judged[item] and not person[item]),
        judge_too_strict=tuple(item for item in numbers if person[item] and not judged[item]),
    )


def _agreement_json(result: Agreement) -> dict[str, Any]:
    return {
        "items": result.items,
        "table": [list(row) for row in result.table],
        "agreement": result.agreement,
        "kappa": result.kappa,
        "kappa_low": result.kappa_low,
        "kappa_high": result.kappa_high,
    }


def check_to_json(result: JudgeCheck) -> str:
    """The file the gate reads: ``judge`` and ``trusted``, with the numbers behind them."""
    raw = {
        "schema": SCHEMA,
        "sheet_id": result.sheet_id,
        "judge": result.judge,
        **_agreement_json(result.overall),
        "bar": BAR,
        "trusted": result.trusted,
        "self": None if result.self_agreement is None else _agreement_json(result.self_agreement),
        "by_model": [
            {"setup": entry.setup, "items": entry.items, "agreement": entry.agreement}
            for entry in result.by_model
        ],
        "by_length": [
            {
                "third": third.third,
                "items": third.items,
                "judge_pass_rate": third.judge_pass_rate,
                "person_pass_rate": third.person_pass_rate,
            }
            for third in result.by_length
        ],
        "judge_too_kind": list(result.judge_too_kind),
        "judge_too_strict": list(result.judge_too_strict),
    }
    return json.dumps(raw, indent=2, ensure_ascii=False) + "\n"


def write_check(path: Path, result: JudgeCheck) -> None:
    """Write the result to ``path``. Raises FileExistsError, and writes nothing, if it exists."""
    with path.open("xb") as file:
        file.write(check_to_json(result).encode("utf-8"))


def _percent(value: float | None) -> str:
    return "none" if value is None else f"{value * 100:.1f}%"


def _kappa_text(result: Agreement) -> str:
    return f"{result.kappa:.2f}, 95% range {result.kappa_low:.2f} to {result.kappa_high:.2f}"


def _undefined(result: Agreement, where: str) -> str:
    """Why kappa is undefined: both graders gave every item the same grade."""
    missing = "failures" if result.table[0][0] else "passes"
    return f"both gave every answer the same grade, so {where} had no {missing} to find"


def _self_lines(result: Agreement | None) -> list[str]:
    if result is None:
        return ["- The person against themselves: not measured, round 2 has no grades"]
    head = (
        f"- The person against themselves, the ceiling: {result.items} answers graded twice, "
        f"agreement {_percent(result.agreement)}, "
    )
    if result.kappa is None:
        return [head + "kappa undefined: " + _undefined(result, "round 2")]
    lines = [head + f"kappa {_kappa_text(result)}"]
    if result.kappa < BAR:
        lines.append(
            f"- The person's own kappa is below the bar of {BAR:.2f}: the rules are unclear and "
            "need rewriting before any judge can pass"
        )
    return lines


def _verdict(result: JudgeCheck) -> str:
    kappa = result.overall.kappa
    if kappa is None:
        return f"**Trusted: no.** Kappa is undefined: {_undefined(result.overall, 'the sheet')}."
    if result.trusted:
        return f"**Trusted: yes.** Kappa {kappa:.2f} is at least the bar of {BAR:.2f}."
    return f"**Trusted: no.** Kappa {kappa:.2f} is below the bar of {BAR:.2f}."


def render(result: JudgeCheck) -> str:
    """The result as Markdown."""
    overall = result.overall
    table = overall.table
    lines = [
        f"## Judge check: {result.judge} on sheet {result.sheet_id}",
        "",
        "| Person \\ Judge | Pass | Fail |",
        "|---|---|---|",
        f"| Pass | {table[0][0]} | {table[0][1]} |",
        f"| Fail | {table[1][0]} | {table[1][1]} |",
        "",
        f"- Answers: {overall.items}",
        f"- Agreement: {_percent(overall.agreement)}",
    ]
    if overall.kappa is None:
        lines.append(f"- Kappa: undefined, {_undefined(overall, 'the sheet')}")
    else:
        margin = overall.kappa - (overall.kappa_low or 0.0)
        lines.append(
            f"- Kappa: {_kappa_text(overall)}. With {overall.items} answers the true value could "
            f"be about {margin:.2f} lower"
        )
    lines.append(f"- Bar: kappa {BAR:.2f}")
    lines += _self_lines(result.self_agreement)
    lines += [
        f"- Judge too kind, passed what the person failed: {_ids(result.judge_too_kind)}",
        f"- Judge too strict, failed what the person passed: {_ids(result.judge_too_strict)}",
        "",
        "| Setup | Answers | Agreement |",
        "|---|---|---|",
        *(
            f"| {entry.setup} | {entry.items} | {_percent(entry.agreement)} |"
            for entry in result.by_model
        ),
        "",
        "| Answer length | Answers | Judge pass rate | Person pass rate |",
        "|---|---|---|---|",
        *(
            f"| {third.third} third | {third.items} | {_percent(third.judge_pass_rate)} | "
            f"{_percent(third.person_pass_rate)} |"
            for third in result.by_length
        ),
        "",
        _verdict(result),
    ]
    return "\n".join(lines) + "\n"


def _ids(ids: Sequence[str]) -> str:
    return ", ".join(ids) if ids else "none"
