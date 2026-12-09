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

### Fair scheduling

Admission decides how much work is accepted. `admission/fairness.py` holds
`FairScheduler`, which decides whose accepted work runs next. It is pure Python with
no I/O and no clock: `enqueue(item, caller, priority, cost_tokens)`, `next()`,
`remove(item)` for a cancelled or expired request, and `len()`.

- **Strict priority.** Every `interactive` item is picked before any `batch` item.
  Batch only fills the slack.
- **Deficit round robin within a priority.** Callers take turns. Each turn adds
  `quantum_tokens` (default 512) to the caller's deficit, and the caller sends head
  items while the deficit covers their `cost_tokens`. Unspent deficit carries to the
  caller's next turn, so an item larger than the quantum still runs after a few
  turns. Backlogged callers get equal shares of tokens, not of requests.
- **No banking.** When a caller's queue empties its deficit resets to 0, so a caller
  that goes idle and comes back competes like a fresh caller.

Trade-offs: strict priority can starve batch work indefinitely under sustained
interactive load, by design. Fairness is measured in the caller's declared
`cost_tokens`, not in tokens actually generated, so an underestimating caller gets
more than its share. A larger quantum means fewer turn switches but burstier service
per caller. `remove()` is linear in the caller's queue length.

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

### Engine metrics

The admission layer reads engine state from the model server's Prometheus `/metrics`
page. `backends/vllm_metrics.py` has `parse_engine_metrics(text)`, which returns an
`EngineMetrics`:

| Field | Source series | Rule |
|---|---|---|
| `num_requests_running` | `vllm:num_requests_running` | summed over label sets; required |
| `num_requests_waiting` | `vllm:num_requests_waiting` | summed over label sets; required |
| `kv_cache_usage` | `vllm:kv_cache_usage_perc`, else `vllm:gpu_cache_usage_perc` | highest value over label sets; required |
| `num_preemptions` | `vllm:num_preemptions_total` | summed over label sets; 0 when absent |

Newer servers name the KV metric `kv_cache_usage_perc` and older ones
`gpu_cache_usage_perc`. The parser reads either one and prefers the newer name when
both appear. Its value is a fraction from 0 to 1, whatever the name says. Samples are
matched by name, so histograms and other families are ignored. A missing required
series raises `MetricsParseError`. Defaulting it to 0 would make an overloaded engine
look idle.

`sim/metrics.py` has `render_vllm_metrics(snapshot, model_name="sim", legacy=False)`.
It writes an `EngineSim` snapshot in the same format, with KV usage equal to
`used_blocks / total_blocks`. `legacy=True` writes the older KV metric name. Tests run
the simulator's state through the same parser production uses.

## Async jobs

TODO: the submit/poll contract, where jobs and results are stored, and the delivery
guarantees.

## Autoscaler

TODO: the scaling signal, the policy, and the cost of reacting too fast or too slow.

## Experiments

TODO: the workloads, what each experiment varies, and how to rerun it. Results are in
[RESULTS.md](RESULTS.md).
