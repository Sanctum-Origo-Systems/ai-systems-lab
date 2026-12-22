"""score_run and ``python -m lab_evals score``: code scores into a finished run file.

The questions and runs are made by hand. Most tests use a fake scorer that records its calls,
so no test needs a model or the workstream's own questions.
"""

import argparse
import asyncio
from dataclasses import replace

import pytest
from lab_evals.__main__ import main
from lab_evals.cases import dataset_sha256, write_cases
from lab_evals.commands import score as score_command
from lab_evals.runfile import load_run, run_to_json
from lab_evals.scoring import ScorerError, score_run
from lab_evals.types import JUDGE, Answer, Case, Run, RunInfo, Score

JUDGE_NAME = "judge@example/judge/rev-1/r1"


class FakeScorer:
    """Passes an answer equal to ``expected["answer"]``. Records every call."""

    def __init__(self, name: str = "fake@1", *, raise_on: str | None = None, spoil=None):
        self.name = name
        self.calls: list[tuple[str, int]] = []
        self._raise_on = raise_on
        self._spoil = spoil

    def check_expected(self, expected):
        return None if set(expected) == {"answer"} else "needs answer"

    async def score(self, case: Case, answer: Answer) -> Score:
        self.calls.append((case.id, answer.sample))
        if case.id == self._raise_on:
            raise KeyError("lanterns")
        passed = answer.text == case.expected["answer"]
        found = Score(
            case_id=answer.case_id,
            sample=answer.sample,
            scorer=self.name,
            passed=passed,
            reason="matches" if passed else f"expected {case.expected['answer']}",
        )
        return found if self._spoil is None else self._spoil(found)


def code_case(category: str, number: int, answer: str = "Tuesday") -> Case:
    return Case(
        id=f"{category}-dev-{number:03d}",
        category=category,
        split="dev",
        prompt=f"Fictitious {category} question {number}: when does the kite fair open?",
        max_tokens=16,
        scorer="fake",
        expected={"answer": answer},
    )


def open_case(number: int) -> Case:
    return Case(
        id=f"open-dev-{number:03d}",
        category="open",
        split="dev",
        prompt=f"Fictitious town {number}: describe the lantern festival.",
        max_tokens=256,
        scorer=JUDGE,
        expected={"rubric": "Mentions the lanterns."},
    )


RIGHT, WRONG, FAILED = code_case("extract", 1), code_case("extract", 2), code_case("math", 1)
OPEN, JUDGED = open_case(1), open_case(2)
CASES = (RIGHT, WRONG, FAILED, OPEN, JUDGED)


def ok(case: Case, text: str, *, sample: int = 0) -> Answer:
    return Answer(
        case_id=case.id,
        sample=sample,
        status="ok",
        text=text,
        output_tokens=2,
        finish_reason="stop",
    )


def no_reply(case: Case, status: str = "503") -> Answer:
    return Answer(case_id=case.id, sample=0, status=status, text="", output_tokens=0)


def make_run(cases=CASES, answers=None, scores=()) -> Run:
    if answers is None:
        answers = (
            ok(RIGHT, "Tuesday"),
            ok(WRONG, "Friday"),
            no_reply(FAILED),
            ok(OPEN, "Lanterns float on the river."),
            ok(JUDGED, "Lanterns everywhere."),
        )
    info = RunInfo(
        run_id="20260304T050607Z-tiny-model",
        started_at="2026-03-04T05:06:07Z",
        split="dev",
        dataset_sha256=dataset_sha256(cases),
        model="example/tiny-model",
        model_revision="rev-0001",
        quantization="16bit",
        engine="vllm",
        engine_version="0.0.0",
        sampling={"temperature": "0"},
        samples=1,
        commit="0123456789abcdef",
        settings={"backend": "vllm"},
    )
    return Run(info=info, answers=tuple(answers), scores=tuple(scores))


def judge_score(case: Case, passed: bool = True) -> Score:
    return Score(case_id=case.id, sample=0, scorer=JUDGE_NAME, passed=passed, reason="judged")


def code_score(case: Case, passed: bool, name: str = "fake@1", reason: str = "matches") -> Score:
    return Score(case_id=case.id, sample=0, scorer=name, passed=passed, reason=reason)


def scored(run: Run, scorer: FakeScorer, cases=CASES) -> Run:
    return asyncio.run(score_run(run, cases, {"fake": scorer}))


def test_right_wrong_and_failed_answers_get_exactly_these_scores():
    scorer = FakeScorer()
    run = make_run(scores=(judge_score(JUDGED),))

    result = scored(run, scorer)

    assert result.info == run.info
    assert result.answers == run.answers
    assert result.scores == (
        code_score(RIGHT, True),
        code_score(WRONG, False, reason="expected Tuesday"),
        code_score(FAILED, False, reason="no answer (503)"),
        judge_score(JUDGED),
    )
    # Neither the failed answer nor an open question reached the scorer.
    assert scorer.calls == [(RIGHT.id, 0), (WRONG.id, 0)]


def cut_off(case: Case, text: str) -> Answer:
    return replace(ok(case, text), output_tokens=case.max_tokens, finish_reason="length")


def test_a_cut_off_answer_fails_without_its_scorer_even_when_its_text_would_pass():
    # The text so far equals the right answer, as "Answer: 13.7" can when 13.74 was on its way.
    scorer = FakeScorer()
    run = make_run(
        answers=(
            cut_off(RIGHT, "Tuesday"),
            ok(WRONG, "Friday"),
            no_reply(FAILED),
            cut_off(OPEN, "Lanterns float on"),
            ok(JUDGED, "Lanterns everywhere."),
        ),
        scores=(judge_score(OPEN, passed=True),),
    )

    result = scored(run, scorer)

    assert result.scores == (
        code_score(RIGHT, False, reason=f"cut off at max_tokens ({RIGHT.max_tokens})"),
        code_score(WRONG, False, reason="expected Tuesday"),
        code_score(FAILED, False, reason="no answer (503)"),
        judge_score(OPEN, passed=True),
    )
    assert scorer.calls == [(WRONG.id, 0)]


def test_only_the_length_finish_reason_counts_as_cut_off():
    scorer = FakeScorer()
    answers = (
        ok(RIGHT, "Tuesday"),
        replace(ok(WRONG, "Tuesday"), finish_reason=None),
        replace(ok(FAILED, "Tuesday"), finish_reason="content_filter"),
        ok(OPEN, "Lanterns float on the river."),
        ok(JUDGED, "Lanterns everywhere."),
    )

    result = scored(make_run(answers=answers), scorer)

    assert [s.passed for s in result.scores] == [True, True, True]
    assert scorer.calls == [(RIGHT.id, 0), (WRONG.id, 0), (FAILED.id, 0)]


def test_a_reply_that_failed_is_no_answer_not_cut_off():
    answer = replace(no_reply(RIGHT, "timeout"), finish_reason="length")
    others = (ok(WRONG, "Friday"), no_reply(FAILED), ok(OPEN, "x"), ok(JUDGED, "y"))

    result = scored(make_run(answers=(answer, *others)), FakeScorer())

    assert result.scores[0] == code_score(RIGHT, False, reason="no answer (timeout)")


def test_judge_scores_survive_and_an_old_scorer_version_leaves_nothing_behind():
    run = make_run(
        scores=(
            code_score(RIGHT, False, name="fake@1", reason="old"),
            code_score(FAILED, True, name="fake@1", reason="old"),
            judge_score(JUDGED, passed=False),
        )
    )

    result = scored(run, FakeScorer("fake@2"))

    assert judge_score(JUDGED, passed=False) in result.scores
    assert {score.scorer for score in result.scores} == {"fake@2", JUDGE_NAME}
    assert [score.case_id for score in result.scores if score.scorer == "fake@2"] == [
        RIGHT.id,
        WRONG.id,
        FAILED.id,
    ]


def test_questions_that_arent_the_runs_are_refused():
    changed = replace(RIGHT, prompt=RIGHT.prompt + "!")
    scorer = FakeScorer()

    with pytest.raises(ValueError, match="hash"):
        scored(make_run(), scorer, cases=(changed, WRONG, FAILED, OPEN, JUDGED))
    assert scorer.calls == []


def test_a_run_that_asked_only_some_categories_is_scored():
    run = make_run(answers=(ok(RIGHT, "Tuesday"), no_reply(FAILED, "error")))

    result = scored(run, FakeScorer())

    assert result.scores == (
        code_score(RIGHT, True),
        code_score(FAILED, False, reason="no answer (error)"),
    )


def test_a_scorer_that_raises_names_the_case():
    with pytest.raises(ScorerError, match=WRONG.id) as raised:
        scored(make_run(), FakeScorer(raise_on=WRONG.id))
    assert isinstance(raised.value, ValueError)
    assert isinstance(raised.value.__cause__, KeyError)


@pytest.mark.parametrize(
    "spoil",
    [
        lambda score: replace(score, case_id=OPEN.id),
        lambda score: replace(score, sample=score.sample + 1),
        lambda score: replace(score, scorer="other@1"),
    ],
    ids=["another case", "another sample", "another name"],
)
def test_a_score_for_another_answer_or_under_another_name_is_an_error(spoil):
    with pytest.raises(ValueError, match=RIGHT.id):
        scored(make_run(), FakeScorer(spoil=spoil))


# The command.


@pytest.fixture
def workspace(tmp_path):
    """Writes the questions and the run file, and runs ``score`` on them."""
    root = tmp_path / "cases"
    write_cases(root / "dev" / "cases.jsonl", CASES)
    results = tmp_path / "results"
    results.mkdir()

    class Workspace:
        cases = root

        @staticmethod
        def save(run: Run):
            path = results / f"{run.info.run_id}.json"
            path.write_text(run_to_json(run), encoding="utf-8")
            return path

        @staticmethod
        def score(path, scorer: FakeScorer | None = None) -> int:
            args = argparse.Namespace(run_file=path, cases=root)
            scorers = None if scorer is None else {"fake": scorer}
            return score_command.run(args, scorers)

    return Workspace


def test_the_command_saves_the_scores_and_prints_the_table(workspace, capsys):
    path = workspace.save(make_run())

    assert workspace.score(path, FakeScorer()) == 0

    assert load_run(path).scores == scored(make_run(), FakeScorer()).scores
    out, _ = capsys.readouterr()
    assert out == (
        "| Category | Passed |\n"
        "|---|---|\n"
        "| extract | 1/2 |\n"
        "| math | 0/1 |\n"
        "| total | 1/3 |\n"
        "\n"
        "Answers with no reply: 1\n"
        "Open answers waiting for the judge: 2\n"
    )


def test_one_changed_character_in_one_prompt_exits_2_and_changes_nothing(workspace, capsys):
    path = workspace.save(make_run())
    before = path.read_bytes()
    changed = replace(WRONG, prompt=WRONG.prompt.replace("kite", "kits"))
    write_cases(workspace.cases / "dev" / "cases.jsonl", (RIGHT, changed, FAILED, OPEN, JUDGED))

    assert workspace.score(path, FakeScorer()) == 2

    assert path.read_bytes() == before
    out, err = capsys.readouterr()
    assert out == ""
    assert "hash" in err


def test_a_scorer_that_raises_leaves_the_file_unchanged_and_names_the_case(workspace, capsys):
    path = workspace.save(make_run(scores=(code_score(RIGHT, False, reason="old"),)))
    before = path.read_bytes()

    assert workspace.score(path, FakeScorer(raise_on=WRONG.id)) == 1

    assert path.read_bytes() == before
    out, err = capsys.readouterr()
    assert out == ""
    assert WRONG.id in err


def test_a_run_file_not_named_after_its_run_id_exits_2(workspace, capsys):
    path = workspace.save(make_run())
    renamed = path.with_name("renamed.json")
    path.rename(renamed)
    before = renamed.read_bytes()

    assert workspace.score(renamed, FakeScorer()) == 2

    assert renamed.read_bytes() == before
    assert not path.exists()
    assert "20260304T050607Z-tiny-model.json" in capsys.readouterr().err


def test_scoring_the_same_file_twice_with_the_real_scorers_gives_identical_bytes(tmp_path, capsys):
    # Through `python -m lab_evals`, with the scorers in lab_evals.scorers.
    cases = (
        replace(RIGHT, scorer="text_match", expected={"accept": ["Tuesday"]}),
        replace(WRONG, scorer="text_match", expected={"accept": ["Tuesday"]}),
        replace(
            FAILED,
            category="unanswerable",
            id="unanswerable-dev-001",
            scorer="abstains",
            expected={},
        ),
        OPEN,
        JUDGED,
    )
    root = tmp_path / "cases"
    write_cases(root / "dev" / "cases.jsonl", cases)
    answers = (
        ok(cases[0], "**Tuesday.**"),
        ok(cases[1], "Friday"),
        no_reply(cases[2], "504"),
        ok(OPEN, "Lanterns float on the river."),
        ok(JUDGED, "Lanterns everywhere."),
    )
    run = make_run(cases=cases, answers=answers, scores=(judge_score(JUDGED),))
    path = tmp_path / f"{run.info.run_id}.json"
    path.write_text(run_to_json(run), encoding="utf-8")

    assert main(["score", str(path), "--cases", str(root)]) == 0
    first = path.read_bytes()
    first_out = capsys.readouterr().out
    assert main(["score", str(path), "--cases", str(root)]) == 0

    assert path.read_bytes() == first
    assert capsys.readouterr().out == first_out
    assert [(s.case_id, s.scorer, s.passed) for s in load_run(path).scores] == [
        (cases[0].id, "text_match@1", True),
        (cases[1].id, "text_match@1", False),
        (JUDGED.id, JUDGE_NAME, True),
        (cases[2].id, "abstains@1", False),
    ]
    assert "| total | 1/3 |" in first_out
    assert "Open answers waiting for the judge: 1" in first_out


def test_an_open_question_with_no_reply_is_not_waiting_for_the_judge():
    # There is no answer to judge: it counts as no reply, and only the answer that came waits.
    run = make_run(
        answers=(
            ok(RIGHT, "Tuesday"),
            ok(WRONG, "Friday"),
            no_reply(FAILED),
            no_reply(OPEN),
            ok(JUDGED, "Lanterns everywhere."),
        )
    )

    out = score_command.render(run, CASES)

    assert "Answers with no reply: 2\n" in out
    assert "Open answers waiting for the judge: 1\n" in out
