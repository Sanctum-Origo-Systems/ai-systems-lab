"""Compare a new run with the approved one on the same questions: pass, fail or can't tell.

A change that lost quality must not pass, and a difference that could be luck must not be
called a loss. ``compare`` pairs the two runs' grades question by question and refuses runs that
didn't ask the same questions the same way. ``decide`` turns the comparison into a verdict.

Answers don't repeat exactly, even at temperature 0: batching and restarts change some of them.
Such flips go both ways, so they widen the interval instead of faking a loss. Comparing two runs
of the same setup measures that noise floor.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from lab_evals.cases import dataset_sha256
from lab_evals.stats import Interval, design_effect, mcnemar_exact, paired_difference
from lab_evals.types import JUDGE, Answer, Case, Run, Score, scorer_base

MARGIN = 0.05
"""The largest drop in pass rate a change may have and still pass: 5 points."""

SIGNIFICANCE = 0.05
"""A p-value below this calls a difference real."""

BACKEND = "backend"
"""The key in ``RunInfo.settings`` that names stage 01's backend: ``vllm`` or ``bedrock``."""

BASELINE_FILE = Path(__file__).resolve().parents[2] / "baseline.json"
"""``02-evals/baseline.json``: which run is approved. Changed by hand only, never by code."""


class Verdict(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    CANNOT_TELL = "cannot_tell"


@dataclass(frozen=True, kw_only=True)
class LeftOut:
    """The open questions, when the judge's grades don't count. Shown apart, never decided on."""

    questions: int
    baseline_passed: int
    baseline_judged: int
    candidate_passed: int
    candidate_judged: int


@dataclass(frozen=True, kw_only=True)
class Comparison:
    baseline_run: str
    candidate_run: str
    questions: int
    """How many questions the numbers below count."""
    gained: int
    """Questions the baseline failed and the candidate passed."""
    lost: int
    """Questions the baseline passed and the candidate failed."""
    gained_ids: tuple[str, ...]
    lost_ids: tuple[str, ...]
    must_pass_failed: tuple[str, ...]
    """The ``must_pass`` questions the candidate failed, among those counted."""
    groups: int
    """How many groups the questions counted fall into: a question and its noisy twin are one
    group, and any other question is a group of its own."""
    p_value: float
    """``mcnemar_exact`` over groups: those that gained more questions than they lost against
    those that lost more. Without twins every group is one question, so it is
    ``mcnemar_exact(gained, lost)``."""
    design_effect: float
    """``stats.design_effect`` of the groups: how much twins that change together widen the
    interval. 1 without twins."""
    interval: Interval
    """``paired_difference(gained, lost, questions, design_effect=...)``: candidate's pass rate
    minus baseline's."""
    baseline_rate: float
    candidate_rate: float
    changed_texts: int
    """How many questions, counted or not, got an answer with a different text."""
    answers: int
    """How many questions each run answered."""
    judge_counted: bool
    """Whether the open questions, which the judge grades, are in the numbers."""
    judge: str | None
    """The trusted judge's name when ``judge_counted``."""
    left_out: LeftOut | None
    """The open questions when they don't count, or None if they do or there are none."""


def compare(
    baseline: Run, candidate: Run, cases: Iterable[Case], *, trusted_judge: str | None
) -> Comparison:
    """Pair the grades of two runs of ``cases``.

    The open questions count only if ``trusted_judge`` names the judge that graded them in both
    runs. Raises ValueError naming the difference if the runs can't be compared.
    """
    cases = tuple(sorted(cases, key=lambda case: case.id))
    _check_comparable(baseline, candidate, cases)
    old_answers = _answers(baseline, cases, "baseline")
    new_answers = _answers(candidate, cases, "candidate")

    counted = tuple(case for case in cases if case.scorer != JUDGE or trusted_judge is not None)
    open_cases = tuple(case for case in cases if case.scorer == JUDGE)
    if not counted:
        raise ValueError("no question counts: every question is open and no judge is trusted")
    old_scores = _scores(baseline, counted, "baseline")
    new_scores = _scores(candidate, counted, "candidate")
    _check_scorers(counted, old_scores, new_scores, trusted_judge)

    old_passed = {case.id: _passed(old_answers[case.id], old_scores[case.id]) for case in counted}
    new_passed = {case.id: _passed(new_answers[case.id], new_scores[case.id]) for case in counted}
    gained_ids = tuple(case.id for case in counted if new_passed[case.id] > old_passed[case.id])
    lost_ids = tuple(case.id for case in counted if new_passed[case.id] < old_passed[case.id])
    total = len(counted)

    # A noisy twin is the same task as its clean question, so the two change together more
    # often than two unrelated questions: they count as one group for the p-value and widen
    # the interval by the design effect.
    groups: dict[str, list[int]] = {}
    for case in counted:
        change = int(new_passed[case.id]) - int(old_passed[case.id])
        groups.setdefault(case.twin or case.id, []).append(change)
    changes = [(sum(group), len(group)) for group in groups.values()]
    effect = design_effect(changes, len(gained_ids), len(lost_ids))

    left_out = None
    if trusted_judge is None and open_cases:
        old_open = _judged(baseline, old_answers, open_cases)
        new_open = _judged(candidate, new_answers, open_cases)
        left_out = LeftOut(
            questions=len(open_cases),
            baseline_passed=old_open[0],
            baseline_judged=old_open[1],
            candidate_passed=new_open[0],
            candidate_judged=new_open[1],
        )

    return Comparison(
        baseline_run=baseline.info.run_id,
        candidate_run=candidate.info.run_id,
        questions=total,
        gained=len(gained_ids),
        lost=len(lost_ids),
        gained_ids=gained_ids,
        lost_ids=lost_ids,
        must_pass_failed=tuple(
            case.id for case in counted if case.must_pass and not new_passed[case.id]
        ),
        groups=len(changes),
        p_value=mcnemar_exact(
            sum(1 for change, _ in changes if change > 0),
            sum(1 for change, _ in changes if change < 0),
        ),
        design_effect=effect,
        interval=paired_difference(len(gained_ids), len(lost_ids), total, design_effect=effect),
        baseline_rate=sum(old_passed.values()) / total,
        candidate_rate=sum(new_passed.values()) / total,
        changed_texts=sum(old_answers[case.id].text != new_answers[case.id].text for case in cases),
        answers=len(cases),
        judge_counted=trusted_judge is not None,
        judge=trusted_judge,
        left_out=left_out,
    )


def decide(comparison: Comparison, margin: float = MARGIN) -> tuple[Verdict, str]:
    """The verdict on a comparison, and why."""
    c = comparison
    points = _points(margin)
    if c.must_pass_failed:
        return Verdict.FAIL, (
            f"the candidate fails {len(c.must_pass_failed)} must-pass question(s): "
            + ", ".join(c.must_pass_failed)
        )
    dropped = c.p_value < SIGNIFICANCE and c.lost > c.gained
    interval = _interval(c.interval)
    if c.interval.low > -margin:
        if dropped:
            return Verdict.PASS, (
                f"the drop is real (p = {c.p_value:.3g}) but certainly smaller than {points} "
                f"points: the 95% interval is {interval}"
            )
        return Verdict.PASS, (
            f"the 95% interval {interval} rules out a drop of {points} points or more"
        )
    if dropped:
        return Verdict.FAIL, (
            f"the candidate lost {c.lost} and gained {c.gained} questions, more than luck "
            f"explains (p = {c.p_value:.3g}), and the 95% interval {interval} allows a drop of "
            f"{points} points or more"
        )
    return Verdict.CANNOT_TELL, (
        f"the 95% interval {interval} allows a drop of {points} points or more, but the "
        f"difference could be luck (p = {c.p_value:.3g}): ask more questions or let a person "
        "decide"
    )


def _points(value: float) -> str:
    return f"{value * 100:g}"


def _interval(interval: Interval) -> str:
    return f"{interval.low * 100:+.1f} to {interval.high * 100:+.1f} points"


def _check_comparable(baseline: Run, candidate: Run, cases: tuple[Case, ...]) -> None:
    for case in cases:
        if case.split != "test":
            raise ValueError(f"the questions must be the test split, but {case.id} is {case.split}")
    expected_sha = dataset_sha256(cases)
    for name, run in (("baseline", baseline), ("candidate", candidate)):
        info = run.info
        if info.split != "test":
            raise ValueError(f"{name} {info.run_id}: split is {info.split}, not test")
        if info.samples != 1:
            raise ValueError(f"{name} {info.run_id}: samples is {info.samples}, not 1")
        if BACKEND not in info.settings:
            raise ValueError(f'{name} {info.run_id}: settings has no "{BACKEND}"')
    old, new = baseline.info, candidate.info
    if old.dataset_sha256 != new.dataset_sha256:
        raise ValueError(
            f"the runs asked different questions: dataset_sha256 {old.dataset_sha256} in the "
            f"baseline, {new.dataset_sha256} in the candidate"
        )
    if old.dataset_sha256 != expected_sha:
        raise ValueError(
            f"the runs asked other questions than these: dataset_sha256 {old.dataset_sha256} in "
            f"the runs, {expected_sha} for the questions"
        )
    if dict(old.sampling) != dict(new.sampling):
        raise ValueError(
            f"the runs sampled differently: {_pairs(old.sampling)} in the baseline, "
            f"{_pairs(new.sampling)} in the candidate"
        )
    if old.settings[BACKEND] != new.settings[BACKEND]:
        raise ValueError(
            f"the runs used different backends: {old.settings[BACKEND]} in the baseline, "
            f"{new.settings[BACKEND]} in the candidate"
        )


def _pairs(values: Mapping[str, str]) -> str:
    return "{" + ", ".join(f"{key}={values[key]}" for key in sorted(values)) + "}"


def _answers(run: Run, cases: tuple[Case, ...], name: str) -> dict[str, Answer]:
    """The one answer to each case, by case id."""
    found = {(answer.case_id, answer.sample): answer for answer in run.answers}
    wanted = {(case.id, 0) for case in cases}
    for case in cases:
        if (case.id, 0) not in found:
            raise ValueError(f"{name} {run.info.run_id}: no answer to {case.id}")
    for case_id, sample in sorted(found):
        if (case_id, sample) not in wanted:
            raise ValueError(
                f"{name} {run.info.run_id}: an answer to {case_id} sample {sample}, "
                "which isn't one of the questions"
            )
    return {case.id: found[(case.id, 0)] for case in cases}


def _scores(run: Run, cases: tuple[Case, ...], name: str) -> dict[str, Score]:
    """The score of each case's one answer, by case id."""
    found = {(score.case_id, score.sample): score for score in run.scores}
    scores: dict[str, Score] = {}
    for case in cases:
        score = found.get((case.id, 0))
        if score is None:
            raise ValueError(f"{name} {run.info.run_id}: no score for {case.id}")
        if scorer_base(score.scorer) != case.scorer:
            raise ValueError(
                f"{name} {run.info.run_id}: {case.id} was graded by {score.scorer}, "
                f"but its scorer is {case.scorer}"
            )
        scores[case.id] = score
    return scores


def _check_scorers(
    cases: tuple[Case, ...],
    old: Mapping[str, Score],
    new: Mapping[str, Score],
    trusted_judge: str | None,
) -> None:
    for case in cases:
        if case.scorer == JUDGE and trusted_judge is not None:
            for name, score in (("baseline", old[case.id]), ("candidate", new[case.id])):
                if score.scorer != trusted_judge:
                    raise ValueError(
                        f"the {name} judged {case.id} with {score.scorer}, not the trusted "
                        f"judge {trusted_judge}"
                    )
        if old[case.id].scorer != new[case.id].scorer:
            raise ValueError(
                f"{case.id} was graded by {old[case.id].scorer} in the baseline and "
                f"{new[case.id].scorer} in the candidate"
            )


def _passed(answer: Answer, score: Score) -> bool:
    """A failed request is a failed answer, whatever its score says."""
    return answer.status == "ok" and score.passed


def _judged(run: Run, answers: Mapping[str, Answer], cases: tuple[Case, ...]) -> tuple[int, int]:
    """How many of ``cases`` passed, and how many have a score at all."""
    found = {(score.case_id, score.sample): score for score in run.scores}
    scores = [(case, found.get((case.id, 0))) for case in cases]
    judged = [(case, score) for case, score in scores if score is not None]
    passed = sum(_passed(answers[case.id], score) for case, score in judged)
    return passed, len(judged)
