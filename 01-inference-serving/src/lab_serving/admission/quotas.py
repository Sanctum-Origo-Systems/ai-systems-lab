"""Per-caller quotas: how much one caller may use, whatever the engine has room for.

A quota answers a different question from an AdmissionPolicy. The policy asks whether
the service has capacity and rejects with 503. A quota asks whether this caller has had
its share and rejects with 429, or with 403 for a priority class it may not use.

read_caller turns the X-Lab-Caller header into a name. The client declares that name and
nothing verifies it, so quotas contain mistakes and noisy neighbours, not attackers.

QuotaBook holds one meter per caller in the quota file, plus a single meter that every
other caller shares. A meter per unlisted name could be escaped by changing the name on
each request, and the book would grow without limit. Its size is fixed when it is built.
"""

import math
import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, fields
from fractions import Fraction
from typing import Any, Literal, Self

from labkit.settings import SettingsError

from lab_serving.admission.policy import Decision
from lab_serving.clock import Clock
from lab_serving.settings import env_name

CALLER_HEADER = "X-Lab-Caller"
ANONYMOUS = "anonymous"
_CALLER = re.compile(r"[A-Za-z0-9._-]{1,64}")

PRIORITY_STATUS = 403
QUOTA_STATUS = 429
PRIORITY_NOT_ALLOWED = "priority_not_allowed"
# When a running request will end isn't known, so this is only a hint.
CONCURRENCY_RETRY_AFTER_S = 1

# Clock values are epoch seconds as floats, so a caller that waited long enough can look
# a fraction of a microsecond early. A bucket short by this much refill counts as enough.
_SLACK_S = Fraction(1, 1000)


def read_caller(values: list[str]) -> str:
    """The caller named by every X-Lab-Caller value of a request, or "anonymous"."""
    if len(values) == 1 and _CALLER.fullmatch(values[0]):
        return values[0]
    return ANONYMOUS


@dataclass(frozen=True)
class Quota:
    tokens_per_minute: int
    max_concurrency: int
    max_priority: Literal["interactive", "batch"]
    """The highest class the caller may use. "batch" forbids interactive requests."""

    def __post_init__(self) -> None:
        for name in ("tokens_per_minute", "max_concurrency"):
            value = getattr(self, name)
            # bool is a subclass of int, and true is not a limit.
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be an integer of at least 1")
        if self.max_priority not in ("interactive", "batch"):
            raise ValueError("max_priority must be 'interactive' or 'batch'")


class QuotaBook:
    """Checks each request against its caller's quota.

    The rejection reasons are checked in this order, and the first match wins:

    1. priority_not_allowed: 403. An interactive request from a batch-only caller.
    2. request_exceeds_quota: 429 without a retry_after_s. The estimate is larger than
       tokens_per_minute, so it can never fit and waiting doesn't help.
    3. quota_concurrency_full: 429. The caller has max_concurrency requests in flight.
    4. quota_tokens_exhausted: 429. retry_after_s is the whole seconds until enough
       tokens have refilled.
    """

    def __init__(self, default: Quota, callers: Mapping[str, Quota], clock: Clock) -> None:
        self._shared = _Meter(default, clock)
        self._listed = {name: _Meter(quota, clock) for name, quota in callers.items()}

    @classmethod
    def from_toml(cls, path: str | os.PathLike[str], clock: Clock) -> Self:
        """Load the file LAB_QUOTA_FILE names. Anything wrong with it raises SettingsError."""
        try:
            with open(path, "rb") as file:
                document = tomllib.load(file)
        except OSError as exc:
            raise _file_error(path, f"cannot be read: {exc.strerror}") from exc
        except ValueError as exc:  # Invalid TOML, or not UTF-8.
            raise _file_error(path, f"is not valid TOML: {exc}") from exc
        try:
            default, callers = _parse(document)
        except ValueError as exc:
            raise _file_error(path, f"is invalid: {exc}") from exc
        return cls(default, callers, clock)

    def check(self, caller: str, estimate: int, priority: str) -> Decision:
        """Admit the request and take its tokens and a slot, or reject it and take nothing."""
        return self._meter(caller).check(estimate, priority)

    def release(self, caller: str, refund_tokens: int = 0) -> None:
        """Free an admitted request's slot. A release with no slot held raises ValueError.

        refund_tokens go back into the bucket, up to its capacity. Pass the estimate for a
        request that did no work.
        """
        self._meter(caller).release(refund_tokens)

    def _meter(self, caller: str) -> "_Meter":
        return self._listed.get(caller, self._shared)


class _Meter:
    """One quota's usage: a token bucket and a count of requests in flight.

    The bucket holds up to tokens_per_minute, starts full and refills continuously. Its
    level is a Fraction, so many small refills add up to exactly one large one, and
    retry_after_s agrees with the check that follows it. The level may go below zero by
    the slack, which is then paid back from the next refill.
    """

    def __init__(self, quota: Quota, clock: Clock) -> None:
        self._quota = quota
        self._clock = clock
        self._tokens_per_s = Fraction(quota.tokens_per_minute, 60)
        self._tokens = Fraction(quota.tokens_per_minute)
        self._refilled_at = Fraction(clock.now())
        self._inflight = 0

    def check(self, estimate: int, priority: str) -> Decision:
        self._refill()
        if priority == "interactive" and self._quota.max_priority == "batch":
            return Decision(admit=False, status=PRIORITY_STATUS, reason=PRIORITY_NOT_ALLOWED)
        if estimate > self._quota.tokens_per_minute:
            return _over_quota("request_exceeds_quota", None)
        if self._inflight >= self._quota.max_concurrency:
            return _over_quota("quota_concurrency_full", CONCURRENCY_RETRY_AFTER_S)
        wait_s = (estimate - self._tokens) / self._tokens_per_s - _SLACK_S
        if wait_s > 0:
            return _over_quota("quota_tokens_exhausted", math.ceil(wait_s))
        self._tokens -= estimate
        self._inflight += 1
        return Decision(admit=True)

    def release(self, refund_tokens: int) -> None:
        if self._inflight < 1:
            raise ValueError("release() without a matching admitted request")
        self._refill()
        self._inflight -= 1
        self._add(refund_tokens)

    def _refill(self) -> None:
        """Add what has accrued since the last call. A clock that went back adds nothing."""
        now = Fraction(self._clock.now())
        self._add(max(0, now - self._refilled_at) * self._tokens_per_s)
        self._refilled_at = now

    def _add(self, tokens: Fraction | int) -> None:
        self._tokens = min(Fraction(self._quota.tokens_per_minute), self._tokens + tokens)


def _over_quota(reason: str, retry_after_s: int | None) -> Decision:
    return Decision(admit=False, status=QUOTA_STATUS, reason=reason, retry_after_s=retry_after_s)


def _file_error(path: str | os.PathLike[str], problem: str) -> SettingsError:
    return SettingsError(f"{env_name('quota_file')}: {os.fspath(path)} {problem}")


def _parse(document: dict[str, Any]) -> tuple[Quota, dict[str, Quota]]:
    """The [default] quota and the [callers.<name>] ones. Raises ValueError."""
    if unknown := sorted(document.keys() - {"default", "callers"}):
        raise ValueError(f"unknown key or table {unknown[0]!r}")
    if "default" not in document:
        raise ValueError("[default] is missing")
    tables = document.get("callers", {})
    if not isinstance(tables, dict):
        raise ValueError("callers must be a table")
    for name in tables:
        if _CALLER.fullmatch(name) is None:
            raise ValueError(f"caller name {name!r} must be 1 to 64 of A-Z a-z 0-9 . _ -")
    return (
        _parse_quota("[default]", document["default"]),
        {name: _parse_quota(f'[callers."{name}"]', table) for name, table in tables.items()},
    )


def _parse_quota(where: str, table: Any) -> Quota:
    if not isinstance(table, dict):
        raise ValueError(f"{where} must be a table")
    keys = {field.name for field in fields(Quota)}
    if unknown := sorted(table.keys() - keys):
        raise ValueError(f"{where} has an unknown key {unknown[0]!r}")
    if missing := sorted(keys - table.keys()):
        raise ValueError(f"{where} needs {', '.join(missing)}")
    try:
        return Quota(**table)
    except ValueError as exc:
        raise ValueError(f"{where} {exc}") from exc
