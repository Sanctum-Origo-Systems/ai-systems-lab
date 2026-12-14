import asyncio
import dataclasses
import json
import random
import re
from collections import defaultdict
from pathlib import Path

import pytest
from lab_serving.backends.base import BackendThrottled, GenerateRequest, StreamEvent
from lab_serving.backends.fake import FakeBackend
from lab_serving.bench.harness import (
    STATUSES,
    BackendTarget,
    Prompt,
    TargetResult,
    TimedEvent,
    backoff_delay,
    file_sha256,
    load_prompts,
    parse_prompts,
    percentile,
    run_request,
    run_sweep,
)
from lab_serving.clock import VirtualClock
from lab_serving.sim.engine import SimConfig

PROMPTS_FILE = Path(__file__).resolve().parents[1] / "bench" / "prompts.jsonl"
START = 1_000.0

# 1 byte per token and 16-token blocks: kv_budget_bytes is the cache size in tokens.
ROOMY = SimConfig(kv_bytes_per_token=1, kv_budget_bytes=64 * 1024, block_size=16)

META_KEYS = {"backend", "settings", "python", "packages", "prompt_file_sha256", "started_at"}
LEVEL_KEYS = {
    "concurrency",
    "count",
    "statuses",
    "ttft_p50_s",
    "ttft_p99_s",
    "tpot_p50_s",
    "tpot_p99_s",
    "output_tokens_per_s",
    "requests",
}


def small_prompts(n=3, max_tokens=4):
    return [
        Prompt(id=f"p{i}", size="short", system_prompt="sys", prompt="hi", max_tokens=max_tokens)
        for i in range(n)
    ]


class ScriptedTarget:
    """Replays a status script per request_id, then streams tokens one step apart."""

    name = "scripted"

    def __init__(self, clock, script, retry_after_s=None, tokens=3, step=0.01):
        self.clock = clock
        self.script = list(script)
        self.retry_after_s = retry_after_s
        self.tokens = tokens
        self.step = step
        self.attempts = defaultdict(int)
        self.starts = defaultdict(list)

    async def run(self, request):
        attempt = self.attempts[request.request_id]
        self.attempts[request.request_id] += 1
        self.starts[request.request_id].append(self.clock.now())
        if attempt < len(self.script):
            await self.clock.sleep(self.step)
            return TargetResult([], self.script[attempt], self.retry_after_s)
        events = []
        for _ in range(self.tokens):
            await self.clock.sleep(self.step)
            events.append(TimedEvent("token", self.clock.now()))
        events += [TimedEvent("usage", self.clock.now()), TimedEvent("done", self.clock.now())]
        return TargetResult(events, "ok")


def fake_sweep(config, concurrencies, requests_per_level=16, seed=0):
    async def main():
        clock = VirtualClock(start=START)
        target = BackendTarget(FakeBackend(config, clock, step_seconds=0.01), clock)
        return await run_sweep(
            target,
            load_prompts(PROMPTS_FILE),
            concurrencies,
            requests_per_level,
            clock,
            random.Random(seed),
            settings={"fake_max_num_seqs": config.max_num_seqs, "fake_step_seconds": 0.01},
            prompt_file_sha256=file_sha256(PROMPTS_FILE),
        )

    return asyncio.run(main())


def scripted_sweep(script, seed, requests_per_level=4, concurrency=2, retry_after_s=None, **kw):
    async def main():
        clock = VirtualClock(start=START)
        target = ScriptedTarget(clock, script, retry_after_s=retry_after_s)
        delays = []
        result = await run_sweep(
            target,
            small_prompts(),
            [concurrency],
            requests_per_level,
            clock,
            random.Random(seed),
            on_backoff=delays.append,
            **kw,
        )
        return result, delays, target

    return asyncio.run(main())


def test_p99_is_at_least_p50_for_ttft_and_tpot_at_every_level():
    result = fake_sweep(ROOMY, [1, 2, 4, 8])
    assert [level["concurrency"] for level in result["levels"]] == [1, 2, 4, 8]
    for level in result["levels"]:
        assert level["statuses"]["ok"] == level["count"] == 16
        assert level["ttft_p50_s"] is not None and level["tpot_p50_s"] is not None
        assert level["ttft_p99_s"] >= level["ttft_p50_s"]
        assert level["tpot_p99_s"] >= level["tpot_p50_s"]


def test_max_num_seqs_below_top_concurrency_raises_p99_ttft_at_the_top_level():
    config = SimConfig(
        kv_bytes_per_token=1, kv_budget_bytes=64 * 1024, block_size=16, max_num_seqs=2
    )
    result = fake_sweep(config, [1, 8])
    low, top = result["levels"]
    # Alone, a request is admitted at once and its first token takes one step.
    assert low["ttft_p99_s"] == pytest.approx(0.01)
    assert top["ttft_p99_s"] > low["ttft_p99_s"]


def test_fake_sweep_is_deterministic():
    assert fake_sweep(ROOMY, [1, 4]) == fake_sweep(ROOMY, [1, 4])


def test_same_seed_gives_identical_backoff_delay_sequences():
    _, first, _ = scripted_sweep(["429", "503"], seed=7)
    _, second, _ = scripted_sweep(["429", "503"], seed=7)
    _, other, _ = scripted_sweep(["429", "503"], seed=8)
    assert len(first) == 8  # 4 requests, 2 retries each
    assert first == second
    assert first != other


def test_target_returning_503_twice_then_ok_has_retry_count_2_and_status_ok():
    result, delays, target = scripted_sweep(
        ["503", "503"], seed=1, requests_per_level=1, concurrency=1
    )
    [level] = result["levels"]
    [request] = level["requests"]
    assert request["status"] == "ok"
    assert request["retries"] == 2
    assert level["statuses"] == {"ok": 1, "429": 0, "503": 0, "504": 0, "error": 0}
    # TTFT and TPOT come from the final attempt: one step to the first token, one per token.
    assert request["ttft_s"] == pytest.approx(0.01)
    assert request["tpot_s"] == pytest.approx(0.01)
    starts = target.starts["c1-r0"]
    assert len(starts) == 3
    assert starts[2] - starts[1] == pytest.approx(0.01 + delays[1])


def test_backoff_uses_full_jitter_capped_at_base_times_two_to_the_retry():
    _, delays, _ = scripted_sweep(["503", "503", "503"], seed=3, requests_per_level=20)
    assert len(delays) == 60
    # Retry n draws from [0, 0.1 * 2**n], so nothing exceeds 0.8 s for retry 3.
    assert all(0 <= delay <= 0.8 for delay in delays)
    assert max(delays) > 0.4  # only retry 3 can draw above 0.4 s


def test_backoff_delay_formula():
    rng = random.Random(5)
    expected = random.Random(5)
    assert backoff_delay(1, None, rng) == expected.uniform(0, 0.2)
    assert backoff_delay(10, None, rng) == expected.uniform(0, 5.0)
    assert backoff_delay(1, 10.0, rng, base=0.5, cap=1.0) == 10.0
    expected.uniform(0, 1.0)
    assert backoff_delay(2, 0.0, rng, base=1.0, cap=2.0) == expected.uniform(0, 2.0)


def test_retry_after_is_a_floor_on_the_delay():
    _, delays, target = scripted_sweep(
        ["429"], seed=2, requests_per_level=1, concurrency=1, retry_after_s=3.0
    )
    assert delays == [3.0]
    first, second = target.starts["c1-r0"]
    assert second - first == pytest.approx(0.01 + 3.0)


def test_after_max_retries_the_request_keeps_its_last_status():
    result, delays, _ = scripted_sweep(["503"] * 10, seed=4, requests_per_level=1, max_retries=3)
    [request] = result["levels"][0]["requests"]
    assert request["status"] == "503"
    assert request["retries"] == 3
    assert len(delays) == 3
    assert request["ttft_s"] is None and request["tpot_s"] is None
    level = result["levels"][0]
    assert level["ttft_p50_s"] is None and level["output_tokens_per_s"] == 0


def test_504_and_error_are_not_retried():
    for status in ("504", "error"):
        result, delays, _ = scripted_sweep([status], seed=0, requests_per_level=1)
        [request] = result["levels"][0]["requests"]
        assert request["status"] == status
        assert request["retries"] == 0
        assert delays == []


def test_result_has_meta_and_level_keys_and_is_json_serializable():
    result = fake_sweep(ROOMY, [1, 2], requests_per_level=4)
    assert META_KEYS <= result["meta"].keys()
    meta = result["meta"]
    assert meta["backend"] == "fake"
    assert meta["settings"] == {"fake_max_num_seqs": 256, "fake_step_seconds": 0.01}
    assert re.fullmatch(r"\d+\.\d+\.\d+.*", meta["python"])
    assert set(meta["packages"]) == {"lab-serving", "labkit"}
    assert meta["packages"]["lab-serving"]
    assert meta["prompt_file_sha256"] == file_sha256(PROMPTS_FILE)
    assert re.fullmatch(r"[0-9a-f]{64}", meta["prompt_file_sha256"])
    assert meta["started_at"] == START
    for level in result["levels"]:
        assert LEVEL_KEYS <= level.keys()
        assert set(level["statuses"]) == set(STATUSES)
        assert level["output_tokens_per_s"] > 0
    assert json.loads(json.dumps(result)) == result


def test_prompt_hash_defaults_to_a_hash_of_the_prompts():
    first, _, _ = scripted_sweep([], seed=0, requests_per_level=1)
    second, _, _ = scripted_sweep([], seed=0, requests_per_level=1)
    assert first["meta"]["prompt_file_sha256"] == second["meta"]["prompt_file_sha256"]
    assert re.fullmatch(r"[0-9a-f]{64}", first["meta"]["prompt_file_sha256"])


def test_backend_target_maps_throttled_to_503_with_retry_after():
    class ThrottlingBackend:
        name = "throttling"

        async def stream(self, request):
            raise BackendThrottled(retry_after_s=2.5)
            yield  # makes this an async generator

    async def main():
        clock = VirtualClock(start=START)
        target = BackendTarget(ThrottlingBackend(), clock)
        request = GenerateRequest(request_id="r", prompt="p", max_tokens=1, prompt_tokens=1)
        return await target.run(request)

    result = asyncio.run(main())
    assert result.status == "503"
    assert result.retry_after_s == 2.5
    assert result.events == []


def test_backend_target_maps_other_backend_errors_to_error():
    async def main():
        clock = VirtualClock(start=START)
        backend = FakeBackend(ROOMY, clock, max_context_tokens=8)
        request = GenerateRequest(request_id="r", prompt="p", max_tokens=8, prompt_tokens=8)
        return await BackendTarget(backend, clock).run(request)

    assert asyncio.run(main()).status == "error"


def test_backend_target_stamps_events_with_the_clock():
    async def main():
        clock = VirtualClock(start=START)
        backend = FakeBackend(ROOMY, clock, step_seconds=0.5)
        request = GenerateRequest(request_id="r", prompt="p", max_tokens=2, prompt_tokens=4)
        return await BackendTarget(backend, clock).run(request)

    result = asyncio.run(main())
    assert result.status == "ok"
    assert [(e.kind, e.t) for e in result.events] == [
        ("token", START + 0.5),
        ("token", START + 1.0),
        ("usage", START + 1.0),
        ("done", START + 1.0),
    ]


def test_tpot_is_none_for_a_single_token():
    async def main():
        clock = VirtualClock(start=START)
        target = BackendTarget(FakeBackend(ROOMY, clock), clock)
        return await run_sweep(target, small_prompts(max_tokens=1), [1], 2, clock, random.Random(0))

    level = asyncio.run(main())["levels"][0]
    assert all(r["tpot_s"] is None for r in level["requests"])
    assert level["tpot_p50_s"] is None and level["ttft_p50_s"] == pytest.approx(0.01)


def test_percentile_is_nearest_rank():
    values = [5, 1, 4, 2, 3]
    assert percentile(values, 50) == 3
    assert percentile(values, 99) == 5
    assert percentile(values, 20) == 1
    assert percentile(list(range(1, 101)), 99) == 99
    assert percentile([], 50) is None


def test_percentile_picks_the_exact_rank_among_200_values():
    values = list(range(200, 0, -1))
    # The value at rank r is r, and ceil(p / 100 * 200) is 2p: every p has its own rank.
    assert [percentile(values, p) for p in (49, 50, 51)] == [98, 100, 102]
    assert [percentile(values, p) for p in (98, 99, 100)] == [196, 198, 200]
    assert percentile(values, 0.5) == 1


@pytest.mark.parametrize("p", [-1, 0, 100.5, 101])
def test_percentile_rejects_p_outside_0_to_100(p):
    with pytest.raises(ValueError):
        percentile([1, 2, 3], p)


def test_prompts_file_has_30_fictitious_prompts_of_three_sizes_sharing_a_system_prompt():
    lines = PROMPTS_FILE.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 30
    rows = [json.loads(line) for line in lines]
    assert len({r["id"] for r in rows}) == 30
    sizes = defaultdict(list)
    for r in rows:
        sizes[r["size"]].append(len(r["prompt"].split()))
    assert {k: len(v) for k, v in sizes.items()} == {"short": 10, "medium": 10, "long": 10}
    assert max(sizes["short"]) < min(sizes["medium"])
    assert max(sizes["medium"]) < min(sizes["long"])
    system_prompts = {r["system_prompt"] for r in rows}
    assert len(system_prompts) == 1 and system_prompts.pop()
    assert load_prompts(PROMPTS_FILE) and len(load_prompts(PROMPTS_FILE)) == 30
    # Fictitious only: no email addresses, links or phone numbers.
    text = PROMPTS_FILE.read_text(encoding="utf-8")
    assert not re.search(r"[\w.+-]+@[\w-]+\.\w+", text)
    assert not re.search(r"https?://|www\.", text)
    assert not re.search(r"\+?\d[\d\s()-]{8,}\d", text)


def test_run_sweep_rejects_bad_arguments():
    async def call(**overrides):
        clock = VirtualClock(start=START)
        args = {
            "target": ScriptedTarget(clock, []),
            "prompts": small_prompts(),
            "concurrencies": [1],
            "requests_per_level": 1,
            "clock": clock,
            "rng": random.Random(0),
        }
        args.update(overrides)
        return await run_sweep(**args)

    for overrides in (
        {"prompts": []},
        {"requests_per_level": 0},
        {"concurrencies": [0]},
        {"max_retries": -1},
    ):
        with pytest.raises(ValueError):
            asyncio.run(call(**overrides))


class GapsTarget:
    """Streams tokens at fixed gaps from the attempt start, with a chosen status."""

    name = "gaps"

    def __init__(self, clock, gaps, status="ok"):
        self.clock = clock
        self.gaps = gaps
        self.status = status
        self.prompt_ids = []

    async def run(self, request):
        events = []
        for gap in self.gaps:
            await self.clock.sleep(gap)
            events.append(TimedEvent("token", self.clock.now()))
        events += [TimedEvent("usage", self.clock.now()), TimedEvent("done", self.clock.now())]
        return TargetResult(events, self.status)


def gaps_level(gaps, status="ok", prompts=None, requests_per_level=1):
    async def main():
        clock = VirtualClock(start=START)
        result = await run_sweep(
            GapsTarget(clock, gaps, status),
            prompts or small_prompts(n=1),
            [1],
            requests_per_level,
            clock,
            random.Random(0),
        )
        return result["levels"][0]

    return asyncio.run(main())


def test_ttft_and_tpot_match_a_hand_computed_uneven_stream():
    # Tokens at +0.5, +0.6 and +0.7 s: TTFT 0.5 s, TPOT (0.7 - 0.5) / 2 = 0.1 s.
    level = gaps_level([0.5, 0.1, 0.1])

    assert level["ttft_p50_s"] == pytest.approx(0.5)
    assert level["tpot_p50_s"] == pytest.approx(0.1)
    # 3 tokens over the 0.7 s the level took.
    assert level["output_tokens_per_s"] == pytest.approx(3 / 0.7)


def test_level_percentiles_are_the_exact_p50_and_p99_ranks():
    n = 200

    class RankedTarget:
        """Request i has TTFT i + 1 ms and TPOT n - i ms, so each rank is its own value."""

        name = "ranked"

        def __init__(self, clock):
            self.clock = clock
            self.sent = 0

        async def run(self, request):
            i = self.sent
            self.sent += 1
            events = []
            for gap_ms in (i + 1, n - i, n - i):
                await self.clock.sleep(gap_ms / 1000)
                events.append(TimedEvent("token", self.clock.now()))
            events += [TimedEvent("usage", self.clock.now()), TimedEvent("done", self.clock.now())]
            return TargetResult(events, "ok")

    async def main():
        # Start at 0 so float rounding stays far below the 1 ms between ranks.
        clock = VirtualClock(start=0.0)
        return await run_sweep(
            RankedTarget(clock), small_prompts(n=1), [1], n, clock, random.Random(0)
        )

    level = asyncio.run(main())["levels"][0]

    # TTFT and TPOT are both 1..200 ms: rank 100 is 100 ms and rank 198 is 198 ms.
    # p49, p51, p98 and p100 would be 98, 102, 196 and 200 ms.
    for metric in ("ttft", "tpot"):
        assert level[f"{metric}_p50_s"] == pytest.approx(0.100)
        assert level[f"{metric}_p99_s"] == pytest.approx(0.198)


def test_tpot_of_exactly_two_tokens_is_the_gap_between_them():
    level = gaps_level([0.5, 0.2])

    assert level["tpot_p50_s"] == pytest.approx(0.2)


def test_an_ok_stream_with_no_tokens_has_no_ttft_and_counts_zero_tokens():
    async def main():
        clock = VirtualClock(start=START)

        class Empty(GapsTarget):
            async def run(self, request):
                await self.clock.sleep(1.0)
                return await super().run(request)

        result = await run_sweep(
            Empty(clock, []), small_prompts(n=1), [1], 1, clock, random.Random(0)
        )
        return result["levels"][0]

    level = asyncio.run(main())
    [request] = level["requests"]

    assert request["status"] == "ok"
    assert (request["ttft_s"], request["tpot_s"], request["output_tokens"]) == (None, None, 0)
    assert level["output_tokens_per_s"] == 0


def test_a_level_that_takes_no_time_has_no_throughput():
    level = gaps_level([0.0, 0.0])

    assert level["elapsed_s"] == 0
    assert level["output_tokens_per_s"] is None


def test_output_tokens_per_second_counts_tokens_not_requests():
    level = gaps_level([0.1] * 5, requests_per_level=2)

    # 2 sequential requests of 5 tokens each, 0.5 s apiece.
    assert level["output_tokens_per_s"] == pytest.approx(10 / 1.0)


def test_failed_requests_are_left_out_of_latency_and_throughput():
    level = gaps_level([5.0, 1.0], status="error")

    assert level["statuses"]["error"] == 1
    assert level["ttft_p50_s"] is None
    assert level["ttft_p99_s"] is None
    assert level["tpot_p99_s"] is None
    assert level["output_tokens_per_s"] == 0


def test_request_i_uses_prompt_i_mod_len():
    prompts = small_prompts(n=3)
    level = gaps_level([0.1], prompts=prompts, requests_per_level=7)

    assert [r["prompt_id"] for r in level["requests"]] == ["p0", "p1", "p2", "p0", "p1", "p2", "p0"]


def test_backend_target_reports_a_stream_without_done_as_error():
    class NoDone:
        name = "no-done"

        async def stream(self, request):
            yield StreamEvent(kind="token", text=" a")
            yield StreamEvent(kind="usage", prompt_tokens=1, output_tokens=1)

    async def main():
        clock = VirtualClock(start=START)
        request = GenerateRequest(request_id="r1", prompt="hi", max_tokens=1, prompt_tokens=1)
        return await BackendTarget(NoDone(), clock).run(request)

    result = asyncio.run(main())

    assert result.status == "error"
    assert [e.kind for e in result.events] == ["token", "usage"]


def test_parse_prompts_rejects_an_unknown_size():
    line = json.dumps(
        {"id": "x1", "size": "huge", "system_prompt": "s", "prompt": "p", "max_tokens": 4}
    )

    with pytest.raises(ValueError, match="unknown size"):
        parse_prompts([line])


# run_request


class EventsTarget:
    """Answers each attempt with the next scripted result, after its scripted delays."""

    name = "events"

    def __init__(self, clock, *attempts):
        self.clock = clock
        self.attempts = list(attempts)

    async def run(self, request):
        delays, status, retry_after_s, counts = self.attempts.pop(0)
        events = []
        for delay in delays:
            await self.clock.sleep(delay)
            events.append(TimedEvent("token", self.clock.now()))
        return TargetResult(events, status, retry_after_s, *counts)


def one_request(*attempts, load_start=None, wait=0.0):
    clock = VirtualClock(start=START)

    async def run():
        await clock.sleep(wait)
        return await run_request(
            EventsTarget(clock, *attempts),
            GenerateRequest("r", "hi", 8, 1),
            clock,
            random.Random(0),
            index=7,
            prompt_id="p",
            load_start=load_start,
        )

    return asyncio.run(run())


def test_the_backend_s_token_count_wins_over_the_number_of_events():
    # 3 events that carried 9 tokens: 8 of them in the 2 s after the first event.
    record = one_request(([1.0, 0.5, 1.5], "ok", None, (6, 9)))
    assert (record.prompt_tokens, record.output_tokens) == (6, 9)
    assert record.tpot_s == 2.0 / 8
    assert record.max_gap_s == 1.5


def test_events_are_counted_when_the_backend_gives_no_count():
    record = one_request(([1.0, 0.5, 1.5], "ok", None, (None, None)))
    assert (record.prompt_tokens, record.output_tokens) == (None, 3)
    assert record.tpot_s == 1.0


def test_a_single_event_has_no_gap_and_no_tpot():
    record = one_request(([1.0], "ok", None, (6, 4)))
    assert record.ttft_s == 1.0
    assert record.tpot_s is None
    assert record.max_gap_s is None
    # Two events that the backend counts as one token.
    assert one_request(([1.0, 0.5], "ok", None, (6, 1))).tpot_s is None


def test_a_record_is_saved_with_every_field():
    record = one_request(([1.0, 0.5, 1.5], "ok", None, (6, 9)))
    assert record.to_dict() == {
        field.name: getattr(record, field.name) for field in dataclasses.fields(record)
    }


def test_first_token_s_includes_rejected_attempts_and_backoff():
    rejected = ([], "503", 3.0, (None, None))
    record = one_request(rejected, ([0.5, 1.0], "ok", None, (6, 2)), load_start=START, wait=2.0)
    assert record.retries == 1
    assert record.ttft_s == 0.5
    assert record.first_token_s == 3.5
    assert record.end_s == 4.5
    assert record.started_s == 2.0


def test_a_request_that_never_got_a_token_has_no_first_token_time():
    record = one_request(*[([], "503", 1.0, (None, None))] * 4)
    assert record.status == "503"
    assert record.retries == 3
    assert record.first_token_s is None
    assert record.end_s == 3.0
    assert record.output_tokens == 0
    assert record.started_s == 0.0


def test_backend_target_passes_on_the_usage_counts():
    clock = VirtualClock(start=START)

    class Backend:
        name = "stub"

        async def stream(self, request):
            yield StreamEvent(kind="token", text="ab")
            yield StreamEvent(kind="usage", prompt_tokens=11, output_tokens=2)
            yield StreamEvent(kind="done", finish_reason="stop")

    result = asyncio.run(BackendTarget(Backend(), clock).run(GenerateRequest("r", "hi", 4, 1)))
    assert (result.status, result.prompt_tokens, result.output_tokens) == ("ok", 11, 2)
