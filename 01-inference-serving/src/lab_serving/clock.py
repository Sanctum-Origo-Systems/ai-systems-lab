"""Injectable time source for async code, plus a virtual clock for tests.

Code that reads the time or waits takes a Clock instead of calling time.time and
asyncio.sleep directly. Production passes SystemClock. Tests pass VirtualClock,
which never waits in real time: a sleep only moves the virtual time.

VirtualClock keeps a heap of pending sleepers keyed by (deadline, start order).
A sleep fixes its deadline when it starts and parks on a future. A driver
callback on the event loop waits until the clock has seen no new sleeps or
cancellations for a few loop turns, then wakes the single earliest sleeper and
moves now() to its deadline. Waking one sleeper at a time lets the woken task
run, and sleep again, before the next deadline is chosen, so overlapping sleeps
never add up.

The trade-off: "no activity for a few turns" stands in for "every task is
blocked". A task that spends more than that many turns waiting on something
other than this clock before it sleeps can see time move first. Code under test
that waits on real I/O should not share a VirtualClock with that I/O.
"""

import asyncio
import heapq
import time
from typing import Protocol, runtime_checkable

# Loop turns with no clock activity before the driver wakes the next sleeper.
_SETTLE_TURNS = 8


@runtime_checkable
class Clock(Protocol):
    def now(self) -> float: ...

    async def sleep(self, seconds: float) -> None: ...


class SystemClock:
    """Wall-clock time from time.time, waits from asyncio.sleep."""

    def now(self) -> float:
        return time.time()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class VirtualClock:
    """A Clock whose time moves only through sleep() and advance()."""

    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self._now = float(start)
        self._sleepers: list[tuple[float, int, asyncio.Future[None]]] = []
        self._started = 0
        self._driver: asyncio.Handle | None = None
        self._quiet_turns = 0

    def now(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        """Move now() forward by exactly seconds. Due sleepers wake on later loop turns."""
        if seconds < 0:
            raise ValueError("cannot advance a clock backwards")
        self._now += seconds

    async def sleep(self, seconds: float) -> None:
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[None] = loop.create_future()
        entry = (self._now + seconds, self._started, waiter)
        self._started += 1
        heapq.heappush(self._sleepers, entry)
        self._activity(loop)
        try:
            await waiter
        except asyncio.CancelledError:
            if entry in self._sleepers:
                self._sleepers.remove(entry)
                heapq.heapify(self._sleepers)
                self._activity(loop)
            raise

    def _activity(self, loop: asyncio.AbstractEventLoop) -> None:
        self._quiet_turns = 0
        if self._driver is None:
            self._driver = loop.call_soon(self._drive, loop)

    def _drive(self, loop: asyncio.AbstractEventLoop) -> None:
        self._driver = None
        if not self._sleepers:
            return
        if self._quiet_turns < _SETTLE_TURNS:
            self._quiet_turns += 1
            self._driver = loop.call_soon(self._drive, loop)
            return
        deadline, _, waiter = heapq.heappop(self._sleepers)
        # A waiter cancelled before its task ran the cleanup is dropped without moving time.
        if not waiter.done():
            self._now = max(self._now, deadline)
            waiter.set_result(None)
        self._activity(loop)
