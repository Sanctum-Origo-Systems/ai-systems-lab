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

TODO: the backend interface, the real model server, the fake backend, and how the
simulator models batching and token throughput.

## Async jobs

TODO: the submit/poll contract, where jobs and results are stored, and the delivery
guarantees.

## Autoscaler

TODO: the scaling signal, the policy, and the cost of reacting too fast or too slow.

## Experiments

TODO: the workloads, what each experiment varies, and how to rerun it. Results are in
[RESULTS.md](RESULTS.md).
