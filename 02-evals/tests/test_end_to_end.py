"""The whole chain, one command after another: ask, score, judge, check the judge, report, gate.

Every command runs through ``lab_evals.__main__.main`` in one temporary directory. Stage 01's
real admission app answers over ``httpx.ASGITransport``, in front of a small engine that looks
its answer up by prompt. The judge is an ``httpx.MockTransport``. No socket, GPU or model.

Two setups answer the same 80 questions: a baseline and a worse version, which gets 12 of the
60 sums wrong and names no color in any of the 20 open answers. The admission app turns one
question away once with a 503, and another every time.
"""

import argparse
import contextlib
import io
import json
import os
import random
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

import httpx
import pytest
from lab_evals import compare as compare_module
from lab_evals.__main__ import build_parser, main
from lab_evals.cases import write_cases
from lab_evals.commands import grade_file, grade_import
from lab_evals.commands import judge as judge_command
from lab_evals.commands import run as run_command
from lab_evals.grading import load_sheet, worksheet_name
from lab_evals.runfile import load_run
from lab_evals.types import Case
from lab_serving.admission.app import create_app
from lab_serving.admission.policy import Decision
from lab_serving.backends.base import BackendCapabilities, StreamEvent
from lab_serving.clock import VirtualClock
from lab_serving.settings import ServingSettings
from prometheus_client import CollectorRegistry

ROOT = Path(__file__).resolve().parents[2]
README = ROOT / "02-evals" / "README.md"
MAKEFILE = ROOT / "Makefile"

SUMS = range(1, 61)
OPEN = range(1, 21)
WRONG_SUMS = range(1, 13)
"""The sums the worse version gets wrong."""
FLAKY = 59
"""The sum the admission app turns away once, with a 503."""
BROKEN = 60
"""The sum the admission app turns away every time."""
ENGINE = "lookup"
JUDGE = "judge@example:7b/6f0a1c2d/r2"
NOW = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)
HEAD = "0123456789abcdef0123456789abcdef01234567"


def sum_prompt(n: int) -> str:
    return (
        f"The fictitious Quillmere depot holds {n} crates and receives {n} more. "
        "How many crates does it hold now? End with a line Answer: <number>."
    )


def open_prompt(n: int) -> str:
    return f"Describe fictitious lantern {n} of the Quillmere depot in one sentence."


def sum_case(n: int) -> Case:
    return Case(
        id=f"math-test-{n:03d}",
        category="math",
        split="test",
        prompt=sum_prompt(n),
        max_tokens=32,
        scorer="number_match",
        expected={"value": str(2 * n), "tolerance": "0"},
    )


def open_case(n: int) -> Case:
    return Case(
        id=f"open-test-{n:03d}",
        category="open",
        split="test",
        prompt=open_prompt(n),
        max_tokens=64,
        scorer="judge",
        expected={"rubric": "It must give the lantern's color."},
    )


def answers(*, worse: bool) -> dict[str, str]:
    """What one setup's model says, by prompt."""
    said = {}
    for n in SUMS:
        total = 2 * n + 1 if worse and n in WRONG_SUMS else 2 * n
        said[sum_prompt(n)] = f"The depot holds {total} crates.\nAnswer: {total}"
    for n in OPEN:
        said[open_prompt(n)] = f"Lantern {n} is {'bright' if worse else 'amber'}."
    return said


class LookupEngine:
    """An InferenceBackend that looks its whole answer up by prompt."""

    name = ENGINE
    capabilities = BackendCapabilities(
        engine_metrics=False, prefix_caching=False, max_context_tokens=8192
    )

    def __init__(self, said: dict[str, str]) -> None:
        self._said = said

    async def stream(self, request):
        text = self._said[request.prompt]
        yield StreamEvent(kind="token", text=text)
        yield StreamEvent(
            kind="usage", prompt_tokens=request.prompt_tokens, output_tokens=len(text.split())
        )
        yield StreamEvent(kind="done", finish_reason="stop")

    async def engine_metrics(self):
        return None

    async def health(self):
        return True


class Doorman:
    """An admission policy that admits everything but FLAKY's first request and every BROKEN one.

    Those get the app's own 503 with ``Retry-After: 0``.
    """

    inflight_tokens = 0

    def __init__(self) -> None:
        self.turned_away: list[str] = []

    async def decide(self, request):
        prompt = request.prompt
        if prompt == sum_prompt(BROKEN) or (
            prompt == sum_prompt(FLAKY) and prompt not in self.turned_away
        ):
            self.turned_away.append(prompt)
            return Decision(admit=False, status=503, reason="fictitious-full", retry_after_s=0)
        return Decision(admit=True)

    def on_first_token(self, request):
        pass

    def release(self, request):
        pass


def admission_app(said: dict[str, str], doorman: Doorman):
    clock = VirtualClock()
    return create_app(ServingSettings(), LookupEngine(said), doorman, clock, CollectorRegistry())


class ChatJudge:
    """A chat API that passes an answer when it names the color amber."""

    def __init__(self) -> None:
        self.requests = 0
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        user = json.loads(request.content)["messages"][1]["content"]
        answer = re.search(r"<<<BEGIN ANSWER (\w+)>>>\n(.*)\n<<<END ANSWER \1>>>", user, re.S)[2]
        verdict = {"reason": "The color is named.", "passed": "amber" in answer}
        message = {"role": "assistant", "content": json.dumps(verdict)}
        return httpx.Response(
            200, json={"choices": [{"message": message, "finish_reason": "stop"}]}
        )


@dataclass(frozen=True)
class Result:
    code: int
    out: str
    err: str


def invoke(*argv: str) -> Result:
    """``python -m lab_evals <argv>``, with what it printed."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(list(argv))
    return Result(code, out.getvalue(), err.getvalue())


async def record_wait(waits: list[float], seconds: float) -> None:
    waits.append(seconds)


def fake_git(*args: str) -> str:
    return {("rev-parse", "HEAD"): HEAD + "\n", ("status", "--porcelain"): ""}[args]


@dataclass
class Chain:
    """Everything the commands printed and wrote."""

    baseline: Path
    worse: Path
    asked: dict[str, Result]
    scored: dict[str, Result]
    judged: dict[str, Result]
    waits: list[float]
    turned_away: list[str]
    judge_requests: int
    checks: dict[str, Path]
    check_output: dict[str, Result]


def ask(monkeypatch, label: str, *, worse: bool, model: str, waits: list[float]):
    """``run`` through the real admission app, with the answers of one setup."""
    doorman = Doorman()
    app = admission_app(answers(worse=worse), doorman)
    environment = partial(
        run_command.Environment,
        now=lambda: NOW,
        git=fake_git,
        transport=httpx.ASGITransport(app=app),
        sleep=partial(record_wait, waits),
        rng=random.Random(0),
    )
    monkeypatch.setattr(run_command, "Environment", environment)
    result = invoke(
        "run",
        "--split=test",
        f"--label={label}",
        f"--model={model}",
        "--model-revision=rev-0001",
        "--quantization=16bit",
        "--engine=vllm",
        "--engine-version=0.0.0",
        "--sampling=temperature=0",
        "--cases=cases",
        "--out=results",
    )
    return result, doorman


def grade_by_hand(directory: Path, *, agree_with_judge: bool) -> None:
    """Fill every grade: as the judge would, or the opposite way."""
    answers_by_item = {
        item.item: item.answer for item in load_sheet(directory / "sheet.json").items
    }
    path = directory / worksheet_name(1)
    text = path.read_text(encoding="utf-8")
    for item, answer in answers_by_item.items():
        passed = ("amber" in answer) is agree_with_judge
        text, count = re.subn(
            rf"(?m)^Grade {item}:$", f"Grade {item}: {'p' if passed else 'f'}", text
        )
        assert count == 1, item
    path.write_text(text, encoding="utf-8")


def check_the_judge(name: str, runs: tuple[Path, Path], *, agree_with_judge: bool):
    """grade-sheet, grade-file, the grades by hand, grade-import and judge-check."""
    directory = Path(f"grading-{name}")
    run_args = [arg for path in runs for arg in ("--run", str(path))]
    drawn = invoke("grade-sheet", *run_args, "--out", str(directory), "--count=20", "--cases=cases")
    assert drawn.code == 0, drawn.err
    assert invoke("grade-file", str(directory)).code == 0
    grade_by_hand(directory, agree_with_judge=agree_with_judge)
    imported = invoke("grade-import", str(directory))
    assert imported.code == 0, imported.err
    out = Path(f"judge-check-{name}.json")
    checked = invoke("judge-check", str(directory), *run_args, "--out", str(out))
    assert checked.code == 0, checked.err
    return out, checked


@pytest.fixture(scope="module")
def chain(tmp_path_factory) -> Chain:
    with pytest.MonkeyPatch.context() as monkeypatch:
        # ServingSettings reads LAB_*, and the app relies on its defaults.
        for name in list(os.environ):
            if name.startswith("LAB_"):
                monkeypatch.delenv(name)
        monkeypatch.chdir(tmp_path_factory.mktemp("lab"))
        clock = partial(grade_file.Environment, now=lambda: NOW)
        monkeypatch.setattr(grade_file, "Environment", clock)
        monkeypatch.setattr(grade_import, "Environment", clock)
        write_cases(Path("cases/test/math.jsonl"), [sum_case(n) for n in SUMS])
        write_cases(Path("cases/test/open.jsonl"), [open_case(n) for n in OPEN])

        waits: list[float] = []
        asked_baseline, doorman = ask(
            monkeypatch, "baseline", worse=False, model="example/tiny-model", waits=waits
        )
        asked_worse, _ = ask(
            monkeypatch, "worse", worse=True, model="example/tinier-model", waits=[]
        )
        baseline = Path(asked_baseline.out.strip())
        worse = Path(asked_worse.out.strip())

        scored = {
            path.stem: invoke("score", str(path), "--cases=cases") for path in (baseline, worse)
        }
        judge = ChatJudge()
        monkeypatch.setattr(
            judge_command, "Environment", partial(judge_command.Environment, judge.transport)
        )
        judged = {
            path.stem: invoke(
                "judge", str(path), "--model=example:7b", "--revision=6f0a1c2d", "--cases=cases"
            )
            for path in (baseline, worse)
        }

        checks, check_output = {}, {}
        for name, agree in (("trusted", True), ("untrusted", False)):
            checks[name], check_output[name] = check_the_judge(
                name, (baseline, worse), agree_with_judge=agree
            )

        # baseline.json names the approved run, relative to the directory it is in.
        approved = {"run": str(baseline), "approved": "2026-03-04", "reason": "the first run"}
        Path("baseline.json").write_text(json.dumps(approved), encoding="utf-8")
        monkeypatch.setattr(compare_module, "BASELINE_FILE", Path("baseline.json").resolve())

        yield Chain(
            baseline=baseline,
            worse=worse,
            asked={"baseline": asked_baseline, "worse": asked_worse},
            scored=scored,
            judged=judged,
            waits=waits,
            turned_away=doorman.turned_away,
            judge_requests=judge.requests,
            checks=checks,
            check_output=check_output,
        )


def case_id(n: int) -> str:
    return f"math-test-{n:03d}"


def test_every_step_succeeds(chain):
    for result in (*chain.asked.values(), *chain.scored.values(), *chain.judged.values()):
        assert result.code == 0, result.err
    assert chain.baseline.parent == chain.worse.parent == Path("results")


def test_the_run_records_the_engine_that_answered(chain):
    for path in (chain.baseline, chain.worse):
        info = load_run(path).info
        assert info.settings["backend"] == ENGINE
        assert (info.split, info.commit, info.sampling) == ("test", HEAD, {"temperature": "0"})


def test_a_503_is_asked_again_and_the_answer_is_right(chain):
    run = load_run(chain.baseline)
    [answer] = [a for a in run.answers if a.case_id == case_id(FLAKY)]
    [score] = [s for s in run.scores if s.case_id == case_id(FLAKY)]
    assert answer.status == "ok"
    assert score.passed is True
    assert chain.turned_away.count(sum_prompt(FLAKY)) == 1


def test_a_request_that_fails_for_good_counts_as_failed(chain):
    run = load_run(chain.baseline)
    [answer] = [a for a in run.answers if a.case_id == case_id(BROKEN)]
    [score] = [s for s in run.scores if s.case_id == case_id(BROKEN)]
    assert (answer.status, answer.text) == ("503", "")
    assert score.passed is False
    assert score.reason == "no answer (503)"
    # Six tries, so five waits of Retry-After's 0 s, and one for the flaky question.
    assert chain.turned_away.count(sum_prompt(BROKEN)) == 6
    assert chain.waits == [0.0] * 6
    assert "1 of 80 answers failed (503: 1)" in chain.asked["baseline"].err


def test_score_counts_the_failed_request_and_leaves_the_open_answers(chain):
    out = chain.scored[chain.baseline.stem].out
    assert "| math | 59/60 |" in out
    assert "Answers with no reply: 1" in out
    assert "Open answers waiting for the judge: 20" in out
    assert "| math | 47/60 |" in chain.scored[chain.worse.stem].out


def test_the_judge_grades_every_open_answer_once(chain):
    assert chain.judge_requests == 40
    for path, passed in ((chain.baseline, 20), (chain.worse, 0)):
        scores = [s for s in load_run(path).scores if s.case_id.startswith("open-")]
        assert {s.scorer for s in scores} == {JUDGE}
        assert sum(s.passed for s in scores) == passed


def test_the_report_counts_the_failed_request_as_failed(chain):
    result = invoke("report", str(chain.baseline), str(chain.worse), "--cases=cases")
    assert result.code == 0, result.err
    rows = result.out.splitlines()

    def row(name: str) -> list[str]:
        [found] = [r for r in rows if r.startswith(f"| {name} |")]
        return [cell.strip() for cell in found.strip("|").split("|")][1:]

    assert row("all code-graded")[0].startswith("59/60,")
    assert row("all code-graded")[1].startswith("47/60,")
    assert row("open, graded by the AI judge")[0].startswith("20/20,")
    assert row("open, graded by the AI judge")[1].startswith("0/20,")
    assert row("failed requests") == ["1", "1"]
    assert row("status 503") == ["1", "1"]
    failed = result.out.partition("## Failures")[2]
    assert case_id(BROKEN) in failed
    assert case_id(FLAKY) not in failed


def test_the_judge_check_trusts_only_a_judge_that_agrees_with_the_person(chain):
    trusted = json.loads(chain.checks["trusted"].read_text(encoding="utf-8"))
    untrusted = json.loads(chain.checks["untrusted"].read_text(encoding="utf-8"))
    assert (trusted["judge"], trusted["items"], trusted["trusted"]) == (JUDGE, 20, True)
    assert (untrusted["judge"], untrusted["items"], untrusted["trusted"]) == (JUDGE, 20, False)
    assert "**Trusted: yes.**" in chain.check_output["trusted"].out
    assert "**Trusted: no.**" in chain.check_output["untrusted"].out


def gate(chain, candidate: Path, check: str | None) -> Result:
    """``gate`` against the run that baseline.json names."""
    extra = [] if check is None else ["--judge-check", str(chain.checks[check])]
    return invoke("gate", str(candidate), "--cases=cases", *extra)


@pytest.mark.parametrize("check", [None, "untrusted", "trusted"])
def test_the_gate_fails_the_worse_version(chain, check):
    result = gate(chain, chain.worse, check)
    assert result.code == 1, result.out + result.err
    assert "**Verdict: fail.**" in result.out


@pytest.mark.parametrize("check", [None, "untrusted", "trusted"])
def test_the_gate_passes_the_baseline_against_itself(chain, check):
    result = gate(chain, chain.baseline, check)
    assert result.code == 0, result.out + result.err
    assert "**Verdict: pass.**" in result.out


@pytest.mark.parametrize("check", [None, "untrusted"])
def test_without_a_trusted_judge_the_open_questions_are_left_out(chain, check):
    out = gate(chain, chain.worse, check).out
    assert "- Questions compared: 60" in out
    assert "- Lost, pass to fail: 12" in out
    assert "- Open questions: 20 left out of every number above" in out
    assert "baseline 100.0% (20 of 20 judged), candidate 0.0% (0 of 20 judged)" in out
    assert "open-test" not in out.partition("Lost: ")[2]


def test_with_a_trusted_judge_the_open_questions_count(chain):
    out = gate(chain, chain.worse, "trusted").out
    assert "- Questions compared: 80" in out
    assert "- Lost, pass to fail: 32" in out
    assert f"- Open questions: counted, judged by the trusted judge {JUDGE}" in out
    lost = out.partition("Lost: ")[2].splitlines()[0].split(", ")
    assert [i for i in lost if i.startswith("open-")] == [f"open-test-{n:03d}" for n in OPEN]


# The README


def subcommands() -> set[str]:
    [action] = [a for a in build_parser()._actions if isinstance(a, argparse._SubParsersAction)]
    return set(action.choices)


def make_targets() -> set[str]:
    return set(re.findall(r"^([a-z][a-z0-9-]*):", MAKEFILE.read_text(), re.MULTILINE))


def readme_code() -> str:
    """The README's code blocks and inline code, where commands are named."""
    text = README.read_text(encoding="utf-8")
    # Fences may be indented, as in a numbered list.
    fence = r"(?ms)^[ \t]*```[a-z]*\n(.*?)^[ \t]*```"
    blocks = re.findall(fence, text)
    inline = re.findall(r"`([^`\n]+)`", re.sub(fence, "", text))
    return "\n".join([*blocks, *inline])


def test_the_readme_code_includes_indented_blocks():
    # The steps' commands sit in code blocks inside a numbered list.
    code = readme_code()
    assert 'make eval-gate ARGS="02-evals/results/<run id>.json --judge-check' in code
    assert "python -m lab_evals grade-sheet --run 02-evals/results/<run a>.json" in code


def test_every_command_the_readme_names_exists():
    named = set(re.findall(r"python -m lab_evals ([a-z][a-z-]*)", readme_code()))
    assert named >= {"run", "score", "judge", "report", "gate", "judge-check"}
    assert named <= subcommands()


def test_every_make_target_the_readme_names_exists():
    named = set(re.findall(r"\bmake ([a-z][a-z0-9-]*)", readme_code()))
    eval_targets = {target for target in make_targets() if target.startswith("eval-")}
    assert eval_targets
    assert named >= eval_targets
    assert named <= make_targets()


def test_every_eval_target_runs_a_command_that_exists():
    for target in make_targets():
        if target.startswith("eval-"):
            assert target.removeprefix("eval-") in subcommands()
