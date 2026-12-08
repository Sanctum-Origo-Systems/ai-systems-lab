"""A deterministic simulator of an LLM engine that schedules once per iteration.

EngineSim models the two things a fixed-delay fake backend cannot: a waiting
queue that grows when the batch is full, and a KV cache that runs out. It has
no clock, no randomness and no asyncio. The caller drives it with step(), and
one step is one engine iteration. Two runs with the same config and the same
calls produce the same results.

KV memory is a pool of fixed-size blocks of block_size tokens. A sequence holding
n tokens (prompt plus generated) holds ceil(n / block_size) blocks. Each step:

1. Admit. While fewer than max_num_seqs sequences run, take the head of the
   waiting queue if blocks for its prompt, its already generated tokens and the
   next token fit. Admission is strictly FIFO: if the head does not fit, nothing
   behind it is admitted. Re-admitting a preempted sequence recomputes its
   prompt and generated tokens, so all of them count as prefill tokens.
2. Decode. Every running sequence emits one token, in admission order. A token
   that crosses a block boundary needs a new block. If none is free, the most
   recently admitted running sequence is preempted: its blocks are freed, it
   goes to the front of the waiting queue with its generated count kept, and the
   emit is retried. A sequence may preempt itself this way. A preempted sequence
   emits nothing in that step.
3. Finish. Sequences that have generated max_tokens leave and free their blocks.

add() rejects a sequence that would not fit in the whole cache even when running
alone. Such a sequence would preempt itself forever and, at the head of a FIFO
queue, block every sequence behind it.
"""

from collections import deque
from dataclasses import dataclass, field


def kv_bytes_per_token(layers: int, kv_heads: int, head_dim: int, dtype_bytes: int = 2) -> int:
    """KV cache bytes one token occupies: a key and a value per layer and KV head."""
    return 2 * layers * kv_heads * head_dim * dtype_bytes


def _blocks_for(tokens: int, block_size: int) -> int:
    return -(-tokens // block_size)


@dataclass(frozen=True)
class SimConfig:
    kv_bytes_per_token: int
    kv_budget_bytes: int
    block_size: int = 16
    max_num_seqs: int = 256

    def __post_init__(self) -> None:
        if self.kv_bytes_per_token < 1:
            raise ValueError("kv_bytes_per_token must be at least 1")
        if self.kv_budget_bytes < 0:
            raise ValueError("kv_budget_bytes must not be negative")
        if self.block_size < 1:
            raise ValueError("block_size must be at least 1")
        if self.max_num_seqs < 1:
            raise ValueError("max_num_seqs must be at least 1")

    @property
    def total_blocks(self) -> int:
        return self.kv_budget_bytes // (self.kv_bytes_per_token * self.block_size)


@dataclass(frozen=True)
class StepResult:
    emitted: dict[str, int]
    """Sequence id to the 0-based index of the token it emitted this step."""
    finished: list[str]
    """Sequences that reached max_tokens this step, in admission order."""
    preempted: list[str]
    """Sequences preempted this step, in the order they were preempted."""
    prefill_tokens: int
    """Prompt and recomputed tokens of the sequences admitted this step."""


@dataclass(frozen=True)
class SimSnapshot:
    running: int
    waiting: int
    used_blocks: int
    total_blocks: int
    num_preemptions_total: int


@dataclass(eq=False)
class _Seq:
    seq_id: str
    prompt_tokens: int
    max_tokens: int
    generated: int = 0
    blocks: int = 0


@dataclass
class EngineSim:
    config: SimConfig
    _waiting: deque[_Seq] = field(default_factory=deque, init=False, repr=False)
    _running: list[_Seq] = field(default_factory=list, init=False, repr=False)
    _used_blocks: int = field(default=0, init=False, repr=False)
    _preemptions: int = field(default=0, init=False, repr=False)

    def add(self, seq_id: str, prompt_tokens: int, max_tokens: int) -> None:
        """Queue a sequence at the back of the waiting queue."""
        if prompt_tokens < 0:
            raise ValueError("prompt_tokens must not be negative")
        if max_tokens < 1:
            raise ValueError("max_tokens must be at least 1")
        if self._find(seq_id) is not None:
            raise ValueError(f"sequence {seq_id!r} is already queued or running")
        needed = _blocks_for(prompt_tokens + max_tokens, self.config.block_size)
        if needed > self.config.total_blocks:
            raise ValueError(
                f"sequence {seq_id!r} needs {needed} KV blocks but the cache has "
                f"{self.config.total_blocks}"
            )
        self._waiting.append(_Seq(seq_id, prompt_tokens, max_tokens))

    def abort(self, seq_id: str) -> None:
        """Drop a waiting or running sequence and free its blocks. Unknown ids are ignored."""
        seq = self._find(seq_id)
        if seq is None:
            return
        if seq in self._running:
            self._running.remove(seq)
            self._free(seq)
        else:
            self._waiting.remove(seq)

    def step(self) -> StepResult:
        """Run one engine iteration: admit, decode one token per sequence, finish."""
        prefill_tokens = self._admit()
        emitted, preempted = self._decode()
        finished = self._finish()
        return StepResult(emitted, finished, preempted, prefill_tokens)

    def snapshot(self) -> SimSnapshot:
        return SimSnapshot(
            running=len(self._running),
            waiting=len(self._waiting),
            used_blocks=self._used_blocks,
            total_blocks=self.config.total_blocks,
            num_preemptions_total=self._preemptions,
        )

    def _admit(self) -> int:
        prefill_tokens = 0
        while self._waiting and len(self._running) < self.config.max_num_seqs:
            seq = self._waiting[0]
            context = seq.prompt_tokens + seq.generated
            needed = _blocks_for(context + 1, self.config.block_size)
            if needed > self._free_blocks():
                break
            self._waiting.popleft()
            seq.blocks = needed
            self._used_blocks += needed
            self._running.append(seq)
            prefill_tokens += context
        return prefill_tokens

    def _decode(self) -> tuple[dict[str, int], list[str]]:
        emitted: dict[str, int] = {}
        preempted: list[str] = []
        i = 0
        while i < len(self._running):
            seq = self._running[i]
            needed = _blocks_for(seq.prompt_tokens + seq.generated + 1, self.config.block_size)
            if needed > seq.blocks and self._free_blocks() == 0:
                # The victim is last in admission order, so it has not emitted this step.
                victim = self._running.pop()
                self._free(victim)
                self._waiting.appendleft(victim)
                self._preemptions += 1
                preempted.append(victim.seq_id)
                continue
            if needed > seq.blocks:
                seq.blocks += 1
                self._used_blocks += 1
            emitted[seq.seq_id] = seq.generated
            seq.generated += 1
            i += 1
        return emitted, preempted

    def _finish(self) -> list[str]:
        finished = [seq for seq in self._running if seq.generated >= seq.max_tokens]
        for seq in finished:
            self._running.remove(seq)
            self._free(seq)
        return [seq.seq_id for seq in finished]

    def _free_blocks(self) -> int:
        return self.config.total_blocks - self._used_blocks

    def _free(self, seq: _Seq) -> None:
        self._used_blocks -= seq.blocks
        seq.blocks = 0

    def _find(self, seq_id: str) -> _Seq | None:
        for seq in self._running:
            if seq.seq_id == seq_id:
                return seq
        for seq in self._waiting:
            if seq.seq_id == seq_id:
                return seq
        return None
