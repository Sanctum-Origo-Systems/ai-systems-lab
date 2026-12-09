from dataclasses import dataclass

import pytest
from lab_serving.admission.fairness import FairScheduler


@dataclass(frozen=True)
class Req:
    caller: str
    n: int
    cost: int = 512


def _enqueue(sched, req, priority="interactive"):
    sched.enqueue(req, req.caller, priority, req.cost)


def _drain(sched):
    out = []
    while (item := sched.next()) is not None:
        out.append(item)
    return out


def test_empty_scheduler_returns_none_and_has_length_zero():
    sched = FairScheduler()
    assert sched.next() is None
    assert len(sched) == 0


def test_len_counts_items_across_priorities_and_callers():
    sched = FairScheduler()
    _enqueue(sched, Req("a", 0))
    _enqueue(sched, Req("a", 1))
    _enqueue(sched, Req("b", 0))
    _enqueue(sched, Req("a", 2), "batch")
    _enqueue(sched, Req("c", 0), "batch")
    assert len(sched) == 5
    sched.next()
    assert len(sched) == 4
    assert len(_drain(sched)) == 4
    assert len(sched) == 0
    assert sched.next() is None


def test_light_caller_is_served_within_first_two_picks():
    sched = FairScheduler(quantum_tokens=512)
    for n in range(10):
        _enqueue(sched, Req("heavy", n))
    light = Req("light", 0)
    _enqueue(sched, light)
    first_two = [sched.next(), sched.next()]
    assert light in first_two


def test_two_backlogged_callers_split_served_tokens_evenly():
    sched = FairScheduler(quantum_tokens=512)
    # Different item sizes, so an even split of picks would not be an even split of tokens.
    for n in range(1000):
        _enqueue(sched, Req("small", n, cost=100))
        _enqueue(sched, Req("large", n, cost=300))
    served = {"small": 0, "large": 0}
    for _ in range(1000):
        item = sched.next()
        served[item.caller] += item.cost
    # Both queues are still non-empty, so both callers stayed backlogged throughout.
    assert len(sched) == 1000
    total = sum(served.values())
    for tokens in served.values():
        assert abs(tokens - total / 2) <= 0.05 * (total / 2)


def test_item_larger_than_quantum_is_served_alone():
    sched = FairScheduler(quantum_tokens=100)
    big = Req("a", 0, cost=350)
    _enqueue(sched, big)
    assert sched.next() is big
    assert sched.next() is None


def test_item_larger_than_quantum_is_not_starved_by_a_backlogged_caller():
    sched = FairScheduler(quantum_tokens=100)
    big = Req("big", 0, cost=350)
    _enqueue(sched, big)
    for n in range(50):
        _enqueue(sched, Req("small", n, cost=100))
    picks = [sched.next() for _ in range(10)]
    # The deficit grows by 100 per turn, so the 350-token item runs on the 4th turn,
    # after 3 small items from the other caller.
    assert picks.index(big) == 3


def test_batch_is_never_picked_while_interactive_work_waits():
    sched = FairScheduler(quantum_tokens=512)
    for n in range(5):
        _enqueue(sched, Req("bulk", n), "batch")
    for n in range(3):
        _enqueue(sched, Req("user-a", n), "interactive")
        _enqueue(sched, Req("user-b", n), "interactive")

    interactive_left = 6
    picks = []
    for step in range(11):
        item = sched.next()
        picks.append(item)
        if item.caller == "bulk":
            assert interactive_left == 0
        else:
            interactive_left -= 1
        # Interactive work that arrives while batch is queued jumps ahead of it.
        if step == 7:
            _enqueue(sched, Req("user-c", 0), "interactive")
            interactive_left += 1
    callers = [item.caller for item in picks]
    assert callers[:6].count("bulk") == 0
    assert callers[6:8] == ["bulk", "bulk"]
    assert callers[8] == "user-c"
    assert callers[9:] == ["bulk", "bulk"]
    assert sched.next().caller == "bulk"
    assert sched.next() is None


def test_remove_drops_a_queued_item():
    sched = FairScheduler()
    keep = [Req("a", 0), Req("a", 2), Req("b", 0)]
    gone = Req("a", 1)
    _enqueue(sched, keep[0])
    _enqueue(sched, gone)
    _enqueue(sched, keep[1])
    _enqueue(sched, keep[2])
    assert len(sched) == 4

    assert sched.remove(gone) is True
    assert len(sched) == 3
    out = _drain(sched)
    assert gone not in out
    assert sorted(out, key=lambda r: (r.caller, r.n)) == keep


def test_remove_unknown_or_already_served_item_returns_false():
    sched = FairScheduler()
    served = Req("a", 0)
    _enqueue(sched, served)
    _enqueue(sched, Req("a", 1))
    assert sched.remove(Req("nobody", 0)) is False
    assert sched.next() is served
    assert sched.remove(served) is False
    assert len(sched) == 1


def test_remove_matches_by_identity_not_equality():
    sched = FairScheduler()
    first, twin = Req("a", 0), Req("a", 0)
    _enqueue(sched, first)
    _enqueue(sched, twin)
    assert sched.remove(twin) is True
    assert sched.next() is first
    assert sched.next() is None


def test_removing_a_callers_last_item_mid_turn_passes_the_turn_on():
    sched = FairScheduler(quantum_tokens=100)
    a0, a1 = Req("a", 0, cost=50), Req("a", 1, cost=50)
    b0 = Req("b", 0, cost=50)
    _enqueue(sched, a0)
    _enqueue(sched, a1)
    _enqueue(sched, b0)
    assert sched.next() is a0
    assert sched.remove(a1) is True
    assert sched.next() is b0
    assert sched.next() is None


def test_idle_caller_does_not_bank_unspent_deficit():
    sched = FairScheduler(quantum_tokens=100)
    for n in range(40):
        _enqueue(sched, Req("steady", n, cost=50))
    blip = Req("returning", 0, cost=10)
    _enqueue(sched, blip)

    # steady spends its 100 on two items, then returning spends 10 of its 100 and
    # goes idle. Without a reset it would keep 90 tokens of credit.
    assert [r.caller for r in (sched.next(), sched.next())] == ["steady", "steady"]
    assert sched.next() is blip

    for n in range(1, 40):
        _enqueue(sched, Req("returning", n, cost=50))
    served = {"steady": 0, "returning": 0}
    callers = []
    for _ in range(8):
        item = sched.next()
        served[item.caller] += item.cost
        callers.append(item.caller)
    # A fresh 100-token turn covers two 50-token items. Banked credit would make it three.
    assert callers == ["steady", "steady", "returning", "returning"] * 2
    assert served["returning"] == served["steady"]


def test_returning_caller_gets_the_same_share_as_a_fresh_caller():
    sched = FairScheduler(quantum_tokens=100)
    _enqueue(sched, Req("returning", 0, cost=10))
    sched.next()
    for n in range(1, 30):
        _enqueue(sched, Req("returning", n, cost=50))
        _enqueue(sched, Req("fresh", n, cost=50))
    callers = [sched.next().caller for _ in range(20)]
    assert callers.count("returning") == callers.count("fresh") == 10


def test_invalid_arguments_are_rejected():
    with pytest.raises(ValueError):
        FairScheduler(quantum_tokens=0)
    sched = FairScheduler()
    with pytest.raises(ValueError):
        sched.enqueue(Req("a", 0), "a", "urgent", 10)
    with pytest.raises(ValueError):
        sched.enqueue(Req("a", 0), "a", "interactive", -1)
    item = Req("a", 1)
    sched.enqueue(item, "a", "interactive", 10)
    with pytest.raises(ValueError):
        sched.enqueue(item, "a", "batch", 10)
    assert len(sched) == 1


def test_callers_take_turns_in_arrival_order():
    sched = FairScheduler(quantum_tokens=100)
    for n in range(3):
        for caller in ("a", "b", "c"):
            _enqueue(sched, Req(caller, n, cost=100))
    assert [sched.next().caller for _ in range(9)] == ["a", "b", "c"] * 3


def test_a_newly_arrived_caller_waits_behind_callers_already_waiting():
    sched = FairScheduler(quantum_tokens=100)
    for n in range(5):
        _enqueue(sched, Req("a", n, cost=100))
        _enqueue(sched, Req("b", n, cost=100))
    assert sched.next().caller == "a"
    # c arrives during a's turn. b has been waiting longer, so b goes before c.
    for n in range(5):
        _enqueue(sched, Req("c", n, cost=100))
    assert [sched.next().caller for _ in range(6)] == ["b", "c", "a", "b", "c", "a"]


def test_a_stream_of_new_callers_cannot_starve_a_waiting_caller():
    sched = FairScheduler(quantum_tokens=100)
    _enqueue(sched, Req("a", 0, cost=100))
    _enqueue(sched, Req("a", 1, cost=100))
    _enqueue(sched, Req("waiting", 0, cost=100))
    served = []
    for n in range(4):
        # A new one-item caller arrives before every pick.
        _enqueue(sched, Req(f"new{n}", 0, cost=100))
        served.append(sched.next().caller)
    assert "waiting" in served[:2]
