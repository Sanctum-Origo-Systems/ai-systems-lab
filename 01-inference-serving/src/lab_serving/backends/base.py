"""Types shared by every inference backend, and the stream contract they all follow.

A backend turns a GenerateRequest into a stream of StreamEvents. A well-formed
stream has one of two shapes:

1. zero or more ``token`` events, then one ``usage``, then one ``done``;
2. zero or more ``token`` events, then one ``error``.

Nothing may follow ``done`` or ``error``. check_stream_contract enforces this so
the admission layer, the worker and the benchmarks can rely on it.
"""

import re
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from typing import Literal, Protocol

StreamEventKind = Literal["token", "usage", "done", "error"]


@dataclass(frozen=True)
class GenerateRequest:
    request_id: str
    prompt: str
    max_tokens: int
    prompt_tokens: int
    priority: str = "interactive"
    caller: str = "anonymous"
    deadline: float | None = None
    """Absolute wall-clock time in seconds (epoch), or None for no deadline."""


@dataclass(frozen=True)
class StreamEvent:
    kind: StreamEventKind
    text: str = ""
    prompt_tokens: int | None = None
    output_tokens: int | None = None
    finish_reason: str | None = None


@dataclass(frozen=True)
class BackendCapabilities:
    engine_metrics: bool
    prefix_caching: bool
    max_context_tokens: int


@dataclass(frozen=True)
class EngineMetrics:
    num_requests_running: int
    num_requests_waiting: int
    kv_cache_usage: float
    """Fraction of the KV cache in use, from 0 to 1."""
    num_preemptions: int


# What an error code may look like: an AWS error code such as ThrottlingException, an
# exception type name such as ConnectionClosedError, or a short token such as http_503.
_ERROR_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_.]{0,63}")


def safe_error_code(code: str | None) -> str | None:
    """code if it is a short identifier, else None. It goes into logs and span attributes,
    so it must never carry free text, which can quote a prompt."""
    if code is not None and _ERROR_CODE.fullmatch(code):
        return code
    return None


class BackendError(Exception):
    """A backend failed to serve a request.

    ``code`` names the failure for logs and traces: the upstream error code or the type of
    the exception that caused it, never message text. It is None when the backend gave
    none, or gave one that isn't a short identifier.
    """

    def __init__(self, message: str = "backend error", *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = safe_error_code(code)


class BackendThrottled(BackendError):
    """The backend refused the request because it is overloaded."""

    def __init__(
        self,
        message: str = "backend throttled",
        retry_after_s: float | None = None,
        *,
        code: str | None = None,
    ) -> None:
        super().__init__(message, code=code)
        self.retry_after_s = retry_after_s


def error_code_of(exc: BaseException) -> str | None:
    """The code a BackendError carries, or None for any other exception."""
    return exc.code if isinstance(exc, BackendError) else None


class StreamContractError(Exception):
    """A sequence of StreamEvents does not follow the stream contract."""


class InferenceBackend(Protocol):
    """A model server that streams generated tokens.

    Contract for ``stream``: the iterator yields events in one of the shapes
    accepted by check_stream_contract. Closing the stream iterator early (for
    example with ``aclose()``, or by breaking out of ``async for``) aborts the
    request upstream, so the engine stops spending compute on it.
    """

    name: str
    capabilities: BackendCapabilities

    def stream(self, request: GenerateRequest) -> AsyncIterator[StreamEvent]: ...

    async def engine_metrics(self) -> EngineMetrics | None: ...

    async def health(self) -> bool: ...


def check_stream_contract(events: Iterable[StreamEvent]) -> None:
    """Raise StreamContractError unless events form a well-formed stream."""
    # States: "tokens" (only tokens so far), "usage" (saw usage), "closed" (saw done or error).
    state = "tokens"
    index = -1
    for index, event in enumerate(events):
        kind = event.kind
        if state == "closed":
            raise StreamContractError(f"event {index} ({kind!r}) follows the terminal event")
        if state == "tokens":
            if kind == "token":
                continue
            if kind == "usage":
                state = "usage"
                continue
            if kind == "error":
                state = "closed"
                continue
            if kind == "done":
                raise StreamContractError(f"event {index} is 'done' without a preceding 'usage'")
        elif state == "usage":
            if kind == "done":
                state = "closed"
                continue
            raise StreamContractError(f"event {index} ({kind!r}) follows 'usage'; expected 'done'")
        raise StreamContractError(f"event {index} has unknown kind {kind!r}")
    if index == -1:
        raise StreamContractError("stream is empty")
    if state != "closed":
        raise StreamContractError("stream ended without 'done' or 'error'")
