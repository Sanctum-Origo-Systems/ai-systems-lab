"""``judge``: grade the open answers of a run file through a fake chat model.

The chat model is an ``httpx.MockTransport``, so no test opens a socket.
"""

import json
import re

import httpx
import pytest
from lab_evals.__main__ import build_parser
from lab_evals.cases import dataset_sha256, write_cases
from lab_evals.commands import judge as judge_command
from lab_evals.commands.judge import DEFAULT_URL, SAVE_EVERY, Environment, run
from lab_evals.runfile import FileSink, load_run
from lab_evals.types import Answer, Case, Run, RunInfo, Score

RUN_ID = "20260304T050607Z-small-model-16bit"
JUDGE_NAME = "judge@example:7b/6f0a1c2d/r3"
OPEN_COUNT = 25


def open_case(number: int) -> Case:
    return Case(
        id=f"open-dev-{number:03d}",
        category="open",
        split="dev",
        prompt=f"Explain fictitious gadget {number} of the Quillmere workshop to a new apprentice.",
        max_tokens=256,
        scorer="judge",
        expected={"rubric": f"It must name gear {number}."},
    )


def extract_case(number: int) -> Case:
    return Case(
        id=f"extract-dev-{number:03d}",
        category="extract",
        split="dev",
        prompt=f"Fictitious invoice {number}: what is the total of the paper kites?",
        max_tokens=32,
        scorer="json_match",
        expected={"value": {"total": number}},
    )


OPEN = tuple(open_case(n) for n in range(1, OPEN_COUNT + 1))
EXTRACT = (extract_case(1), extract_case(2))
CASES = OPEN + EXTRACT
CODE_SCORES = (
    Score(case_id="extract-dev-001", sample=0, scorer="json_match@1", passed=True, reason="ok"),
    Score(case_id="extract-dev-002", sample=0, scorer="json_match@1", passed=False, reason="total"),
)


def answer_to(case: Case, status="ok") -> Answer:
    text = f"It turns gear {case.id[-3:]}." if status == "ok" else ""
    return Answer(case_id=case.id, sample=0, status=status, text=text, output_tokens=5)


def make_run(answers=None, scores=CODE_SCORES, dataset=None) -> Run:
    info = RunInfo(
        run_id=RUN_ID,
        started_at="2026-03-04T05:06:07Z",
        split="dev",
        dataset_sha256=dataset or dataset_sha256(CASES),
        model="example/tiny-model",
        model_revision="rev-0001",
        quantization="16bit",
        engine="fake-engine",
        engine_version="9.9.9",
        sampling={"temperature": "0"},
        samples=1,
        commit="0123456789abcdef0123456789abcdef01234567",
        settings={"backend": "vllm"},
    )
    if answers is None:
        answers = tuple(answer_to(case) for case in CASES)
    return Run(info=info, answers=tuple(answers), scores=tuple(scores))


class ChatModel:
    """A fake chat API. Every answer ``It turns gear N.`` passes when N is even.

    From request number ``fail_from`` on, every request gets HTTP 500, or raises
    ``interrupt`` if one is given.
    """

    def __init__(self, *, fail_from=None, interrupt=None):
        self.fail_from = fail_from
        self.interrupt = interrupt
        self.requests = []
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request):
        self.requests.append(request)
        if self.fail_from is not None and len(self.requests) >= self.fail_from:
            if self.interrupt is not None:
                raise self.interrupt
            return httpx.Response(500)
        number = int(re.search(r"It turns gear ([0-9]+)\.", self.user(request))[1])
        verdict = {"reason": f"Gear {number} is named.", "passed": number % 2 == 0}
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"role": "assistant", "content": json.dumps(verdict)},
                        "finish_reason": "stop",
                    }
                ]
            },
        )

    @staticmethod
    def user(request):
        return json.loads(request.content)["messages"][1]["content"]

    def graded(self):
        """The gear number in each request, in order."""
        return [int(re.search(r"gear ([0-9]+)\.", self.user(r))[1]) for r in self.requests]


@pytest.fixture
def lab(tmp_path):
    """The questions in dev, and a run file with every answer and the code scores."""
    root = tmp_path / "cases"
    write_cases(root / "dev" / "open.jsonl", OPEN)
    write_cases(root / "dev" / "extract.jsonl", EXTRACT)
    results = tmp_path / "results"
    FileSink(results).write(make_run())
    return root, results / f"{RUN_ID}.json"


def invoke(lab, *extra, model=None, revision="6f0a1c2d", path=None):
    root, run_file = lab
    argv = ["judge", str(path or run_file), "--cases", str(root), "--model", "example:7b"]
    argv += ["--revision", revision, *extra]
    args = build_parser().parse_args(argv)
    env = Environment(transport=(model or ChatModel()).transport)
    return run(args, env)


def judge_scores(path, name=JUDGE_NAME):
    return {s.case_id: s for s in load_run(path).scores if s.scorer == name}


# A whole run


def test_grades_every_open_answer_in_case_id_order(lab, capsys):
    model = ChatModel()
    code = invoke(lab, model=model)

    assert code == 0
    assert model.graded() == list(range(1, OPEN_COUNT + 1))
    for request in model.requests:
        assert str(request.url) == f"{DEFAULT_URL}/chat/completions"
    scores = judge_scores(lab[1])
    assert sorted(scores) == [case.id for case in OPEN]
    assert scores["open-dev-004"].passed is True
    assert scores["open-dev-005"].passed is False
    assert scores["open-dev-005"].reason == "Gear 5 is named."
    _, err = capsys.readouterr()
    assert f"25 of 25 answers judged by {JUDGE_NAME}" in err


def test_a_cut_off_answer_fails_without_a_request_and_is_counted(tmp_path, capsys):
    root = tmp_path / "cases"
    write_cases(root / "dev" / "open.jsonl", OPEN)
    write_cases(root / "dev" / "extract.jsonl", EXTRACT)
    answers = [answer_to(case) for case in CASES]
    # open-dev-002 and open-dev-004 ran into their limit: their text is unfinished.
    for index in (1, 3):
        case = OPEN[index]
        answers[index] = Answer(
            case_id=case.id,
            sample=0,
            status="ok",
            text=f"It turns gear {case.id[-3:]}, and then the",
            output_tokens=case.max_tokens,
            finish_reason="length",
        )
    results = tmp_path / "results"
    FileSink(results).write(make_run(answers))
    model = ChatModel()

    code = invoke((root, results / f"{RUN_ID}.json"), model=model)

    assert code == 0
    # Gears 2 and 4 would pass if asked about; they are never sent.
    assert model.graded() == [n for n in range(1, OPEN_COUNT + 1) if n not in (2, 4)]
    scores = judge_scores(results / f"{RUN_ID}.json")
    assert len(scores) == OPEN_COUNT
    for case_id in ("open-dev-002", "open-dev-004"):
        assert (scores[case_id].passed, scores[case_id].reason) == (
            False,
            "cut off at max_tokens (256)",
        )
    _, err = capsys.readouterr()
    assert f"25 of 25 answers judged by {JUDGE_NAME}" in err
    assert "2 cut off at max_tokens: failed without a request" in err


def test_a_run_without_cut_off_answers_prints_no_cut_off_line(lab, capsys):
    invoke(lab)
    assert "cut off" not in capsys.readouterr().err


def test_code_scores_are_untouched(lab):
    before = {s.case_id: s for s in load_run(lab[1]).scores}
    invoke(lab)

    after = load_run(lab[1])
    assert tuple(s for s in after.scores if s.case_id.startswith("extract")) == CODE_SCORES
    assert before == {s.case_id: s for s in CODE_SCORES}
    assert len(after.scores) == OPEN_COUNT + len(CODE_SCORES)


def test_the_requests_are_blind_to_the_run(lab):
    model = ChatModel()
    invoke(lab, model=model)

    for request in model.requests:
        body = request.content.decode()
        for secret in ("example/tiny-model", RUN_ID, "16bit", "open-dev-"):
            assert secret not in body
        assert "authorization" not in request.headers


def test_running_twice_with_the_same_judge_sends_nothing(lab, capsys):
    invoke(lab)
    saved = lab[1].read_bytes()
    capsys.readouterr()

    again = ChatModel()
    code = invoke(lab, model=again)

    assert code == 0
    assert again.requests == []
    assert lab[1].read_bytes() == saved
    assert "0 of 0 answers judged" in capsys.readouterr().err


def test_another_revision_grades_everything_again_and_replaces_the_scores(lab):
    invoke(lab)

    other = ChatModel()
    code = invoke(lab, model=other, revision="9b8c7d6e")

    assert code == 0
    assert other.graded() == list(range(1, OPEN_COUNT + 1))
    assert judge_scores(lab[1]) == {}
    assert len(judge_scores(lab[1], "judge@example:7b/9b8c7d6e/r3")) == OPEN_COUNT
    assert tuple(s for s in load_run(lab[1]).scores if s.case_id.startswith("extract")) == (
        CODE_SCORES
    )


def test_an_answer_that_never_came_fails_without_a_request(lab, tmp_path):
    answers = [answer_to(case, "503" if case.id == "open-dev-002" else "ok") for case in CASES]
    path = tmp_path / "other" / f"{RUN_ID}.json"
    FileSink(path.parent).write(make_run(answers))
    model = ChatModel()

    code = invoke(lab, model=model, path=path)

    assert code == 0
    assert 2 not in model.graded()
    assert len(model.requests) == OPEN_COUNT - 1
    score = judge_scores(path)["open-dev-002"]
    assert (score.passed, score.reason) == (False, "no answer (503)")


# Stopping and continuing


def test_a_judge_that_fails_for_good_saves_the_others_and_a_rerun_asks_only_the_rest(lab, capsys):
    broken = ChatModel(fail_from=14)
    code = invoke(lab, model=broken)

    assert code == 1
    saved = judge_scores(lab[1])
    assert len(saved) >= SAVE_EVERY
    assert sorted(saved) == [f"open-dev-{n:03d}" for n in range(1, 14)]
    err = capsys.readouterr().err
    missing = [f"open-dev-{n:03d}" for n in range(14, OPEN_COUNT + 1)]
    assert "no verdict: " + ", ".join(missing) in err

    healthy = ChatModel()
    assert invoke(lab, model=healthy) == 0
    assert healthy.graded() == list(range(14, OPEN_COUNT + 1))
    assert len(judge_scores(lab[1])) == OPEN_COUNT


def test_an_interrupted_run_keeps_every_tenth_verdict_and_continues(lab):
    stopped = ChatModel(fail_from=14, interrupt=KeyboardInterrupt())
    code = invoke(lab, model=stopped)

    assert code == 130
    assert sorted(judge_scores(lab[1])) == [f"open-dev-{n:03d}" for n in range(1, 11)]

    healthy = ChatModel()
    assert invoke(lab, model=healthy) == 0
    assert healthy.graded() == list(range(11, OPEN_COUNT + 1))
    assert len(judge_scores(lab[1])) == OPEN_COUNT


@pytest.mark.parametrize(
    "scorer",
    # The same model and revision under rubric 2, which judged answers cut off at max_tokens,
    # is another judge too.
    ["judge@example:3b/0000aaaa/r3", "judge@example:7b/6f0a1c2d/r2"],
    ids=["another model", "an older rubric"],
)
def test_a_score_from_another_judge_is_replaced(lab, tmp_path, scorer):
    old = Score(
        case_id="open-dev-003",
        sample=0,
        scorer=scorer,
        passed=True,
        reason="Old judge.",
    )
    path = tmp_path / "other" / f"{RUN_ID}.json"
    FileSink(path.parent).write(make_run(scores=(*CODE_SCORES, old)))
    model = ChatModel()

    assert invoke(lab, model=model, path=path) == 0
    assert 3 in model.graded()
    assert judge_scores(path)["open-dev-003"].reason == "Gear 3 is named."
    assert not [s for s in load_run(path).scores if s.scorer == old.scorer]


# --limit


def test_limit_grades_at_most_n_and_says_how_many_are_left(lab, capsys):
    model = ChatModel()
    code = invoke(lab, "--limit", "5", model=model)

    assert code == 0
    assert model.graded() == [1, 2, 3, 4, 5]
    assert len(judge_scores(lab[1])) == 5
    assert "20 answers left to judge" in capsys.readouterr().err

    rest = ChatModel()
    assert invoke(lab, "--limit", "100", model=rest) == 0
    assert rest.graded() == list(range(6, OPEN_COUNT + 1))


@pytest.mark.parametrize("limit", ["0", "-1"])
def test_a_limit_below_one_is_refused(lab, limit):
    model = ChatModel()
    assert invoke(lab, "--limit", limit, model=model) == 2
    assert model.requests == []


# Refused before any request


@pytest.mark.parametrize(
    "url", ["http://192.0.2.10:11434/v1", "http://judge.example.test/v1", "ftp://127.0.0.1/v1"]
)
def test_a_remote_url_without_the_flag_exits_2_before_any_request(lab, url, capsys):
    before = lab[1].read_bytes()
    model = ChatModel()

    assert invoke(lab, "--url", url, model=model) == 2
    assert model.requests == []
    assert lab[1].read_bytes() == before
    assert url not in capsys.readouterr().err


def test_the_client_ignores_proxy_variables(lab, monkeypatch):
    # httpx ignores proxy variables whenever a transport is given, so a test can't watch a
    # proxy being skipped without a socket. Check the client is told to ignore them.
    made = []
    real = httpx.AsyncClient

    def client(**kwargs):
        made.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(judge_command.httpx, "AsyncClient", client)
    assert invoke(lab) == 0
    assert [kwargs["trust_env"] for kwargs in made] == [False]


def test_a_remote_url_with_the_flag_is_used(lab):
    model = ChatModel()
    assert invoke(lab, "--url", "http://192.0.2.10:11434/v1", "--allow-remote", model=model) == 0
    assert str(model.requests[0].url) == "http://192.0.2.10:11434/v1/chat/completions"


def test_other_questions_than_the_run_asked_exit_2(lab, tmp_path):
    path = tmp_path / "other" / f"{RUN_ID}.json"
    FileSink(path.parent).write(make_run(dataset="0" * 64))
    model = ChatModel()

    assert invoke(lab, model=model, path=path) == 2
    assert model.requests == []
    assert judge_scores(path) == {}


def test_an_answer_to_a_question_not_in_cases_exits_2(lab, tmp_path):
    stray = Answer(case_id="open-dev-999", sample=0, status="ok", text="Gear 999.", output_tokens=3)
    answers = (*(answer_to(case) for case in CASES), stray)
    path = tmp_path / "other" / f"{RUN_ID}.json"
    FileSink(path.parent).write(make_run(answers))
    model = ChatModel()

    assert invoke(lab, model=model, path=path) == 2
    assert model.requests == []
    assert judge_scores(path) == {}


@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("--model", "example@7b"),
        ("--model", "example 7b"),
        ("--revision", "6f0a@1c2d"),
        ("--revision", "6f0a 1c2d"),
        ("--revision", ""),
    ],
)
def test_a_model_or_revision_with_at_or_whitespace_exits_2(lab, option, value):
    root, run_file = lab
    argv = ["judge", str(run_file), "--cases", str(root), "--model", "example:7b"]
    argv += ["--revision", "6f0a1c2d", f"{option}={value}"]
    model = ChatModel()
    code = run(build_parser().parse_args(argv), Environment(transport=model.transport))

    assert code == 2
    assert model.requests == []


def test_a_missing_run_file_exits_2(lab, tmp_path):
    model = ChatModel()
    assert invoke(lab, model=model, path=tmp_path / f"{RUN_ID}.json") == 2
    assert model.requests == []


def test_a_run_file_under_another_name_exits_2(lab, tmp_path):
    path = tmp_path / "renamed.json"
    path.write_bytes(lab[1].read_bytes())
    model = ChatModel()

    assert invoke(lab, model=model, path=path) == 2
    assert model.requests == []
    assert not (tmp_path / f"{RUN_ID}.json").exists()
