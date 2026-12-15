# ai-systems-lab

Small, working versions of common AI system designs. Each one has real code and runs on
one PC with a single 24 GB GPU. Those that make sense in the cloud also come with
Terraform for AWS. Each one ends with measured trade-offs, not just a diagram.

## What it teaches

| # | Workstream | What it shows | Status |
|---|---|---|---|
| 00 | Foundation | One layout, one config, one gate, so adding a workstream is copy-and-fill | done |
| 01 | [Inference serving](01-inference-serving/README.md) | An open-weights LLM behind an admission layer: what admission control buys under overload, and what it costs | in progress: the code is merged and the local experiments are done, the AWS run is next |
| 02 | [Evals](02-evals/README.md) | Repeatable tests of how good a model's answers are: when a difference in scores is real, and when an AI judge can be trusted (local only) | in progress: the data types, the statistics and the Langfuse stack are merged, the runner, scorers and reports are being built |
| 03 | Distributed job scheduler | Leases, retries, a dead-letter queue and DAG dependencies on Postgres: what "at least once" means when workers die | planned |
| 04 | GPU scheduling | Bin-packing, gang scheduling, preemption and quotas, compared on one workload trace | planned |
| 05 | Chatbot | A chat app on the 01 serving layer: the cost and latency of conversation state, context and retrieval | planned |
| 06 | Cloud IDE | One sandboxed browser workspace per user, with fast suspend and resume (local only) | planned |

Every workstream gets a `README.md` (design and trade-offs) and a `RESULTS.md`
(measured numbers and what they mean). This table links to them as they land.

## Quick start

Requires Python 3.13 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
./scripts/verify.sh   # lint, format check, tests: the same gate CI runs
```

## License

MIT. See [LICENSE](LICENSE).
