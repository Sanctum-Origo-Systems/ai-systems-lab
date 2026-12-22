"""Comparing two runs: a lost change fails, a luck-sized difference isn't called a loss."""

from dataclasses import replace

import pytest
from lab_evals.cases import dataset_sha256
from lab_evals.compare import MARGIN, Verdict, compare, decide
from lab_evals.stats import Interval, design_effect, mcnemar_exact, paired_difference
from lab_evals.types import Answer, Case, Run, RunInfo, Score

JUDGE_NAME = "judge@example/grader/rev1/r1"
BASELINE_ID = "20261201T090000Z-baseline"
CANDIDATE_ID = "20261202T090000Z-candidate"


def make_cases(total: int, *, open_questions: int = 0, must_pass: tuple[str, ...] = ()):
    """``total`` test questions, the last ``open_questions`` of them graded by the judge."""
    cases = []
    for number in range(1, total - open_questions + 1):
        case_id = f"extract-test-{number:03d}"
        cases.append(
            Case(
                id=case_id,
                category="extract",
                split="test",
                prompt=f"Extract question {number}: on which day does club {number} meet?",
                max_tokens=20,
                scorer="text_match",
                expected={"accept": ["Tuesday"]},
                must_pass=case_id in must_pass,
            )
        )
    for number in range(1, open_questions + 1):
        cases.append(
            Case(
                id=f"open-test-{number:03d}",
                category="open",
                split="test",
                prompt=f"Open question {number}: describe garden {number} in two sentences.",
                max_tokens=100,
                scorer="judge",
                expected={"rubric": "Two sentences about a garden."},
            )
        )
    return tuple(cases)


def make_run(
    cases,
    passed,
    *,
    run_id: str = BASELINE_ID,
    judge: str = JUDGE_NAME,
    failed=(),
    texts=None,
    settings=None,
    **info,
) -> Run:
    """A run that answered every case once: ``passed`` ids pass, ``failed`` ids got a 503."""
    texts = texts or {}
    answers, scores = [], []
    for case in cases:
        status = "503" if case.id in failed else "ok"
        answers.append(
            Answer(
                case_id=case.id,
                sample=0,
                status=status,
                text="" if status != "ok" else texts.get(case.id, f"Answer to {case.id}"),
                output_tokens=5,
                finish_reason="stop",
            )
        )
        scores.append(
            Score(
                case_id=case.id,
                sample=0,
                scorer=judge if case.scorer == "judge" else f"{case.scorer}@1",
                passed=case.id in passed,
                reason="graded",
            )
        )
    run_info = RunInfo(
        run_id=run_id,
        started_at="2026-12-01T09:00:00Z",
        split="test",
        dataset_sha256=dataset_sha256(cases),
        model="example/tiny",
        model_revision="rev1",
        quantization="none",
        engine="vllm",
        engine_version="1.0",
        sampling={"temperature": "0"},
        samples=1,
        commit="abc1234",
        settings={"backend": "vllm"} if settings is None else settings,
    )
    return Run(info=replace(run_info, **info), answers=tuple(answers), scores=tuple(scores))


def make_pair(gained: int, lost: int, total: int, **candidate_info):
    """Cases and two runs that differ in exactly ``gained`` and ``lost`` questions."""
    cases = make_cases(total)
    ids = [case.id for case in cases]
    lost_ids = ids[:lost]
    gained_ids = ids[lost : lost + gained]
    rest = ids[lost + gained :]
    both = rest[: len(rest) * 3 // 4]  # the rest pass in both runs or fail in both
    baseline = make_run(cases, {*lost_ids, *both})
    candidate = make_run(cases, {*gained_ids, *both}, run_id=CANDIDATE_ID, **candidate_info)
    return cases, baseline, candidate


@pytest.mark.parametrize(
    ("gained", "lost", "total", "verdict"),
    [
        (20, 20, 400, Verdict.PASS),
        (3, 12, 400, Verdict.PASS),
        (8, 30, 400, Verdict.FAIL),
        (5, 12, 300, Verdict.CANNOT_TELL),
        (30, 8, 400, Verdict.PASS),
    ],
)
def test_the_decision_table(gained, lost, total, verdict):
    cases, baseline, candidate = make_pair(gained, lost, total)

    comparison = compare(baseline, candidate, cases, trusted_judge=None)

    assert (comparison.questions, comparison.gained, comparison.lost) == (total, gained, lost)
    assert decide(comparison)[0] is verdict


def test_a_real_but_small_drop_passes_and_says_so():
    cases, baseline, candidate = make_pair(3, 12, 400)

    comparison = compare(baseline, candidate, cases, trusted_judge=None)
    verdict, reason = decide(comparison)

    assert comparison.p_value < 0.05
    assert verdict is Verdict.PASS
    assert "the drop is real" in reason
    assert "certainly smaller than 5 points" in reason


@pytest.mark.parametrize(("gained", "lost"), [(20, 20), (30, 8)], ids=["even", "real gain"])
def test_a_pass_without_a_real_drop_doesnt_call_it_one(gained, lost):
    cases, baseline, candidate = make_pair(gained, lost, 400)

    _, reason = decide(compare(baseline, candidate, cases, trusted_judge=None))

    assert "real" not in reason


def test_cant_tell_gives_the_interval_and_what_to_do():
    cases, baseline, candidate = make_pair(5, 12, 300)

    comparison = compare(baseline, candidate, cases, trusted_judge=None)
    verdict, reason = decide(comparison)

    assert verdict is Verdict.CANNOT_TELL
    assert f"{comparison.interval.low * 100:+.1f} to" in reason
    assert "ask more questions or let a person decide" in reason


def test_a_failed_must_pass_question_fails_a_change_that_is_better_everywhere_else():
    cases = make_cases(400, must_pass=("extract-test-400",))
    ids = [case.id for case in cases]
    baseline = make_run(cases, set(ids[100:399]))
    # Gains 100 questions and loses none, but fails the must-pass one, as the baseline did.
    candidate = make_run(cases, set(ids[:399]), run_id=CANDIDATE_ID)

    comparison = compare(baseline, candidate, cases, trusted_judge=None)
    verdict, reason = decide(comparison)

    assert comparison.interval.low > 0
    assert comparison.must_pass_failed == ("extract-test-400",)
    assert verdict is Verdict.FAIL
    assert "extract-test-400" in reason


def test_a_must_pass_question_the_candidate_passes_doesnt_fail_it():
    # 200 questions: with 40, even no change at all can't rule out a 5-point drop.
    cases = make_cases(200, must_pass=("extract-test-001",))
    baseline = make_run(cases, {"extract-test-001"})
    candidate = make_run(cases, {"extract-test-001"}, run_id=CANDIDATE_ID)

    comparison = compare(baseline, candidate, cases, trusted_judge=None)

    assert comparison.must_pass_failed == ()
    assert decide(comparison)[0] is Verdict.PASS


def test_an_interval_whose_low_end_is_exactly_minus_the_margin_doesnt_pass():
    cases, baseline, candidate = make_pair(20, 20, 400)
    comparison = compare(baseline, candidate, cases, trusted_judge=None)

    on_the_edge = replace(comparison, interval=Interval(-0.02, -MARGIN, 0.01))
    just_inside = replace(comparison, interval=Interval(-0.02, -0.0499, 0.01))

    assert decide(on_the_edge)[0] is not Verdict.PASS
    assert decide(just_inside)[0] is Verdict.PASS
    # The same with a real interval and a margin equal to its low end.
    assert decide(comparison, margin=-comparison.interval.low)[0] is not Verdict.PASS


def test_swapping_baseline_and_candidate_turns_gained_into_lost():
    cases, baseline, candidate = make_pair(8, 30, 400)

    forward = compare(baseline, candidate, cases, trusted_judge=None)
    backward = compare(candidate, baseline, cases, trusted_judge=None)

    assert (backward.gained, backward.lost) == (forward.lost, forward.gained)
    assert (backward.gained_ids, backward.lost_ids) == (forward.lost_ids, forward.gained_ids)
    assert backward.p_value == forward.p_value
    assert (backward.baseline_rate, backward.candidate_rate) == (
        forward.candidate_rate,
        forward.baseline_rate,
    )
    assert decide(forward)[0] is Verdict.FAIL
    assert decide(backward)[0] is Verdict.PASS


def test_the_comparison_holds_the_ids_rates_and_statistics():
    cases, baseline, candidate = make_pair(2, 3, 20)

    comparison = compare(baseline, candidate, cases, trusted_judge=None)

    assert comparison.baseline_run == BASELINE_ID
    assert comparison.candidate_run == CANDIDATE_ID
    assert comparison.lost_ids == ("extract-test-001", "extract-test-002", "extract-test-003")
    assert comparison.gained_ids == ("extract-test-004", "extract-test-005")
    # 15 questions remain: 11 pass in both.
    assert comparison.baseline_rate == pytest.approx(14 / 20)
    assert comparison.candidate_rate == pytest.approx(13 / 20)
    assert comparison.p_value == pytest.approx(1.0)
    assert comparison.interval.estimate == pytest.approx(-1 / 20)


def open_runs(trusted_judge_name: str = JUDGE_NAME):
    """400 questions, 100 of them open. The candidate does worse on the open ones only."""
    cases = make_cases(400, open_questions=100)
    ids = [case.id for case in cases]
    closed, opened = ids[:300], ids[300:]
    baseline = make_run(cases, {*closed[:250], *opened[:90]}, judge=trusted_judge_name)
    candidate = make_run(
        cases, {*closed[:250], *opened[:40]}, run_id=CANDIDATE_ID, judge=trusted_judge_name
    )
    return cases, baseline, candidate


def test_without_a_trusted_judge_open_questions_are_left_out_and_shown_apart():
    cases, baseline, candidate = open_runs()

    comparison = compare(baseline, candidate, cases, trusted_judge=None)

    assert comparison.questions == 300
    assert (comparison.gained, comparison.lost) == (0, 0)
    assert comparison.judge_counted is False
    assert comparison.left_out is not None
    assert comparison.left_out.questions == 100
    assert (comparison.left_out.baseline_passed, comparison.left_out.baseline_judged) == (90, 100)
    assert (comparison.left_out.candidate_passed, comparison.left_out.candidate_judged) == (
        40,
        100,
    )
    assert decide(comparison)[0] is Verdict.PASS


def test_a_left_out_must_pass_open_question_doesnt_fail_the_change():
    cases = make_cases(40, open_questions=1)
    cases = (*cases[:-1], replace(cases[-1], must_pass=True))
    baseline = make_run(cases, {case.id for case in cases})
    candidate = make_run(cases, {case.id for case in cases[:-1]}, run_id=CANDIDATE_ID)

    comparison = compare(baseline, candidate, cases, trusted_judge=None)

    assert comparison.must_pass_failed == ()
    assert comparison.questions == 39


def test_a_trusted_judge_counts_the_open_questions():
    cases, baseline, candidate = open_runs()

    comparison = compare(baseline, candidate, cases, trusted_judge=JUDGE_NAME)

    assert comparison.questions == 400
    assert comparison.lost == 50
    assert comparison.judge_counted is True
    assert comparison.left_out is None
    assert decide(comparison)[0] is Verdict.FAIL


def test_a_trusted_judge_under_another_name_than_the_runs_is_an_error():
    cases, baseline, candidate = open_runs(trusted_judge_name="judge@example/grader/rev2/r1")

    with pytest.raises(ValueError, match="trusted judge"):
        compare(baseline, candidate, cases, trusted_judge=JUDGE_NAME)


def test_two_different_judges_are_an_error_when_one_is_trusted():
    cases = make_cases(40, open_questions=10)
    baseline = make_run(cases, set())
    candidate = make_run(cases, set(), run_id=CANDIDATE_ID, judge="judge@example/grader/rev2/r1")

    with pytest.raises(ValueError, match="trusted judge"):
        compare(baseline, candidate, cases, trusted_judge=JUDGE_NAME)
    # Without a trusted judge, the open questions don't count, so the judges may differ.
    assert compare(baseline, candidate, cases, trusted_judge=None).questions == 30


def test_a_failed_request_in_the_candidate_counts_as_a_failed_answer():
    cases = make_cases(40)
    everything = {case.id for case in cases}
    baseline = make_run(cases, everything)
    # The score claims a pass, but the request failed.
    candidate = make_run(cases, everything, run_id=CANDIDATE_ID, failed={"extract-test-007"})

    comparison = compare(baseline, candidate, cases, trusted_judge=None)

    assert comparison.lost_ids == ("extract-test-007",)
    assert comparison.gained == 0


def test_a_failed_must_pass_request_fails_the_change():
    cases = make_cases(40, must_pass=("extract-test-007",))
    everything = {case.id for case in cases}
    baseline = make_run(cases, everything)
    candidate = make_run(cases, everything, run_id=CANDIDATE_ID, failed={"extract-test-007"})

    assert decide(compare(baseline, candidate, cases, trusted_judge=None))[0] is Verdict.FAIL


def test_model_quantization_engine_and_machine_may_differ():
    cases, baseline, candidate = make_pair(
        0,
        0,
        40,
        model="example/other",
        model_revision="rev9",
        quantization="awq",
        engine="other-engine",
        engine_version="2.0",
        commit="fed4321",
        settings={"backend": "vllm", "where": "aws", "gpu": "l4"},
    )

    assert compare(baseline, candidate, cases, trusted_judge=None).questions == 40


def test_two_runs_of_the_same_setup_measure_the_noise_floor():
    cases = make_cases(40)
    ids = [case.id for case in cases]
    baseline = make_run(cases, set(ids[:30]))
    # The same setup again: two answers flipped each way, five texts changed.
    texts = {case_id: "Tuesday, again" for case_id in ids[:5]}
    candidate = make_run(cases, {*ids[2:30], *ids[30:32]}, run_id=CANDIDATE_ID, texts=texts)

    comparison = compare(baseline, candidate, cases, trusted_judge=None)

    assert (comparison.gained, comparison.lost) == (2, 2)
    assert comparison.changed_texts == 5
    assert comparison.answers == 40


@pytest.mark.parametrize(
    ("break_it", "message"),
    [
        (lambda run: replace(run, info=replace(run.info, split="dev")), "split is dev"),
        (lambda run: replace(run, info=replace(run.info, samples=2)), "samples is 2"),
        (
            lambda run: replace(run, info=replace(run.info, settings={"where": "local"})),
            'no "backend"',
        ),
    ],
)
def test_each_run_is_checked_on_its_own(break_it, message):
    cases, baseline, candidate = make_pair(0, 0, 20)

    for broken in (
        lambda: compare(break_it(baseline), candidate, cases, trusted_judge=None),
        lambda: compare(baseline, break_it(candidate), cases, trusted_judge=None),
    ):
        with pytest.raises(ValueError, match=message):
            broken()


def test_questions_from_another_split_are_refused():
    cases, baseline, candidate = make_pair(0, 0, 20)

    with pytest.raises(ValueError, match="test split"):
        compare(
            baseline, candidate, [replace(case, split="dev") for case in cases], trusted_judge=None
        )


def test_with_only_open_questions_and_no_trusted_judge_nothing_can_be_compared():
    cases = make_cases(10, open_questions=10)
    baseline = make_run(cases, set())
    candidate = make_run(cases, set(), run_id=CANDIDATE_ID)

    with pytest.raises(ValueError, match="no question counts"):
        compare(baseline, candidate, cases, trusted_judge=None)


def test_a_drop_with_p_between_5_and_10_percent_is_not_called_real():
    # p = 0.0755 and the interval reaches below -5 points: luck can't be ruled out.
    cases, baseline, candidate = make_pair(8, 18, 400)

    comparison = compare(baseline, candidate, cases, trusted_judge=None)

    assert 0.05 < comparison.p_value < 0.1
    assert comparison.interval.low <= -0.05
    assert decide(comparison)[0] is Verdict.CANNOT_TELL


def test_a_score_from_another_scorer_than_the_cases_is_an_error_even_in_both_runs():
    cases, baseline, candidate = make_pair(0, 0, 20)

    def other_scorer(run):
        first, *rest = run.scores
        return replace(run, scores=(replace(first, scorer="json_match@1"), *rest))

    with pytest.raises(ValueError, match="graded by json_match@1, but its scorer is text_match"):
        compare(other_scorer(baseline), other_scorer(candidate), cases, trusted_judge=None)


# --- noisy twins ------------------------------------------------------------------------------


def with_twins(cases):
    """``cases`` and a noisy twin of each: the same question, typed carelessly."""
    twins = [
        replace(
            case,
            id=case.id + "-noisy",
            prompt=case.prompt.replace("question", "qeustion"),
            twin=case.id,
            must_pass=False,
        )
        for case in cases
    ]
    return tuple(cases) + tuple(twins)


def test_without_twins_every_question_is_its_own_group():
    cases, baseline, candidate = make_pair(12, 30, 400)
    c = compare(baseline, candidate, cases, trusted_judge=None)
    assert c.groups == 400
    assert c.design_effect == 1.0
    assert c.p_value == mcnemar_exact(12, 30)
    assert c.interval == paired_difference(12, 30, 400)


def test_twins_that_change_together_count_once_for_p_and_widen_the_interval():
    cases = with_twins(make_cases(200))
    clean = [case.id for case in cases if case.twin is None]
    lost = clean[:15]  # both twins of these pass in the baseline and fail in the candidate
    gained = clean[15:20]
    both = clean[20:170]
    twins = lambda ids: {*ids, *(i + "-noisy" for i in ids)}  # noqa: E731
    baseline = make_run(cases, twins(lost) | twins(both))
    candidate = make_run(cases, twins(gained) | twins(both), run_id=CANDIDATE_ID)

    c = compare(baseline, candidate, cases, trusted_judge=None)
    assert (c.questions, c.gained, c.lost, c.groups) == (400, 10, 30, 200)
    assert c.p_value == mcnemar_exact(5, 15)  # groups, not questions
    assert c.p_value > mcnemar_exact(10, 30)
    assert c.design_effect == pytest.approx(
        design_effect([(2, 2)] * 5 + [(-2, 2)] * 15 + [(0, 2)] * 180, 10, 30)
    )
    assert c.design_effect > 1.9
    assert c.interval == paired_difference(10, 30, 400, design_effect=c.design_effect)
    plain = paired_difference(10, 30, 400)
    assert c.interval.low < plain.low and c.interval.high > plain.high


def test_a_twin_left_out_with_the_open_questions_leaves_its_clean_question_alone():
    cases = with_twins(make_cases(20, open_questions=5))
    passed = {case.id for case in cases}
    c = compare(
        make_run(cases, passed),
        make_run(cases, passed, run_id=CANDIDATE_ID),
        cases,
        trusted_judge=None,
    )
    assert (c.questions, c.groups) == (30, 15)
    assert c.left_out.questions == 10


def test_the_gate_says_when_twins_are_counted_as_groups():
    from lab_evals.commands.gate import render

    cases = with_twins(make_cases(100))
    clean = [case.id for case in cases if case.twin is None]
    lost = {*clean[:6], *(i + "-noisy" for i in clean[:6])}
    rest = {case.id for case in cases} - lost
    c = compare(
        make_run(cases, {case.id for case in cases}),
        make_run(cases, rest, run_id=CANDIDATE_ID),
        cases,
        trusted_judge=None,
    )
    out = render(c, *decide(c))
    assert (
        "- McNemar exact p-value: 0.0312, over 100 groups: a question and its noisy twin are one\n"
        in out
    )
    assert f"widened for twins that change together (design effect {c.design_effect:.2f})" in out

    plain_cases, baseline, candidate = make_pair(2, 6, 100)
    plain = render(
        *(lambda c: (c, *decide(c)))(compare(baseline, candidate, plain_cases, trusted_judge=None))
    )
    assert "groups" not in plain and "design effect" not in plain
