"""``run``: ask a split through a fake admission service and write one run file.

Time, git and the HTTP transport are injected, so no test opens a socket or waits.
"""

import json
import random
import subprocess
from datetime import UTC, datetime, timedelta, timezone

import httpx
import pytest
from lab_evals.__main__ import build_parser
from lab_evals.cases import CASES_ROOT, dataset_sha256, load_cases, write_cases
from lab_evals.commands.run import (
    DATA_DIRS,
    RESULTS_ROOT,
    STATUS,
    Environment,
    commit_of,
    http_client,
    run,
)
from lab_evals.runfile import load_run
from lab_evals.scorers import load_scorers
from lab_evals.types import Case

NOW = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)
RUN_ID = "20260304T050607Z-small-model-16bit"
HEAD = "0123456789abcdef0123456789abcdef01234567"
URL = "http://127.0.0.1:8080"


def extract(number: int) -> Case:
    return Case(
        id=f"extract-dev-{number:03d}",
        category="extract",
        split="dev",
        prompt=f"Fictitious invoice {number}: what is the total of the paper kites?",
        max_tokens=32,
        scorer="json_match",
        expected={"value": {"total": number}},
    )


def math(number: int) -> Case:
    return Case(
        id=f"math-dev-{number:03d}",
        category="math",
        split="dev",
        prompt=f"Fictitious sum {number}: how many lanterns are left in the orchard?",
        max_tokens=64,
        scorer="number_match",
        expected={"value": str(number), "tolerance": "0"},
    )


CASES = (extract(1), extract(2), extract(3), math(1), math(2))
PROMPTS = {case.prompt for case in CASES}


def done(text: str) -> bytes:
    events = [
        {"type": "token", "text": text},
        {"type": "usage", "prompt_tokens": 9, "output_tokens": 3},
        {"type": "done", "finish_reason": "stop"},
    ]
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()


class Service:
    """A fake admission service. A prompt in ``failing`` gets HTTP 500, which isn't retried."""

    def __init__(self, *, ready=200, backend="vllm", failing=(), interrupt=None):
        self.ready = ready
        self.metrics = (
            "" if backend is None else f'lab_ttft_seconds_count{{backend="{backend}"}} 0.0\n'
        )
        self.failing = set(failing)
        self.interrupt = interrupt
        self.prompts = []
        self.urls = []
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request):
        self.urls.append(str(request.url))
        path = request.url.path
        if path == "/readyz":
            return httpx.Response(self.ready)
        if path == "/metrics":
            return httpx.Response(200, text=self.metrics)
        prompt = json.loads(request.content)["prompt"]
        self.prompts.append(prompt)
        if prompt == self.interrupt:
            raise KeyboardInterrupt
        if prompt in self.failing:
            return httpx.Response(500)
        return httpx.Response(200, content=done("The total is 12."))


async def no_sleep(seconds):  # pragma: no cover - only reached by a retry, which would fail
    raise AssertionError(f"the command waited {seconds} s")


def fake_git(*, head=HEAD, status=""):
    calls = []

    def git(*args):
        calls.append(args)
        return {("rev-parse", "HEAD"): head + "\n", STATUS: status}[args]

    git.calls = calls
    return git


REQUIRED = {
    "--split": "dev",
    "--label": "small-model-16bit",
    "--model": "example/tiny-model",
    "--model-revision": "rev-0001",
    "--quantization": "16bit",
    "--engine": "fake-engine",
    "--engine-version": "9.9.9",
    "--sampling": "temperature=0",
}


@pytest.fixture
def lab(tmp_path):
    """A cases root with CASES in dev, and an empty place for the results."""
    root = tmp_path / "cases"
    write_cases(root / "dev" / "extract.jsonl", [c for c in CASES if c.category == "extract"])
    write_cases(root / "dev" / "math.jsonl", [c for c in CASES if c.category == "math"])
    return root, tmp_path / "results"


def invoke(lab, *extra, service=None, git=None, now=NOW, label=None, options=None):
    """Run the command with REQUIRED, ``label`` and ``options`` (None drops one), then ``extra``."""
    root, out = lab
    merged = {**REQUIRED, **({} if label is None else {"--label": label}), **(options or {})}
    argv = ["run", "--cases", str(root), "--out", str(out)]
    for name, value in merged.items():
        if value is not None:
            argv.append(f"{name}={value}")  # also a value that starts with "-"
    args = build_parser().parse_args([*argv, *extra])
    env = Environment(
        now=lambda: now,
        git=git or fake_git(),
        transport=(service or Service()).transport,
        sleep=no_sleep,
        rng=random.Random(5),
    )
    return run(args, env)


def written(lab):
    _, out = lab
    return sorted(out.iterdir()) if out.exists() else []


# A whole run


def test_writes_one_file_with_every_option_in_its_field(lab, capsys):
    service = Service(backend="vllm")
    code = invoke(
        lab,
        "--sampling",
        "top_p=0.9",
        "--setting",
        "where=aws",
        "--setting",
        "gpu=g6.xlarge",
        "--samples",
        "2",
        service=service,
        git=fake_git(status=" M 02-evals/README.md\n"),
    )

    assert code == 0
    (path,) = written(lab)
    assert path.name == f"{RUN_ID}.json"
    out, err = capsys.readouterr()
    assert out == f"{path}\n"
    assert "0 of 10 answers failed" in err

    run_file = load_run(path)
    info = run_file.info
    assert info.run_id == RUN_ID
    assert info.started_at == "2026-03-04T05:06:07Z"
    assert info.split == "dev"
    assert info.dataset_sha256 == dataset_sha256(CASES)
    assert (info.model, info.model_revision, info.quantization) == (
        "example/tiny-model",
        "rev-0001",
        "16bit",
    )
    assert (info.engine, info.engine_version) == ("fake-engine", "9.9.9")
    assert info.sampling == {"temperature": "0", "top_p": "0.9"}
    assert info.samples == 2
    assert info.commit == f"{HEAD}-dirty"
    assert info.settings == {"where": "aws", "gpu": "g6.xlarge", "backend": "vllm"}
    assert [(a.case_id, a.sample) for a in run_file.answers] == sorted(
        (c.id, s) for c in CASES for s in (0, 1)
    )
    assert {a.status for a in run_file.answers} == {"ok"}
    assert run_file.scores == ()

    text = path.read_text()
    assert "127.0.0.1" not in text
    assert "8080" not in text
    for prompt in PROMPTS:
        assert prompt not in text
    assert sorted(service.prompts) == sorted([*PROMPTS, *PROMPTS])
    assert all(url.startswith(URL) for url in service.urls)


def test_the_backend_the_service_names_is_recorded(lab):
    assert invoke(lab, service=Service(backend="bedrock")) == 0
    (path,) = written(lab)
    assert load_run(path).info.settings == {"backend": "bedrock"}


def test_a_clean_tree_records_the_bare_commit(lab):
    git = fake_git(status="")
    assert invoke(lab, git=git) == 0
    (path,) = written(lab)
    assert load_run(path).info.commit == HEAD
    assert set(git.calls) == {("rev-parse", "HEAD"), STATUS}


def test_the_run_id_is_in_utc_whatever_the_clocks_zone(lab):
    plus_two = NOW.astimezone(timezone(timedelta(hours=2)))
    assert invoke(lab, now=plus_two) == 0
    (path,) = written(lab)
    info = load_run(path).info
    assert (info.run_id, info.started_at) == (RUN_ID, "2026-03-04T05:06:07Z")


def test_categories_ask_only_those_but_hash_the_whole_split(lab):
    code = invoke(lab, "--category", "math", "--category", "extract", "--category", "math")
    assert code == 0

    service = Service()
    assert invoke(lab, "--category", "math", service=service, label="only-math") == 0
    assert sorted(service.prompts) == sorted(c.prompt for c in CASES if c.category == "math")
    path = lab[1] / "20260304T050607Z-only-math.json"
    run_file = load_run(path)
    assert run_file.info.dataset_sha256 == dataset_sha256(CASES)
    assert run_file.info.settings == {"categories": "math", "backend": "vllm"}
    assert {a.case_id for a in run_file.answers} == {"math-dev-001", "math-dev-002"}

    both = load_run(lab[1] / f"{RUN_ID}.json")
    assert both.info.settings["categories"] == "extract,math"


def test_a_category_with_no_questions_exits_2(lab):
    service = Service()
    assert invoke(lab, "--category", "open", service=service) == 2
    assert written(lab) == []
    assert service.urls == []


def test_the_http_client_ignores_proxy_variables_and_has_the_timeouts():
    # Building a client opens no connection.
    client = http_client(None)
    assert client.trust_env is False
    assert client.timeout == httpx.Timeout(None, connect=5.0, write=10.0, read=300.0)


def test_localhost_and_ipv6_loopback_need_no_flag(lab):
    assert invoke(lab, "--url", "http://localhost:8080", label="name") == 0
    assert invoke(lab, "--url", "http://[::1]:8080", label="six") == 0
    assert invoke(lab, "--url", "http://127.9.8.7:8080", label="wide") == 0


def test_a_remote_url_is_used_with_allow_remote(lab):
    service = Service()
    assert invoke(lab, "--url", "http://10.20.30.40:8080", "--allow-remote", service=service) == 0
    assert all(url.startswith("http://10.20.30.40:8080/") for url in service.urls)


# Failed answers are data


def test_one_failed_answer_of_five_exits_0_and_is_in_the_file(lab, capsys):
    code = invoke(lab, service=Service(failing={CASES[3].prompt}))

    assert code == 0
    (path,) = written(lab)
    statuses = {a.case_id: a.status for a in load_run(path).answers}
    assert statuses == {
        "extract-dev-001": "ok",
        "extract-dev-002": "ok",
        "extract-dev-003": "ok",
        "math-dev-001": "error",
        "math-dev-002": "ok",
    }
    out, err = capsys.readouterr()
    assert out == f"{path}\n"
    assert "1 of 5 answers failed (error: 1)" in err


def test_five_failed_answers_of_five_exit_1_and_the_file_exists(lab, capsys):
    code = invoke(lab, service=Service(failing=PROMPTS))

    assert code == 1
    (path,) = written(lab)
    assert {a.status for a in load_run(path).answers} == {"error"}
    assert len(load_run(path).answers) == 5
    out, err = capsys.readouterr()
    assert out == f"{path}\n"
    assert "5 of 5 answers failed (error: 5)" in err


# Refused before anything is written


def refused(lab, capsys, *extra, service=None, label=None):
    service = service or Service()
    assert invoke(lab, *extra, service=service, label=label) == 2
    assert written(lab) == []
    assert service.prompts == []
    out, err = capsys.readouterr()
    assert out == ""
    assert err
    return service, err


def test_a_service_that_isnt_ready_exits_2(lab, capsys):
    _, err = refused(lab, capsys, service=Service(ready=503))
    assert "readyz" in err


def test_a_remote_url_without_the_flag_exits_2_and_asks_nothing(lab, capsys):
    service, err = refused(lab, capsys, "--url", "http://10.20.30.40:8080")
    assert service.urls == []
    assert "--allow-remote" in err


@pytest.mark.parametrize(
    "url",
    [
        "http://reader:s3cret-fake@127.0.0.1:8080",
        "http://reader@127.0.0.1:8080",
        "http://:s3cret-fake@localhost:8080",
    ],
)
def test_a_url_with_a_user_or_password_exits_2_even_with_allow_remote(lab, capsys, url):
    service, err = refused(lab, capsys, "--url", url, "--allow-remote")
    assert service.urls == []
    assert "s3cret-fake" not in err


@pytest.mark.parametrize(
    "url", ["ftp://127.0.0.1/x", "127.0.0.1:8080", "http://127.0.0.1:port", "http:///v1"]
)
def test_a_url_that_isnt_http_exits_2(lab, capsys, url):
    service, _ = refused(lab, capsys, "--url", url)
    assert service.urls == []


@pytest.mark.parametrize("label", ["Big-Model", "-early", "a/b", "x" * 65, "two words"])
def test_a_bad_label_exits_2_before_asking(lab, capsys, label):
    service, _ = refused(lab, capsys, label=label)
    assert service.urls == []


@pytest.mark.parametrize(
    "extra",
    [
        ["--sampling", "temperature"],
        ["--sampling", "=0"],
        ["--sampling", "temperature="],
        ["--sampling", "temperature=1"],  # temperature=0 is given already
        ["--setting", "where=aws", "--setting", "where=lab"],
        ["--setting", "no equals sign"],
        ["--setting", "bad key=1"],
    ],
)
def test_a_repeated_or_malformed_pair_exits_2(lab, capsys, extra):
    service, _ = refused(lab, capsys, *extra)
    assert service.urls == []


@pytest.mark.parametrize("key", ["backend", "categories"])
def test_a_setting_the_command_fills_in_exits_2(lab, capsys, key):
    service, err = refused(lab, capsys, "--setting", f"{key}=x")
    assert service.urls == []
    assert key in err


def test_a_service_whose_metrics_name_no_backend_exits_2(lab, capsys):
    _, err = refused(lab, capsys, service=Service(backend=None))
    assert "backend" in err


@pytest.mark.parametrize("option", ["--samples", "--concurrency"])
def test_samples_or_concurrency_below_one_exit_2(lab, capsys, option):
    refused(lab, capsys, option, "0")


def test_a_run_file_that_exists_already_exits_2(lab, capsys):
    _, out = lab
    out.mkdir()
    (out / f"{RUN_ID}.json").write_text("{}")
    service = Service()
    assert invoke(lab, service=service) == 2
    assert (out / f"{RUN_ID}.json").read_text() == "{}"
    assert service.urls == []


def test_questions_with_problems_exit_2(lab, capsys):
    root, _ = lab
    (root / "dev" / "broken.jsonl").write_text("not json\n")
    refused(lab, capsys)


def test_sampling_is_required(lab, capsys):
    with pytest.raises(SystemExit) as exit_info:
        invoke(lab, options={"--sampling": None})
    assert exit_info.value.code == 2
    assert written(lab) == []


def test_ctrl_c_writes_nothing(lab, capsys):
    service = Service(interrupt=CASES[0].prompt)
    assert invoke(lab, service=service) == 130
    assert written(lab) == []


# The defaults and the commit


def test_the_defaults():
    args = build_parser().parse_args(["run", *[item for pair in REQUIRED.items() for item in pair]])
    assert args.url == URL
    assert (args.samples, args.concurrency, args.allow_remote) == (1, 4, False)
    assert (args.cases, args.out) == (CASES_ROOT, RESULTS_ROOT)
    assert RESULTS_ROOT == CASES_ROOT.parent / "results"
    assert (args.category, args.setting) == (None, [])


def test_commit_is_unknown_when_git_fails():
    def failing(*args):
        raise subprocess.CalledProcessError(128, ["git", *args])

    def missing(*args):
        raise FileNotFoundError("git")

    assert commit_of(failing) == "unknown"
    assert commit_of(missing) == "unknown"
    assert commit_of(fake_git(head="")) == "unknown"
    assert commit_of(fake_git(status="?? new.txt\n")) == f"{HEAD}-dirty"


def git_repo(tmp_path):
    """A repository with a workstream ``ws`` holding source and one committed run file."""
    repo = tmp_path / "repo"
    workstream = repo / "ws"
    for name, text in {"src/a.py": "a = 1\n", "results/old.json": "{}\n", "top.md": "x\n"}.items():
        path = repo / name if name == "top.md" else workstream / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=workstream, capture_output=True, text=True, check=True
        ).stdout

    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    git("add", "-A", ":/")
    git("-c", "user.name=Example", "-c", "user.email=example@example.com", "commit", "-qm", "i")
    return workstream, git


def test_run_files_and_grading_output_dont_make_the_commit_dirty(tmp_path):
    workstream, git = git_repo(tmp_path)
    head = git("rev-parse", "HEAD").strip()
    assert DATA_DIRS == ("results", "grading")
    assert commit_of(git) == head

    (workstream / "results" / "new.json").write_text("{}\n")
    (workstream / "results" / "old.json").write_text('{"scores": []}\n')
    (workstream / "grading").mkdir()
    (workstream / "grading" / "grades.jsonl").write_text("{}\n")
    assert commit_of(git) == head


@pytest.mark.parametrize(
    "path",
    ["ws/src/new.py", "ws/src/a.py", "top.md", "results/x.json", "ws/src/results/x.json"],
    ids=["new-source", "changed-source", "outside-the-workstream", "results-at-the-root", "nested"],
)
def test_any_other_change_still_makes_it_dirty(tmp_path, path):
    workstream, git = git_repo(tmp_path)
    head = git("rev-parse", "HEAD").strip()
    (workstream / "results" / "new.json").write_text("{}\n")
    changed = workstream.parent / path
    changed.parent.mkdir(parents=True, exist_ok=True)
    changed.write_text("changed\n")
    assert commit_of(git) == f"{head}-dirty"


def test_the_dataset_hash_matches_the_loaded_split(lab):
    root, _ = lab
    assert dataset_sha256(load_cases(root, "dev", load_scorers())) == dataset_sha256(CASES)
