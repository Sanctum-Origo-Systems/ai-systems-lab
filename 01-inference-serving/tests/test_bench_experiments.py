import asyncio
import json
import random
import re

import httpx
import pytest
from lab_serving.bench import experiments as exp
from lab_serving.bench.harness import TargetResult, TimedEvent
from lab_serving.clock import VirtualClock
from lab_serving.settings import ServingSettings

ARMS = [(name, arm) for name, arms in exp.experiments().items() for arm in arms]
IDS = [f"{name}-{arm.name}" for name, arm in ARMS]


class InstantTarget:
    name = "instant"

    async def run(self, request):
        return TargetResult([TimedEvent("token", 0.0)], "ok", None, 5, 1)


def all_loads(arm):
    target = InstantTarget()
    targets = exp.Targets(target, lambda caller, priority: target)
    rng = random.Random(0)
    return [load for level in arm.levels for load in level.loads(targets, rng)]


def test_engine_args_come_after_the_model_s_own_and_name_every_setting():
    assert exp.engine_args(exp.ENGINE, "--own=1") == (
        "--own=1 --enable-chunked-prefill --enable-prefix-caching"
    )
    other = exp.ENGINE | {"chunked": "0", "prefix": "0"}
    assert exp.engine_args(other, "") == ("--no-enable-chunked-prefill --no-enable-prefix-caching")


def test_stack_env_sets_the_engine_and_the_admission_service(monkeypatch):
    monkeypatch.setenv("LAB_ENGINE_EXTRA_ARGS", "--own=1")
    engine = {"max_num_seqs": "5", "max_num_batched_tokens": "512"}
    env = exp.stack_env(exp.Arm("a", [], {"LAB_X": "1"}, engine))
    assert env["LAB_ENGINE_MAX_NUM_SEQS"] == "5"
    assert env["LAB_ENGINE_MAX_NUM_BATCHED_TOKENS"] == "512"
    assert env["LAB_ENGINE_EXTRA_ARGS"].startswith("--own=1 --enable-chunked-prefill")
    assert env["LAB_X"] == "1"


def test_model_args_fall_back_to_the_env_file(monkeypatch, tmp_path):
    monkeypatch.delenv("LAB_ENGINE_EXTRA_ARGS", raising=False)
    monkeypatch.setattr(exp, "ROOT", tmp_path)
    (tmp_path / ".env").write_text("OTHER=x\nLAB_ENGINE_EXTRA_ARGS=--a.b=c --d\n")
    assert exp.model_args() == "--a.b=c --d"
    (tmp_path / ".env").write_text("OTHER=x\n")
    assert exp.model_args() == ""


@pytest.mark.parametrize(("name", "arm"), ARMS, ids=IDS)
def test_every_arm_can_run(name, arm):
    """Requests fit the context, files can be named, and a needed queue can form."""
    engine = exp.ENGINE | arm.engine
    assert set(arm.engine) <= set(exp.ENGINE)
    assert re.fullmatch(r"[a-z0-9-]+", arm.name)
    if arm.admission["LAB_ADMISSION_POLICY"] in ("off", "engine_metrics") and name not in (
        "fairness",
        "batch-tier",
    ):
        waiting = int(arm.admission.get("LAB_ADMISSION_MAX_WAITING", "0"))
        slots = int(arm.admission["LAB_DISPATCH_CONCURRENCY"])
        assert slots >= int(engine["max_num_seqs"]) + waiting
    if engine["chunked"] == "0":
        assert int(engine["max_num_batched_tokens"]) >= exp.MAX_MODEL_LEN
    loads = all_loads(arm)
    assert any(load.requests for load in loads) or all(level.duration_s for level in arm.levels)
    for load in loads:
        for prompt in load.prompts:
            # Measured with the model's tokenizer: under 1.05 tokens per word of filler, and
            # under 60 for the instruction and the chat template.
            words = len(f"{prompt.system_prompt} {prompt.prompt}".split())
            assert words * 1.05 + 60 + prompt.max_tokens < exp.MAX_MODEL_LEN


def test_every_arm_sets_what_its_policy_reads():
    """The preset fills in what an arm leaves out, so an arm could measure something else."""
    reads = {
        "off": set(),
        "engine_metrics": {"LAB_ADMISSION_MAX_WAITING", "LAB_ADMISSION_MAX_KV_USAGE"},
        "token_budget": {"LAB_TOKEN_BUDGET_CONCURRENCY", "LAB_TOKEN_BUDGET_TOKENS"},
    }
    for name, arm in ARMS:
        policy = arm.admission["LAB_ADMISSION_POLICY"]
        missing = reads[policy] - arm.admission.keys()
        assert not missing, f"{name} {arm.name}"


def test_the_capped_arms_are_named_after_their_cap():
    """So the tables in RESULTS.md say what was measured."""
    caps = {
        name: [a for a in exp.experiments()[name] if a.name.startswith("token-budget-")]
        for name in ("overload", "overload-mixed-lengths")
    }
    assert [arm.name for arm in caps["overload"]] == ["token-budget-32", f"token-budget-{exp.CAP}"]
    for arm in caps["overload"] + caps["overload-mixed-lengths"]:
        cap = arm.admission["LAB_TOKEN_BUDGET_CONCURRENCY"]
        assert arm.name == f"token-budget-{cap}"
        assert arm.admission["LAB_ADMISSION_POLICY"] == "token_budget"
        assert int(arm.admission["LAB_DISPATCH_CONCURRENCY"]) >= int(cap)


def test_preemption_starts_from_requests_that_exactly_use_up_the_token_budget():
    [arm] = exp.experiments()["preemption"]
    for load, total, prompt_tokens in zip(
        all_loads(arm), (2048, 3100, 2048, 3100), (1000, 1000, 1900, 2950), strict=True
    ):
        assert load.name == f"total-{total}-prompt-{prompt_tokens}"
        assert (load.clients, load.requests) == (exp.SEQS, exp.SEQS)
        for prompt in load.prompts:
            # The filler's words, one token each, and about 48 tokens of instruction.
            assert len(prompt.system_prompt.split()) + 48 == prompt_tokens
            assert prompt.max_tokens == total - prompt_tokens
    assert exp.SEQS * 2048 == ServingSettings.model_fields["token_budget_tokens"].default


def test_arms_have_unique_names_within_an_experiment():
    for name, arms in exp.experiments().items():
        assert len({arm.name for arm in arms}) == len(arms), name


def test_arms_that_share_an_engine_take_turns_and_the_others_do_not():
    a, b = exp.Arm("a", []), exp.Arm("b", [])
    c = exp.Arm("c", [], engine={"max_num_seqs": "4"})
    order = [(repeat, arm.name) for repeat, arm in exp.schedule([a, b, c], 3)]
    assert order == [
        *[(1, "a"), (1, "b"), (2, "b"), (2, "a"), (3, "a"), (3, "b")],
        *[(1, "c"), (2, "c"), (3, "c")],
    ]


@pytest.fixture
def stack(monkeypatch):
    """A stand-in for Compose, the engine and the GPU. Returns the stack changes."""
    started = []
    monkeypatch.setenv("LAB_ENGINE_EXTRA_ARGS", "--hf-config-path=/secret/place")
    monkeypatch.setattr(exp, "start_stack", lambda arm: started.append(arm.name))
    monkeypatch.setattr(exp, "engine_url", lambda: "http://192.0.2.1:8000")
    monkeypatch.setattr(exp, "BackendTarget", lambda backend, clock: InstantTarget())
    monkeypatch.setattr(exp, "HttpTarget", lambda *args: InstantTarget())

    class Watch:
        async def __aenter__(self):
            return {"engine": {"kv_usage_max": 0.04}, "gpu": {}}

        async def __aexit__(self, *exc):
            return None

    monkeypatch.setattr(exp, "watch", lambda url: Watch())

    def answer(request):
        if request.url.path == "/version":
            return httpx.Response(200, json={"version": "0.31.0"})
        return httpx.Response(200, json={"data": [{"id": "served"}]})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        exp.httpx,
        "AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(answer)),
    )
    return started


def test_a_run_writes_one_file_per_repeat_and_skips_those_that_exist(stack, tmp_path, capsys):
    arms = [exp.Arm("a", [exp.direct(2, 4, 8)]), exp.Arm("b", [exp.through(2, 4, 8)])]
    exp.run("demo", arms, 2, "a 7B", tmp_path)
    files = {f"{arm}-r{repeat}.json" for arm in "ab" for repeat in (1, 2)}
    assert {path.name for path in (tmp_path / "demo").iterdir()} == files
    assert stack == ["a"]  # the same configuration isn't started twice

    before = (tmp_path / "demo" / "a-r1.json").read_text()
    (tmp_path / "demo" / "b-r2.json").unlink()
    exp.run("demo", arms, 2, "a 7B", tmp_path)
    assert (tmp_path / "demo" / "a-r1.json").read_text() == before
    assert (tmp_path / "demo" / "b-r2.json").exists()
    assert capsys.readouterr().out.count("exists, skipped") == 3


def test_a_results_file_records_the_settings_but_no_prompt_address_or_path(stack, tmp_path):
    arm = exp.Arm("a", [exp.direct(2, 4, 8)], engine={"max_num_seqs": "4"})
    exp.run("demo", [arm], 1, "a 7B", tmp_path)
    text = (tmp_path / "demo" / "a-r1.json").read_text()
    for private in ("/secret/place", "192.0.2.1", "whole number", "river"):
        assert private not in text
    result = json.loads(text)
    settings = result["meta"]["settings"]
    assert settings["engine_max_num_seqs"] == "4"
    assert settings["engine_prefix"] == "1"
    assert settings["admission_policy"] == "off"
    assert (settings["experiment"], settings["arm"], settings["repeat"]) == ("demo", "a", 1)
    assert settings["model"] == "a 7B"
    assert result["meta"]["packages"]["vllm"] == "0.31.0"
    [level] = result["levels"]
    assert (level["load"], level["concurrency"], level["count"]) == ("direct", 2, 4)
    assert level["monitor"]["engine"] == {"kv_usage_max": 0.04}


def test_arms_of_one_repeat_get_the_same_prompts(stack, monkeypatch):
    sent = {}

    async def record(loads, clock, rng, duration_s=None):
        for load in loads:
            sent.setdefault(load.name, []).append([p.prompt for p in load.prompts])
        return {load.name: [] for load in loads}, 1.0

    monkeypatch.setattr(exp, "run_loads", record)
    for level, repeat in ((exp.direct, 1), (exp.through, 1), (exp.direct, 2)):
        arm = exp.Arm(level.__name__, [level(2, 4, 8)])
        asyncio.run(exp.run_arm("demo", arm, repeat, "m", False))
    [first, again] = sent["direct"]
    assert sent["service"] == [first]
    assert again != first


def test_a_drain_is_timed_until_the_engine_is_empty(monkeypatch):
    clock = VirtualClock()
    pages = [(3, 0), (1, 0), (0, 1), (0, 0)]

    def answer(request):
        running, waiting = pages.pop(0)
        return httpx.Response(
            200,
            text=f"vllm:num_requests_running {running}\nvllm:num_requests_waiting {waiting}\n",
        )

    client = httpx.AsyncClient
    transport = httpx.MockTransport(answer)
    monkeypatch.setattr(exp.httpx, "AsyncClient", lambda **kwargs: client(transport=transport))
    assert asyncio.run(exp.drain_time("http://engine", clock)) == 0.3
    pages[:] = [(1, 0)] * 1000
    assert asyncio.run(exp.drain_time("http://engine", clock, limit_s=1.0)) is None


def test_the_dashboard_s_own_query_is_asked_and_its_answers_are_named(monkeypatch):
    asked = []

    def answer(request):
        asked.append(request)
        values = [[0, "0"], [15, "2"], [30, "2"]]
        return httpx.Response(200, json={"data": {"result": [{"values": values}]}})

    client = httpx.AsyncClient
    transport = httpx.MockTransport(answer)
    monkeypatch.setattr(exp.httpx, "AsyncClient", lambda **kwargs: client(transport=transport))
    monkeypatch.setattr(exp, "container_address", lambda name: "192.0.2.2")
    causes = asyncio.run(exp.ask_dashboard(60.0, 180.0))
    assert causes == {"Sequence cap": 2, "No queue, steady tokens": 1}
    [request] = asked
    assert (request.url.params["start"], request.url.params["end"]) == ("60.0", "180.0")
    assert request.url.params["query"] == exp.cause_query()[0]


@pytest.fixture
def level_steps(stack, monkeypatch):
    """Runs a level with no real waiting. Returns the dashboard's questions and the results."""
    clock = VirtualClock(start=1000.0)
    asked = []

    async def ask(start, end):
        asked.append((start, end))
        return {"Sequence cap": 2}

    async def drained(url, clock):
        return 0.1

    async def loads(loads, clock, rng, duration_s=None):
        await clock.sleep(duration_s or 0)
        return {load.name: [] for load in loads}, duration_s or 1.0

    monkeypatch.setattr(exp, "SystemClock", lambda: clock)
    monkeypatch.setattr(exp, "ask_dashboard", ask)
    monkeypatch.setattr(exp, "drain_time", drained)
    monkeypatch.setattr(exp, "run_loads", loads)
    target = InstantTarget()
    targets = exp.Targets(target, lambda caller, priority: target)

    def run(level):
        return asyncio.run(exp.run_level(level, targets, "http://engine", random.Random(0)))

    return run, asked


def test_the_dashboard_is_asked_only_about_the_time_after_the_build_up(level_steps):
    run, asked = level_steps
    quiet, fault = exp.fault(lambda t, rng: [exp.Load("x", t.engine, [], 1)], 5, build_up_s=240)
    [before] = run(quiet)
    [during] = run(fault)
    assert asked == [(1060.0, 1090.0), (1330.0, 1450.0)]
    assert (before["load"], before["concurrency"], before["count"]) == ("quiet", 0, 0)
    assert during["load"] == "x"
    assert before["monitor"]["likely_cause"] == during["monitor"]["likely_cause"]


def test_only_a_drain_level_times_the_drain(level_steps):
    run, asked = level_steps
    [left] = run(exp.walk_away(16))
    [stayed] = run(exp.direct(2, 4, 8))
    assert left["monitor"]["drained_s"] == 0.1
    assert "drained_s" not in stayed["monitor"]
    assert asked == []


def test_the_follow_up_breaks_up_the_waves():
    """With one length for all answers it would only repeat the overload experiment."""
    for arm in exp.experiments()["overload-mixed-lengths"]:
        [load] = all_loads(arm)
        lengths = {prompt.max_tokens for prompt in load.prompts}
        assert min(lengths) < 64 and max(lengths) > 192


def test_the_cli_lists_and_refuses_an_unnamed_model(capsys):
    assert exp.main(["--list"]) == 0
    assert "overload: off, engine-metrics" in capsys.readouterr().out
    for argv in ([], ["overload"], ["--model", "x"], ["nonsense", "--model", "x"]):
        with pytest.raises(SystemExit):
            exp.main(argv)
