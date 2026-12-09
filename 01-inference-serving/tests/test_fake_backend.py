import asyncio
from itertools import pairwise

import pytest
from lab_serving.backends.base import (
    BackendError,
    GenerateRequest,
    InferenceBackend,
    check_stream_contract,
)
from lab_serving.backends.fake import FakeBackend
from lab_serving.backends.vllm_metrics import parse_engine_metrics
from lab_serving.clock import VirtualClock
from lab_serving.sim.engine import SimConfig
from lab_serving.sim.metrics import render_vllm_metrics

START = 0.0
STEP = 0.01

# 1 byte per token and 16-token blocks: kv_budget_bytes is the cache size in tokens.
ROOMY = SimConfig(kv_bytes_per_token=1, kv_budget_bytes=16 * 1024, block_size=16)


def req(request_id, max_tokens=5, prompt_tokens=4):
    return GenerateRequest(
        request_id=request_id, prompt="hello", max_tokens=max_tokens, prompt_tokens=prompt_tokens
    )


def make(config=ROOMY, **kwargs):
    clock = VirtualClock(start=START)
    return FakeBackend(config, clock, **kwargs), clock


async def collect(backend, clock, request, log, on_token=None):
    """Consume a stream, appending (request_id, time, event) to log."""
    events = []
    async for event in backend.stream(request):
        events.append(event)
        log.append((request.request_id, clock.now(), event))
        if event.kind == "token" and on_token is not None:
            await on_token()
    return events


def token_times(log, request_id):
    return [t for rid, t, e in log if rid == request_id and e.kind == "token"]


def test_single_request_follows_the_stream_contract_and_first_token_takes_one_step():
    async def main():
        backend, clock = make()
        log = []
        events = await collect(backend, clock, req("r1", max_tokens=5, prompt_tokens=7), log)
        return events, log

    events, log = asyncio.run(main())
    check_stream_contract(events)
    tokens = [e for e in events if e.kind == "token"]
    assert [e.text for e in tokens] == [" tok0", " tok1", " tok2", " tok3", " tok4"]
    assert events[-2].kind == "usage"
    assert events[-2].prompt_tokens == 7
    assert events[-2].output_tokens == 5
    assert events[-1].kind == "done"
    assert events[-1].finish_reason == "length"
    times = token_times(log, "r1")
    assert times[0] == pytest.approx(START + STEP)
    assert times == pytest.approx([START + STEP * n for n in range(1, 6)])


def _three_way_run():
    async def main():
        backend, clock = make(prefill_seconds_per_token=0.001)
        log = []
        await asyncio.gather(
            collect(backend, clock, req("a", max_tokens=4, prompt_tokens=10), log),
            collect(backend, clock, req("b", max_tokens=6, prompt_tokens=3), log),
            collect(backend, clock, req("c", max_tokens=2, prompt_tokens=50), log),
        )
        return log

    return asyncio.run(main())


def test_two_runs_under_virtual_clock_are_identical():
    first = _three_way_run()
    second = _three_way_run()
    assert len(first) == 4 + 6 + 2 + 3 * 2
    assert first == second


def test_full_batch_queues_the_third_request():
    config = SimConfig(kv_bytes_per_token=1, kv_budget_bytes=16 * 1024, max_num_seqs=2)

    async def main():
        backend, clock = make(config)
        log = []
        waiting_seen = []

        async def record():
            waiting_seen.append((await backend.engine_metrics()).num_requests_waiting)

        results = await asyncio.gather(
            *(
                collect(backend, clock, req(rid, max_tokens=3), log, on_token=record)
                for rid in ("r1", "r2", "r3")
            )
        )
        return results, log, waiting_seen

    results, log, waiting_seen = asyncio.run(main())
    for events in results:
        check_stream_contract(events)
    assert 1 in waiting_seen
    first = {rid: token_times(log, rid)[0] for rid in ("r1", "r2", "r3")}
    assert first["r3"] > first["r1"]
    assert first["r3"] > first["r2"]


def test_closing_a_stream_early_aborts_it_and_frees_its_blocks():
    async def main():
        backend, clock = make()
        a = backend.stream(req("a", max_tokens=10))
        b = backend.stream(req("b", max_tokens=10))
        for _ in range(2):
            assert (await anext(a)).kind == "token"
            assert (await anext(b)).kind == "token"
        before_metrics = await backend.engine_metrics()
        before_blocks = backend.sim.snapshot().used_blocks
        await a.aclose()
        after_metrics = await backend.engine_metrics()
        after_blocks = backend.sim.snapshot().used_blocks
        rest = [event async for event in b]
        return before_metrics, before_blocks, after_metrics, after_blocks, rest

    before, before_blocks, after, after_blocks, rest = asyncio.run(main())
    # Each sequence holds at most 4 + 10 tokens, which fits in one 16-token block.
    assert before.num_requests_running == 2
    assert before_blocks == 2
    assert after.num_requests_running == 1
    assert after_blocks == 1
    assert [e.kind for e in rest] == ["token"] * 8 + ["usage", "done"]


def test_cancelling_the_consumer_task_aborts_the_sequence():
    async def main():
        backend, clock = make()
        aborted = []
        real_abort = backend.sim.abort

        def spy(seq_id):
            aborted.append(seq_id)
            real_abort(seq_id)

        backend.sim.abort = spy
        got_two = asyncio.Event()
        seen = []

        async def consume():
            async for event in backend.stream(req("victim", max_tokens=100)):
                seen.append(event)
                if len(seen) == 2:
                    got_two.set()

        task = asyncio.create_task(consume())
        await got_two.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return aborted, backend.sim.snapshot()

    aborted, snapshot = asyncio.run(main())
    assert aborted == ["victim"]
    assert snapshot.running == 0
    assert snapshot.waiting == 0
    assert snapshot.used_blocks == 0


def test_finished_streams_do_not_abort():
    async def main():
        backend, clock = make()
        aborted = []
        backend.sim.abort = aborted.append
        await collect(backend, clock, req("r1", max_tokens=3), [])
        return aborted

    assert asyncio.run(main()) == []


def test_tiny_kv_budget_preempts_and_every_stream_still_completes():
    # 4 blocks of 4 tokens. Each request needs 3 blocks alone, so two cannot grow together.
    tiny = SimConfig(kv_bytes_per_token=1, kv_budget_bytes=16, block_size=4)

    async def main():
        backend, clock = make(tiny)
        results = await asyncio.gather(
            *(
                collect(backend, clock, req(rid, max_tokens=8, prompt_tokens=4), [])
                for rid in ("r1", "r2", "r3")
            )
        )
        return results, await backend.engine_metrics()

    results, metrics = asyncio.run(main())
    assert metrics.num_preemptions > 0
    for events in results:
        check_stream_contract(events)
        assert [e.text for e in events if e.kind == "token"] == [f" tok{n}" for n in range(8)]
        assert events[-1].kind == "done"


def test_long_prompt_joining_slows_running_streams():
    prefill = 0.001

    async def main():
        backend, clock = make(prefill_seconds_per_token=prefill)
        log = []
        joined = []

        async def join_after_third_token():
            if len(token_times(log, "short")) == 3:
                joined.append(
                    asyncio.create_task(
                        collect(backend, clock, req("long", max_tokens=2, prompt_tokens=500), log)
                    )
                )

        await collect(
            backend,
            clock,
            req("short", max_tokens=8, prompt_tokens=0),
            log,
            on_token=join_after_third_token,
        )
        await joined[0]
        return log

    log = asyncio.run(main())
    times = token_times(log, "short")
    gaps = [b - a for a, b in pairwise(times)]
    assert gaps[0] == pytest.approx(STEP)
    assert max(gaps) == pytest.approx(STEP + 500 * prefill)
    assert gaps[-1] == pytest.approx(STEP)


def test_identity_capabilities_health_and_metrics_text():
    async def main():
        backend, clock = make(max_context_tokens=4096)
        stream = backend.stream(req("r1", max_tokens=10))
        await anext(stream)
        text = await backend.metrics_text()
        expected = render_vllm_metrics(backend.sim.snapshot())
        metrics = await backend.engine_metrics()
        healthy = await backend.health()
        await stream.aclose()
        return backend, text, expected, metrics, healthy

    backend, text, expected, metrics, healthy = asyncio.run(main())
    backend_as_protocol: InferenceBackend = backend
    assert backend_as_protocol.name == "fake"
    assert backend.capabilities.engine_metrics is True
    assert backend.capabilities.prefix_caching is False
    assert backend.capabilities.max_context_tokens == 4096
    assert healthy is True
    assert text == expected
    assert parse_engine_metrics(text) == metrics
    assert metrics.num_requests_running == 1


def test_request_the_cache_cannot_hold_raises_backend_error():
    tiny = SimConfig(kv_bytes_per_token=1, kv_budget_bytes=16, block_size=4)

    async def main():
        backend, _ = make(tiny)
        with pytest.raises(BackendError):
            await anext(backend.stream(req("huge", max_tokens=100)))

    asyncio.run(main())
