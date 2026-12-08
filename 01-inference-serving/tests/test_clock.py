import asyncio
import time

import pytest
from lab_serving.clock import Clock, SystemClock, VirtualClock

START = 1_700_000_000.0


async def _sleeper(clock, name, seconds, events):
    await clock.sleep(seconds)
    events.append((name, clock.now()))


def test_both_clocks_satisfy_the_protocol():
    assert isinstance(SystemClock(), Clock)
    assert isinstance(VirtualClock(), Clock)


def test_system_clock_now_comes_from_time_time(monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 123.25)
    assert SystemClock().now() == 123.25


def test_system_clock_sleep_delegates_to_asyncio_sleep(monkeypatch):
    calls = []

    async def fake_sleep(seconds):
        calls.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    asyncio.run(SystemClock().sleep(2.5))
    assert calls == [2.5]


def test_virtual_clock_starts_at_default_epoch():
    assert VirtualClock().now() == START


def test_lone_sleep_advances_by_exactly_its_duration_without_real_waiting():
    clock = VirtualClock()
    real_start = time.perf_counter()
    asyncio.run(clock.sleep(0.5))
    assert time.perf_counter() - real_start < 0.5
    assert clock.now() == START + 0.5


def test_long_virtual_sleep_does_not_wait_in_real_time():
    clock = VirtualClock(start=0.0)
    real_start = time.perf_counter()
    asyncio.run(clock.sleep(3600.0))
    assert time.perf_counter() - real_start < 1.0
    assert clock.now() == 3600.0


def test_sleep_zero_still_yields_to_other_tasks():
    clock = VirtualClock()
    order = []

    async def other():
        order.append("other")

    async def main():
        task = asyncio.create_task(other())
        await clock.sleep(0)
        order.append("after sleep")
        await task

    asyncio.run(main())
    assert order == ["other", "after sleep"]
    assert clock.now() == START


def test_advance_moves_now_by_exactly_that_amount():
    clock = VirtualClock()
    clock.advance(3.25)
    assert clock.now() == START + 3.25
    clock.advance(0.75)
    assert clock.now() == START + 4.0


def test_advance_rejects_negative_seconds():
    clock = VirtualClock()
    with pytest.raises(ValueError):
        clock.advance(-1.0)
    assert clock.now() == START


def test_overlapping_sleeps_wake_in_deadline_order_and_do_not_add_up():
    clock = VirtualClock()
    events = []

    async def main():
        await asyncio.gather(
            _sleeper(clock, "long", 2.0, events),
            _sleeper(clock, "short", 0.5, events),
        )

    asyncio.run(main())
    assert events == [("short", START + 0.5), ("long", START + 2.0)]
    assert clock.now() == START + 2.0


def test_equal_deadlines_wake_in_start_order():
    clock = VirtualClock()
    events = []

    async def main():
        await asyncio.gather(
            _sleeper(clock, "first", 1.0, events),
            _sleeper(clock, "second", 1.0, events),
            _sleeper(clock, "third", 1.0, events),
        )

    asyncio.run(main())
    assert events == [("first", START + 1.0), ("second", START + 1.0), ("third", START + 1.0)]


def test_task_sleeping_twice_wakes_both_times_before_longer_sleeper():
    clock = VirtualClock()
    events = []

    async def twice():
        await _sleeper(clock, "twice-1", 0.5, events)
        await _sleeper(clock, "twice-2", 0.5, events)

    async def main():
        await asyncio.gather(_sleeper(clock, "long", 2.0, events), twice())

    asyncio.run(main())
    assert events == [
        ("twice-1", START + 0.5),
        ("twice-2", START + 1.0),
        ("long", START + 2.0),
    ]


def test_advance_past_pending_deadline_wakes_sleeper_without_moving_now_again():
    clock = VirtualClock()
    events = []

    async def main():
        task = asyncio.create_task(_sleeper(clock, "pending", 2.0, events))
        await asyncio.sleep(0)  # let the task start its sleep
        assert events == []
        clock.advance(5.0)
        await task

    asyncio.run(main())
    assert events == [("pending", START + 5.0)]
    assert clock.now() == START + 5.0


def test_advance_wakes_due_sleepers_in_deadline_order():
    clock = VirtualClock()
    events = []

    async def main():
        tasks = [
            asyncio.create_task(_sleeper(clock, "c", 3.0, events)),
            asyncio.create_task(_sleeper(clock, "a", 1.0, events)),
            asyncio.create_task(_sleeper(clock, "b", 2.0, events)),
        ]
        await asyncio.sleep(0)
        clock.advance(10.0)
        await asyncio.gather(*tasks)

    asyncio.run(main())
    assert events == [("a", START + 10.0), ("b", START + 10.0), ("c", START + 10.0)]


def test_cancelled_sleep_does_not_move_now_or_block_later_sleepers():
    clock = VirtualClock()
    events = []

    async def main():
        short = asyncio.create_task(_sleeper(clock, "short", 0.5, events))
        long = asyncio.create_task(_sleeper(clock, "long", 2.0, events))
        await asyncio.sleep(0)  # both sleeps are pending
        short.cancel()
        with pytest.raises(asyncio.CancelledError):
            await short
        assert clock.now() == START
        await long

    asyncio.run(main())
    assert events == [("long", START + 2.0)]
    assert clock.now() == START + 2.0


def test_sleep_after_cancellation_uses_the_current_time():
    clock = VirtualClock()

    async def main():
        doomed = asyncio.create_task(clock.sleep(0.5))
        await asyncio.sleep(0)
        doomed.cancel()
        with pytest.raises(asyncio.CancelledError):
            await doomed
        await clock.sleep(1.0)

    asyncio.run(main())
    assert clock.now() == START + 1.0
