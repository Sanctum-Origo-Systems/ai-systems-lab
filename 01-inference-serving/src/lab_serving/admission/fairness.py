"""Picks which admitted request runs next: strict priority, then deficit round robin.

Admission decides how much work is accepted. FairScheduler decides whose accepted
work goes first, so a caller with many queued requests can't starve a light caller,
and batch work can't delay interactive work.

Priority is strict: next() serves "interactive" until it is empty, and "batch" only
fills the slack. Within one priority, callers take turns by deficit round robin
(DRR). Each time a caller's turn comes up, quantum_tokens is added to its deficit,
and it sends head items while the deficit covers their cost_tokens, paying the cost
from the deficit. When the head no longer fits, the turn passes to the next caller
and the unspent deficit carries over, so an item larger than the quantum still runs
after enough turns. When a caller's queue empties its deficit resets to 0: idle
share is not banked, so a caller that returns after a pause starts level with a
fresh caller.

Items are tracked by identity, not equality, so two equal requests are two entries.
The scheduler is pure Python with no I/O, no clock and no locking. The caller
serializes access.
"""

from collections import deque
from dataclasses import dataclass, field
from typing import Any

PRIORITIES = ("interactive", "batch")


# eq=False: entries compare by identity, so deque.remove never picks an equal twin.
@dataclass(eq=False)
class _Entry:
    item: Any
    caller: str
    priority: str
    cost_tokens: int


@dataclass
class _Tier:
    """DRR state for one priority level."""

    queues: dict[str, deque[_Entry]] = field(default_factory=dict)
    deficits: dict[str, int] = field(default_factory=dict)
    # Callers with queued items, in turn order. active[0] holds the current turn.
    active: deque[str] = field(default_factory=deque)
    # Whether active[0] has already received its quantum for the current turn.
    granted: bool = False
    size: int = 0


class FairScheduler:
    def __init__(self, quantum_tokens: int = 512) -> None:
        if quantum_tokens <= 0:
            raise ValueError("quantum_tokens must be positive")
        self.quantum_tokens = quantum_tokens
        self._tiers = {priority: _Tier() for priority in PRIORITIES}
        self._entries: dict[int, _Entry] = {}

    def __len__(self) -> int:
        return len(self._entries)

    def enqueue(self, item: Any, caller: str, priority: str, cost_tokens: int) -> None:
        if priority not in self._tiers:
            raise ValueError(f"unknown priority {priority!r}, expected one of {PRIORITIES}")
        if cost_tokens < 0:
            raise ValueError("cost_tokens must not be negative")
        if id(item) in self._entries:
            raise ValueError("item is already queued")
        entry = _Entry(item, caller, priority, cost_tokens)
        self._entries[id(item)] = entry
        tier = self._tiers[priority]
        queue = tier.queues.get(caller)
        if queue is None:
            queue = tier.queues[caller] = deque()
            tier.deficits[caller] = 0
            tier.active.append(caller)
        queue.append(entry)
        tier.size += 1

    def next(self) -> Any | None:
        for priority in PRIORITIES:
            tier = self._tiers[priority]
            if tier.size:
                return self._pick(tier)
        return None

    def remove(self, item: Any) -> bool:
        entry = self._entries.get(id(item))
        if entry is None:
            return False
        tier = self._tiers[entry.priority]
        tier.queues[entry.caller].remove(entry)
        self._forget(tier, entry)
        return True

    def _pick(self, tier: _Tier) -> Any:
        # Terminates: every pass that doesn't serve grants a positive quantum to the
        # next caller, so some head item's cost is covered after finitely many turns.
        while True:
            caller = tier.active[0]
            if not tier.granted:
                tier.deficits[caller] += self.quantum_tokens
                tier.granted = True
            queue = tier.queues[caller]
            head = queue[0]
            if head.cost_tokens <= tier.deficits[caller]:
                tier.deficits[caller] -= head.cost_tokens
                queue.popleft()
                self._forget(tier, head)
                return head.item
            tier.active.rotate(-1)
            tier.granted = False

    def _forget(self, tier: _Tier, entry: _Entry) -> None:
        del self._entries[id(entry.item)]
        tier.size -= 1
        if tier.queues[entry.caller]:
            return
        # Queue empty: drop the caller so its unspent deficit is not banked.
        if tier.active[0] == entry.caller:
            tier.granted = False
        tier.active.remove(entry.caller)
        del tier.queues[entry.caller]
        del tier.deficits[entry.caller]
