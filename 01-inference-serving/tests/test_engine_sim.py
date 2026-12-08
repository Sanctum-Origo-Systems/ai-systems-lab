import ast
from pathlib import Path

import lab_serving.sim.engine as engine_module
import pytest
from lab_serving.sim.engine import EngineSim, SimConfig, SimSnapshot, StepResult, kv_bytes_per_token


def _config(total_blocks: int, block_size: int = 4, max_num_seqs: int = 256) -> SimConfig:
    return SimConfig(
        kv_bytes_per_token=1,
        kv_budget_bytes=total_blocks * block_size,
        block_size=block_size,
        max_num_seqs=max_num_seqs,
    )


def _run_to_completion(sim: EngineSim, max_steps: int = 1000) -> list[StepResult]:
    results = []
    for _ in range(max_steps):
        snap = sim.snapshot()
        if snap.running == 0 and snap.waiting == 0:
            return results
        results.append(sim.step())
    raise AssertionError("simulation did not drain")


def test_kv_bytes_per_token_counts_key_and_value_per_layer_and_head():
    assert kv_bytes_per_token(32, 8, 128) == 131072
    assert kv_bytes_per_token(28, 4, 128) == 57344
    assert kv_bytes_per_token(2, 3, 5, dtype_bytes=4) == 2 * 2 * 3 * 5 * 4


def test_total_blocks_is_budget_floor_divided_by_block_bytes():
    config = SimConfig(kv_bytes_per_token=131072, kv_budget_bytes=10 * 2**30)
    assert config.block_size == 16
    assert config.max_num_seqs == 256
    assert config.total_blocks == (10 * 2**30) // (131072 * 16)
    assert SimConfig(kv_bytes_per_token=3, kv_budget_bytes=100, block_size=4).total_blocks == 8
    assert SimConfig(kv_bytes_per_token=3, kv_budget_bytes=11, block_size=4).total_blocks == 0


def test_add_rejects_prompt_larger_than_the_whole_cache():
    sim = EngineSim(_config(total_blocks=4))
    with pytest.raises(ValueError):
        sim.add("big", prompt_tokens=17, max_tokens=1)
    assert sim.snapshot().waiting == 0


def test_add_rejects_prompt_plus_max_tokens_larger_than_the_whole_cache():
    sim = EngineSim(_config(total_blocks=4))
    with pytest.raises(ValueError):
        sim.add("fits-prompt", prompt_tokens=10, max_tokens=7)
    with pytest.raises(ValueError):
        sim.add("fills-budget", prompt_tokens=16, max_tokens=1)
    assert sim.snapshot().waiting == 0


def test_add_accepts_sequence_that_exactly_fills_the_cache_and_it_finishes_alone():
    sim = EngineSim(_config(total_blocks=4))
    sim.add("exact", prompt_tokens=10, max_tokens=6)
    results = _run_to_completion(sim)
    assert [r.emitted for r in results] == [{"exact": i} for i in range(6)]
    assert results[-1].finished == ["exact"]
    assert all(r.preempted == [] for r in results)
    assert results[0].prefill_tokens == 10
    assert sim.snapshot() == SimSnapshot(0, 0, 0, 4, 0)


def test_finished_slot_is_refilled_on_the_next_step():
    sim = EngineSim(_config(total_blocks=100, max_num_seqs=2))
    sim.add("a", prompt_tokens=5, max_tokens=1)
    sim.add("b", prompt_tokens=5, max_tokens=3)
    sim.add("c", prompt_tokens=7, max_tokens=2)

    first = sim.step()
    assert first.prefill_tokens == 10
    assert first.emitted == {"a": 0, "b": 0}
    assert first.finished == ["a"]
    assert sim.snapshot().running == 1
    assert sim.snapshot().waiting == 1

    second = sim.step()
    assert second.prefill_tokens == 7
    assert second.emitted == {"b": 1, "c": 0}
    assert sim.snapshot().running == 2
    assert sim.snapshot().waiting == 0


def test_running_never_exceeds_max_num_seqs_while_waiting_grows():
    sim = EngineSim(_config(total_blocks=1000, max_num_seqs=3))
    waiting_seen = []
    for i in range(10):
        sim.add(f"s{i}", prompt_tokens=4, max_tokens=50)
        sim.step()
        snap = sim.snapshot()
        assert snap.running <= 3
        waiting_seen.append(snap.waiting)
    assert sim.snapshot().running == 3
    assert waiting_seen == [0, 0, 0, 1, 2, 3, 4, 5, 6, 7]
    for result in _run_to_completion(sim):
        assert len(result.emitted) <= 3
        assert sim.snapshot().running <= 3


def test_admission_is_fifo_and_a_large_head_blocks_smaller_sequences():
    sim = EngineSim(_config(total_blocks=4))
    sim.add("first", prompt_tokens=8, max_tokens=4)  # 3 blocks once admitted
    sim.add("large", prompt_tokens=8, max_tokens=4)  # needs 3, only 1 free
    sim.add("small", prompt_tokens=1, max_tokens=1)  # needs 1, would fit

    result = sim.step()
    assert result.emitted == {"first": 0}
    assert result.prefill_tokens == 8
    snap = sim.snapshot()
    assert (snap.running, snap.waiting, snap.used_blocks) == (1, 2, 3)

    for _ in range(3):
        result = sim.step()
        assert "small" not in result.emitted
    assert result.finished == ["first"]

    result = sim.step()  # the head is admitted first, then small fits behind it
    assert list(result.emitted) == ["large", "small"]
    assert result.prefill_tokens == 8 + 1
    assert sim.snapshot().waiting == 0


def test_kv_pressure_preempts_most_recent_first_and_every_sequence_finishes():
    sim = EngineSim(_config(total_blocks=4))
    for name in ["a", "b", "c", "d"]:
        sim.add(name, prompt_tokens=3, max_tokens=5)  # 1 block to start, 2 to finish

    first = sim.step()
    assert first.prefill_tokens == 12
    assert first.emitted == {"a": 0, "b": 0, "c": 0, "d": 0}
    assert first.preempted == []
    assert sim.snapshot().used_blocks == 4

    second = sim.step()
    assert second.preempted == ["d", "c"]
    assert second.emitted == {"a": 1, "b": 1}
    snap = sim.snapshot()
    assert (snap.running, snap.waiting, snap.used_blocks) == (2, 2, 4)
    assert snap.num_preemptions_total == 2

    results = [first, second, *_run_to_completion(sim)]
    total_preempted = sum(len(r.preempted) for r in results)
    assert sim.snapshot().num_preemptions_total == total_preempted

    finished = [seq for r in results for seq in r.finished]
    assert sorted(finished) == ["a", "b", "c", "d"]

    # Each sequence emits tokens 0..4 exactly once and never in a step where it was preempted.
    for name in ["a", "b", "c", "d"]:
        indexes = [r.emitted[name] for r in results if name in r.emitted]
        assert indexes == [0, 1, 2, 3, 4]
    for r in results:
        assert not set(r.preempted) & set(r.emitted)

    # c and d wait (each needs 2 blocks to resume) until a and b finish, then resume from
    # their kept generated count, recomputing prompt plus that 1 token as prefill.
    assert results[4].finished == ["a", "b"]
    assert results[5].prefill_tokens == 2 * (3 + 1)
    assert results[5].emitted == {"c": 1, "d": 1}
    assert total_preempted == 2
    assert sim.snapshot() == SimSnapshot(0, 0, 0, 4, 2)


def test_running_sequence_preempts_itself_when_it_is_the_most_recent():
    sim = EngineSim(_config(total_blocks=2))
    sim.add("old", prompt_tokens=1, max_tokens=3)  # 1 block throughout
    sim.add("new", prompt_tokens=3, max_tokens=5)  # 1 block to start, 2 to finish

    first = sim.step()
    assert first.emitted == {"old": 0, "new": 0}
    assert sim.snapshot().used_blocks == 2

    second = sim.step()  # new needs a 2nd block, none is free, and new is the most recent
    assert second.preempted == ["new"]
    assert second.emitted == {"old": 1}
    snap = sim.snapshot()
    assert (snap.running, snap.waiting, snap.used_blocks) == (1, 1, 1)

    third = sim.step()  # new needs 2 blocks to resume, only 1 free
    assert third.emitted == {"old": 2}
    assert third.finished == ["old"]

    fourth = sim.step()
    assert fourth.prefill_tokens == 3 + 1
    assert fourth.emitted == {"new": 1}
    assert sim.snapshot().used_blocks == 2


def test_abort_running_frees_its_blocks_immediately():
    sim = EngineSim(_config(total_blocks=10))
    sim.add("a", prompt_tokens=7, max_tokens=10)  # ceil(8/4) = 2 blocks
    sim.add("b", prompt_tokens=11, max_tokens=10)  # ceil(12/4) = 3 blocks
    sim.step()
    assert sim.snapshot().used_blocks == 5

    sim.abort("b")
    snap = sim.snapshot()
    assert (snap.running, snap.used_blocks) == (1, 2)
    assert "b" not in sim.step().emitted


def test_abort_waiting_removes_it_from_the_queue():
    sim = EngineSim(_config(total_blocks=10, max_num_seqs=1))
    sim.add("a", prompt_tokens=1, max_tokens=5)
    sim.add("b", prompt_tokens=1, max_tokens=5)
    sim.add("c", prompt_tokens=1, max_tokens=5)
    sim.step()
    assert sim.snapshot().waiting == 2

    sim.abort("b")
    assert sim.snapshot().waiting == 1
    results = _run_to_completion(sim)
    assert [seq for r in results for seq in r.finished] == ["a", "c"]
    assert all("b" not in r.emitted for r in results)


def test_abort_unknown_id_is_ignored():
    sim = EngineSim(_config(total_blocks=10))
    sim.add("a", prompt_tokens=1, max_tokens=2)
    sim.step()
    before = sim.snapshot()
    sim.abort("nope")
    assert sim.snapshot() == before


def test_aborted_id_can_be_added_again_but_duplicates_are_rejected():
    sim = EngineSim(_config(total_blocks=10))
    sim.add("a", prompt_tokens=1, max_tokens=2)
    with pytest.raises(ValueError):
        sim.add("a", prompt_tokens=1, max_tokens=2)
    sim.abort("a")
    sim.add("a", prompt_tokens=1, max_tokens=2)
    assert sim.snapshot().waiting == 1


def _scripted_run() -> list[StepResult]:
    sim = EngineSim(_config(total_blocks=12, block_size=4, max_num_seqs=4))
    for i in range(8):
        sim.add(f"s{i}", prompt_tokens=3 + (i * 5) % 11, max_tokens=4 + (i * 7) % 9)
    results = [sim.step(), sim.step()]
    sim.abort("s5")
    sim.add("late", prompt_tokens=6, max_tokens=6)
    results.extend(_run_to_completion(sim))
    return results


def test_identical_runs_produce_identical_step_results():
    first = _scripted_run()
    second = _scripted_run()
    assert first == second
    assert any(r.preempted for r in first)


def test_engine_imports_no_time_random_or_asyncio():
    tree = ast.parse(Path(engine_module.__file__).read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert not imported & {"time", "random", "asyncio"}


def test_preempted_sequence_goes_to_the_front_of_waiting_ahead_of_older_waiters():
    sim = EngineSim(_config(total_blocks=3, max_num_seqs=2))
    sim.add("a", prompt_tokens=3, max_tokens=5)  # 1 block to start, 2 to finish
    sim.add("b", prompt_tokens=3, max_tokens=5)
    sim.add("e", prompt_tokens=1, max_tokens=1)  # waits: the batch is full

    assert sim.step().emitted == {"a": 0, "b": 0}

    second = sim.step()  # a takes the last free block, b finds none and preempts itself
    assert second.preempted == ["b"]
    assert second.emitted == {"a": 1}

    # b is now the head of waiting, ahead of e. It needs 2 blocks and only 1 is free,
    # so FIFO admission stops there and e, which would fit, stays behind it.
    third = sim.step()
    assert third.emitted == {"a": 2}
    assert sim.snapshot().waiting == 2

    results = [third, *_run_to_completion(sim)]
    resumed = next(r for r in results if "b" in r.emitted)
    assert list(resumed.emitted) == ["b", "e"]
    assert resumed.emitted == {"b": 1, "e": 0}
