"""``gate``: exit 0 pass, 1 fail, 3 can't tell, and 2 with one line for input it can't compare."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from lab_evals import compare as compare_module
from lab_evals.__main__ import main
from lab_evals.cases import dataset_sha256, write_cases
from lab_evals.commands.gate import VERDICT_TEXT
from lab_evals.compare import Verdict
from lab_evals.runfile import run_to_json
from lab_evals.types import Answer, Case, Run, RunInfo, Score

JUDGE_NAME = "judge@example/grader/rev1/r1"
BASELINE_ID = "20261201T090000Z-baseline"
CANDIDATE_ID = "20261202T090000Z-candidate"


def make_cases(total: int, *, open_questions: int = 0) -> tuple[Case, ...]:
    """``total`` test questions, the last ``open_questions`` of them graded by the judge."""
    closed = tuple(
        Case(
            id=f"extract-test-{number:03d}",
            category="extract",
            split="test",
            prompt=f"Extract question {number}: on which day does club {number} meet?",
            max_tokens=20,
            scorer="text_match",
            expected={"accept": ["Tuesday"]},
        )
        for number in range(1, total - open_questions + 1)
    )
    opened = tuple(
        Case(
            id=f"open-test-{number:03d}",
            category="open",
            split="test",
            prompt=f"Open question {number}: describe garden {number} in two sentences.",
            max_tokens=100,
            scorer="judge",
            expected={"rubric": "Two sentences about a garden."},
        )
        for number in range(1, open_questions + 1)
    )
    return closed + opened


def make_run(cases, passed, *, run_id: str = BASELINE_ID, judge: str = JUDGE_NAME) -> Run:
    """A run of a local vLLM that answered every case once, where ``passed`` ids pass."""
    answers = tuple(
        Answer(case_id=case.id, sample=0, status="ok", text="Tuesday", output_tokens=2)
        for case in cases
    )
    scores = tuple(
        Score(
            case_id=case.id,
            sample=0,
            scorer=judge if case.scorer == "judge" else f"{case.scorer}@1",
            passed=case.id in passed,
            reason="graded",
        )
        for case in cases
    )
    info = RunInfo(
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
        settings={"backend": "vllm", "where": "local"},
    )
    return Run(info=info, answers=answers, scores=scores)


def make_pair(gained: int, lost: int, total: int):
    cases = make_cases(total)
    ids = [case.id for case in cases]
    lost_ids, gained_ids = ids[:lost], ids[lost : lost + gained]
    rest = ids[lost + gained :]
    both = rest[: len(rest) * 3 // 4]
    baseline = make_run(cases, {*lost_ids, *both})
    candidate = make_run(cases, {*gained_ids, *both}, run_id=CANDIDATE_ID)
    return cases, baseline, candidate


class Workspace:
    """A copy of 02-evals in a temporary directory: cases/, results/ and baseline.json."""

    def __init__(self, root: Path, cases, baseline: Run, candidate: Run) -> None:
        self.root = root
        self.cases_dir = root / "cases"
        write_cases(
            self.cases_dir / "test" / "extract.jsonl", [c for c in cases if c.scorer != "judge"]
        )
        opened = [c for c in cases if c.scorer == "judge"]
        if opened:
            write_cases(self.cases_dir / "test" / "open.jsonl", opened)
        self.baseline_path = self.write_run(baseline)
        self.candidate_path = self.write_run(candidate)
        self.baseline_file = root / "baseline.json"
        self.baseline_file.write_text(
            json.dumps(
                {
                    "run": f"results/{baseline.info.run_id}.json",
                    "approved": "2026-12-01",
                    "reason": "the first run of the local model",
                }
            )
        )

    def write_run(self, run: Run) -> Path:
        path = self.root / "results" / f"{run.info.run_id}.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(run_to_json(run))
        return path

    def argv(self, *extra: str) -> list[str]:
        return ["gate", str(self.candidate_path), "--cases", str(self.cases_dir), *extra]

    def judge_check(self, judge: str, trusted) -> str:
        path = self.root / "judge-check.json"
        path.write_text(json.dumps({"judge": judge, "trusted": trusted, "kappa": 0.8}))
        return str(path)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    def make(cases, baseline: Run, candidate: Run) -> Workspace:
        made = Workspace(tmp_path, cases, baseline, candidate)
        monkeypatch.setattr(compare_module, "BASELINE_FILE", made.baseline_file)
        return made

    return make


def assert_one_line_error(capsys) -> str:
    out, err = capsys.readouterr()
    assert out == ""
    assert "Traceback" not in err
    assert err.endswith("\n")
    assert err.count("\n") == 1
    return err


@pytest.mark.parametrize(
    ("gained", "lost", "total", "code", "verdict"),
    [
        (20, 20, 400, 0, "pass"),
        (8, 30, 400, 1, "fail"),
        (5, 12, 300, 3, "can't tell"),
    ],
)
def test_the_exit_code_gives_the_verdict(workspace, capsys, gained, lost, total, code, verdict):
    ws = workspace(*make_pair(gained, lost, total))
    approved = ws.baseline_file.read_bytes()

    assert main(ws.argv()) == code

    out = capsys.readouterr().out
    assert f"**Verdict: {verdict}.**" in out
    assert "cannot_tell" not in out
    assert f"- Questions compared: {total}" in out
    assert f"- Gained, fail to pass: {gained}" in out
    assert f"- Lost, pass to fail: {lost}" in out
    assert BASELINE_ID in out and CANDIDATE_ID in out
    assert ws.baseline_file.read_bytes() == approved  # the command never writes it


def test_input_it_cant_compare_exits_2_with_one_line(workspace, capsys):
    ws = workspace(*make_pair(0, 0, 20))
    ws.candidate_path.unlink()

    assert main(ws.argv()) == 2
    assert "candidate" in assert_one_line_error(capsys)


def test_the_cant_tell_reason_says_what_to_do(workspace, capsys):
    ws = workspace(*make_pair(5, 12, 300))

    assert main(ws.argv()) == 3
    assert "ask more questions or let a person decide" in capsys.readouterr().out


def test_baseline_overrides_baseline_json(workspace, capsys):
    cases, baseline, candidate = make_pair(20, 20, 400)
    ws = workspace(cases, baseline, candidate)
    ws.baseline_file.unlink()
    other = ws.write_run(
        replace(baseline, info=replace(baseline.info, run_id="20261130T000000Z-older"))
    )

    assert main(ws.argv("--baseline", str(other))) == 0
    assert "against 20261130T000000Z-older" in capsys.readouterr().out


def _set_info(**changes):
    return lambda run: replace(run, info=replace(run.info, **changes))


def _without_answer(run: Run) -> Run:
    return replace(
        run,
        answers=tuple(a for a in run.answers if a.case_id != "extract-test-003"),
        scores=tuple(s for s in run.scores if s.case_id != "extract-test-003"),
    )


def _without_score(run: Run) -> Run:
    return replace(run, scores=tuple(s for s in run.scores if s.case_id != "extract-test-003"))


def _other_scorer_version(run: Run) -> Run:
    return replace(
        run,
        scores=tuple(
            replace(s, scorer="text_match@2") if s.case_id == "extract-test-003" else s
            for s in run.scores
        ),
    )


def _extra_answer(run: Run) -> Run:
    extra = Answer(case_id="extract-test-999", sample=0, status="ok", text="", output_tokens=0)
    return replace(run, answers=(*run.answers, extra))


@pytest.mark.parametrize(
    ("break_candidate", "message"),
    [
        (_set_info(split="dev"), "split is dev, not test"),
        (_set_info(dataset_sha256="f" * 64), "the runs asked different questions"),
        (_set_info(samples=2), "samples is 2, not 1"),
        (_set_info(sampling={"temperature": "0.7"}), "the runs sampled differently"),
        (
            _set_info(settings={"backend": "bedrock", "where": "aws"}),
            "different backends: vllm in the baseline, bedrock in the candidate",
        ),
        (_set_info(settings={"where": "local"}), 'settings has no "backend"'),
        (_without_answer, "no answer to extract-test-003"),
        (_without_score, "no score for extract-test-003"),
        (_other_scorer_version, "text_match@1 in the baseline and text_match@2"),
        (_extra_answer, "extract-test-999"),
    ],
    ids=[
        "split",
        "dataset",
        "samples",
        "sampling",
        "bedrock-vs-vllm",
        "no-backend",
        "answer",
        "score",
        "scorer-name",
        "extra-answer",
    ],
)
def test_each_condition_for_comparing_breaks_on_its_own(
    workspace, capsys, break_candidate, message
):
    cases, baseline, candidate = make_pair(0, 0, 20)
    ws = workspace(cases, baseline, break_candidate(candidate))

    assert main(ws.argv()) == 2
    assert message in assert_one_line_error(capsys)


def test_two_bedrock_runs_can_be_compared(workspace, capsys):
    cases, baseline, candidate = make_pair(0, 0, 400)
    bedrock = _set_info(settings={"backend": "bedrock", "where": "aws"})
    ws = workspace(cases, bedrock(baseline), bedrock(candidate))

    assert main(ws.argv()) == 0
    assert "- Questions compared: 400" in capsys.readouterr().out


def test_runs_of_other_questions_than_the_cases_exit_2(workspace, capsys):
    cases, baseline, candidate = make_pair(0, 0, 20)
    other = _set_info(dataset_sha256="e" * 64)
    ws = workspace(cases, other(baseline), other(candidate))

    assert main(ws.argv()) == 2
    assert "for the questions" in assert_one_line_error(capsys)


def open_workspace(workspace, judge: str = JUDGE_NAME) -> Workspace:
    """400 questions, 100 open, on which the candidate does worse. All else is equal."""
    cases = make_cases(400, open_questions=100)
    ids = [case.id for case in cases]
    baseline = make_run(cases, {*ids[:250], *ids[300:390]}, judge=judge)
    candidate = make_run(cases, {*ids[:250], *ids[300:340]}, run_id=CANDIDATE_ID, judge=judge)
    return workspace(cases, baseline, candidate)


def test_without_a_judge_check_open_questions_are_left_out(workspace, capsys):
    ws = open_workspace(workspace)

    assert main(ws.argv()) == 0
    out = capsys.readouterr().out
    assert "- Questions compared: 300" in out
    assert "100 left out of every number above" in out
    assert "baseline 90.0% (90 of 100 judged), candidate 40.0% (40 of 100 judged)" in out


def test_an_untrusted_judge_check_leaves_open_questions_out(workspace, capsys):
    ws = open_workspace(workspace)

    assert main(ws.argv("--judge-check", ws.judge_check(JUDGE_NAME, False))) == 0
    assert "- Questions compared: 300" in capsys.readouterr().out


def test_a_trusted_judge_check_counts_the_open_questions(workspace, capsys):
    ws = open_workspace(workspace)

    assert main(ws.argv("--judge-check", ws.judge_check(JUDGE_NAME, True))) == 1
    out = capsys.readouterr().out
    assert "- Questions compared: 400" in out
    assert f"judged by the trusted judge {JUDGE_NAME}" in out


def test_a_trusted_judge_under_another_name_exits_2(workspace, capsys):
    ws = open_workspace(workspace, judge="judge@example/grader/rev2/r1")

    assert main(ws.argv("--judge-check", ws.judge_check(JUDGE_NAME, True))) == 2
    assert "trusted judge" in assert_one_line_error(capsys)


def _write(name: str, text: str):
    def write(ws: Workspace) -> list[str]:
        (ws.root / name).write_text(text)
        return ws.argv()

    return write


def _judge_check(text: str):
    def write(ws: Workspace) -> list[str]:
        path = ws.root / "judge-check.json"
        path.write_text(text)
        return ws.argv("--judge-check", str(path))

    return write


def _remove(name: str):
    def remove(ws: Workspace) -> list[str]:
        (ws.root / name).unlink()
        return ws.argv()

    return remove


def _bad_cases(ws: Workspace) -> list[str]:
    with (ws.cases_dir / "test" / "extract.jsonl").open("a") as file:
        file.write("not json\n")
    return ws.argv()


@pytest.mark.parametrize(
    "spoil",
    [
        _remove("baseline.json"),
        _write("baseline.json", "{not json"),
        _write("baseline.json", "[]"),
        _write(
            "baseline.json",
            json.dumps({"run": f"results/{BASELINE_ID}.json", "approved": "2026-12-01"}),
        ),
        _write(
            "baseline.json",
            json.dumps(
                {"run": f"results/{BASELINE_ID}.json", "approved": "1 December", "reason": "r"}
            ),
        ),
        _write(
            "baseline.json",
            json.dumps({"run": "results/missing.json", "approved": "2026-12-01", "reason": "r"}),
        ),
        _write(f"results/{CANDIDATE_ID}.json", '{"schema": 1}'),
        _write(f"results/{CANDIDATE_ID}.json", "\n\n{"),
        _judge_check("{not json"),
        _judge_check(json.dumps({"judge": JUDGE_NAME, "trusted": "yes"})),
        _judge_check(json.dumps({"trusted": True})),
        _bad_cases,
        lambda ws: [*ws.argv(), "--cases", str(ws.root / "no-such-directory")],
    ],
    ids=[
        "baseline-json-missing",
        "baseline-json-not-json",
        "baseline-json-not-object",
        "baseline-json-no-reason",
        "baseline-json-bad-date",
        "baseline-run-missing",
        "candidate-invalid",
        "candidate-not-json",
        "judge-check-not-json",
        "judge-check-trusted-not-bool",
        "judge-check-no-judge",
        "cases-invalid",
        "cases-missing",
    ],
)
def test_a_missing_or_invalid_file_exits_2_with_one_line(workspace, capsys, spoil):
    ws = workspace(*make_pair(0, 0, 20))

    assert main(spoil(ws)) == 2
    assert_one_line_error(capsys)


@pytest.mark.parametrize("approved", ["1 December", "2026-02-30", "2026-12-1", " 2026-12-01"])
def test_baseline_json_with_an_approved_value_that_isnt_a_date_exits_2(workspace, capsys, approved):
    # The run it names exists, so only the date can be wrong.
    ws = workspace(*make_pair(0, 0, 20))
    ws.baseline_file.write_text(
        json.dumps({"run": f"results/{BASELINE_ID}.json", "approved": approved, "reason": "r"})
    )

    assert main(ws.argv()) == 2
    assert "approved must be a date YYYY-MM-DD" in assert_one_line_error(capsys)


def test_the_text_says_cant_tell_and_the_json_value_stays_cannot_tell():
    assert VERDICT_TEXT[Verdict.CANNOT_TELL] == "can't tell"
    assert json.dumps(Verdict.CANNOT_TELL) == '"cannot_tell"'
    assert set(VERDICT_TEXT) == set(Verdict)
