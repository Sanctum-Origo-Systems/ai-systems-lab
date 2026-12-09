"""An InferenceBackend over EngineSim, for tests that need engine behavior under load.

FakeBackend streams tokens the way a continuous-batching engine does: requests
queue when the batch is full, long sequences run out of KV cache and get
preempted, and a closed stream frees its slot. It needs no GPU, no model and no
real time. Pass a VirtualClock and two runs with the same calls produce the same
events at the same times.

One shared driver task advances the simulator while it holds any sequence. Each
iteration it calls ``sim.step()``, sleeps ``step_seconds + prefill_tokens *
prefill_seconds_per_token`` on the clock, then hands each stream the tokens that
step emitted. A step that admits a long prompt therefore delays the next token of
every running stream, as prefill does on a real engine. The driver exits when
the simulator is empty and restarts on the next request.

Each stream yields one ``token`` event per emitted token, with text ``" tok{n}"``
for the 0-based token index n, then ``usage`` and ``done`` with
``finish_reason="length"``: the simulator always generates max_tokens. Closing a
stream before ``done``, with ``aclose()`` or by cancelling the consuming task,
calls ``sim.abort()`` so its batch slot and KV blocks are freed at once. A
request_id can be reused once its stream ends, but not while it is open. If the
driver fails, every open stream raises BackendError and the next stream restarts it.
"""

import asyncio
from collections.abc import AsyncIterator

from lab_serving.backends.base import (
    BackendCapabilities,
    BackendError,
    EngineMetrics,
    GenerateRequest,
    StreamEvent,
)
from lab_serving.clock import Clock
from lab_serving.sim.engine import EngineSim, SimConfig
from lab_serving.sim.metrics import kv_cache_usage, render_vllm_metrics

# Queue items that tell a stream its sequence has finished, or that the driver failed.
_FINISHED = -1
_DRIVER_FAILED = -2


class FakeBackend:
    name = "fake"

    def __init__(
        self,
        sim_config: SimConfig,
        clock: Clock,
        step_seconds: float = 0.01,
        prefill_seconds_per_token: float = 0.0,
        max_context_tokens: int = 8192,
    ) -> None:
        if step_seconds < 0:
            raise ValueError("step_seconds must not be negative")
        if prefill_seconds_per_token < 0:
            raise ValueError("prefill_seconds_per_token must not be negative")
        self.sim = EngineSim(sim_config)
        self.capabilities = BackendCapabilities(
            engine_metrics=True, prefix_caching=False, max_context_tokens=max_context_tokens
        )
        self._clock = clock
        self._step_seconds = step_seconds
        self._prefill_seconds_per_token = prefill_seconds_per_token
        self._streams: dict[str, asyncio.Queue[int]] = {}
        self._driver: asyncio.Task[None] | None = None

    async def stream(self, request: GenerateRequest) -> AsyncIterator[StreamEvent]:
        seq_id = request.request_id
        if seq_id in self._streams:
            raise BackendError(f"request_id {seq_id!r} already has an open stream")
        context = request.prompt_tokens + request.max_tokens
        if context > self.capabilities.max_context_tokens:
            raise BackendError(
                f"prompt_tokens + max_tokens = {context} exceeds max_context_tokens "
                f"{self.capabilities.max_context_tokens}"
            )
        try:
            self.sim.add(seq_id, request.prompt_tokens, request.max_tokens)
        except ValueError as exc:
            raise BackendError(str(exc)) from exc
        inbox: asyncio.Queue[int] = asyncio.Queue()
        self._streams[seq_id] = inbox
        if self._driver is None:
            self._driver = asyncio.create_task(self._drive())
        output_tokens = 0
        finished = False
        try:
            while True:
                index = await inbox.get()
                if index == _FINISHED:
                    finished = True
                    break
                if index == _DRIVER_FAILED:
                    raise BackendError("fake engine driver failed")
                output_tokens += 1
                yield StreamEvent(kind="token", text=f" tok{index}")
        finally:
            # Only remove our own entry: never another stream's.
            if self._streams.get(seq_id) is inbox:
                del self._streams[seq_id]
            if not finished:
                self.sim.abort(seq_id)
        yield StreamEvent(
            kind="usage", prompt_tokens=request.prompt_tokens, output_tokens=output_tokens
        )
        yield StreamEvent(kind="done", finish_reason="length")

    async def engine_metrics(self) -> EngineMetrics:
        snapshot = self.sim.snapshot()
        return EngineMetrics(
            num_requests_running=snapshot.running,
            num_requests_waiting=snapshot.waiting,
            kv_cache_usage=kv_cache_usage(snapshot),
            num_preemptions=snapshot.num_preemptions_total,
        )

    async def metrics_text(self) -> str:
        """The simulator's state as a vLLM ``/metrics`` page."""
        return render_vllm_metrics(self.sim.snapshot())

    async def health(self) -> bool:
        return True

    async def _drive(self) -> None:
        try:
            while True:
                snapshot = self.sim.snapshot()
                if snapshot.running == 0 and snapshot.waiting == 0:
                    return
                result = self.sim.step()
                # Bind tokens to the streams that exist now, so a stream that closes
                # during the sleep and a new stream reusing its request_id never get
                # mixed up.
                inboxes = dict(self._streams)
                await self._clock.sleep(
                    self._step_seconds + result.prefill_tokens * self._prefill_seconds_per_token
                )
                for seq_id, index in result.emitted.items():
                    if (inbox := inboxes.get(seq_id)) is not None:
                        inbox.put_nowait(index)
                for seq_id in result.finished:
                    if (inbox := inboxes.get(seq_id)) is not None:
                        inbox.put_nowait(_FINISHED)
        except Exception:
            # Wake every open stream with an error instead of leaving it waiting forever.
            for inbox in self._streams.values():
                inbox.put_nowait(_DRIVER_FAILED)
            raise
        finally:
            self._driver = None
