"""Where a job's request and its result live: two objects per job, each written once.

``jobs/{job_id}/request.json`` is the GenerateRequest. ``jobs/{job_id}/terminal.json`` is
how the job ended. Both are conditional puts, so a second writer of either one fails and
changes nothing. That is what gives a job exactly one terminal state, even if the queue
delivers it twice and two workers finish it.

JobStore is synchronous, like the ObjectStore port. It puts job ids into object keys as
they are, so a caller that takes an id from a client has to check it first.
"""

import json
from dataclasses import asdict, dataclass
from typing import Any, Literal

from labkit.objectstore import ObjectNotFoundError, ObjectStore, PreconditionFailedError

from lab_serving.backends.base import GenerateRequest

TerminalStatus = Literal["done", "failed", "expired"]
JobStatus = Literal["queued", "done", "failed", "expired", "unknown"]


@dataclass(frozen=True)
class TerminalRecord:
    """How a job ended."""

    status: TerminalStatus
    attempt: int
    text: str = ""
    prompt_tokens: int | None = None
    output_tokens: int | None = None
    finish_reason: str | None = None
    error: str | None = None
    """A fixed code, never an exception's message, which may quote the prompt."""


class JobStore:
    """Jobs on an ObjectStore. Only ObjectNotFoundError means missing; other errors propagate."""

    def __init__(self, object_store: ObjectStore) -> None:
        self._objects = object_store

    def create(self, job_id: str, request: GenerateRequest) -> None:
        """Store the request. An id that exists raises PreconditionFailedError."""
        self._objects.put(_request_key(job_id), _encode(request), if_none_match=True)

    def load(self, job_id: str) -> GenerateRequest | None:
        """The stored request, or None if there is no such job."""
        fields = self._read(_request_key(job_id))
        return None if fields is None else GenerateRequest(**fields)

    def commit_terminal(self, job_id: str, record: TerminalRecord) -> bool:
        """Store how the job ended. False, changing nothing, if it has already ended."""
        try:
            self._objects.put(_terminal_key(job_id), _encode(record), if_none_match=True)
        except PreconditionFailedError:
            return False
        return True

    def terminal(self, job_id: str) -> TerminalRecord | None:
        """How the job ended, or None if it hasn't or there is no such job."""
        fields = self._read(_terminal_key(job_id))
        return None if fields is None else TerminalRecord(**fields)

    def status(self, job_id: str) -> JobStatus:
        """The job's state. A running job is still "queued": nothing records the start."""
        record = self.terminal(job_id)
        if record is not None:
            return record.status
        return "queued" if self._objects.exists(_request_key(job_id)) else "unknown"

    def _read(self, key: str) -> dict[str, Any] | None:
        try:
            data = self._objects.get(key)
        except ObjectNotFoundError:
            return None
        return json.loads(data)


def _request_key(job_id: str) -> str:
    return f"jobs/{job_id}/request.json"


def _terminal_key(job_id: str) -> str:
    return f"jobs/{job_id}/terminal.json"


def _encode(value: GenerateRequest | TerminalRecord) -> bytes:
    return json.dumps(asdict(value)).encode()
