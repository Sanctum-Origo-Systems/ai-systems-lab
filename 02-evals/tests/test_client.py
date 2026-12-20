"""GenerateClient: one question to the admission service, always one Answer back."""

import asyncio
import json
import logging
import os
import random

import httpx
import pytest
from lab_evals.client import GenerateClient, ServiceError
from lab_evals.types import Case
from lab_serving.admission.app import create_app
from lab_serving.admission.policy import OffPolicy
from lab_serving.backends.fake import FakeBackend
from lab_serving.clock import VirtualClock
from lab_serving.settings import ServingSettings
from lab_serving.sim.engine import SimConfig
from prometheus_client import CollectorRegistry

URL = "http://127.0.0.1:8080"
PROMPT = "fictitious zebra prompt"
CASE = Case(
    id="extract-001",
    category="extract",
    split="dev",
    prompt=PROMPT,
    max_tokens=16,
    scorer="exact",
    expected={"text": "Hello"},
)
SEED = 7

USAGE = {"type": "usage", "prompt_tokens": 9, "output_tokens": 2}
DONE = {"type": "done", "finish_reason": "stop"}
METRICS = 'lab_ttft_seconds_count{backend="bedrock"} 0.0\n'


def token(text):
    return {"type": "token", "text": text}


def error(text):
    return {"type": "error", "text": text}


def sse(*items):
    """SSE messages. A str is sent as the data of its message, unchanged."""
    datas = [item if isinstance(item, str) else json.dumps(item) for item in items]
    return "".join(f"data: {data}\n\n" for data in datas).encode()


def ok(*texts):
    return httpx.Response(200, content=sse(*map(token, texts), USAGE, DONE))


THROTTLED = httpx.Response(200, content=sse(error("throttled")))


class Chunks(httpx.AsyncByteStream):
    """A body sent as the given chunks. An exception in them is raised when reached."""

    def __init__(self, *chunks):
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk


class Service:
    """A scripted admission service. Answers are used in order, the last one repeats."""

    def __init__(self, *answers, metrics=METRICS):
        self.answers = list(answers)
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


class Sleeps:
    """An injected sleep that only records how long it was asked to wait."""

    def __init__(self):
        self.waits = []

    async def __call__(self, seconds):
        self.waits.append(seconds)


def ask(*answers, base_url=URL, **kwargs):
    """One ask() against scripted answers. Returns the answer, the service and the sleeps."""
    service = Service(*answers)
    sleeps = Sleeps()

    async def main():
        async with httpx.AsyncClient(transport=service.transport) as http:
            client = GenerateClient(base_url, http, sleep=sleeps, rng=random.Random(SEED), **kwargs)
            return await client.ask(CASE, 0)

    return asyncio.run(main()), service, sleeps


def call_backend(metrics, base_url=URL):
    service = Service(ok("x"), metrics=metrics)

    async def main():
        async with httpx.AsyncClient(transport=service.transport) as http:
            client = GenerateClient(base_url, http, sleep=Sleeps(), rng=random.Random(SEED))
            return await client.backend()

    return asyncio.run(main())


def jitter(*steps):
    """The waits for these backoff steps with the client's rng."""
    rng = random.Random(SEED)
    return [step * rng.uniform(0.5, 1.0) for step in steps]


# The request


def test_posts_the_question_with_its_headers():
    answer, service, _ = ask(ok("Hello"))
    (request,) = service.requests
    assert (request.method, str(request.url)) == ("POST", f"{URL}/v1/generate")
    assert json.loads(request.content) == {"prompt": PROMPT, "max_tokens": 16, "priority": "batch"}
    assert request.headers["X-Lab-Caller"] == "lab-evals"
    assert request.headers["X-Request-ID"] == "extract-001-0-1"
    assert answer.status == "ok"


def test_caller_and_priority_can_be_set_and_each_attempt_has_its_own_id():
    _, service, _ = ask(THROTTLED, ok("Hi"), caller="demo-caller", priority="interactive")
    assert [r.headers["X-Request-ID"] for r in service.requests] == [
        "extract-001-0-1",
        "extract-001-0-2",
    ]
    assert {r.headers["X-Lab-Caller"] for r in service.requests} == {"demo-caller"}
    assert {json.loads(r.content)["priority"] for r in service.requests} == {"interactive"}


@pytest.mark.parametrize(
    ("base_url", "posted"),
    [
        (URL + "/", f"{URL}/v1/generate"),
        ("http://h:1/x", "http://h:1/x/v1/generate"),
        ("http://h:1/x/", "http://h:1/x/v1/generate"),
    ],
)
def test_base_url_keeps_its_prefix_and_loses_one_trailing_slash(base_url, posted):
    _, service, _ = ask(ok("Hi"), base_url=base_url)
    (request,) = service.requests
    assert str(request.url) == posted


def test_max_attempts_below_one_is_refused():
    http = httpx.AsyncClient(transport=Service(ok("Hi")).transport)
    with pytest.raises(ValueError, match="max_attempts"):
        GenerateClient(URL, http, sleep=Sleeps(), rng=random.Random(SEED), max_attempts=0)


# Row: 200 that ends with done


def test_a_stream_that_ends_with_done_is_ok():
    answer, service, sleeps = ask(ok("Hel", "lo"))
    assert (answer.status, answer.text, answer.output_tokens, answer.finish_reason) == (
        "ok",
        "Hello",
        2,
        "stop",
    )
    assert (answer.case_id, answer.sample) == ("extract-001", 0)
    assert len(service.requests) == 1
    assert sleeps.waits == []


def test_a_cut_off_answer_is_still_ok():
    body = sse(token("Hel"), USAGE, {"type": "done", "finish_reason": "length"})
    answer, _, _ = ask(httpx.Response(200, content=body))
    assert (answer.status, answer.text, answer.finish_reason) == ("ok", "Hel", "length")


def test_without_usage_output_tokens_is_zero():
    answer, _, _ = ask(httpx.Response(200, content=sse(token("Hi"), DONE)))
    assert (answer.status, answer.text, answer.output_tokens) == ("ok", "Hi", 0)


def test_blank_lines_and_comments_are_ignored():
    body = b": keepalive\n\n" + sse(token("Hi")) + b"\n\n:another\n" + sse(DONE)
    answer, _, _ = ask(httpx.Response(200, content=body))
    assert (answer.status, answer.text) == ("ok", "Hi")


# Rows: 429 and 503, and a throttled stream


@pytest.mark.parametrize("status", [429, 503])
def test_a_rejection_is_tried_again(status):
    answer, service, sleeps = ask(httpx.Response(status), ok("Hel", "lo"))
    assert (answer.status, answer.text) == ("ok", "Hello")
    assert len(service.requests) == 2
    assert len(sleeps.waits) == 1


@pytest.mark.parametrize("status", [429, 503])
def test_rejections_until_the_last_attempt_keep_their_status(status):
    answer, service, sleeps = ask(httpx.Response(status))
    assert (answer.status, answer.text, answer.output_tokens) == (str(status), "", 0)
    assert len(service.requests) == 6
    assert sleeps.waits == jitter(1, 2, 4, 8, 16)


def test_max_attempts_counts_every_try():
    answer, service, sleeps = ask(httpx.Response(503), max_attempts=2)
    assert answer.status == "503"
    assert len(service.requests) == 2
    assert len(sleeps.waits) == 1


def test_a_throttled_stream_is_tried_again_and_its_text_is_dropped():
    body = sse(token("stale "), token("words"), error("throttled"))
    throttled = httpx.Response(200, content=body)
    answer, service, _ = ask(throttled, ok("fresh"))
    assert (answer.status, answer.text) == ("ok", "fresh")
    assert len(service.requests) == 2


def test_throttled_on_every_attempt_is_503():
    throttled = httpx.Response(200, content=sse(token("stale"), USAGE, error("throttled")))
    answer, service, sleeps = ask(throttled)
    assert (answer.status, answer.text, answer.output_tokens) == ("503", "", 0)
    assert answer.finish_reason is None
    assert len(service.requests) == 6
    assert sleeps.waits == jitter(1, 2, 4, 8, 16)


# Row: 504, or deadline_exceeded


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(504, headers={"Retry-After": "1"}),
        httpx.Response(200, content=sse(token("late"), USAGE, error("deadline_exceeded"))),
    ],
)
def test_too_late_is_504_and_not_tried_again(response):
    answer, service, sleeps = ask(response)
    assert (answer.status, answer.text, answer.output_tokens) == ("504", "", 0)
    assert len(service.requests) == 1
    assert sleeps.waits == []


# Row: no status arrived


@pytest.mark.parametrize(
    "exc",
    [httpx.ConnectError("refused"), httpx.ConnectTimeout("slow"), httpx.ReadTimeout("slow")],
)
def test_no_status_is_tried_again(exc):
    answer, service, sleeps = ask(exc, ok("Hi"))
    assert (answer.status, answer.text) == ("ok", "Hi")
    assert len(service.requests) == 2
    assert sleeps.waits == jitter(1)


def test_no_status_on_every_attempt_is_error():
    answer, service, sleeps = ask(httpx.ConnectError("refused"))
    assert (answer.status, answer.text, answer.output_tokens) == ("error", "", 0)
    assert len(service.requests) == 6
    assert len(sleeps.waits) == 5


# Row: everything else is error, and not tried again


def broken(*chunks):
    return httpx.Response(200, stream=Chunks(*chunks))


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500),
        httpx.Response(403),
        httpx.Response(413),
        httpx.Response(422),
        httpx.Response(201, content=sse(token("a"), DONE)),
        httpx.Response(204),
        httpx.Response(302, headers={"Location": f"{URL}/v1/generate"}),
        httpx.Response(200, content=sse(token("a"), error("backend_error"))),
        httpx.Response(200, content=sse(token("a"), error(None))),
        httpx.Response(200, content=sse(token("a"), {"type": "error"})),
        httpx.Response(200, content=sse(token("a"), USAGE)),
        httpx.Response(200, content=b""),
        httpx.Response(200, content=sse(token("a"), DONE, token("b"))),
        httpx.Response(200, content=sse(token("a"), DONE, DONE)),
        httpx.Response(200, content=sse(token("a"), error("throttled"), DONE)),
        httpx.Response(200, content=sse("not json", DONE)),
        httpx.Response(200, content=sse("[1, 2]", DONE)),
        httpx.Response(200, content=sse({"type": "thought", "text": "a"}, DONE)),
        httpx.Response(200, content=sse({"text": "a"}, DONE)),
        httpx.Response(200, content=sse({"type": "token", "text": 5}, DONE)),
        httpx.Response(200, content=sse("[" * 100_000, DONE)),
        httpx.Response(200, content=b"event: token\n" + sse(token("a"), DONE)),
        broken(sse(token("a")), httpx.ReadError("reset")),
        broken(sse(token("a")), httpx.ReadTimeout("slow")),
        broken(sse(token("a")), httpx.RemoteProtocolError("cut")),
    ],
)
def test_anything_else_is_error_after_one_request(response):
    answer, service, sleeps = ask(response)
    assert (answer.status, answer.text, answer.output_tokens) == ("error", "", 0)
    assert answer.finish_reason is None
    assert len(service.requests) == 1
    assert sleeps.waits == []


def test_a_bad_line_still_reads_the_stream_to_its_end():
    consumed = []

    class Tracked(httpx.AsyncByteStream):
        async def __aiter__(self):
            for chunk in (sse("not json"), sse(token("a")), sse(DONE)):
                consumed.append(chunk)
                yield chunk

    answer, _, _ = ask(httpx.Response(200, stream=Tracked()))
    assert answer.status == "error"
    assert len(consumed) == 3


# Waiting


def test_retry_after_sets_the_wait():
    _, _, sleeps = ask(httpx.Response(503, headers={"Retry-After": "3"}), ok("Hi"))
    assert sleeps.waits == [3.0]


def test_retry_after_zero_is_no_wait():
    _, _, sleeps = ask(httpx.Response(429, headers={"Retry-After": "0"}), ok("Hi"))
    assert sleeps.waits == [0.0]


def test_retry_after_waits_at_most_60_seconds():
    _, _, sleeps = ask(httpx.Response(429, headers={"Retry-After": "600"}), ok("Hi"))
    assert sleeps.waits == [60.0]


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Retry-After": "-1"},
        {"Retry-After": "nan"},
        {"Retry-After": "inf"},
        {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"},
    ],
)
def test_without_a_usable_retry_after_the_wait_is_jittered(headers):
    _, _, sleeps = ask(httpx.Response(503, headers=headers), ok("Hi"))
    assert sleeps.waits == jitter(1)
    assert 0.5 <= sleeps.waits[0] <= 1.0


def test_six_503s_are_six_requests_and_five_sleeps():
    answer, service, sleeps = ask(httpx.Response(503))
    assert answer.status == "503"
    assert len(service.requests) == 6
    assert len(sleeps.waits) == 5
    for wait, step in zip(sleeps.waits, (1, 2, 4, 8, 16), strict=True):
        assert step * 0.5 <= wait <= step


def test_waits_after_attempt_five_stay_at_16_seconds():
    _, _, sleeps = ask(httpx.Response(503), max_attempts=8)
    assert sleeps.waits == jitter(1, 2, 4, 8, 16, 16, 16)


# The text


def test_an_event_split_across_chunks_arrives_whole():
    body = sse(json.dumps(token("line one\nline two 🪁"), ensure_ascii=False), USAGE, DONE)
    emoji = body.index("🪁".encode())  # the cut below falls inside its four bytes
    cuts = [10, emoji + 2, len(body) - 5]
    chunks = [body[a:b] for a, b in zip([0, *cuts], [*cuts, len(body)], strict=True)]
    answer, _, _ = ask(httpx.Response(200, stream=Chunks(*chunks)))
    assert (answer.status, answer.text) == ("ok", "line one\nline two 🪁")


def test_text_sent_as_utf8_without_escapes_arrives_whole():
    data = json.dumps(token("größer 🪁\n"), ensure_ascii=False)
    answer, _, _ = ask(httpx.Response(200, content=sse(data, DONE)))
    assert answer.text == "größer 🪁\n"


def test_a_lone_surrogate_becomes_a_replacement_character():
    body = sse('{"type": "token", "text": "a\\ud83db"}', DONE)
    answer, _, _ = ask(httpx.Response(200, content=body))
    assert answer.text == "a\ufffdb"
    answer.text.encode("utf-8")


def test_surrogate_halves_in_two_events_become_one_character():
    body = sse('{"type": "token", "text": "\\ud83d"}', '{"type": "token", "text": "\\ude00"}', DONE)
    answer, _, _ = ask(httpx.Response(200, content=body))
    assert answer.text == "😀"
    assert answer.text.encode("utf-8") == "😀".encode()


def test_halves_in_the_wrong_order_are_two_replacements():
    body = sse('{"type": "token", "text": "\\ude00\\ud83d"}', DONE)
    answer, _, _ = ask(httpx.Response(200, content=body))
    assert answer.text == "\ufffd\ufffd"


def test_a_finish_reason_with_a_lone_surrogate_is_writable():
    body = sse(token("a"), '{"type": "done", "finish_reason": "x\\ud83d"}')
    answer, _, _ = ask(httpx.Response(200, content=body))
    assert answer.finish_reason == "x\ufffd"


# Never raises, always cancellable, logs nothing private


def test_cancelling_ask_cancels_it():
    entered = asyncio.Event()

    async def handle(request):
        entered.set()
        await asyncio.Event().wait()  # never answers

    async def main():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            client = GenerateClient(URL, http, sleep=Sleeps(), rng=random.Random(SEED))
            task = asyncio.create_task(client.ask(CASE, 0))
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(main())


def test_nothing_logged_holds_the_prompt_or_the_answer(caplog):
    caplog.set_level(logging.DEBUG)
    answer, _, _ = ask(httpx.Response(503), ok("secret-ish fictitious reply"))
    assert answer.status == "ok"
    assert PROMPT not in caplog.text
    assert "secret-ish" not in caplog.text


# ready()


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (httpx.Response(200), True),
        (httpx.Response(204), False),
        (httpx.Response(503), False),
        (httpx.Response(307, headers={"Location": f"{URL}/healthz"}), False),
        (httpx.ConnectError("refused"), False),
    ],
)
def test_ready_is_a_200_from_readyz(answer, expected):
    service = Service(answer)

    async def main():
        async with httpx.AsyncClient(transport=service.transport) as http:
            client = GenerateClient(URL, http, sleep=Sleeps(), rng=random.Random(SEED))
            return await client.ready()

    assert asyncio.run(main()) is expected
    (request,) = service.requests
    assert (request.method, str(request.url)) == ("GET", f"{URL}/readyz")


# backend()


def test_backend_is_the_one_name_in_metrics():
    metrics = METRICS + 'lab_tpot_seconds_count{backend="other"} 0.0\n'
    assert call_backend(metrics, base_url="http://h:1/x/") == "bedrock"


@pytest.mark.parametrize(
    "metrics",
    [
        httpx.ConnectError(f"cannot reach {URL}/metrics"),
        httpx.ReadTimeout("slow"),
        httpx.Response(500, text=METRICS),
        httpx.Response(307, headers={"Location": f"{URL}/metrics"}),
        "<html>not metrics</html>",
        'lab_ttft_seconds_count{ ="bedrock"} 0.0\n',
        "",
        "lab_ttft_seconds_count 0.0\n",
        'lab_tpot_seconds_count{backend="bedrock"} 0.0\n',
        METRICS + 'lab_ttft_seconds_count{backend="vllm"} 0.0\n',
        'lab_ttft_seconds_count{backend="../x"} 0.0\n',
        'lab_ttft_seconds_count{backend=".hidden"} 0.0\n',
        'lab_ttft_seconds_count{backend="a b"} 0.0\n',
        'lab_ttft_seconds_count{backend="' + "x" * 65 + '"} 0.0\n',
    ],
)
def test_backend_raises_service_error_without_the_url(metrics):
    with pytest.raises(ServiceError) as raised:
        call_backend(metrics)
    assert str(raised.value)
    assert "127.0.0.1" not in str(raised.value)


# The real admission app


@pytest.fixture
def no_lab_variables(monkeypatch):
    """ServingSettings reads LAB_*, and the app below relies on its defaults."""
    for name in list(os.environ):
        if name.startswith("LAB_"):
            monkeypatch.delenv(name)


def test_the_real_admission_app_answers_ok(no_lab_variables):
    clock = VirtualClock()
    config = SimConfig(kv_bytes_per_token=1, kv_budget_bytes=64 * 1024, block_size=16)
    backend = FakeBackend(config, clock, step_seconds=0.01)
    app = create_app(ServingSettings(), backend, OffPolicy(), clock, CollectorRegistry())
    sleeps = Sleeps()

    async def main():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=URL) as http:
            client = GenerateClient(URL, http, sleep=sleeps, rng=random.Random(SEED))
            return await client.ready(), await client.backend(), await client.ask(CASE, 2)

    ready, name, answer = asyncio.run(main())
    assert ready is True
    assert name == backend.name == "fake"
    assert (answer.case_id, answer.sample, answer.status) == ("extract-001", 2, "ok")
    assert answer.text
    assert answer.output_tokens > 0
    assert answer.finish_reason is not None
    answer.text.encode("utf-8")
    assert sleeps.waits == []
