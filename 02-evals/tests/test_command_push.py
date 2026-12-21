"""``push``: a scored run file uploaded to Langfuse through a fake SDK.

The SDK the command imports is replaced by a fake client factory and a fake evaluation class,
so no test needs the ``langfuse`` package, a network or a model. The fake client plays
``run_experiment`` the way Langfuse does: the task with each item, then the evaluator.
"""

import subprocess
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from lab_evals.__main__ import build_parser
from lab_evals.cases import dataset_sha256, write_cases
from lab_evals.client import GenerateClient
from lab_evals.commands.push import DEFAULT_URL, Environment, Sdk, run
from lab_evals.runfile import FileSink
from lab_evals.types import JUDGE, Answer, Case, Run, RunInfo, Score

RUN_ID = "20260304T050607Z-small-model-16bit"
PUBLIC = "pk-lf-example-public"
SECRET = "sk-lf-example-not-a-real-secret-7f3a"
JUDGE_NAME = "judge@example:7b/6f0a1c2d/r2"
REPO = Path(__file__).resolve().parents[2]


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


def open_case(number: int) -> Case:
    return Case(
        id=f"open-dev-{number:03d}",
        category="open",
        split="dev",
        prompt=f"Explain fictitious gadget {number} of the Quillmere workshop to a new apprentice.",
        max_tokens=256,
        scorer=JUDGE,
        expected={"rubric": f"It must name gear {number}."},
    )


EXTRACT = (extract_case(1), extract_case(2), extract_case(3))
OPEN = (open_case(1), open_case(2))
CASES = EXTRACT + OPEN


def ok(case: Case, text: str) -> Answer:
    return Answer(case_id=case.id, sample=0, status="ok", text=text, output_tokens=4)


def failed(case: Case, status: str) -> Answer:
    return Answer(case_id=case.id, sample=0, status=status, text="", output_tokens=0)


def score(case: Case, scorer: str, passed: bool, reason: str) -> Score:
    return Score(case_id=case.id, sample=0, scorer=scorer, passed=passed, reason=reason)


ANSWERS = (
    ok(EXTRACT[0], '{"total": 1}'),
    ok(EXTRACT[1], '{"total": 9}'),
    failed(EXTRACT[2], "503"),
    ok(OPEN[0], "It turns gear 1."),
    ok(OPEN[1], "It turns gear 2."),
)
SCORES = (
    score(EXTRACT[0], "json_match@1", True, "matches"),
    score(EXTRACT[1], "json_match@1", False, "total is 9, not 2"),
    score(EXTRACT[2], "json_match@1", False, "no answer (503)"),
    score(OPEN[0], JUDGE_NAME, True, "Gear 1 is named."),
    score(OPEN[1], JUDGE_NAME, True, "Gear 2 is named."),
)


def make_run(*, answers=ANSWERS, scores=SCORES, **info_changes) -> Run:
    info = RunInfo(
        run_id=RUN_ID,
        started_at="2026-03-04T05:06:07Z",
        split="dev",
        dataset_sha256=dataset_sha256(CASES),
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
    return Run(info=replace(info, **info_changes), answers=answers, scores=scores)


@dataclass(frozen=True, kw_only=True)
class FakeEvaluation:
    name: str
    value: Any
    data_type: str
    comment: str


class FakeClient:
    """Records calls in order. ``keep`` cuts the item results, ``raises`` fails the named call."""

    def __init__(self, *, authorized=True, keep=None, raises=None, error=None) -> None:
        self.authorized = authorized
        self.keep = keep
        self.raises = raises
        self.error = error
        self.calls: list[str] = []
        self.items: dict[str, SimpleNamespace] = {}
        self.evaluations: list[Any] = []

    def _record(self, name: str) -> None:
        self.calls.append(name)
        if self.raises == name:
            raise self.error

    def auth_check(self):
        self._record("auth_check")
        return self.authorized

    def create_dataset(self, **kwargs):
        self._record("create_dataset")

    def create_dataset_item(self, **kwargs):
        self._record("create_dataset_item")
        self.items[kwargs["id"]] = SimpleNamespace(
            id=kwargs["id"],
            input=kwargs["input"],
            expected_output=kwargs["expected_output"],
            metadata=kwargs["metadata"],
        )

    def get_dataset(self, name):
        self._record("get_dataset")
        return SimpleNamespace(items=list(self.items.values()))

    def run_experiment(self, **kwargs):
        self._record("run_experiment")
        results = []
        for item in kwargs["data"]:
            output = kwargs["task"](item=item)
            evaluations = [
                evaluator(
                    input=item.input,
                    output=output,
                    expected_output=item.expected_output,
                    metadata=item.metadata,
                )
                for evaluator in kwargs["evaluators"]
            ]
            self.evaluations += evaluations
            results.append(SimpleNamespace(item=item, output=output, evaluations=evaluations))
        if self.keep is not None:
            results = results[: self.keep]
        return SimpleNamespace(item_results=results)

    def flush(self):
        self._record("flush")


class FakeSdk:
    """The client factory and evaluation class the command would take from ``langfuse``."""

    def __init__(self, client: FakeClient | None = None, *, missing=False) -> None:
        self.client = client or FakeClient()
        self.missing = missing
        self.built: list[dict[str, Any]] = []

    def factory(self, **kwargs):
        self.built.append(kwargs)
        return self.client

    def load(self) -> Sdk:
        if self.missing:
            raise ImportError("No module named 'langfuse'")
        return Sdk(client=self.factory, evaluation=FakeEvaluation)


CREATES = {"create_dataset", "create_dataset_item", "run_experiment"}


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    monkeypatch.delenv("LANGFUSE_BASE_URL", raising=False)
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", PUBLIC)
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", SECRET)


@pytest.fixture
def lab(tmp_path):
    """The questions in dev, and the run file. Returns (cases root, run file, pushed root)."""
    root = tmp_path / "cases"
    write_cases(root / "dev" / "extract.jsonl", EXTRACT)
    write_cases(root / "dev" / "open.jsonl", OPEN)
    results = tmp_path / "results"
    FileSink(results).write(make_run())
    return root, results / f"{RUN_ID}.json", tmp_path / ".pushed"


def write_run(tmp_path, run: Run) -> Path:
    directory = tmp_path / "other"
    FileSink(directory).write(run)
    return directory / f"{run.info.run_id}.json"


def invoke(lab, *extra, sdk=None, path=None):
    root, run_file, pushed = lab
    argv = ["push", str(path or run_file), "--cases", str(root), *extra]
    args = build_parser().parse_args(argv)
    sdk = sdk or FakeSdk()
    return run(args, Environment(import_sdk=sdk.load, pushed_root=pushed))


# A push


def test_pushes_the_run_without_asking_a_model(lab, monkeypatch, capsys):
    asked = []

    async def ask(self, case, sample):
        asked.append(case.id)
        raise AssertionError("push must not ask the model")

    def send(self, request, **kwargs):
        asked.append(str(request.url))
        raise AssertionError("push must not make a request")

    async def send_async(self, request, **kwargs):
        asked.append(str(request.url))
        raise AssertionError("push must not make a request")

    monkeypatch.setattr(GenerateClient, "ask", ask)
    monkeypatch.setattr(httpx.Client, "send", send)
    monkeypatch.setattr(httpx.AsyncClient, "send", send_async)
    sdk = FakeSdk()

    code = invoke(lab, sdk=sdk)

    assert code == 0
    assert sdk.client.calls == [
        "auth_check",
        "create_dataset",
        *["create_dataset_item"] * len(CASES),
        "get_dataset",
        "run_experiment",
        "flush",
    ]
    assert asked == []
    out = capsys.readouterr().out
    assert DEFAULT_URL in out
    assert f"pushed 5 answers of run {RUN_ID}" in out


def test_without_a_base_url_the_client_gets_the_default_and_the_keys(lab):
    sdk = FakeSdk()

    assert invoke(lab, sdk=sdk) == 0

    assert sdk.built == [
        {"base_url": "http://127.0.0.1:3001", "public_key": PUBLIC, "secret_key": SECRET}
    ]


@pytest.mark.parametrize("url", ["http://localhost:3001", "http://[::1]:3001", "http://127.0.0.2"])
def test_every_loopback_url_is_this_machine(lab, monkeypatch, url):
    monkeypatch.setenv("LANGFUSE_BASE_URL", url)
    sdk = FakeSdk()

    assert invoke(lab, sdk=sdk) == 0
    assert sdk.built[0]["base_url"] == url


def test_a_remote_url_is_refused_without_allow_remote(lab, monkeypatch, capsys):
    monkeypatch.setenv("LANGFUSE_BASE_URL", "https://cloud.langfuse.example")
    sdk = FakeSdk()

    code = invoke(lab, sdk=sdk)

    assert code == 2
    assert sdk.built == []
    assert sdk.client.calls == []
    assert "--allow-remote" in capsys.readouterr().err


@pytest.mark.parametrize("url", ["ftp://127.0.0.1:3001", "file:///tmp/langfuse", "127.0.0.1:3001"])
def test_a_url_that_is_not_http_is_refused_even_with_allow_remote(lab, monkeypatch, url):
    monkeypatch.setenv("LANGFUSE_BASE_URL", url)
    sdk = FakeSdk()

    assert invoke(lab, "--allow-remote", sdk=sdk) == 2
    assert sdk.built == []


def test_a_remote_url_is_used_with_allow_remote_and_printed(lab, monkeypatch, capsys):
    monkeypatch.setenv("LANGFUSE_BASE_URL", "https://cloud.langfuse.example")
    sdk = FakeSdk()

    code = invoke(lab, "--allow-remote", sdk=sdk)

    assert code == 0
    assert sdk.built[0]["base_url"] == "https://cloud.langfuse.example"
    assert "https://cloud.langfuse.example" in capsys.readouterr().out
    assert "flush" in sdk.client.calls


def test_a_url_with_a_user_name_is_refused_even_with_allow_remote(lab, monkeypatch):
    monkeypatch.setenv("LANGFUSE_BASE_URL", "https://someone:pw@cloud.langfuse.example")
    sdk = FakeSdk()

    assert invoke(lab, "--allow-remote", sdk=sdk) == 2
    assert sdk.built == []


# Refused before anything is created


@pytest.mark.parametrize("variable", ["LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"])
@pytest.mark.parametrize("unset", ["deleted", "empty"])
def test_a_missing_key_is_refused_by_name(lab, monkeypatch, capsys, variable, unset):
    if unset == "deleted":
        monkeypatch.delenv(variable)
    else:
        monkeypatch.setenv(variable, "")
    sdk = FakeSdk()

    code = invoke(lab, sdk=sdk)

    assert code == 2
    assert variable in capsys.readouterr().err
    assert sdk.built == []


def test_without_the_langfuse_package_it_names_the_extra(lab, capsys):
    sdk = FakeSdk(missing=True)

    code = invoke(lab, sdk=sdk)

    assert code == 2
    assert "--extra langfuse" in capsys.readouterr().err
    assert sdk.built == []


def test_unscored_answers_are_refused_with_how_many(lab, tmp_path, capsys):
    # One code score and one judge score are missing.
    path = write_run(tmp_path, make_run(scores=SCORES[:2] + SCORES[3:4]))
    sdk = FakeSdk()

    code = invoke(lab, sdk=sdk, path=path)

    assert code == 2
    assert "2 of 5 answers have no score" in capsys.readouterr().err
    assert sdk.built == []
    assert sdk.client.calls == []


def test_more_than_one_sample_is_refused(lab, tmp_path, capsys):
    path = write_run(tmp_path, make_run(samples=2))
    sdk = FakeSdk()

    code = invoke(lab, sdk=sdk, path=path)

    assert code == 2
    assert "samples 2" in capsys.readouterr().err
    assert sdk.built == []
    assert not CREATES & set(sdk.client.calls)


def test_questions_of_another_hash_are_refused(lab, tmp_path, capsys):
    path = write_run(tmp_path, make_run(dataset_sha256=dataset_sha256(CASES[:-1])))
    sdk = FakeSdk()

    code = invoke(lab, sdk=sdk, path=path)

    assert code == 2
    assert "dataset_sha256 differs" in capsys.readouterr().err
    assert sdk.built == []
    assert not CREATES & set(sdk.client.calls)


def test_keys_that_fail_auth_check_create_nothing(lab, capsys):
    sdk = FakeSdk(FakeClient(authorized=False))

    code = invoke(lab, sdk=sdk)

    assert code == 2
    assert sdk.client.calls == ["auth_check"]
    assert "refused the keys" in capsys.readouterr().err
    assert not (lab[2] / RUN_ID).exists()


# The pushed marker


def test_a_pushed_run_is_marked_and_is_pushed_again_only_with_again(lab, capsys):
    marker = lab[2] / RUN_ID
    assert invoke(lab) == 0
    assert marker.is_file()
    assert marker.read_bytes() == b""
    capsys.readouterr()

    second = FakeSdk()
    assert invoke(lab, sdk=second) == 2
    assert "--again" in capsys.readouterr().err
    assert second.built == []
    assert second.client.calls == []

    third = FakeSdk()
    assert invoke(lab, "--again", sdk=third) == 0
    assert "run_experiment" in third.client.calls
    assert marker.is_file()


def test_missing_item_results_fail_without_a_marker(lab, capsys):
    sdk = FakeSdk(FakeClient(keep=3))

    code = invoke(lab, sdk=sdk)

    assert code == 1
    assert "2 of 5 answers have no item result" in capsys.readouterr().err
    assert not (lab[2] / RUN_ID).exists()


def test_one_missing_item_result_is_enough_to_fail_without_a_marker(lab, capsys):
    sdk = FakeSdk(FakeClient(keep=4))

    assert invoke(lab, sdk=sdk) == 1
    assert "1 of 5 answers have no item result" in capsys.readouterr().err
    assert not (lab[2] / RUN_ID).exists()


def test_an_answer_to_a_question_not_in_cases_is_refused(lab, tmp_path, capsys):
    stray = replace(ANSWERS[0], case_id="extract-dev-999")
    stray_score = replace(SCORES[0], case_id="extract-dev-999")
    path = write_run(tmp_path, make_run(answers=(*ANSWERS, stray), scores=(*SCORES, stray_score)))
    sdk = FakeSdk()

    assert invoke(lab, sdk=sdk, path=path) == 2
    assert "extract-dev-999, which isn't in" in capsys.readouterr().err
    assert sdk.built == []


# The secret key


@pytest.mark.parametrize("call", ["auth_check", "create_dataset", "run_experiment"])
def test_an_error_that_quotes_the_secret_key_is_reported_without_it(lab, capsys, call):
    error = RuntimeError(f"401 for secret_key={SECRET} at {DEFAULT_URL}")
    sdk = FakeSdk(FakeClient(raises=call, error=error))

    code = invoke(lab, sdk=sdk)

    assert code in (1, 2)
    out, err = capsys.readouterr()
    assert SECRET not in out
    assert SECRET not in err
    assert "RuntimeError: 401 for secret_key=[redacted]" in err
    assert not (lab[2] / RUN_ID).exists()


def test_a_normal_push_never_prints_the_secret_key(lab, capsys):
    assert invoke(lab) == 0

    out, err = capsys.readouterr()
    assert SECRET not in out
    assert SECRET not in err


# What is uploaded


def test_failed_requests_are_pushed_so_the_counts_match_the_run_file(lab):
    sdk = FakeSdk()

    assert invoke(lab, sdk=sdk) == 0

    values = [evaluation.value for evaluation in sdk.client.evaluations]
    passed = sum(s.passed for s in SCORES)
    assert values.count(True) == passed == 3
    assert values.count(False) == len(SCORES) - passed == 2
    assert len(values) == len(ANSWERS)
    assert any(answer.status != "ok" for answer in ANSWERS)


def test_importing_the_command_does_not_import_langfuse():
    code = (
        "import sys, lab_evals.commands.push; "
        "print(any(m == 'langfuse' or m.startswith('langfuse.') for m in sys.modules))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "False"


def test_git_ignores_the_pushed_markers():
    result = subprocess.run(
        ["git", "check-ignore", "02-evals/.pushed/example-run-id"],
        cwd=REPO,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
