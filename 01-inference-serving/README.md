# 01: Inference serving

An open-weights LLM behind an admission layer. The question this workstream answers:
what does admission control buy when the model server is overloaded, and what does it cost?

Status: skeleton. Each section below is filled in by the task that builds that part.
Measured numbers go in [RESULTS.md](RESULTS.md).

## Layout

All Python lives in `src/lab_serving/`:

| Package | Role |
|---|---|
| `admission` | The admission layer in front of the backend |
| `backends` | The backend interface, the real model server client and the fake backend tests use |
| `sim` | The engine simulator used for experiments without a GPU |
| `jobs` | The async job API: submit, poll, fetch result |
| `worker` | The worker that drains the job queue into a backend |
| `autoscaler` | The policy that sizes the worker pool |
| `bench` | Load generators and the experiment harness |

Tests live in `tests/` and run offline with the fake backend and labkit's in-memory
Queue and ObjectStore.

## Admission

TODO: what is admitted, queued or rejected, on what signal, and the trade-off between
tail latency and goodput.

## Backends and the engine simulator

TODO: the backend interface, the real model server and the fake backend.

### Engine simulator

`sim/engine.py` holds `EngineSim`, a deterministic model of an engine that schedules
once per iteration. A fake backend with a fixed delay never queues and never runs out
of KV cache, so the admission layer, the autoscaler and diagnosis code can't fail
against it the way they fail against a real engine. The simulator can.

It has no clock, no randomness and no asyncio. The caller calls `step()`, and each
call is one engine iteration. Identical inputs give identical `StepResult`s, so tests
can assert exact token and preemption sequences.

KV memory is a pool of `total_blocks = kv_budget_bytes // (kv_bytes_per_token * block_size)`
blocks, and `kv_bytes_per_token(layers, kv_heads, head_dim)` sizes a model's cache.
Each step:

1. **Admit.** While fewer than `max_num_seqs` run, the head of the waiting queue is
   admitted if blocks for its prompt, its generated tokens and one more fit.
   Admission is strictly FIFO, so a large head blocks smaller sequences behind it.
   Admitted tokens count as `prefill_tokens`, so a re-admitted preempted sequence
   pays for recomputing its context.
2. **Decode.** Each running sequence emits one token in admission order. When a token
   needs a new block and none is free, the most recently admitted sequence is
   preempted: its blocks are freed and it goes back to the front of the queue.
3. **Finish.** Sequences that reach `max_tokens` free their blocks, and the next step
   refills their slots (continuous batching).

`add()` rejects a sequence that can't fit in the whole cache even alone, because it
would preempt itself forever and stall the FIFO queue. `abort()` frees blocks at once.

Trade-offs: every token costs one step whatever the batch size, prefill costs no
extra steps, and preemption always recomputes rather than swaps. The simulator
models scheduling and memory pressure, not latency. Callers that need time map
steps to seconds themselves.

## Async jobs

TODO: the submit/poll contract, where jobs and results are stored, and the delivery
guarantees.

## Autoscaler

`autoscaler/policy.py` holds `ScalePolicy`, which turns `Signals` into a
`ScaleDecision(desired, reason)`. GPU and CPU utilization rise only after work is
already running, so they show demand late. The policy reads signals that rise first:
`queue_depth` (jobs in the job queue), `waiting` (requests the engines have admitted
but not started) and `kv_cache_usage`. `Signals` has no utilization field.

Each `decide(signals)`:

1. **From zero.** With 0 replicas, any backlog (`queue_depth + waiting`) above 0
   asks for 1 replica. The next decision sizes the pool.
2. **Up.** If backlog per replica is above `target_backlog_per_replica`, ask for
   `ceil(backlog / target)`. If `kv_cache_usage` is above `kv_high`, ask for one
   more replica. When both fire, the larger count wins.
3. **Down.** Every signal has a low mark. For KV it is `kv_low`. For backlog it is
   what one fewer replica can hold at the target, so a scale-down can't trigger a
   scale-up on the next call. Once every signal has stayed below its low mark for
   `scale_down_cooldown_s` on the injected clock, ask for one fewer replica.
   Each scale-down starts a new cooldown.
4. **Hold** otherwise. The result is always clamped to `[min_replicas, max_replicas]`.

Scale-up happens right away and scale-down is slow and one replica at a time. After a
quiet spell, idle replicas cost money for the cooldown, but each brief dip doesn't
lead to a cold start. The cooldown and `kv_low < kv_high` gap stop the policy from
flapping.

`autoscaler/actuator.py` defines the `ScaleActuator` port, `set_desired(n, reason)`.
Locally the only implementation is `DryRunActuator(stream)`. It writes one JSON line
`{"ts", "desired", "reason"}` per decision and changes nothing else, so running the
autoscaler locally only logs its decisions.

## Experiments

TODO: the workloads, what each experiment varies, and how to rerun it. Results are in
[RESULTS.md](RESULTS.md).
