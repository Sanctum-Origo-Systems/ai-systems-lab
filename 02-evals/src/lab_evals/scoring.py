"""Grades the answers of a finished run with the scorers that are plain code.

Scoring is its own step over a run file, so a fixed scorer can grade an old run again without
asking the model again. The judge's questions are left alone: their scores, if any, are kept.
"""

from collections.abc import Iterable, Mapping

from lab_evals.cases import dataset_sha256
from lab_evals.types import JUDGE, Answer, Case, Run, Score, Scorer


class ScorerError(ValueError):
    """A scorer raised or returned a wrong score: a bug in the scorer, not a failed answer."""


async def score_run(run: Run, cases: Iterable[Case], scorers: Mapping[str, Scorer]) -> Run:
    """``run`` with one code score for every answer whose case has a code scorer.

    ``cases`` must be the questions the run asked, and ``scorers`` is keyed by the base name
    that ``Case.scorer`` holds, as ``load_scorers()`` returns it. Every earlier score of a
    code-graded answer is replaced, and the scores of the judge's questions are kept. An answer
    whose status isn't ``ok``, or that was cut off at ``max_tokens``, fails without calling its
    scorer.

    Raises ValueError if the cases don't hash to the run's ``dataset_sha256``, if an answer's
    case isn't among them, or if a case's scorer isn't in ``scorers``. Raises ScorerError, which
    names the case, if a scorer raises or returns a score for another answer or under another
    name. Nothing is returned then, so nothing half-scored can be saved.
    """
    cases = tuple(cases)
    found = dataset_sha256(cases)
    if found != run.info.dataset_sha256:
        raise ValueError(
            f"the questions given aren't the ones run {run.info.run_id} asked: their hash is "
            f"{found}, not {run.info.dataset_sha256}"
        )
    by_id = {case.id: case for case in cases}
    kept = {(score.case_id, score.sample): score for score in run.scores}
    scores: list[Score] = []
    for answer in run.answers:
        case = by_id.get(answer.case_id)
        if case is None:
            raise ValueError(f"case {answer.case_id} has an answer but isn't one of the questions")
        if case.scorer == JUDGE:
            earlier = kept.get((answer.case_id, answer.sample))
            if earlier is not None:
                scores.append(earlier)
            continue
        scorer = scorers.get(case.scorer)
        if scorer is None:
            raise ValueError(f"case {case.id}: no scorer named {case.scorer}")
        scores.append(await _score_one(scorer, case, answer))
    scores.sort(key=lambda score: (score.case_id, score.sample))
    return Run(info=run.info, answers=run.answers, scores=tuple(scores))


async def _score_one(scorer: Scorer, case: Case, answer: Answer) -> Score:
    if answer.status != "ok":
        return Score(
            case_id=answer.case_id,
            sample=answer.sample,
            scorer=scorer.name,
            passed=False,
            reason=f"no answer ({answer.status})",
        )
    if answer.cut_off:
        # A cut-off answer is incomplete, whatever its text holds so far: the scorer could
        # otherwise read a half-written number or a JSON object that was still growing.
        return Score(
            case_id=answer.case_id,
            sample=answer.sample,
            scorer=scorer.name,
            passed=False,
            reason=f"cut off at max_tokens ({case.max_tokens})",
        )
    where = f"case {case.id} sample {answer.sample}"
    try:
        score = await scorer.score(case, answer)
    except Exception as exc:
        # Re-raised with the case named: a bug in a scorer must stop the step, never become
        # a failed answer.
        raise ScorerError(
            f"{where}: scorer {scorer.name} raised {type(exc).__name__}: {exc}"
        ) from exc
    if (score.case_id, score.sample) != (answer.case_id, answer.sample):
        raise ScorerError(
            f"{where}: scorer {scorer.name} returned a score for case {score.case_id} "
            f"sample {score.sample}"
        )
    if score.scorer != scorer.name:
        raise ScorerError(f"{where}: scorer {scorer.name} returned a score named {score.scorer}")
    return score
