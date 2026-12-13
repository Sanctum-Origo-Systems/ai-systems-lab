"""Holds admitted requests until a dispatch slot is free, and grants slots in fair order.

Admission decides how much work is accepted. The Dispatcher limits how many accepted
requests run on the backend at once, and FairScheduler picks which waiting request gets
the next free slot. A slot is never left free while a request waits.

The dispatcher has no clock, no I/O and no logging. A request that expires or whose
client leaves is cancelled while it waits in acquire, and gives up its place. It can
be cancelled at three moments, and none of them loses a slot:

1. Still queued: it leaves the queue.
2. Granted a slot, but its task hasn't resumed yet: the slot goes to the next request.
3. Cancelled, but its task hasn't cleaned up yet when a slot frees: it is skipped.

It isn't thread-safe. Every call must come from one event loop.
"""

import asyncio

from lab_serving.admission.estimate import estimate_tokens
from lab_serving.admission.fairness import FairScheduler
from lab_serving.backends.base import GenerateRequest


class Slot:
    """The right to run one request on the backend, until it is released."""


class Dispatcher:
    def __init__(self, scheduler: FairScheduler, slots: int) -> None:
        if slots < 1:
            raise ValueError("slots must be at least 1")
        self._scheduler = scheduler
        self._slots = slots
        self._held: set[Slot] = set()

    @property
    def free_slots(self) -> int:
        return self._slots - len(self._held)

    @property
    def waiting(self) -> int:
        """Requests queued without a slot."""
        return len(self._scheduler)

    async def acquire(self, request: GenerateRequest) -> Slot:
        """Wait for a slot. Returns without suspending if one is free."""
        # The future is queued, not the request: the scheduler tracks items by identity,
        # and the same request object may wait twice.
        waiter: asyncio.Future[Slot] = asyncio.get_running_loop().create_future()
        self._scheduler.enqueue(waiter, request.caller, request.priority, estimate_tokens(request))
        self._grant()
        try:
            return await waiter
        except asyncio.CancelledError:
            if waiter.cancelled():
                self._scheduler.remove(waiter)  # Does nothing if _grant already skipped it.
            else:
                self.release(waiter.result())
            raise

    def release(self, slot: Slot) -> None:
        """Free a slot and grant it to the next request. Raises ValueError if it isn't held."""
        if slot not in self._held:
            raise ValueError("release() of a slot that is not held")
        self._held.remove(slot)
        self._grant()

    def _grant(self) -> None:
        while self.free_slots and (waiter := self._scheduler.next()) is not None:
            if waiter.cancelled():
                continue
            slot = Slot()
            self._held.add(slot)
            waiter.set_result(slot)
