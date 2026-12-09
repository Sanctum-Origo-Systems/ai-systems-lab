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
calls ``sim.abort()`` so its batch slot and KV blocks are freed at once.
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

# Queue item that tells a stream its sequence has finished.
_FINISHED = -1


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
                output_tokens += 1
                yield StreamEvent(kind="token", text=f" tok{index}")
        finally:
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
        while True:
            snapshot = self.sim.snapshot()
            if snapshot.running == 0 and snapshot.waiting == 0:
                self._driver = None
                return
            result = self.sim.step()
            # Bind tokens to the streams that exist now, so a stream that closes during
            # the sleep and a new stream reusing its request_id never get mixed up.
            inboxes = dict(self._streams)
            await self._clock.sleep(
                self._step_seconds + result.prefill_tokens * self._prefill_seconds_per_token
            )
            for seq_id, index in result.emitted.items():
                inboxes[seq_id].put_nowait(index)
            for seq_id in result.finished:
                inboxes[seq_id].put_nowait(_FINISHED)
