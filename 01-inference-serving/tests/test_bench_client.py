import asyncio
import io
import json
import os
import random
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from lab_serving.admission.app import create_app
from lab_serving.admission.policy import Decision, OffPolicy
from lab_serving.backends.base import GenerateRequest
from lab_serving.backends.fake import FakeBackend
from lab_serving.bench import __main__ as cli
from lab_serving.bench import report
from lab_serving.bench.client import HttpTarget
from lab_serving.bench.harness import Prompt, TimedEvent, file_sha256, load_prompts, run_sweep
from lab_serving.clock import VirtualClock
from lab_serving.settings import ServingSettings
from lab_serving.sim.engine import SimConfig
from prometheus_client import CollectorRegistry

START = 1_700_000_000.0
STAMP = "20231114T221320Z"  # START in UTC
URL = "http://127.0.0.1:8080"
SYSTEM_PROMPT = "fictitious walrus system prompt"
PROMPT = "fictitious zebra prompt"
REQUEST = GenerateRequest(
    request_id="c1-r0", prompt=PROMPT, max_tokens=16, prompt_tokens=6, priority="batch"
)

TOKEN = {"type": "token", "text": "a"}
USAGE = {"type": "usage", "prompt_tokens": 6, "output_tokens": 1}
DONE = {"type": "done", "finish_reason": "stop"}
METRICS = 'lab_ttft_seconds_count{backend="demo"} 0.0\n'


def error(text):
    return {"type": "error", "text": text}


def sse(*items):
    """SSE messages. A str is sent as the data of its message, unchanged."""
    datas = [item if isinstance(item, str) else json.dumps(item) for item in items]
    return "".join(f"data: {data}\n\n" for data in datas).encode()


OK_BODY = sse(TOKEN, USAGE, DONE)


class SteppedStream(httpx.AsyncByteStream):
    """A body from a script: a number moves the clock, an exception is raised and bytes
    are one chunk."""

    def __init__(self, clock, *script):
        self._clock = clock
        self._script = script

    async def __aiter__(self):
        for step in self._script:
            if isinstance(step, bytes):
                yield step
            elif isinstance(step, Exception):
                raise step
            else:
                self._clock.advance(step)


class Service:
    """A scripted admission service. Answers repeat the last one given and are recorded."""

    def __init__(self, *answers, metrics=METRICS):
        self.answers = list(answers) or [httpx.Response(200, content=OK_BODY)]
        self.metrics = metrics
        self.requests = []
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request):
        self.requests.append(request)
        if request.url.path.endswith("/metrics"):
            answer = self.metrics
            if isinstance(answer, str):
                answer = httpx.Response(200, text=answer)
        else:
            answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        # A new Response each time, because one can be read only once.
        return httpx.Response(answer.status_code, headers=answer.headers, stream=answer.stream)

    @property
    def work(self):
        return [r for r in self.requests if not r.url.path.endswith("/metrics")]


def run_target(answer, clock=None, request=REQUEST, base_url=URL, client=None, **kwargs):
    """One HttpTarget.run() against one scripted answer. Returns the result and the service."""
    service = Service(answer)

    async def main():
        async with httpx.AsyncClient(transport=service.transport, **(client or {})) as http:
            target = HttpTarget(base_url, http, clock or VirtualClock(start=START), **kwargs)
            return await target.run(request)

    return asyncio.run(main()), service


def status_of(*items):
    result, _ = run_target(httpx.Response(200, content=sse(*items)))
    return result.status


def prompts(n=3, max_tokens=4):
    return [
        Prompt(f"p{i}", "short", SYSTEM_PROMPT, PROMPT, max_tokens=max_tokens) for i in range(n)
    ]


def sweep(transport, clock, concurrencies=(1,), requests=1, **kwargs):
    async def main():
        async with httpx.AsyncClient(transport=transport) as http:
            return await run_sweep(
                HttpTarget(URL, http, clock),
                prompts(),
                concurrencies,
                requests,
                clock,
                random.Random(0),
                **kwargs,
            )

    return asyncio.run(main())


def make_app(clock, policy=None):
    """The real admission app over the fake backend, as an httpx transport."""
    config = SimConfig(kv_bytes_per_token=1, kv_budget_bytes=64 * 1024, block_size=16)
    backend = FakeBackend(config, clock, step_seconds=0.01)
    app = create_app(ServingSettings(), backend, policy or OffPolicy(), clock, CollectorRegistry())
    return httpx.ASGITransport(app=app)


class RejectOnce:
    """Rejects the first request, then admits everything."""

    def __init__(self, clock, retry_after_s):
        self._clock = clock
        self._retry_after_s = retry_after_s
        self.decided_at = []

    async def decide(self, request):
        self.decided_at.append(self._clock.now())
        if len(self.decided_at) == 1:
            return Decision(admit=False, status=503, retry_after_s=self._retry_after_s)
        return Decision(admit=True)

    def on_first_token(self, request):
        pass

    def release(self, request):
        pass


@pytest.fixture(autouse=True)
def no_lab_variables(monkeypatch):
    """ServingSettings reads LAB_*, and these tests rely on its defaults."""
    for name in list(os.environ):
        if name.startswith("LAB_"):
            monkeypatch.delenv(name)


# HttpTarget: the request


def test_posts_the_prompt_max_tokens_and_its_own_priority():
    result, service = run_target(httpx.Response(200, content=OK_BODY), base_url=URL + "/")
    (request,) = service.requests
    assert result.status == "ok"
    assert (request.method, str(request.url)) == ("POST", f"{URL}/v1/generate")
    assert json.loads(request.content) == {
        "prompt": PROMPT,
        "max_tokens": 16,
        "priority": "interactive",
    }
    assert request.headers["X-Request-ID"] == "c1-r0"
    assert "X-Lab-Caller" not in request.headers


def test_sends_caller_and_priority_when_given():
    _, service = run_target(
        httpx.Response(200, content=OK_BODY), caller="demo-caller", priority="batch"
    )
    (request,) = service.requests
    assert request.headers["X-Lab-Caller"] == "demo-caller"
    assert json.loads(request.content)["priority"] == "batch"


def test_name_defaults_to_http_and_can_be_set():
    assert HttpTarget(URL, None, None).name == "http"
    assert HttpTarget(URL, None, None, name="demo").name == "demo"


# HttpTarget: statuses


def test_a_stream_ending_with_done_is_ok():
    result, _ = run_target(httpx.Response(200, content=OK_BODY))
    assert result.status == "ok"
    assert result.retry_after_s is None
    assert [e.kind for e in result.events] == ["token", "usage", "done"]


def test_blank_lines_and_comments_are_ignored():
    body = b": ping\n\n\n" + sse(TOKEN) + b": data: nope\n\n" + sse(USAGE, DONE) + b"\n: bye\n"
    result, _ = run_target(httpx.Response(200, content=body))
    assert result.status == "ok"
    assert [e.kind for e in result.events] == ["token", "usage", "done"]


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ("throttled", "503"),
        ("deadline_exceeded", "504"),
        ("backend_error", "error"),
        (None, "error"),
        (["throttled"], "error"),
    ],
)
def test_a_stream_ending_with_an_error_event(text, status):
    result, _ = run_target(httpx.Response(200, content=sse(TOKEN, error(text))))
    assert result.status == status
    assert result.retry_after_s is None
    assert [e.kind for e in result.events] == ["token", "error"]


@pytest.mark.parametrize(
    "items",
    [
        (),
        (TOKEN,),
        (TOKEN, USAGE),
        (TOKEN, USAGE, DONE, TOKEN),
        (TOKEN, USAGE, DONE, DONE),
        (TOKEN, USAGE, DONE, "not json"),
        (TOKEN, error("throttled"), DONE),
        (error("deadline_exceeded"), error("deadline_exceeded")),
    ],
)
def test_a_stream_without_exactly_one_final_event_is_an_error(items):
    assert status_of(*items) == "error"


@pytest.mark.parametrize(
    "data",
    [
        "not json",
        '{"type": "token"',
        "",
        "[DONE]",
        '["token"]',
        '"token"',
        "null",
        "{}",
        '{"type": "mystery"}',
        '{"type": ["token"]}',
        "[" * 100_000,
    ],
)
def test_malformed_data_is_an_error_and_keeps_earlier_events(data):
    body = sse(TOKEN, data, USAGE, DONE)
    result, _ = run_target(httpx.Response(200, content=body))
    assert result.status == "error"
    assert [e.kind for e in result.events] == ["token"]


@pytest.mark.parametrize("code", [429, 503, 504])
def test_rejections_keep_their_status_and_retry_after(code):
    result, _ = run_target(httpx.Response(code, headers={"Retry-After": "2"}, json={}))
    assert result.status == str(code)
    assert result.retry_after_s == 2.0
    assert result.events == []


@pytest.mark.parametrize(
    "value", [None, "-1", "inf", "nan", "soon", "", "Wed, 21 Oct 2026 07:28:00 GMT"]
)
def test_an_unusable_retry_after_is_none(value):
    headers = {} if value is None else {"Retry-After": value}
    result, _ = run_target(httpx.Response(503, headers=headers))
    assert result.status == "503"
    assert result.retry_after_s is None


@pytest.mark.parametrize("code", [201, 204, 400, 404, 422, 500, 502])
def test_any_other_status_is_an_error(code):
    # The body would be a complete stream, so only the status can make this an error.
    result, _ = run_target(httpx.Response(code, content=OK_BODY, headers={"Retry-After": "2"}))
    assert (result.status, result.retry_after_s, result.events) == ("error", None, [])


def test_a_redirect_is_an_error_even_when_the_client_follows_them():
    answer = httpx.Response(307, headers={"Location": f"{URL}/elsewhere"})
    result, service = run_target(answer, client={"follow_redirects": True})
    assert result.status == "error"
    assert len(service.requests) == 1


@pytest.mark.parametrize(
    "failure",
    [httpx.ConnectError("refused"), httpx.ConnectTimeout("slow"), httpx.ReadTimeout("slow")],
)
def test_a_failure_before_the_response_is_an_error(failure):
    result, service = run_target(failure)
    assert (result.status, result.retry_after_s, result.events) == ("error", None, [])
    assert len(service.requests) == 1


@pytest.mark.parametrize("failure", [httpx.ReadError("reset"), httpx.ReadTimeout("slow")])
def test_a_failure_during_the_stream_keeps_the_events_before_it(failure):
    clock = VirtualClock(start=START)
    stream = SteppedStream(clock, 0.5, sse(TOKEN), 0.5, failure)
    result, _ = run_target(httpx.Response(200, stream=stream), clock)
    assert result.status == "error"
    assert result.events == [TimedEvent("token", START + 0.5)]


# HttpTarget: timing


def test_events_are_timed_when_their_line_arrives():
    clock = VirtualClock(start=START)
    token = sse(TOKEN)
    stream = SteppedStream(
        clock,
        0.5,
        token[:15],  # half a line: not an event yet
        0.25,
        token[15:],
        0.5,
        token,
        1.0,
        token,
        2.0,
        sse({**USAGE, "output_tokens": 3}, DONE),
    )
    service = Service(httpx.Response(200, stream=stream))
    level = sweep(service.transport, clock)["levels"][0]
    (record,) = level["requests"]
    assert record["status"] == "ok"
    assert record["output_tokens"] == 3
    # First token after 0.5 + 0.25 s. Then gaps of 0.5 and 1.0 s.
    assert record["ttft_s"] == 0.75
    assert record["tpot_s"] == 0.75
    assert level["elapsed_s"] == 4.25


# HttpTarget: sweeps


def test_a_sweep_through_the_real_app_is_all_ok():
    clock = VirtualClock(start=START)
    result = sweep(make_app(clock), clock, concurrencies=(1, 4, 16), requests=20)
    assert [level["concurrency"] for level in result["levels"]] == [1, 4, 16]
    for level in result["levels"]:
        assert level["statuses"] == {"ok": 20, "429": 0, "503": 0, "504": 0, "error": 0}
        assert all(r["output_tokens"] == 4 for r in level["requests"])
        assert level["ttft_p50_s"] > 0


def test_a_503_from_the_real_app_is_retried_after_its_retry_after():
    clock = VirtualClock(start=START)
    policy = RejectOnce(clock, retry_after_s=7)
    delays = []
    result = sweep(make_app(clock, policy), clock, on_backoff=delays.append)
    (record,) = result["levels"][0]["requests"]
    assert (record["status"], record["retries"]) == ("ok", 1)
    # The jitter is at most 0.2 s before the first retry, so 7 s can only be the header.
    assert delays == [7.0]
    assert policy.decided_at == [START, START + 7]


# CLI


@pytest.fixture
def prompt_file(tmp_path):
    path = tmp_path / "prompts.jsonl"
    rows = [
        {
            "id": p.id,
            "size": p.size,
            "system_prompt": p.system_prompt,
            "prompt": p.prompt,
            "max_tokens": p.max_tokens,
        }
        for p in prompts()
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


@pytest.fixture
def bench(tmp_path, prompt_file):
    """Run the CLI on a small sweep into tmp_path/out, with extra arguments."""

    def run(*argv, transport=None, clock=None):
        base = ["--out", str(tmp_path / "out"), "--prompts", str(prompt_file)]
        base += ["--concurrency", "1,2", "--requests", "3"]
        return cli.main(
            [*base, *argv],
            transport=transport or Service().transport,
            clock=clock or VirtualClock(start=START),
        )

    return run


def exit_code(run, *argv, **kwargs):
    """The process exit code, whether main returns it or argparse raises it."""
    try:
        return run(*argv, **kwargs)
    except SystemExit as exc:
        return exc.code


def test_cli_writes_one_file_the_report_accepts(tmp_path, bench, prompt_file, capsys):
    clock = VirtualClock(start=START)
    code = bench(
        "--setting",
        "admission_policy=off",
        "--setting",
        "note=a=b",
        "--caller",
        "demo-caller",
        "--seed",
        "7",
        transport=make_app(clock),
        clock=clock,
    )
    (path,) = (tmp_path / "out").iterdir()
    printed = capsys.readouterr()
    assert code == 0
    assert path.name == f"{STAMP}-fake.json"
    assert printed.out == f"{path}\n"

    text = path.read_text(encoding="utf-8")
    result = json.loads(text)
    assert result["meta"]["backend"] == "fake"
    assert result["meta"]["started_at"] == START
    assert result["meta"]["prompt_file_sha256"] == file_sha256(prompt_file)
    assert result["meta"]["settings"] == {
        "priority": "interactive",
        "requests": 3,
        "seed": 7,
        "max_retries": 3,
        "admission_policy": "off",
        "note": "a=b",
    }
    assert [level["concurrency"] for level in result["levels"]] == [1, 2]
    assert all(level["statuses"]["ok"] == 3 for level in result["levels"])
    for private in ("127.0.0.1", "8080", "http", "demo-caller", PROMPT, SYSTEM_PROMPT):
        assert private not in text

    out, err = io.StringIO(), io.StringIO()
    assert report.main([str(path)], out=out, err=err) == 0
    assert err.getvalue() == ""
    assert "| fake | 2 | 3 | 100.0 |" in out.getvalue()


def test_cli_defaults(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    service = Service()
    clock = VirtualClock(start=START)
    assert cli.main(["--out", "new/dir"], transport=service.transport, clock=clock) == 0
    (path,) = (tmp_path / "new" / "dir").iterdir()
    result = json.loads(path.read_text(encoding="utf-8"))

    assert {str(r.url) for r in service.requests} == {f"{URL}/metrics", f"{URL}/v1/generate"}
    assert all("X-Lab-Caller" not in r.headers for r in service.requests)
    assert [(v["concurrency"], v["count"]) for v in result["levels"]] == [
        (1, 50),
        (4, 50),
        (16, 50),
        (64, 50),
    ]
    assert result["meta"]["settings"] == {
        "priority": "interactive",
        "requests": 50,
        "seed": 0,
        "max_retries": 3,
    }
    workstream = Path(__file__).resolve().parents[1]
    committed = workstream / "bench" / "prompts.jsonl"
    assert result["meta"]["prompt_file_sha256"] == file_sha256(committed)
    assert len(load_prompts(committed)) == 30
    assert cli.build_parser().parse_args([]).out == workstream / "results"


def test_cli_passes_priority_and_caller_to_the_service(bench):
    service = Service()
    assert bench("--priority", "batch", "--caller", "demo", transport=service.transport) == 0
    assert len(service.work) == 6
    assert {json.loads(r.content)["priority"] for r in service.work} == {"batch"}
    assert {r.headers["X-Lab-Caller"] for r in service.work} == {"demo"}


def test_cli_seed_decides_the_retry_jitter(tmp_path, bench):
    def elapsed(run, seed):
        service = Service(httpx.Response(503), httpx.Response(200, content=OK_BODY))
        out = tmp_path / run
        assert bench("--seed", str(seed), "--out", str(out), transport=service.transport) == 0
        (path,) = out.iterdir()
        return json.loads(path.read_text(encoding="utf-8"))["levels"][0]["elapsed_s"]

    first = elapsed("first", 1)
    assert elapsed("same-seed", 1) == first
    assert elapsed("other-seed", 2) != first


def test_cli_exits_0_when_every_request_failed(tmp_path, bench):
    service = Service(httpx.Response(500))
    assert bench(transport=service.transport) == 0
    (path,) = (tmp_path / "out").iterdir()
    levels = json.loads(path.read_text(encoding="utf-8"))["levels"]
    assert [level["statuses"]["error"] for level in levels] == [3, 3]


def test_cli_never_overwrites_a_file(tmp_path, bench, capsys):
    path = tmp_path / "out" / f"{STAMP}-demo.json"
    path.parent.mkdir()
    path.write_text("earlier results", encoding="utf-8")
    service = Service()
    assert exit_code(bench, transport=service.transport) == 2
    assert path.read_text(encoding="utf-8") == "earlier results"
    assert service.work == []
    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err.startswith("error: cannot create the results file")


def test_cli_leaves_no_file_when_the_run_is_interrupted(tmp_path, bench):
    def handler(request):
        if request.url.path == "/metrics":
            return httpx.Response(200, text=METRICS)
        raise RuntimeError("interrupted")

    with pytest.raises(ExceptionGroup):
        bench(transport=httpx.MockTransport(handler))
    assert list((tmp_path / "out").iterdir()) == []


# CLI: the URL check


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8080",
        "http://127.0.0.2",
        "https://127.0.0.1",
        "http://[::1]:8080",
        "http://localhost:8080",
        "HTTP://LOCALHOST",
    ],
)
def test_cli_accepts_a_loopback_url(bench, url):
    service = Service()
    assert bench("--url", url, transport=service.transport) == 0
    assert len(service.work) == 6


def test_cli_keeps_a_path_prefix_in_the_url(bench):
    service = Service()
    assert bench("--url", f"{URL}/prefix/", transport=service.transport) == 0
    paths = {r.url.path for r in service.requests}
    assert paths == {"/prefix/metrics", "/prefix/v1/generate"}


REMOTE = [
    "http://example.com:8080",
    "http://127.0.0.1.example.com",
    "http://localhost.example.com",
    "http://0.0.0.0:8080",
    "http://[::]:8080",
    "http://192.0.2.1",
    "http://2130706433",
]


@pytest.mark.parametrize("url", REMOTE)
def test_cli_refuses_a_remote_url_without_the_flag(tmp_path, bench, url, capsys):
    service = Service()
    assert exit_code(bench, "--url", url, transport=service.transport) == 2
    assert "--allow-remote" in capsys.readouterr().err
    assert service.requests == []
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("url", REMOTE)
def test_cli_accepts_a_remote_url_with_the_flag(bench, url):
    service = Service()
    assert bench("--url", url, "--allow-remote", transport=service.transport) == 0
    assert {r.url.host for r in service.requests} == {httpx.URL(url).host}


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1@example.com",
        "http://demo@127.0.0.1:8080",
        "http://demo:fake-password@127.0.0.1:8080",
        "http://:fake-password@127.0.0.1:8080",
        "ftp://127.0.0.1",
        "file:///etc/hostname",
        "127.0.0.1:8080",
        "//127.0.0.1:8080",
        "http://",
        "http://127.0.0.1:port",
        "http://127.0.0.1\x00",
        "",
    ],
)
@pytest.mark.parametrize("flags", [(), ("--allow-remote",)])
def test_cli_refuses_a_bad_url_even_with_the_flag(tmp_path, bench, url, flags, capsys):
    service = Service()
    assert exit_code(bench, "--url", url, *flags, transport=service.transport) == 2
    assert "fake-password" not in capsys.readouterr().err
    assert service.requests == []
    assert not (tmp_path / "out").exists()


def test_module_entry_point_exits_2_for_a_remote_url():
    command = [sys.executable, "-m", "lab_serving.bench", "--url", "http://example.com:8080"]
    done = subprocess.run(command, capture_output=True, text=True, timeout=60)
    assert done.returncode == 2
    assert done.stdout == ""
    assert "--allow-remote" in done.stderr


# CLI: other arguments


@pytest.mark.parametrize(
    "argv",
    [
        ("--concurrency", ""),
        ("--concurrency", "1,,2"),
        ("--concurrency", "0"),
        ("--concurrency", "1,two"),
        ("--requests", "0"),
        ("--requests", "many"),
        ("--priority", "urgent"),
        ("--seed", "x"),
        ("--caller", ""),
        ("--caller", "two\nlines"),
        ("--caller", "café"),
        ("--setting", "no-equals"),
        ("--setting", "=value"),
        ("--setting", "priority=batch"),
        ("--setting", "requests=1"),
        ("--setting", "seed=1"),
        ("--setting", "max_retries=1"),
        ("--setting", "a=1", "--setting", "a=2"),
        ("--prompts", "does-not-exist.jsonl"),
        ("--prompts", os.devnull),
        ("--prompts", __file__),
    ],
)
def test_cli_bad_arguments_exit_2_before_any_request(tmp_path, bench, argv, capsys):
    service = Service()
    assert exit_code(bench, *argv, transport=service.transport) == 2
    printed = capsys.readouterr()
    assert printed.out == ""
    assert "error: " in printed.err
    assert service.requests == []
    assert not (tmp_path / "out").exists()


# CLI: the backend name


@pytest.mark.parametrize(
    "metrics",
    [
        httpx.ConnectError("refused"),
        httpx.ReadTimeout("slow"),
        httpx.Response(500, text=METRICS),
        httpx.Response(307, headers={"Location": f"{URL}/metrics"}),
        "",
        "<html>not metrics</html>",
        'lab_ttft_seconds_count{ ="demo"} 0.0\n',
        "lab_ttft_seconds_count 0.0\n",
        'lab_tpot_seconds_count{backend="demo"} 0.0\n',
        METRICS + 'lab_ttft_seconds_count{backend="other"} 0.0\n',
    ],
)
def test_cli_needs_exactly_one_backend_name(tmp_path, bench, metrics, capsys):
    service = Service(metrics=metrics)
    assert exit_code(bench, transport=service.transport) == 2
    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err.startswith("error: ")
    assert service.work == []
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(
    "name", ["../x", "a/b", ".hidden", "..", "", "a b", "demo\\n", "café", "x" * 65]
)
def test_cli_refuses_an_unsafe_backend_name(tmp_path, bench, name):
    service = Service(metrics=f'lab_ttft_seconds_count{{backend="{name}"}} 0.0\n')
    assert exit_code(bench, transport=service.transport) == 2
    assert service.work == []
    assert not (tmp_path / "out").exists()
    assert not list(tmp_path.glob("**/*.json"))


@pytest.mark.parametrize("name", ["vllm", "demo-1.2_B", "x" * 64])
def test_cli_accepts_a_safe_backend_name(tmp_path, bench, name):
    service = Service(metrics=f'lab_ttft_seconds_count{{backend="{name}"}} 0.0\n')
    assert bench(transport=service.transport) == 0
    (path,) = (tmp_path / "out").iterdir()
    assert path.name == f"{STAMP}-{name}.json"


# CLI: the HTTP client


def test_cli_client_ignores_proxies_and_has_no_connection_cap(tmp_path, prompt_file, monkeypatch):
    """Runs without a transport, so the CLI builds its own. Only the network call is replaced."""
    service = Service()
    proxies = {}
    caps = {}
    used = []
    real_init = httpx.AsyncHTTPTransport.__init__

    def init(self, *args, **kwargs):
        proxies[self] = kwargs.get("proxy")
        caps[self] = kwargs["limits"].max_connections
        real_init(self, *args, **kwargs)

    async def handle(self, request):
        used.append((proxies[self], caps[self], request.extensions["timeout"]))
        return await service.transport.handle_async_request(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "__init__", init)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    for name in ("NO_PROXY", "no_proxy", "REQUEST_METHOD"):
        monkeypatch.delenv(name, raising=False)
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://proxy.test:3128")

    async def default_client():
        async with httpx.AsyncClient() as http:
            await http.get(f"{URL}/metrics")

    asyncio.run(default_client())
    assert used.pop()[0] is not None  # An ordinary client would use the proxy.

    argv = ["--out", str(tmp_path / "out"), "--prompts", str(prompt_file)]
    argv += ["--concurrency", "2", "--requests", "3"]
    assert cli.main(argv, clock=VirtualClock(start=START)) == 0
    assert len(used) == 4
    timeout = {"connect": 5.0, "write": 10.0, "read": 300.0, "pool": None}
    assert all(call == (None, None, timeout) for call in used)


@pytest.mark.parametrize(
    ("counts", "expected"),
    [
        ({"prompt_tokens": 6, "output_tokens": 5}, (6, 5)),
        ({"prompt_tokens": 0, "output_tokens": 0}, (0, 0)),
        ({}, (None, None)),
        ({"prompt_tokens": "6", "output_tokens": True}, (None, None)),
        ({"prompt_tokens": 6.0, "output_tokens": -1}, (None, None)),
    ],
)
def test_the_token_counts_come_from_the_usage_event(counts, expected):
    body = sse(TOKEN, {"type": "usage", **counts}, DONE)
    clock = VirtualClock(start=START)
    service = Service(httpx.Response(200, content=body))

    async def run():
        async with httpx.AsyncClient(transport=service.transport) as client:
            target = HttpTarget("http://127.0.0.1:8080", client, clock)
            return await target.run(GenerateRequest("r", "hi", 4, 1))

    result = asyncio.run(run())
    assert result.status == "ok"
    assert (result.prompt_tokens, result.output_tokens) == expected
