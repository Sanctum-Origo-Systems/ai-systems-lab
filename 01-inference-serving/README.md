# 01: Inference serving

An open-weights LLM behind an admission layer. The question this workstream answers:
what does admission control buy when the model server is overloaded, and what does it cost?

Status: in progress. The code is merged: admission, worker and autoscaler run locally, with
a simulated engine or with vLLM on a GPU. The local experiments are done. The stack ran once on
AWS, for experiments 5 and 6 (cost and cold start), and was destroyed after the run.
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

## Run it locally

```bash
make serve
```

This starts the admission service on `127.0.0.1:8080` with the fake backend. It needs no GPU,
Docker or AWS account. The fake backend simulates the engine's timing and memory limits
and doesn't generate real text. The service stays in the foreground and logs there as
JSON, so run the `curl` commands in a second terminal. Ctrl-C stops it, after waiting up
to 5 seconds for open streams.

Stream a response. `-N` turns off curl's buffering, so tokens show up as they are sent:

```bash
curl -N http://127.0.0.1:8080/v1/generate \
  -H 'Content-Type: application/json' \
  -d '{"prompt": "Describe a fictitious lighthouse.", "max_tokens": 50}'
```

Check that it is ready, and read its metrics:

```bash
curl http://127.0.0.1:8080/readyz
curl http://127.0.0.1:8080/metrics
```

To see a rejection, stop the service and start it with room for one request at a time:

```bash
LAB_TOKEN_BUDGET_CONCURRENCY=1 make serve
```

Then send one long request in the background (1000 tokens, about 10 seconds) and a second
one while the first is still streaming:

```bash
curl -sN -o /dev/null http://127.0.0.1:8080/v1/generate \
  -H 'Content-Type: application/json' \
  -d '{"prompt": "Describe a fictitious lighthouse.", "max_tokens": 1000}' &
sleep 1
curl -i http://127.0.0.1:8080/v1/generate \
  -H 'Content-Type: application/json' \
  -d '{"prompt": "Describe a fictitious harbour.", "max_tokens": 50}'
```

The second request gets a `503` with a `Retry-After` header and the body
`{"error": "over_capacity"}`. Once the first one finishes, the same request is admitted.

To try [per-caller quotas](#caller-quotas), start the service with the example quota file:

```bash
LAB_QUOTA_FILE=01-inference-serving/config/quotas.example.toml make serve
```

`demo-nightly-batch` may only send batch work there, so this `interactive` request gets a
`403`:

```bash
curl -i http://127.0.0.1:8080/v1/generate \
  -H 'Content-Type: application/json' -H 'X-Lab-Caller: demo-nightly-batch' \
  -d '{"prompt": "Describe a fictitious harbour.", "max_tokens": 50}'
```

`/v1/jobs` accepts jobs here too, but they stay `queued`. The default queue and object store
are in this process's memory, where no worker can reach them, and they are lost when the
service stops. Jobs finish only when the admission service and the worker share a real queue
and bucket, which is what the containers below set up.

### In containers

[compose.yaml](compose.yaml) runs `admission`, `worker` and `autoscaler` from one image, with
a local SQS queue and S3 bucket between them. With the default fake backend it needs no GPU or
AWS account. Run all of this from the repository root, and stop `make serve` first, because
both use port 8080. Build the image and create `.env`, then set your own values in it:

```bash
docker build -f 01-inference-serving/services/serving/Dockerfile -t ai-systems-lab/serving:local .
cp .env.example .env   # skip this if you already have one
```

Start the services:

```bash
make up WS=01   # the same as make up WS=01 BACKEND=fake
```

`BACKEND` picks a preset, `deploy/env/local-<name>.env`:

| `BACKEND` | Runs against | Before it works |
|---|---|---|
| `fake` (default) | the simulated engine | nothing |
| `gpu` | vLLM in a container on this machine's GPU | the model, see [below](#vllm-on-this-machines-gpu) |
| `ec2` | vLLM on another machine | `LAB_VLLM_BASE_URL` and `LAB_VLLM_MODEL` in `.env` |

Presets are committed, so they hold defaults and placeholders but no secrets. Real values go
into `.env`, which is read last and wins. A variable exported in your shell wins over both.
Remove such values from `.env` when you switch to another `BACKEND`, or they override its
preset too. The `vllm` container starts only if the preset itself points at it, so an override
in `.env` can't start one.

There is no local `bedrock` preset. The containers' AWS keys are the local object store's, and
real AWS keys never go into local containers (#215), so Bedrock couldn't answer them. To reach
Bedrock from this machine, run the admission service with your own AWS profile instead:

```bash
AWS_PROFILE=<profile> LAB_INFERENCE_BACKEND=bedrock LAB_BEDROCK_MODEL_ID=<model id> make serve
```

The `curl` commands above work unchanged, and `make bench WS=01` runs the
[benchmark](#http-client-and-cli) against the running service. To stop everything, whatever
`BACKEND` it was started with:

```bash
make down WS=01
```

That also stops the shared datastores. Their volumes stay, so stored results survive, but
ElasticMQ keeps its messages in memory and loses them. `make clean WS=01` deletes the volumes
too. Every workstream shares them, so that also deletes what is in the local Postgres.

- **One image.** `services/serving/Dockerfile` installs the locked dependencies in a build
  stage and copies only the virtual environment into the final one, so the image has no uv and
  no source tree. Each service picks its module with its command, as the ECS tasks do.
- **Locked down.** The three services run as user 10001 with a read-only root file system, no
  Linux capabilities and a writable `/tmp` in memory. Only `admission` publishes a port, on
  `127.0.0.1`. The worker and the autoscaler answer `/healthz` on port 9100, inside the Docker
  network only.
- **Build context.** The image builds from the repository root, where `.env` also lives. The
  root `.dockerignore` ignores everything and then allows only the files the build needs.
- **Queue and bucket.** `deploy/compose/elasticmq/elasticmq.conf` declares `lab-jobs` and its
  dead-letter queue. `results-init` creates the `lab-results` bucket and exits.

Trade-offs: sharing one image means every service carries the dependencies of all three, but
there is only one thing to build and pin. With the fake backend each service simulates an
engine of its own. A job runs in the worker's, so admission's metrics don't show it, and jobs
and streams never compete for capacity the way they would on one real server.

### vLLM on this machine's GPU

`make up WS=01 BACKEND=gpu` also starts `vllm`, which serves the official
[Qwen3.5-9B](https://huggingface.co/Qwen/Qwen3.5-9B) at 16-bit. It needs an NVIDIA GPU with
24 GB, a driver from the 580 series or later and the NVIDIA Container Toolkit.

Get the model once, 19 GB, into any folder outside the repository:

```bash
uv run --locked python scripts/fetch_model.py \
  01-inference-serving/services/vllm/qwen3.5-9b.sha256 <model folder>
```

The list pins revision `c202236235762e1c871ad0ccb60c8ee5ba337b9a` and a SHA-256 for every file.
Run the command again to check the folder, or to go on after an interruption. Then put the
folder into `.env`. User 10001 must be able to read it:

```bash
LAB_ENGINE_MODEL_DIR=<model folder, as an absolute path>
```

The first `make up` pulls the vLLM image, about 9 GB. `make up` never downloads a model, and
vLLM runs offline. Loading takes about 2 minutes, and `make up` waits for it. If it fails,
`docker logs ai-systems-lab-vllm-1` says why. `make down WS=01` frees the GPU.

The preset, `deploy/env/local-gpu.env`, holds the limits measured on an RTX 4090. They can be
changed in `.env` or the shell:

| Variable | Preset | Value |
|---|---|---|
| `LAB_ENGINE_MAX_NUM_SEQS` | 16 | requests that run at once. The services read it too, for `engine_metrics` |
| `LAB_ENGINE_MAX_NUM_BATCHED_TOKENS` | 2048 | tokens per engine step, shared by prompts being read and answers being written |
| `LAB_ENGINE_GPU_MEMORY_UTILIZATION` | 0.92 | share of the GPU's memory vLLM may take |
| `LAB_ENGINE_EXTRA_ARGS` | none | more `vllm serve` arguments, separated by spaces. They come last, so they win |

- **Text only, without thinking.** The model can also read images and think before it answers.
  Both are off: the image part would take memory, and thinking would arrive as part of the
  answer and use up `max_tokens`.
- **Keep the limits in step.** `LAB_VLLM_MODEL` and `LAB_VLLM_MAX_MODEL_LEN` set both what vLLM
  serves and what the services ask for. `LAB_TOKEN_BUDGET_CONCURRENCY` is
  `LAB_ENGINE_MAX_NUM_SEQS` plus a few that wait. `LAB_DISPATCH_CONCURRENCY` must be at least
  `LAB_ENGINE_MAX_NUM_SEQS`, or the engine never gets that many. With
  `LAB_ADMISSION_POLICY=engine_metrics` or `off` it must be that plus
  `LAB_ADMISSION_MAX_WAITING`, or vLLM's own queue never fills.
- **Another model** needs its own folder, name and limits, and the two fixed arguments above may
  not suit it. Any format that plain vLLM reads will do, which leaves GGUF out.
- **Locked down like the rest,** with one exception: files in its `/tmp` may be executed,
  because vLLM compiles GPU code at startup. It publishes no port and never restarts by
  itself, so a reboot doesn't take the GPU.

Trade-offs: at 16-bit the weights fill three quarters of the card, so about 16 requests fit at
once. A 4-bit model would leave more room or allow a larger one. But this is the same model,
format and engine as on the EC2 GPU server, so the two can be compared. An earlier version served
a 4-bit GGUF file of a 27B model through a vLLM plugin. [RESULTS.md](RESULTS.md) has its numbers.

## Configuration

Every 01 service loads `ServingSettings` (`settings.py`) from `LAB_*` environment
variables and builds its parts in `composition.py`, the one place that reads settings
to choose adapters. Business code takes the built objects and never reads the
environment.

| Variable | Default | Choices | Requires |
|---|---|---|---|
| `LAB_INFERENCE_BACKEND` | `fake` | `fake`, `vllm`, `bedrock` | `LAB_VLLM_BASE_URL` and `LAB_VLLM_MODEL` for `vllm`, `LAB_BEDROCK_MODEL_ID` for `bedrock` |
| `LAB_VLLM_MAX_MODEL_LEN` | `8192` | | must match vLLM's `--max-model-len` |
| `LAB_BEDROCK_MAX_CONTEXT_TOKENS` | `8192` | | must not exceed the Bedrock model's context window |
| `LAB_ADMISSION_POLICY` | `token_budget` | `engine_metrics`, `token_budget`, `off` | |
| `LAB_QUEUE_BACKEND` | `memory` | `memory`, `sqs` | `LAB_JOB_QUEUE_URL` for `sqs` |
| `LAB_OBJECT_STORE_BACKEND` | `memory` | `memory`, `s3` | `LAB_RESULTS_BUCKET` for `s3` |
| `LAB_AUTOSCALER_ACTUATOR` | `dry_run` | `dry_run`, `asg` | `LAB_ASG_NAME` for `asg` |
| `LAB_HTTP_HOST`, `LAB_HTTP_PORT` | `127.0.0.1`, `8080` | | |
| `LAB_MAX_REQUEST_BYTES` | `1048576` | at least 1 | |
| `LAB_SERVICE_NAME` | `lab-serving` | | |
| `LAB_ADMISSION_MAX_WAITING`, `LAB_ADMISSION_MAX_KV_USAGE`, `LAB_ADMISSION_RETRY_AFTER_S` | `4`, `0.9`, `1` | | |
| `LAB_ENGINE_MAX_NUM_SEQS` | `8` | at least 1 | must match vLLM's `--max-num-seqs`. Compose passes the one value to both |
| `LAB_TOKEN_BUDGET_TOKENS`, `LAB_TOKEN_BUDGET_CONCURRENCY` | `32768`, `32` | | |
| `LAB_DISPATCH_CONCURRENCY` | `16` | | |
| `LAB_QUOTA_FILE` | unset, so no quotas | path of a TOML file, see [Caller quotas](#caller-quotas) | |
| `LAB_LOG_PAYLOADS` | `false` | | |
| `LAB_METRICS_BIND`, `LAB_METRICS_PORT` | `127.0.0.1`, `9100` | address of the worker's and the autoscaler's health server | |
| `LAB_WORKER_IDLE_S` | `1` | above 0 | |
| `LAB_AUTOSCALER_INTERVAL_S` | `15` | above 0 | |
| `LAB_AUTOSCALER_TARGET_BACKLOG` | `4` | above 0 | |
| `LAB_AUTOSCALER_KV_LOW`, `LAB_AUTOSCALER_KV_HIGH` | `0.3`, `0.8` | above 0, at most 1 | low not above high |
| `LAB_AUTOSCALER_MIN_REPLICAS`, `LAB_AUTOSCALER_MAX_REPLICAS` | `0`, `1` | at least 0 | minimum not above maximum |
| `LAB_AUTOSCALER_COOLDOWN_S` | `300` | at least 0 | |

`LAB_AUTOSCALER_KV_LOW` can't be 0. The policy scales down only while cache use is below it,
so 0 would keep a paid server running for good.

The `memory` queue belongs to one process. A worker or autoscaler started with the default
`LAB_QUEUE_BACKEND` runs but never sees a job.

A missing required variable, a value or combination outside the choices, a quota file that
can't be used, or a URL or region that a client refuses raises `SettingsError` at startup
naming the variable, so a bad combination fails before the service takes traffic.
`build_backend` looks the backend up in `BACKEND_BUILDERS`, which registers `fake`, `vllm` and
`bedrock`. The vllm builder serves local and EC2 deployments alike; only `LAB_VLLM_BASE_URL`
differs. `LAB_VLLM_MODEL` is vLLM's `--served-model-name` and goes out as `model` in every
request, and `LAB_VLLM_MAX_MODEL_LEN` becomes the backend's `max_context_tokens`. The bedrock
builder calls the model that `LAB_BEDROCK_MODEL_ID` names in `LAB_AWS_REGION`, and
`LAB_BEDROCK_MAX_CONTEXT_TOKENS` becomes its `max_context_tokens`. The fake backend uses a
Qwen2.5-7B-shaped KV cache (57,344 bytes per token) sized by `LAB_FAKE_KV_BUDGET_TOKENS`
(default 4,096), with `LAB_FAKE_MAX_NUM_SEQS` (default 8) and `LAB_FAKE_STEP_MS` (default 10).
The defaults are deliberately small, so preemption and admission pressure show up in tests and
demos. Building the SQS and S3 adapters and the bedrock backend only creates boto3 clients, and
building the vllm backend only creates an `httpx.AsyncClient`. None of them makes a network
call until first use.

## Admission

Admission decides at once: a request is accepted or refused, never parked without an answer.
A refusal says which limit was hit. 429 means this caller sent too much, 503 means the service
is full. An accepted request may still wait for a [dispatch slot](#fair-dispatch), where callers
take turns and interactive work goes first.

**What it buys, as measured.** On a 4090 that runs 8 requests at once, 32 clients without
admission wait 25 s at the median for a first token. With `token_budget` capped at 12 requests,
accepted ones wait 3.4 s and throughput drops by 4%. But 7 of 10 requests give up after three
retries. Admission doesn't add capacity. It decides whether overload shows up as waiting or as
refusals. The layer itself costs nothing measurable.

**Choosing a policy**

| Policy | Use it | Watch out |
|---|---|---|
| `token_budget` | by default, with any engine. Set `LAB_TOKEN_BUDGET_CONCURRENCY` to the engine's `max_num_seqs` plus the few requests you accept to have waiting | The default of 32 is far too high for an engine that runs 8: it was as slow as no admission |
| `engine_metrics` | with an engine that reports metrics, with `LAB_ENGINE_MAX_NUM_SEQS` set to what it runs at once | Before it counted the requests it had admitted, 64 simultaneous requests were all admitted with a limit of 4. It hasn't been measured since |
| `off` | as the baseline | The queue builds in the engine, where callers don't take turns |

Keep `LAB_DISPATCH_CONCURRENCY` at the engine's `max_num_seqs` if callers must be treated
fairly. With more slots the queue forms in vLLM, which serves first come, first served. In the
experiment a light caller then waited 25 s instead of 9 s. `engine_metrics` needs more slots than
that, so it and fair dispatch work against each other.

### HTTP API

`create_app(settings, backend, policy, clock, registry, quotas=None, dispatcher=None, jobs=None)`
in `admission/app.py` returns the FastAPI app. The caller builds the parts, and the app takes no
configuration from the environment. Without `quotas` there are no per-caller limits. Without
a `dispatcher` the app builds one with `settings.dispatch_concurrency` slots, so
[fair dispatch](#fair-dispatch) is always on. Without `jobs` the two `/v1/jobs` routes don't
exist. Its metrics live only on `registry`. The schema and docs pages are off, and every
response carries `X-Request-ID`.

| Route | Answer |
|---|---|
| `POST /v1/generate` | The generated tokens as server-sent events, or one of the errors below |
| `POST /v1/jobs` | 202 `{"job_id": "..."}` once the request is stored and queued, or an error. See [Async jobs](#async-jobs) |
| `GET /v1/jobs/{job_id}` | 200 with the job's status, and its result once it is done, or 404 `{"error": "not_found"}` |
| `GET /healthz` | 200 `{"status": "ok"}` while the process is up |
| `GET /readyz` | 200 `{"status": "ok"}` if `backend.health()` is true, else 503 `{"status": "unavailable"}`, also when it raises |
| `GET /metrics` | The registry in the Prometheus text format |

The body of `POST /v1/generate` is a JSON object sent with a JSON content type. Types are
strict, so `"16"`, `true` and `16.0` are not integers. Unknown fields are ignored.

| Field | Type | Rule |
|---|---|---|
| `prompt` | string | required, at least 1 character, no lone surrogates |
| `max_tokens` | integer | required, 1 to 4096 |
| `priority` | string | `interactive` (default) or `batch` |

The optional `X-Lab-Deadline` header is the time after which the caller no longer wants the
answer, in absolute epoch seconds: 1 to 11 digits, then optionally a dot and 1 to 9 more.
Eleven digits reach the year 5138, so a millisecond timestamp is refused instead of meaning
"never". Without the header there is no deadline. A deadline has passed once the server's
clock is at or after it.

The optional `X-Lab-Caller` header names the caller whose quota the request uses, as
described in [Caller quotas](#caller-quotas). The checks run in this order: the deadline
header's format, the body, the deadline, the quota, the policy.

| Status | Body | When |
|---|---|---|
| 400 | `{"error": "invalid_deadline"}` | `X-Lab-Deadline` is malformed or repeated. Sent before the body is read |
| 413 | `{"error": "request_too_large"}` | The body is over `LAB_MAX_REQUEST_BYTES`. Sent with `Connection: close` and without reading the rest of the body. Like a 422, it is neither counted nor logged |
| 422 | `{"error": "invalid_request", "fields": [...]}` | `fields` is the sorted names of the known fields that failed, or `[]` if the body isn't a JSON object in UTF-8 or the content type isn't JSON |
| 504 | `{"error": "deadline_exceeded"}` | The deadline had passed by the time the body was read. No `Retry-After`, because the same deadline can't succeed later |
| 403 | `{"error": "priority_not_allowed"}` | An `interactive` request from a caller whose quota allows only `batch`. No `Retry-After` |
| 429 | `{"error": "over_quota"}` | The caller is over its own quota. `Retry-After` says how long to wait. It is missing if the request is larger than the whole quota, because waiting doesn't help |
| 503 | `{"error": "over_capacity"}` | The policy rejected the request. `Retry-After` is the decision's `retry_after_s`, or 1 |
| 500 | `{"error": "internal"}` | The policy raised, or the request failed before its stream started |

A 400 or 422 is sent before the policy is asked, so it changes no metrics and logs nothing.
Every other `/v1/generate` request is counted once by final status and logged once. A 504 counts as
`deadline_exceeded`, and a 403 or 429 as `rejected_quota`. Those three reach neither the
policy nor the backend, so they aren't counted as admission decisions. A deadline that
passes after admission, even while the request waits for a dispatch slot, ends the 200
response with an `error` event instead, as described in
[Streaming an admitted request](#streaming-an-admitted-request). The app raises
`lab_inflight_tokens` when a request is admitted. The stream's cleanup lowers it and
releases the reservation. If the request fails or is cancelled before the stream takes
over, the app does both itself.

Trade-offs: error bodies carry fixed codes and never the prompt, the rejection reason or an
exception message. A client can't tell why it was rejected, and an operator has to look up
the request id in the log. Invalid requests are invisible in the metrics, so a client that
keeps sending bad bodies doesn't show up there. A request cancelled while the policy is
still deciding is neither counted nor logged. TTFT starts before the body is read, so a
slow upload counts towards it. `LAB_MAX_REQUEST_BYTES` limits the size of a body: the app
refuses a larger `Content-Length` without reading anything, and otherwise counts the bytes
and stops reading as soon as they pass the limit. That bounds the memory one request's body
can take, not the number of requests uploading at once. An absolute deadline
includes the time a request spends on the network, but the client's and the server's clocks
must roughly agree. If the client's clock is behind, live requests expire early. If it is
ahead, the engine keeps working after the client has given up.

### Caller quotas

The policy protects the engine. It doesn't stop one caller from using the whole budget, or
a batch caller from sending `interactive` traffic. `admission/quotas.py` limits each caller
before the policy is asked, so a caller over its quota never consumes service capacity. The
two rejections are distinct: `429` means this caller sent too much, `503` means the service
is full.

**`X-Lab-Caller` is declared by the client and not authenticated.** Anyone who can reach the
service can use a listed caller's name and quota. Quotas protect against mistakes and noisy
neighbours, not attackers. `read_caller(values)` accepts exactly one value of 1 to 64
characters of `[A-Za-z0-9._-]`. Anything else, including a missing or repeated header, is
the caller `anonymous`, not an error.

To turn quotas on, set `LAB_QUOTA_FILE` to the path of a TOML file. A relative path is
relative to the directory the service starts in, which for `make serve` is the repository
root. `composition.build_app` loads the file with `QuotaBook.from_toml(path, clock)` once, at
startup, so a change to it needs a restart. Without the variable there are no quotas. If it
is set but empty, startup fails, so a blank value can't turn quotas off unnoticed.
[config/quotas.example.toml](config/quotas.example.toml) is a complete example. Two of its
tables:

```toml
[default]
tokens_per_minute = 20000
max_concurrency = 4
max_priority = "interactive"

[callers.demo-nightly-batch]
tokens_per_minute = 60000
max_concurrency = 8
max_priority = "batch"
```

`[default]` is required, and so are all three keys in every table. A bad value, an unknown
key or table, a caller name that breaks the header's rule or an unreadable file raises
`SettingsError` naming `LAB_QUOTA_FILE` and the problem.

**Unlisted callers share one quota.** Every caller without a table draws on the same
`[default]` token bucket and concurrency count. The client picks its own name, so a quota
per unlisted name could be escaped by changing the name on each request, and memory would
grow with every new name.

`check(caller, estimate, priority)` returns a `Decision`. An admission takes
`estimate_tokens(request)` from the caller's bucket and one concurrency slot. A rejection
takes nothing. The checks run in order, and the first match is the reason in the log record:

| Reason | Status | `Retry-After` |
|---|---|---|
| `priority_not_allowed` | 403 | none |
| `request_exceeds_quota`: larger than `tokens_per_minute`, so it can never fit | 429 | none |
| `quota_concurrency_full` | 429 | 1, because when a slot will free up isn't known |
| `quota_tokens_exhausted` | 429 | whole seconds until enough tokens refill, rounded up |

The bucket holds up to `tokens_per_minute`, starts full and refills continuously on the
injected clock. If the clock moves backwards, nothing is added or removed. A bucket that is
short by at most one millisecond of refill counts as full enough, so a caller that waits
exactly `Retry-After` seconds isn't refused because of float rounding in the time.

`release(caller, refund_tokens=0)` frees the slot, and the app calls it exactly once per
request that passed the check. When the stream ends, in any way, nothing is refunded. When
the policy rejects the request or raises, or the request fails or is cancelled before its
stream takes over, the tokens are refunded too, because no work was done.

Trade-offs: callers are charged for `max_tokens`, not for what was generated, so one that
asks for long outputs and stops early runs out sooner than its output suggests. A full bucket
can be spent at once and refills meanwhile, so a caller can use nearly twice
`tokens_per_minute` within one minute. One noisy unlisted caller can use up the shared quota
for all the others, until it or they get a table of their own. Usage lives in the process's
memory, so a restart fills every bucket and each replica counts separately. The caller name
is never a metric label and isn't in the log record, so neither shows which caller was
rejected.

### Policies

`admission/policy.py` defines the `AdmissionPolicy` protocol: `async decide(request)`
returns a `Decision(admit, status, reason, retry_after_s)`, `on_first_token(request)` is
called when an admitted request's first token arrives from the backend,
`release(request)` is called once an admitted request ends, and `inflight_tokens` is the
number of tokens reserved for admitted requests that have not been released. A capacity
rejection is always `503` with the configured `retry_after_s`. `429` is never used for
capacity.

- **`OffPolicy`** admits everything. It is the baseline.
- **`EngineMetricsPolicy(backend, max_num_seqs, max_waiting, max_kv_usage, retry_after_s)`**
  reads `backend.engine_metrics()` on every decision. The checks run in order, and the
  first match is the reason. With no metrics it fails closed with
  `engine_metrics_unavailable`: a layer that can't see the engine doesn't admit blindly.
  It rejects with `engine_queue_full` when `num_requests_waiting >= max_waiting` (the
  primary signal), and again with `engine_queue_full` when `num_requests_running +
  num_requests_waiting + pending >= max_num_seqs + max_waiting`. Last, it rejects with
  `kv_cache_full` when `kv_cache_usage >= max_kv_usage`.

  `pending` is the number of requests the policy has admitted that have had neither a
  first token nor a release. The engine's counts move only once a request reaches it,
  so without `pending` every request decided on the same metrics would pass. With an
  idle engine that runs 8 and a waiting limit of 4, 64 requests decided together admit
  12. `max_num_seqs` is in the sum because counting `pending` against the waiting limit
  alone would admit only 4 to an idle engine that runs 8. A request stops counting at
  its first token or its release, whichever comes first, and only once. The checks and
  the count happen with nothing awaited between them, and no lock is held while the
  metrics are read.
- **`TokenBudgetPolicy(budget_tokens, max_concurrency, clock, retry_after_s,
  throttle_factor=0.5, throttle_cooldown_s=10)`** reserves `estimate_tokens(request)`
  for each admitted request and returns it on `release`. A request is admitted when
  `inflight_tokens + estimate_tokens(request) <= effective budget` (an exact fit is
  admitted) and fewer than `max_concurrency` requests are in flight. The checks run in
  order, and the first match is the reason. `request_exceeds_budget` means the request
  alone is larger than the configured `budget_tokens`, so it can never fit.
  `concurrency_full` means the cap has been reached. `token_budget_full` means the
  request doesn't fit the effective budget right now. A release with nothing to return,
  such as a double release, raises `ValueError`. `on_throttled()` cuts the effective
  budget to `max(1, floor(budget_tokens * throttle_factor))` until
  `throttle_cooldown_s` has passed on the injected clock. Each new call restarts the
  cooldown, and the cuts never compound. Throttling evicts nothing that is already in
  flight.

`OffPolicy` and `EngineMetricsPolicy` reserve no tokens, so both keep `inflight_tokens`
at 0. `on_first_token` does nothing in `OffPolicy` and `TokenBudgetPolicy`.

`policy_from_settings(settings, backend, clock)` builds the policy that
`LAB_ADMISSION_POLICY` names. It feeds `TokenBudgetPolicy` from `LAB_TOKEN_BUDGET_*`
and `LAB_ADMISSION_RETRY_AFTER_S`, and feeds `EngineMetricsPolicy` from
`LAB_ENGINE_MAX_NUM_SEQS` and `LAB_ADMISSION_*`. If `engine_metrics` is selected on a backend whose
`capabilities.engine_metrics` is False, it raises `SettingsError` at construction, and
the message names `LAB_ADMISSION_POLICY`, `LAB_INFERENCE_BACKEND` and the backend.
Without that check, every request would be rejected as `engine_metrics_unavailable`.

`admission/estimate.py` estimates cost without a tokenizer.
`estimate_prompt_tokens(text)` is `ceil(len(text.encode()) / 4)`. It counts UTF-8
bytes, not characters, so CJK and emoji text is charged more per character.
`estimate_tokens(request)` adds `max_tokens`, so a request is charged for its longest
possible output.

Trade-offs: `EngineMetricsPolicy` counts a request twice, in the engine's metrics and in
`pending`, from when the engine takes it until its first token. So it is a little too
strict while prompts are being read. It needs `LAB_ENGINE_MAX_NUM_SEQS` to match the
engine: set lower, the engine runs less than it could, and set higher, more requests wait
in it. Failing closed turns a metrics outage into a full outage. The byte estimate is wrong by
a model-dependent factor, and its error is systematic, not random.
`TokenBudgetPolicy` needs no engine signal, but it charges every request its full
`max_tokens` up front. Requests that stop early leave the budget under-used until they
are released. Its budget is fixed, so it doesn't follow the engine's real KV pressure.

### Streaming an admitted request

`admission/streaming.py` sends an admitted request's events to the client as
server-sent events and returns its reservation exactly once, however the response ends.

- **Wire format.** `encode_event(event)` writes `data: {}` and a blank line. The JSON has
  `type` and only that type's fields: `text` for `token` and `error`, `prompt_tokens` and
  `output_tokens` for `usage`, `finish_reason` for `done`.
- **`AdmittedStreamResponse(backend, policy, request, clock, on_finish, dispatcher=None)`**
  always answers 200 with `Cache-Control: no-store`. With a `dispatcher` it sends the status
  line, waits for a slot, and only then calls `backend.stream(request)`. Without one it
  doesn't wait. A failure is a final `error` event whose `text` is a
  fixed code: `throttled` for `BackendThrottled`, which also calls `policy.on_throttled()`
  if the policy has it, and `backend_error` for anything else, including a stream that
  ends early. The backend's own message is never sent, because it may quote the prompt.
- **First token.** When the backend's first token arrives, before it is sent, the response
  calls `policy.on_first_token(request)`, once.
- **Expiry.** If `request.deadline` passes on the injected clock before `done` or `error`
  was sent, the read or send in progress is cancelled and the backend stream is closed,
  which aborts the request upstream. Then an `error` event with the text
  `deadline_exceeded` ends the response, which is still a 200. No tokens follow. This also
  covers a deadline that passes before the first byte, while the backend is silent, or
  while the client isn't reading. Those last sends get at most 5 seconds in total. If the
  deadline passes while the request waits for a slot, that event is the only one, and the
  backend is never called.
- **Disconnect.** When the client leaves, the backend stream is closed, which aborts the
  request upstream, and nothing more is sent. A client that leaves while its request waits
  for a slot never reaches the backend.
- **Cleanup** closes the backend stream if it was opened and expiry hasn't closed it,
  releases the slot if one is held, calls `policy.release(request)`, then calls
  `on_finish(StreamOutcome)`. Each step runs even if an earlier one raises. The close gets
  at most 5 seconds, and its errors are ignored. The slot comes after the close so that the
  engine doesn't get a new request while it still runs the old one.
- **`StreamOutcome`** has `status`, the number of token events sent, the first and last
  token times on the injected clock, `error_type`, the name of the exception type the
  backend raised, and `error_code`, that exception's `code` if it was a `BackendError` that
  had one. `status` is `ok` once `done` was sent, and `error` once the `error` event
  of a backend failure was sent. Before either, whatever ended the stream first decides:
  `deadline_exceeded` if the deadline passed, always without an `error_type` or
  `error_code`, or
  `cancelled` if the client left or the task was cancelled. The module logs nothing and
  records no metrics. That is the caller's job.

Trade-offs: the 200 goes out before the backend answers, so a client has to read the
stream to learn that the request failed. A fixed error code protects the prompt but gives
the client nothing to debug with. A backend that hangs on close holds its reservation and
slot for up to 5 seconds, and after that the engine may still be working on a request that
neither the policy nor the dispatcher counts. A request that expires mid-stream can hold
both for up to 10 seconds past its deadline: 5 to close the stream and 5 to send the last
event. The deadline doesn't interrupt the status line or the empty body after `done`. A
client that stops reading at the status line holds its reservation, and one that stops at
the empty body also holds its slot, until it disconnects.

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

### Fair dispatch

`admission/dispatch.py` holds `Dispatcher(scheduler, slots)`, which puts the fair scheduler
between admission and the backend. At most `slots` admitted requests run on the backend at
once, and the others wait in the order `FairScheduler` picks. The app uses
`LAB_DISPATCH_CONCURRENCY` slots, 16 by default, and every admitted request goes through it.

- **`await acquire(request)`** queues the request under its caller and priority, at a cost
  of `estimate_tokens(request)`, and returns a slot. If one is free it returns at once.
- **`release(slot)`** frees the slot and grants it to the next request in the same call, so
  a slot is never free while a request waits. Releasing a slot that isn't held raises
  `ValueError`.
- **Leaving the queue.** The dispatcher has no clock. A deadline or a disconnect reaches it
  as cancellation of `acquire`. The request then gives up its place, and a slot granted at
  the same moment goes to the next request.
- **What a waiting request holds.** It was admitted, so it keeps its policy reservation, its
  quota slot and its share of `lab_inflight_tokens`. If it ends in the queue, its quota
  tokens aren't refunded.
- **`free_slots` and `waiting`** are the number of slots not held and of requests queued
  without one.

**The admission policy bounds the queue**, not the dispatcher. `token_budget` admits at most
`LAB_TOKEN_BUDGET_CONCURRENCY` requests, so at the defaults (32 and 16) up to 16 run and 16
wait. `engine_metrics` counts the requests that wait for a slot as `pending`, so it admits
no more than `LAB_ENGINE_MAX_NUM_SEQS` plus `LAB_ADMISSION_MAX_WAITING` that haven't had a
first token. `off` puts no limit on how many wait.

**Slots for `engine_metrics` and `off`.** `engine_metrics` rejects on the engine's own
waiting queue, which can't form if there are fewer slots than the engine runs at once. With
that policy, or when measuring `off`, set `LAB_DISPATCH_CONCURRENCY` to at least the engine's
maximum running requests plus `LAB_ADMISSION_MAX_WAITING`. The defaults meet this for the
fake backend, which needs 8 + 4.

Trade-offs: more slots keep the engine's batch full but leave more of the ordering to the
engine, which serves in arrival order. Fewer slots give fairer order but can leave the engine
idle. Fairness is counted in tokens and a turn is 512 of them, so a light caller may wait
behind several small requests from a heavy one. Running streams are never preempted, so an
`interactive` request still waits for a slot that a `batch` request holds. Callers are the
names clients declare in `X-Lab-Caller`, so a client that changes its name on every request
gets a turn for each name. Nothing is sent between the status line and the first event, so a
proxy with an idle timeout can cut a long wait, which counts as `cancelled`. There is no
metric for the wait itself. It shows up in `lab_ttft_seconds`.

### Metrics and request logs

`admission/app_metrics.py` holds the helpers the admission app records with.
`AdmissionMetrics(registry, backend_name)` creates every metric on the registry it is
given:

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `lab_admission_decisions_total` | counter | `decision`: `admitted`, `rejected` | Policy decisions |
| `lab_requests_total` | counter | `status`: `ok`, `rejected_capacity`, `rejected_quota`, `deadline_exceeded`, `cancelled`, `error` | Each request once, by final status |
| `lab_ttft_seconds` | histogram | `backend` | Handler start to first token, including the wait for a dispatch slot, for any stream that produced one |
| `lab_tpot_seconds` | histogram | `backend` | `(last - first) / (tokens - 1)`, for `ok` streams with at least 2 tokens |
| `lab_inflight_tokens` | gauge | | Estimated tokens admitted and not yet released |

The request id and caller are never labels, because clients choose them and each new
value would add a series. The gauge counts admissions and releases itself instead of
reading the policy's `inflight_tokens`, so it also works under policies that reserve
nothing.

`log_request` writes one INFO record per request on the logger `lab_serving.admission`.
A failure logs only the exception's type name as `error_type`, because an upstream error
message can quote the prompt, and the backend's code for it as `error_code` when there is
one: the AWS error code, such as `ThrottlingException`, the type of the exception that
caused it, such as `ConnectionClosedError`, or `http_<status>` from vLLM. A `BackendError`
keeps a `code` only if it is a short identifier (a letter, then up to 63 letters, digits,
`_` and `.`), and `log_request` checks it again, so free text can't get in. The cost is that
the log alone may not explain a failure. The prompt
is logged only when the caller passes `log_payloads=True` (from `LAB_LOG_PAYLOADS`), and
generated text is never logged.

### Tracing

Tracing shows where one request or job spent its time. For a `/v1/generate` request that is
deciding, waiting for a dispatch slot or generating. It is off by default. A service then has no
exporter, no extra thread and no connection.

**Turning it on.** Set `OTEL_EXPORTER_OTLP_ENDPOINT` to the base URL of an OpenTelemetry
collector that accepts OTLP over HTTP. On AWS, `enable_tracing = true` in
`deploy/terraform/01-app` sets it, and the collector in each task sends the spans to X-Ray. The
autoscaler has no spans, because its log lines already say why it decided something.

**Locally.** `make up WS=00 OBS=1` (or `OBS=gpu`) also starts Tempo, which keeps traces for
72 hours on the `tempodata` volume. Set `OTEL_EXPORTER_OTLP_ENDPOINT=http://tempo:4318` in
`.env`, as the commented line in `.env.example` shows, then start 01 with `make up WS=01`. In
Grafana on `127.0.0.1:3000`, open Explore, pick Tempo and search by service name, `admission`
or `worker`. A span links to the log lines of its trace in Loki, and a log line with a
`trace_id` links back to its trace. Sampling works as on AWS, below. Without the variable
nothing changes: the services have no exporter and never connect to Tempo.

| Span | Parent | Covers | Attributes |
|---|---|---|---|
| `admission.request` | none | A valid `POST /v1/generate`, from the start of the handler until its one status is counted | `lab.status`, `lab.backend`, `lab.priority`, `lab.prompt_tokens`, `lab.output_tokens`, and `lab.error_code` when the status is `error` and the backend gave a code |
| `admission.decide` | `admission.request` | The admission policy's decision | `lab.admitted` |
| `admission.queue_wait` | `admission.request` | Waiting for a dispatch slot, also when one is free at once | none |
| `backend.stream` | `admission.request` | As in the worker, below | `lab.backend`, `lab.output_tokens`, and `lab.error_code` as in the worker |
| `jobs.submit` | none | A valid `POST /v1/jobs`, from the start of the handler | `lab.status`, `lab.priority`, and `lab.job_id` once accepted |
| `worker.job` | none | One message, from receiving it to its outcome | `lab.job_id` if the message holds a valid one, `lab.attempt`, and `lab.outcome` unless `run_once` raised |
| `backend.stream` | `worker.job` | One generation, from opening the stream until it is closed. The event `first_token` marks the first token | `lab.backend`, `lab.output_tokens`, and `lab.error_code` when the backend raised a `BackendError` with a code |

`lab.status` and `lab.outcome` hold the same values as the logs of
[requests](#metrics-and-request-logs) and [jobs](#async-jobs). `lab.output_tokens` counts the
`token` events, also for a generation that failed.

A request that is over its quota or past its deadline on arrival has no child spans. One that is
refused before it is known to be valid (400, 413 or 422) has no span, and neither have
`/healthz`, `/readyz`, `/metrics` and `GET /v1/jobs/{id}`. A request cancelled while the policy
decides has no `lab.status`, because it isn't counted under any status either.

A job isn't one trace. It can wait in the queue for hours, so `worker.job` starts a trace of its
own, and `lab.job_id` connects the two. While a span is open, each log line carries its
`trace_id`.

**Errors.** A span whose work raised has the status `ERROR` with the exception's type name. A
backend that yields `error` or ends early gives `ERROR` without a description. A cancellation
isn't a failure and leaves the status unset, and neither is a client that leaves or a deadline
that passes. An `admission.request` whose `lab.status` is `error` is `ERROR` too. In the worker,
a failed generation marks `backend.stream` only: `worker.job` handled its message, and
`lab.outcome` says `retry` or `failed`.

**What a span never holds.** The prompt, the generated text, the caller, the request id and
exception messages. Clients choose the request id, so it can hold anything. The log line has
both ids, which leads from one to the other. The tracer provider isn't registered globally,
because libraries such as FastAPI would then create spans of their own and record what a client
puts in a URL. `create_app` also turns FastAPI's own telemetry off. A `traceparent` header is
ignored, so a client can't decide what gets traced. The cost is that a trace never continues one
the client started.

**Without a working collector.** Spans are exported in batches on a thread of their own, and a
full queue drops spans. A slow or missing collector therefore costs spans, and never delays a
request or a job or changes its result. Only stopping waits: `labkit.tracing.shutdown_tracing`
sends the last spans and gives up after 5 seconds. The SDK alone would wait up to 30, which is as
long as ECS waits before it kills a task.

**Sampling.** The default records every trace, and X-Ray bills per trace. Before a load test,
lower the share, for example to 1%:

```bash
OTEL_TRACES_SAMPLER=parentbased_traceidratio
OTEL_TRACES_SAMPLER_ARG=0.01
```

On AWS both go into `admission_env` and `worker_env`. The trade-off is that a rare failure is
then probably not traced. Its log line is still there, with the `trace_id` of a trace that was
never sent.

## Backends and the engine simulator

A backend turns a request into a stream of events, behind one interface in `backends/base.py`.
Settings pick one of three: `fake` simulates an engine for tests, `vllm` calls a vLLM server by
URL, here or on EC2, and `bedrock` calls Amazon's managed models. Admission, the worker and the
benchmarks don't know which one they have. Bedrock reports no engine metrics, so with
it the `engine_metrics` policy refuses to start.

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

### Fake backend

`backends/fake.py` holds `FakeBackend(sim_config, clock, step_seconds=0.01,
prefill_seconds_per_token=0.0, max_context_tokens=8192)`, the `InferenceBackend` tests
use. It runs an `EngineSim` and maps its steps to time on the injected clock.

- `stream(request)` adds the request to the simulator. The stream yields one `token`
  event per emitted token (text `" tok{n}"`), then `usage` and `done` with
  `finish_reason="length"`. `stream()` raises `BackendError` for a request the cache
  could never hold, one whose `prompt_tokens + max_tokens` exceeds `max_context_tokens`,
  or a `request_id` that still has an open stream. An id can be reused once its stream
  ends.
- One driver task advances the simulator while it holds any sequence: `step()`, then
  `clock.sleep(step_seconds + prefill_tokens * prefill_seconds_per_token)`, then each
  stream gets the tokens of that step. A step that admits a long prompt delays the next
  token of every running stream.
- Closing a stream before `done`, with `aclose()` or by cancelling the consuming task,
  calls `sim.abort()`, which frees its batch slot and KV blocks at once. If the driver
  task fails, every open stream raises `BackendError`, and the next stream starts a new
  driver.
- `engine_metrics()` converts the simulator snapshot to `EngineMetrics`, and
  `metrics_text()` renders it with `render_vllm_metrics`. Capabilities report
  `engine_metrics=True` and `prefix_caching=False`. `health()` is always true.

With a `VirtualClock`, two runs with the same requests give the same events at the
same times. Trade-off: there is one fixed cost per step and one per prefill token. Batch
size doesn't slow decoding, so the fake shows queueing and preemption but not how
throughput bends as the batch grows.

### vLLM backend

`backends/vllm.py` holds `VllmBackend(base_url, model, http_client, max_context_tokens)`,
the `InferenceBackend` for a vLLM server's OpenAI-compatible API. The caller owns the
`httpx.AsyncClient` and its timeouts. `composition.build_backend` builds it for
`LAB_INFERENCE_BACKEND=vllm` with a client bound to `LAB_VLLM_BASE_URL`, timeouts of
5 s to connect, 60 s to read, 10 s to write and 5 s for a pool slot, and no transport
retries.

- `stream(request)` POSTs a streaming chat completion to `/v1/chat/completions` with
  `X-Request-Id` set to the request id and `stream_options.include_usage` on. Each
  non-empty content delta is one `token` event. Role-only and empty deltas yield
  nothing, so they never count as the first token. `[DONE]` yields `usage`, with
  `completion_tokens` as `output_tokens`, then `done`, carrying the last
  `finish_reason`. `usage` waits for `[DONE]` because a stream that breaks after the
  usage chunk has to end in `error`, and the contract forbids `error` after `usage`.
- Before a 2xx response, failures raise. 429 and 503 raise `BackendThrottled`, with
  `retry_after_s` from a numeric `Retry-After` header or `None`. Other statuses and
  transport failures raise `BackendError`. Messages name the status, never the body. The
  error's `code` is `http_<status>`, or the httpx exception type for a transport failure.
- After a 2xx response, failures end the stream with an `error` event. That covers a
  transport failure, a malformed chunk, no `[DONE]`, or `[DONE]` without a usage chunk.
- Closing the stream early closes the HTTP response, and vLLM aborts the request. The
  adapter never retries. Retry policy belongs to the caller, which sees `retry_after_s`.
- `engine_metrics()` reads `/metrics` through `parse_engine_metrics`, and `health()`
  is true only for a 200 from `/health`. Neither raises: a failure is `None` or `False`.
  Capabilities report `engine_metrics=True` and `prefix_caching=True`.

Tests replay `tests/fixtures/vllm_chat_stream.txt`, a stream in vLLM's recorded SSE
format with fictitious content, through `httpx.MockTransport`. No server is needed.

### Bedrock backend

`backends/bedrock.py` holds `BedrockBackend(model_id, client, max_context_tokens=8192)`,
the `InferenceBackend` for a managed model behind Amazon Bedrock's ConverseStream API.
`composition.build_backend` builds it for `LAB_INFERENCE_BACKEND=bedrock` with a boto3
`bedrock-runtime` client: 5 s to connect, 60 s to read, one attempt per call, and a pool of
`POOL_CONNECTIONS` (10) connections kept for reuse. boto3's own retries are off because
they would hide the throttling signal that admission acts on.

- `stream(request)` sends the prompt as one user message with `max_tokens` as
  `inferenceConfig.maxTokens`. Each `contentBlockDelta` with non-empty text is one
  `token` event. Reasoning deltas, tool-use deltas and every other event yield nothing.
  When the stream ends it yields `usage`, then `done`. `stopReason` maps `max_tokens` to
  `length`, and `end_turn` and `stop_sequence` to `stop`. Other values pass through.
- If the `converse_stream` call fails, `stream` raises: `BackendThrottled` for
  `ThrottlingException`, with `retry_after_s=None`, and `BackendError` for the rest.
  Throttling reported inside the stream before the first token also raises
  `BackendThrottled`.
- Any other failure in the stream, and throttling after the first token, ends it with an
  `error` event. So does a stream with no `messageStop` or no integer usage counts.
- Messages carry the AWS error code or the exception type, never AWS's message text,
  which can quote the prompt. The raised errors carry the same as `code`, which the request
  log and the spans show as `error_code`.
- **A dead pooled connection is retried.** A NAT gateway drops a connection after 350 s
  without traffic and answers its next packet with a reset. The service reaches Bedrock
  through `base`'s NAT gateway, so after a quiet spell the pooled connections are dead, and
  the first calls on them fail in milliseconds: with `ConnectionClosedError` when the
  connection is reset, or with `SSLError` when it is closed during the TLS handshake.
  Neither comes with a response, so such a call is made again, up to `POOL_CONNECTIONS`
  more times: each dead connection fails one call and is then discarded, and with calls in
  flight together the next connection the pool hands out can be dead too, but there can't
  be more dead ones than the pool holds. Each retry logs
  `backend call retried` with `error_code`. Nothing has been streamed then, so a retry can't
  duplicate output. If the reset came after Bedrock had read the whole request, which the
  error can't tell apart, a retry may be billed twice for one answer. Nothing else is
  retried: not throttling, which admission must see as it happened, not other AWS errors,
  not a failed connect or a timeout, and nothing after the stream opened, when Bedrock may
  already be generating. A certificate that fails validation also raises `SSLError`, so it
  is tried the same number of times, each failing in milliseconds, and then fails.
- `engine_metrics()` is always `None`, and capabilities report `engine_metrics=False` and
  `prefix_caching=False`, so `LAB_ADMISSION_POLICY=engine_metrics` is refused at startup.
  `max_context_tokens` is only reported. The backend doesn't reject on it.
- `health()` is always true and doesn't prove Bedrock is reachable. The service's role
  can only invoke one model, so there is no free call to check with.

Trade-off: boto3 is synchronous, so the call, each event read and the close run in a
worker thread. The event loop stays free, but each open stream holds one of the 40
threads in anyio's default pool while it waits for the next event, and every event costs
a thread hop. Cancelling a stream wakes a blocked read and closes the event stream, so
Bedrock stops generating. `stream` waits at most 2 s for that close, which runs outside
the 40-thread limit so that a full pool can't delay it. One limit remains: cancelling
during the `converse_stream` call itself returns at once, but the call can't be
interrupted. Its thread lives until the call returns, at most about 65 s, and then closes
the stream. Those threads no longer count against the limit of 40.

Tests drive the backend with a stub client and check the request arguments against
botocore's bundled service model. The dead-connection tests also run a real boto3 client
against a local server that resets each connection when its second request arrives, as the
NAT gateway does. No AWS account or network is needed.

Not done: keeping the connections alive instead. TCP keepalive below 350 s would need
`tcp_keepalive` in the client and a `net.ipv4.tcp_keepalive_time` system control on the
task, and it would send packets forever to save a few milliseconds after each pause. The
vLLM path doesn't have this problem: httpx closes a connection after 5 s idle, well before
the load balancer's 60 s, and the traffic doesn't cross the NAT gateway.

## Async jobs

A long generation, or one nobody is waiting for, doesn't need an open stream. The client
submits it as a job, gets an id back, and polls for the result. `jobs/api.py` holds the two
routes, `jobs/store.py` holds `JobStore`, which keeps the jobs, and `worker/worker.py` holds
the `Worker` that runs them.

`create_app` serves the routes only when it is given
`Jobs(store, queue, id_factory=labkit.request_id.new_id)`, and answers 404 on both otherwise.
`composition.build_app` decides what the running service gets. `Worker.run_once` handles one
message, and `python -m lab_serving.worker` calls it in a loop.

### Submitting

`POST /v1/jobs` takes the body and headers of `POST /v1/generate` and makes the same checks
in the same order: 400, 413, 422, 504, then 403 or 429. `admission/parsing.py` holds the code
both routes share, so their answers can't drift apart. The submission then does three things:

1. stores the request in the object store;
2. sends `{"job_id": "..."}` to the queue, with the request id in the attribute `request_id`;
3. answers 202 `{"job_id": "..."}`.

The 202 is sent only after both writes have succeeded, so with a durable store and queue an
accepted job survives a restart of this process. If either raises, the answer is 503
`{"error": "unavailable"}` with `Retry-After: 1`.

**No admission policy and no dispatcher.** A job uses no engine capacity until a worker takes
it, so neither is asked.

**Quota.** A job takes its tokens when it is submitted. Nothing in this process learns when
it ends, so the concurrency slot is freed as soon as the submission is answered.
`tokens_per_minute` limits jobs and `max_concurrency` doesn't. A 503 refunds the tokens.

### Polling

`GET /v1/jobs/{job_id}` answers 200 with `Cache-Control: no-store`, `job_id` and `status`:

| Status | Meaning | Extra fields |
|---|---|---|
| `queued` | Accepted and not finished. A running job is still `queued` | none |
| `done` | Finished | `text`, `finish_reason`, and `usage` with `prompt_tokens` and `output_tokens` |
| `failed` | Ended in an error | `error`, a fixed code |
| `expired` | Its deadline passed first | none |

An unknown id is 404 `{"error": "not_found"}`. So is an id that isn't 32 lowercase hex
characters. That is checked before the object store is asked, because the id becomes part of
an object key. If the store raises, the answer is the same 503 as for a submission.

**Whoever knows a job id can read its result.** There is no other access check. An id is a
128-bit random UUID (122 of the bits are random), too many to guess, and no route lists them.
The log record of an accepted job does hold its id, so whoever reads the log can read the
results.

### What is stored

| Object | Holds | Written by |
|---|---|---|
| `jobs/{job_id}/request.json` | Every field of the `GenerateRequest`, including the prompt | `JobStore.create` |
| `jobs/{job_id}/terminal.json` | The `TerminalRecord`: status, attempt, text, token counts, finish reason, error code | `JobStore.commit_terminal` |

Both are conditional puts (`If-None-Match: *`). The queue delivers at least once, so two
workers may finish the same job. The first `commit_terminal` wins. The second returns False
and changes nothing, so a job has exactly one terminal state. The bucket deletes objects
after 7 days, and the id is then unknown.

`JobStore`, the object store and the queue are synchronous. The routes call them in worker
threads, so a slow AWS call doesn't hold up open streams.

Each submission that reaches the deadline check logs one INFO record on `lab_serving.jobs`
with `status` (`accepted`, `deadline_exceeded`, `rejected_quota` or `error`), `priority`,
`prompt_tokens` and, once accepted, `job_id`. The prompt is never logged. Jobs add no metric
and aren't counted in `lab_requests_total`.

Trade-offs: a 503 can leave a trace. If the send fails after the store write, the request
object stays until the bucket deletes it, and no client knows its id. If the send worked but
its answer was lost, the job may still run, and a client that retries gets a second job.
Nothing is deleted or retried here, because this process can't tell the two cases apart. The
log record of a 503 doesn't say what failed, and polls aren't logged at all. The worker
threads are anyio's default pool of 40, which the Bedrock backend's open streams also use. A
stalled store under many polls can delay those streams, and a pool full of streams delays
jobs.

On AWS the admission and worker roles both have `s3:ListBucket` on the results bucket, because
the store treats only a 404 as missing, and S3 answers 403 instead of 404 for a missing object
to a caller that may not list the bucket.

### Running a job

`Worker(queue, store, backend, clock, registry, *, visibility_s=30, heartbeat_s=10,
max_attempts=3)` runs jobs. `run_once()` takes at most one message and returns its outcome, or
None if the queue gave none. The attempt number is the message's receive count.

| Outcome | When | Terminal record | Message |
|---|---|---|---|
| `invalid` | The body isn't `{"job_id": <32 lowercase hex>}`, or no such job is stored | none | left |
| `already_finished` | The job already has a terminal record | unchanged | deleted |
| `expired` | The deadline passed before the generation started | `expired` | deleted |
| `done` | The generation finished | `done` | deleted |
| `duplicate` | The generation finished, but another attempt had ended the job | unchanged | deleted |
| `retry` | The generation failed, below `max_attempts` | none | left |
| `failed` | The generation failed, at `max_attempts` or above | `failed` | deleted |

The first three make no backend call. A generation fails if the stream raises, yields `error`
or ends without `done`. The stored code is `throttled` for `BackendThrottled` and
`backend_error` for anything else.

**The lease.** A received message is hidden from other workers for `visibility_s`. While a job
generates, a heartbeat sets that back to `visibility_s` every `heartbeat_s`, so a job that
takes longer than its lease isn't delivered again. If the worker dies, the heartbeat dies with
it, and the job is delivered again within `visibility_s`. A heartbeat that fails is logged and
tried again at the next beat. Once the message has been delivered again, its old receipt is
invalid and the heartbeat stops.

**The fence.** A worker that loses its lease carries on, so two attempts can run at once. That
wastes a generation but can't produce two results, because `commit_terminal` accepts only the
first record. `lab_worker_duplicate_executions_total` counts the generations that finished
second. A message is deleted only after its job has a terminal record, so a crash at any point
before that leads to another delivery. Each attempt uses its own backend request id,
`{job_id}-{attempt}`, since both streams can be open together.

**Dead letters.** `max_attempts` must not be above the queue's own maximum receive count
(`max_receive_count`, 3 in `deploy/terraform/01-data`). If it is, the queue moves the job to
the dead-letter queue before the worker marks it `failed`. The worker can't read that setting,
so it doesn't check. A worker that crashes on the last attempt also leaves its job in the
dead-letter queue. In both cases the job's status stays `queued`, because nothing reads that
queue. `invalid` messages end up there too.

Every queue and store call runs in a worker thread, because a slow one on the event loop would
stop the heartbeat. If one raises outside the heartbeat, `run_once` raises it. The message
stays in the queue, or the next delivery finds the terminal record and deletes it. Cancelling
`run_once` closes the backend stream and leaves the message.

Each message that gets an outcome logs one INFO record on `lab_serving.worker` with `outcome`,
`job_id`, `attempt` and `output_tokens`, under the request id of the submission, and
`error_code` when this attempt's backend raised a `BackendError` with a code, as in the
[request log](#metrics-and-request-logs). The prompt, the generated text and exception
messages are never logged.

Trade-offs:

- `heartbeat_s` against `visibility_s`: with 10 and 30, one failed beat is harmless, and after
  two in a row the third comes just as the lease runs out. A shorter lease brings a dead
  worker's job back sooner, but costs more queue calls and is lost more easily.
- A failed job isn't released early. It waits out the rest of its lease, which serves as a
  short, fixed backoff.
- The deadline is checked once, before the generation. A job that finishes late is still
  `done`, because the tokens are already paid for.
- The whole text is stored at the end, so a retry starts from the first token.
- `expired` and `failed` describe the attempt. If another attempt ended the job first, that
  attempt's record stays and only the outcome in the log differs. It isn't counted as a
  duplicate, because no second result was generated.
- The log says why an attempt failed only as far as `error_code` does. Only the code of the
  last one is stored.

**The loop.** `python -m lab_serving.worker` runs `run` in `worker/service.py`, which handles
one job at a time until the process gets SIGTERM or SIGINT. Each pass asks `backend.health()`
first and calls `run_once()` only if the answer is true. With no job, no healthy backend or an
error, which is logged by its type, it waits `LAB_WORKER_IDLE_S` and tries again.

Asking before receiving matters when no GPU server is running. Starting one takes minutes, and
a worker that received anyway would use up a job's attempts and mark it `failed` before the
server was up. It would also hide the backlog that the [autoscaler](#autoscaler) scales on.

**Stopping.** A signal ends a wait at once, but a job in progress always finishes first. ECS
kills a task 30 seconds after SIGTERM by default. A job that needs longer is cut off there and
delivered again once its lease runs out.

**Health.** A health server on `LAB_METRICS_BIND` and `LAB_METRICS_PORT` answers `/healthz`,
`/readyz` and `/metrics`. Readiness has one check, `backend`, which is `backend.health()` with
a limit of 2 seconds.

Trade-offs: every job costs one extra health request, and an idle worker sends the queue one
request per `LAB_WORKER_IDLE_S`. A longer wait means fewer requests and a later start for the
next job. A backend that is healthy but fails every request still uses up attempts.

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
lead to a cold start. On a `g6.xlarge` a cold start took 12 min 13 s, most of it pulling the
vLLM image and loading the weights. The cooldown and `kv_low < kv_high` gap stop the policy from
flapping.

`autoscaler/actuator.py` defines the `ScaleActuator` port, `set_desired(n, reason)`.
`composition.build_actuator` picks the implementation from `LAB_AUTOSCALER_ACTUATOR`:

- **`dry_run`**, the default, is `DryRunActuator(stream)`. It writes one JSON line
  `{"ts", "desired", "reason"}` per decision and changes nothing else, so running the
  autoscaler locally only logs its decisions.
- **`asg`** is `AsgActuator(asg_name, client)`. It calls `SetDesiredCapacity`, and no other
  AWS API, on the Auto Scaling group `LAB_ASG_NAME` in `LAB_AWS_REGION`. `HonorCooldown` is
  off because the policy has its own cooldown. The client allows 5 s to connect, 10 s to
  read and 3 attempts in all, since setting a fixed count is safe to repeat. Building it
  makes no AWS API call.

`AsgActuator` never changes the count or the group's limits. A negative or non-integer
count raises `ValueError`, and AWS refuses one outside the group's minimum and maximum.
Each change is logged with the group, count and reason. Each failure is logged with the
group, count and AWS error code, or the exception type, and then re-raised. AWS's message
text is never logged, because it can hold ARNs and account IDs.

Trade-off: a count equal to the last one successfully set is skipped, which saves an API
call per decision, but that count is only this process's memory and the group is never
read. After a restart the first call always goes out. If someone changes the group by hand,
the actuator doesn't notice until the policy asks for a different count. A failed call
clears the remembered count, so the next one always goes out: AWS may have applied a call
that timed out, and a skipped count would leave the group at the wrong size.

`python -m lab_serving.autoscaler` runs `run` in `autoscaler/service.py` until SIGTERM or
SIGINT. It ticks at once, and again `LAB_AUTOSCALER_INTERVAL_S` after each tick ends:

1. Read the queue's `approximate_depth()`. If that fails, skip the tick.
2. If the current count is above 0, read `backend.engine_metrics()`. At 0 there is no engine to
   ask. A backend that can't report metrics at all, such as Bedrock, is never asked, and the
   queue depth alone decides.
3. Ask the policy. If it says 0 while the engine reports running requests, use 1 instead, with
   the reason `requests still running`. The next scale-down then waits for another cooldown.
4. Call `set_desired`. If that fails, the current count stays as it was, and the next tick tries
   again. A failed scale-down doesn't wait for another cooldown: `ScalePolicy.scale_down_failed`
   takes back the one it started.

**Health.** The autoscaler has the same health server as the [worker](#running-a-job). Its one
check, `signals`, is true if the last tick read every signal it needed. It has no metrics of its
own, so `/metrics` is empty.

**An engine that can't be read counts as idle**: no waiting or running requests and no cache
use. The autoscaler isn't ready then, but it still scales down after the cooldown, so a server
that never comes up doesn't cost money for good. If the metrics fail while the engine is busy,
a scale-down can cut off running requests.

**A restart starts from the minimum.** The current count is the last one set successfully, and
it is kept in memory. The autoscaler has no permission to read the group's size, so after a
restart it assumes `LAB_AUTOSCALER_MIN_REPLICAS` and sets that on the first tick. That can stop
a server that is in use, but never leaves a paid one running unnoticed.

**Only queued jobs scale up from 0.** An interactive request sent while no server runs fails,
and nothing signals that demand to the autoscaler.

With the fake backend each process simulates an engine of its own, so a local autoscaler sees
only the queue.

### Trace replay

`bench/replay.py` replays a load trace through `ScalePolicy` to compare signals without
running services. A trace is JSONL, one row per observation:
`{"t", "queue_depth", "waiting", "kv_cache_usage", "demand_replicas"}`, with `t` in
seconds and never decreasing. `demand_replicas` is how many replicas the load really
needs. The policy never sees it.

`replay(trace, policy_factory, signal, initial_replicas=1)` builds the policy on a
`VirtualClock`, moves the clock to each row's `t`, and feeds only the chosen signal
(`queue_depth`, `waiting` or `kv`), with the other two set to 0. Each decision applies
at once, like a dry-run actuator with no start-up delay. It returns the rows where the
replica count changed, as `ReplayDecision(t, previous, desired, reason)`. The same
trace and signal always give the same decisions.

`lead_time_s(trace, decisions)` is the `t` of the first row whose `demand_replicas`
exceeds the initial count minus the `t` of the first scale-up. A positive value means
the policy scaled up before it was needed. It is `None` if either event never happens.

```
python -m lab_serving.bench.replay bench/traces/burst.jsonl
```

`bench/traces/burst.jsonl` is synthetic: steady load, a burst where queue depth rises
first, then engine waiting, then KV usage, then a decline and a quiet tail long enough
for every signal to scale back to one replica. Demand first exceeds one replica at
t=120 and peaks at 4. With the CLI's policy (target 4, `kv_high` 0.8, `kv_low` 0.3,
cooldown 60 s, 1 to 8 replicas):

| Signal | Lead time (s) | Decisions | Peak replicas | Back to 1 at (s) |
|---|---|---|---|---|
| `queue_depth` | 20 | 11 | 8 | 610 |
| `waiting` | 10 | 8 | 5 | 430 |
| `kv` | -10 | 12 | 7 | 590 |

Queue depth leads because jobs pile up before an engine admits them. KV usage crosses
`kv_high` only once the engines are full, which is after the need, and then adds one
replica per decision while it stays high.

All three signals overshoot the peak demand of 4. The trace's `demand_replicas` is a
separate estimate of need, and the policy's target of 4 per replica is not calibrated
to it: at the peak queue depth of 34, the target asks for 9 replicas, clamped to 8.
Overshoot here measures the target setting as much as the signal. Each extra replica
also takes one cooldown (60 s) to remove, so the Decisions column grows with the
overshoot. The replay measures each signal alone, with instant actuation. It shows
which signal moves first, not how the combined policy behaves or how long a cold start
takes.

## Experiments

[RESULTS.md](RESULTS.md) has every experiment: what each one asked, what we expected, what
happened and how far to trust it. Parts 1 and 2 ran on the 4090, part 3 on AWS.

What they mean for running Qwen3.5-9B on a 4090, and what the preset is based on:

- **Run 16 requests at once, and admit 20.** The first word then comes in 0.1 s even with more
  clients than that. The price is that the rest are refused.
- **Raise the limits together for short requests:** `LAB_ENGINE_MAX_NUM_SEQS=32`, and 36 for
  both `LAB_TOKEN_BUDGET_CONCURRENCY` and `LAB_DISPATCH_CONCURRENCY`. 32 at once wrote 1,340
  tokens/s instead of 770, and each answer took only 14% longer. They fit while a request stays
  under about 500 tokens.
- **Keep the token budget at 32,768.** 16 requests of 2,048 tokens fit in the cache. 16 of 3,100
  don't quite.
- **Plan cache in blocks, not tokens.** It comes in blocks of 528 tokens, plus a fixed share of at
  least 3 blocks per request.
- **Another model needs its own numbers.** The 27B model measured first was best at a cap of 12
  and 512 batched tokens. It also read prompts far more slowly, mostly because of the plugin
  that its file format needed.

What the AWS run means:

- **On AWS, Bedrock cost less per token than a GPU server.** Qwen3 32B cost $0.79 per
  million output tokens, input included. A `g6.xlarge` that was kept busy cost $2.22 for
  Qwen3.5-9B. The server bills by the hour, so idle hours make it worse. The two models differ,
  so this compares price and service, not the answers.
- **The L4 is slower than the 4090 by about the ratio of their memory bandwidths.** It took 62.6 ms
  per token against 17.6. At 8 at once it wrote 101 tokens/s. 16 at once is estimated at about
  180, about $1.2 per million tokens, if the cache holds it. That hasn't been measured.
- **A GPU server needs about 12 minutes to serve its first job,** and 5 of those minutes go to the
  image pull. Scaling to zero saves money but costs that wait.
- **On Bedrock the token budget never limited anything.** At 32 clients the `aws-bedrock`
  preset refused nothing, but the median first token came about 3 times later. About half of
  that came from its 16 dispatch slots, which send only 16 requests to Bedrock at once. The
  rest wasn't pinned down, but Bedrock already answered a burst of 16 more slowly. More slots
  would remove the slots' share, at the cost of fair order. Keep them under the 40 threads that
  the Bedrock streams share.

### Benchmark harness

`bench/harness.py` produces the latency numbers the experiments report. A `Target` sends
one request and returns a `TargetResult(events, status, retry_after_s, prompt_tokens,
output_tokens)`: stream events as `TimedEvent(kind, t)` stamped with the injected clock, a
status of `ok`, `429`, `503`, `504` or `error`, and the backend's own token counts. `BackendTarget(backend, clock)` wraps any `InferenceBackend` in-process.
It maps `BackendThrottled` to `503` with its `retry_after_s`, and any other `BackendError`
to `error`. It never retries.

`run_sweep(target, prompts, concurrencies, requests_per_level, clock, rng, max_retries=3,
*, settings, prompt_file_sha256, base=0.1, cap=5.0, on_backoff)` runs each concurrency
level as a closed loop: `concurrency` workers share `requests_per_level` requests, each
sending its next request when the previous one ends. Request i uses prompt
`i % len(prompts)`.

- **Retries.** On `429` or `503`, retry n (from 1) waits
  `max(retry_after_s or 0, rng.uniform(0, min(cap, base * 2**n)))` on the clock. The
  full jitter spreads throttled clients out, and the server's Retry-After is a floor.
  After `max_retries` the request keeps its last status. `504` and `error` are not
  retried.
- **Per request.** TTFT is the first token's time minus the start of the final attempt,
  so it excludes backoff. `first_token_s` and `end_s` count from the first attempt instead,
  so they are what the client waited. TPOT is the mean time per token after the first, and
  None with fewer than 2 tokens. `max_gap_s` is the longest pause in the stream. Each request
  also records its status, retry count and start. Tokens are the backend's count from its
  `usage` event, because one event can carry more than one token.
- **Per level.** `count`, counts by status, p50 and p99 TTFT and TPOT, output tokens per
  second (tokens of successful requests over the level's elapsed time) and the
  per-request records. Percentiles are nearest-rank over successful requests with a
  value: the value at rank `ceil(p / 100 * n)`, always a measured sample.
- **Meta.** Backend name, the `settings` mapping passed in, the Python version, the
  `lab-serving` and `labkit` versions, the prompt file's SHA-256 and the start time. The
  result is plain JSON.

`bench/prompts.jsonl` is the fixed prompt set: 30 fictitious prompts, 10 each of
`short`, `medium` and `long`, with `id`, `size`, `max_tokens`, `prompt` and one
`system_prompt` shared by every line, so a prefix-caching experiment can reuse it.
`prompt_tokens` is estimated at 4 characters per token of system prompt plus prompt.

Trade-offs: a closed loop holds the number of in-flight requests fixed, not the arrival
rate, so when the server slows down the offered load drops with it and queueing delay
is understated compared with an open-loop client. Up to `concurrency` requests can be
backing off at once, so a level with many retries runs below its nominal concurrency.

### HTTP client and CLI

`HttpTarget(base_url, http_client, clock, caller=None, priority="interactive", *,
name="http")` in `bench/client.py` is a `Target` that drives a running admission service.
It posts to `/v1/generate` with the request id in `X-Request-ID` (and `X-Lab-Caller` when
`caller` is set) and stamps each server-sent event when its line arrives, so TTFT and TPOT
include the network and the admission layer. It never raises for a failed request, retries
or follows a redirect; `run_sweep` does the retries. Events received before a failure are
kept.

| Response | Status |
|---|---|
| 200 that ends with `done` | `ok` |
| 200 that ends with an `error` event | `503` for the text `throttled`, `504` for `deadline_exceeded`, else `error` |
| 200 with no final event, an event after the final one, or a `data:` line that isn't a JSON object with a known `type` | `error` |
| 429, 503, 504 | the same, with a numeric `Retry-After` in seconds |
| Any other status, a connection error or a timeout | `error` |

`python -m lab_serving.bench` runs the sweep and writes one results file:

```
python -m lab_serving.bench --concurrency 1,4,16,64 --requests 50 --setting admission_policy=off
```

| Option | Default | |
|---|---|---|
| `--url` | `http://127.0.0.1:8080` | The service. Only loopback hosts, unless `--allow-remote` is given |
| `--concurrency` | `1,4,16,64` | Levels, run in order |
| `--requests` | `50` | Requests per level |
| `--out` | `results/` here | Created if needed |
| `--prompts` | `bench/prompts.jsonl` here | |
| `--priority` | `interactive` | `interactive` or `batch` |
| `--caller` | none | Sent as `X-Lab-Caller`. Matters only if the service has a `LAB_QUOTA_FILE` |
| `--seed` | `0` | Seeds the retry jitter |
| `--setting KEY=VALUE` | none | Recorded in `meta.settings`. Repeatable |

- **Output.** The file is `<UTC start time>-<backend>.json`, such as
  `20260102T030405Z-fake.json`. The backend name is the `backend` label of
  `lab_ttft_seconds` in the service's `/metrics`. The file is created before the first
  request is sent, never replaces an existing one, and is removed if the run is
  interrupted.
- **Exit status.** 0 once the file is written, with only its path on stdout. Failed
  requests don't change that, because they are the data. Bad arguments, a service whose
  `/metrics` doesn't give exactly one usable backend name, or a file that can't be created
  exit 2 before any work is sent.
- **Settings.** `meta.settings` holds `priority`, `requests`, `seed`, `max_retries` and
  every `--setting`. The client can't see how the service was configured, so whoever runs
  it has to say so. A key given twice is an error.
- **Privacy.** Results are committed to a public repository, so the file holds prompt ids
  but never the URL, the caller or any prompt text.
- **Remote hosts.** The loopback check stops a mistyped URL from sending load to someone
  else's server. An SSM tunnel is a 127.0.0.1 URL and needs no flag. A URL with a user
  name or password is always refused.

The HTTP client ignores proxy variables, which could reroute loopback traffic. It has no
connection cap, because requests waiting for a connection inside the client would be
measured as server latency. Timeouts are 5 s to connect, 10 s to write and 300 s between
reads.

Trade-offs: the recorded settings are only as true as what was typed. Client and service
usually share a machine, so at high concurrency the client competes for CPU and its
latencies include that. With no connection cap, the largest level needs as many sockets as
its concurrency.

### Experiment runner

`python -m lab_serving.bench.experiments` runs the experiments behind RESULTS.md on this
machine's GPU. It needs everything [vLLM on this machine's GPU](#vllm-on-this-machines-gpu)
needs, and starts the stack itself:

```bash
uv run python -m lab_serving.bench.experiments --list
uv run python -m lab_serving.bench.experiments overload --model "<what the model is>"
uv run python -m lab_serving.bench.report --pool 01-inference-serving/results/overload/*.json
```

- **Arms and repeats.** An experiment compares arms, each one a configuration of the stack. Every
  arm gets the same prompts and runs `--repeats` times (default 3), each time after a warm-up
  that is thrown away if the configuration changed. Arms that differ only in the admission
  service take turns. Arms that differ in the engine need a restart of about 3 minutes, so their
  repeats share one engine start.
- **Load.** `bench/load.py` runs several groups of clients at once, such as a light caller beside
  a heavy one. Where speed is the question it asks for a long list of numbers, so that every
  answer reaches `max_tokens`. Each prompt starts with its own words, so the prefix cache can't
  help by accident.
- **What else happened.** `bench/monitor.py` samples vLLM's `/metrics` twice a second and
  `nvidia-smi` once a second. Each result holds the engine's running and waiting requests, cache
  use and preemptions, and the GPU's power, temperature, clock and throttle reasons.
- **Files.** One JSON file per arm and repeat, in `results/<experiment>/`. A file that exists is
  kept and its run skipped, so an interrupted session continues where it stopped. `--model` is
  required: it says in the public files what was served, and `--out` keeps models apart.
- **Diagnosis.** `diagnosis` also asks Prometheus what the dashboard showed, so start the
  monitoring first with `make up WS=00 OBS=gpu`.

Trade-offs: the runner reaches vLLM and Prometheus at their addresses on the Docker network,
which works on Linux only. The client runs on the machine it measures. Every load is a closed
loop, so waiting under overload is understated compared with real traffic.

### Dashboard

`make up WS=00 OBS=gpu` starts Prometheus, Loki, Tempo and Grafana, plus NVIDIA's DCGM exporter
for the GPU. `OBS=1` leaves the exporter out, for machines without an NVIDIA GPU. Grafana is on
`127.0.0.1:3000`, with the data sources and the dashboard "01 Inference serving" already there.
Tempo holds traces only once 01 sends them, as [Tracing](#tracing) says.
Both are files in `deploy/compose/grafana`, so change them there: Grafana can't save over them.

The first panel names what holds requests up, from three patterns in the engine's metrics:

| It says | When | What helps |
|---|---|---|
| Out of cache | more than 1 request waits and the cache is over 80% full | shorter requests, more GPU memory, or fewer admitted tokens |
| Sequence cap | more than 1 request waits, and the cache has room | a higher `LAB_ENGINE_MAX_NUM_SEQS` |
| Long prompts stall running streams | nothing waits, but 1 in 100 gaps between tokens is over 150 ms | a lower `--max-num-batched-tokens` |

It reads the engine only, over the last minute. Requests that wait in the admission service's
dispatcher don't show there.

### Results report

`bench/report.py` turns results JSON into the markdown tables quoted in RESULTS.md, so
the numbers there always come from the raw files.

```
python -m lab_serving.bench.report results/*.json
python -m lab_serving.bench.report --compare A.json B.json
python -m lab_serving.bench.report --pool results/overload/*.json
```

For each file it prints one header line (base name, backend, settings as `key=value`
sorted by key, Python version, package versions sorted by name, the first 12 characters
of the prompt-file hash) and a table with one row per level, sorted by concurrency:
backend, concurrency, requests, ok %, p50/p99 TTFT and TPOT in ms, and output tok/s.
Several files print in the order given, separated by a blank line. `--compare` prints
both header lines, prefixed `A:` and `B:`, then one table with rows matched by
concurrency: each side's ok %, p50 and p99 TTFT and tok/s, and `Δ p99 TTFT` as B minus A
in ms and as a percentage of A (`+12.3 ms (+30.8%)`). A concurrency present in only one
file shows `n/a` on the other side and in the delta. A concurrency repeated within one
file can't be matched and is an error in compare mode.

`--pool` is for the experiment runner's files. It makes one table per experiment, with a row
per arm, load and number of clients. Percentiles are over the requests of all repeats, and a
p99 is printed only from 100 requests or more. Rates are per repeat, shown as the median with
the lowest and highest. "First token" there is what the client waited since its first attempt.
**Goodput** is the output tokens per second of requests whose first token came within 2 s.

Values are rounded half up on their decimal string (`ROUND_HALF_UP` on `str(value)`),
not with float formatting: 0.00125 s prints as 1.3 ms, where `f"{1.25:.1f}"` gives 1.2.
Latencies and ok % keep 1 decimal place and tok/s is a whole number. `null`, or ok %
when `count` is 0, prints `n/a`. Output goes to stdout and is byte-stable. A missing
file, invalid JSON or a file without `levels` prints `error: <path>: <reason>` to stderr
and exits with status 2.

## Deploying to AWS

The Terraform is split into layers. Each layer is a root with its own state, and they are
applied in this order:

| Layer | Root | Holds | Changes |
|---|---|---|---|
| `base` | `deploy/terraform/base` | VPC, NAT gateway, image repositories, budget alert. Every workstream shares it | rarely |
| `data` | `deploy/terraform/01-data` | Jobs queue and its dead-letter queue, results bucket, Prometheus workspace | rarely |
| `platform` | `deploy/terraform/01-platform` | ECS cluster, security groups, internal load balancer, GPU Auto Scaling group | with a new vLLM image, model or GPU size |
| `app` | `deploy/terraform/01-app` | Task definitions, services, their roles and log groups, collector configuration | with every release |

`deploy/terraform/layers.toml` holds the order of the stage's own layers. At plan time
`scripts/tf_layers.py` passes each layer the outputs it needs from the layers before it. The
services' environments are built from them, so the queue URL, the bucket name, vLLM's address
and the Auto Scaling group's name are never copied by hand. Values in `admission_env`,
`worker_env` and `autoscaler_env` can't override them.

These steps ran once on AWS, for experiments 5 and 6 (#108), and every layer's destroy
succeeded. [AWS-RUN.md](AWS-RUN.md) has the run step by step: a read-only preflight, a round
on Bedrock and one on a GPU server, the check after each step, the teardown and a cost
estimate.

### Before the first apply

`deploy/terraform/bootstrap-state.sh` creates the state bucket. In each of the four roots, copy
`backend.hcl.example` to `backend.hcl` and `terraform.tfvars.example` to `terraform.tfvars`,
and fill them in. Both copies are git-ignored. `base` needs two settings that are off or empty
by default:

```hcl
enable_nat_gateway = true # the way out to AWS for the services and the GPU servers
ecr_repositories   = ["ai-systems-lab/serving", "lab/vllm"]
```

`ai-systems-lab/serving` is the repository `make push WS=01` pushes to, and `lab/vllm` holds
the vLLM image. The example files of `app` and `platform` use the same two names.
`private_subnet_ids` and `vpc_id` in `platform` come from `base`'s outputs and are copied by
hand, because `base` isn't one of the stage's layers.

With `inference_backend = "bedrock"` no GPU server ever starts, so the vLLM image and the
weights aren't needed. `platform` still requires its vLLM variables. The example values pass
its checks once `<account-id>` is replaced, but `gpu_ami_id` must name a real AMI, because AWS
checks it when it creates the Auto Scaling group. `LAB_BEDROCK_MODEL_ID` must be in all three
service maps.

### Applying

`make tf-plan` saves a plan and `make tf-apply` applies exactly that plan, so read it in
between.

```bash
make tf-plan WS=base
make tf-apply WS=base

# LAB_ECR_REGISTRY and AWS_PROFILE must be set. Prints the digest for serving_image_digest.
make push WS=01

# Straight from Hugging Face, each file checked against the manifest on the way.
scripts/stream_model_to_s3.sh 01-inference-serving/services/vllm/qwen3.5-9b.sha256 \
  "s3://<weights_bucket_name>/<weights_prefix>/<model_revision>"
# Or from the model folder that scripts/fetch_model.py filled, with its SHA256SUMS.
aws s3 sync <model folder> "s3://<weights_bucket_name>/<weights_prefix>/<model_revision>/" \
  --exclude '.*' --exclude '*.part'

make tf-plan WS=01 LAYER=data
make tf-apply WS=01 LAYER=data
make tf-plan WS=01 LAYER=platform
make tf-apply WS=01 LAYER=platform
make tf-plan WS=01 LAYER=app
make tf-apply WS=01 LAYER=app
```

`make push` covers only the serving image. The vLLM image's `linux/amd64` variant is copied to
`lab/vllm` by hand, and its digest goes into `vllm_image_digest`. No root creates the weights
bucket: it must exist, be private and be in the stage's region. The GPU server copies the files
that `SHA256SUMS` names and checks them against it before it starts vLLM.

### Engine limits

Four variables in `platform` keep vLLM within the GPU's memory. Without them Qwen3.5-9B at
16-bit ran out of memory while starting on a 24 GB card, an RTX 4090.

| Variable | Default | Allowed | `vllm serve` argument |
|---|---|---|---|
| `vllm_max_num_seqs` | 8 | 1 to 256 | `--max-num-seqs`, requests that run at once |
| `vllm_max_num_batched_tokens` | 2048 | 512 to 32768 | `--max-num-batched-tokens`, tokens processed in one step |
| `vllm_gpu_memory_utilization` | 0.92 | 0.5 to 0.95 | `--gpu-memory-utilization`, share of the GPU's memory vLLM may take |
| `vllm_extra_args` | `["--language-model-only", "--default-chat-template-kwargs.enable_thinking=false"]` | `--name` or `--name=value` | each entry as it is, last |

- **The admission cap has to follow `vllm_max_num_seqs`.** `LAB_TOKEN_BUDGET_CONCURRENCY` in
  `admission_env` should be that number plus the few requests you accept to have waiting, so
  about 12 for the default of 8. Terraform doesn't check this, and the 32 in
  `deploy/env/aws-ec2.env` is too high for it. [Admission](#admission) has the measurements.
- **The extra arguments depend on the model.** The defaults suit one that can read images and
  think: they leave out the image encoder and turn thinking off. Set `[]` for a model that can
  do neither.
- **Extra arguments are checked at plan time,** because they go into the boot script unquoted.
  Spaces, quotes and shell characters are refused, and so are the port and any argument that
  has its own variable.

Trade-offs: 8 at once is a careful default. Limited to the memory of an L4, the GPU in a
`g6.xlarge`, the 4090 ran 16 short requests, but only 8 with prompts of 3,000 tokens. A higher
number serves more short requests and risks running out of cache on long ones. On the L4, 8 at
once wrote 101 tokens/s with the mixed prompt set, and at 16 and 32 clients the cap of 12
refused the rest. 16 at once is estimated to write about 180 tokens/s, but it hasn't been
tried. See part 3 of [RESULTS.md](RESULTS.md).

A change reaches only GPU servers that start after the apply. One that is already running keeps
its old settings until it is replaced.

### Releasing the services

Commit, push the image, put the digest it prints into `serving_image_digest`, and apply the
last layer only:

```bash
make push WS=01
make tf-plan WS=01 LAYER=app
make tf-apply WS=01 LAYER=app
```

### Metrics

A collector in every task scrapes its own service every 60 s and writes to the Prometheus
workspace in `data`. With `inference_backend = "vllm"`, the collector beside the autoscaler also
scrapes vLLM's `/metrics` every 15 s, through the internal load balancer like every other call
to vLLM. The job is called `vllm`, as in the local Prometheus, so the dashboard's queries work
on both.

- **Why the autoscaler's.** Exactly one autoscaler task runs. Beside the admission service, every
  further task would write vLLM's series again. Keep `autoscaler_desired_count` at 1.
- **No GPU server running.** The scrape fails and `up{job="vllm"}` is 0. That is the normal
  resting state, so nothing alerts on it.
- **Limit: one GPU server.** Behind the load balancer two servers would answer in turn, and
  their counters would jump. `gpu_max_size` is 1 by default. More than one needs a collector on
  each server.
- **Not collected:** the GPU's own metrics, such as power and temperature. They would need an
  exporter and a collector on the GPU server, and permission for its role to write metrics.
  `nvidia-smi` shows them on the server itself.

### Teardown

Last layer first:

```bash
make tf-destroy WS=01 LAYER=app
make tf-destroy WS=01 LAYER=platform
bucket="$(terraform -chdir=deploy/terraform/01-data output -raw results_bucket_name)" &&
  aws s3 rm "s3://$bucket" --recursive
make tf-destroy WS=01 LAYER=data
make tf-destroy WS=base
```

`make tf-destroy-all WS=01` does the same with one question. It saves a destroy plan for every
layer that still has resources, shows them, asks for `yes` once, then applies the saved plans
last layer first, each after the same check as `make tf-destroy`, and stops at the first
failure. A rerun skips the layers that are already empty. `base` is included only with
`INCLUDE_BASE=1`, last, and the question says that every stage shares it. No destroy skips the
question: nothing passes `-auto-approve`.

Until a layer is destroyed, it keeps costing money:

| Layer | What is billed |
|---|---|
| `app` | The Fargate tasks |
| `platform` | The GPU servers and the load balancer. Destroying `app` stops the autoscaler, so GPU servers that are running then stay until this step |
| `data` | Stored results and metrics, which is little |
| `base` | The NAT gateway, about $33 a month plus traffic |

The weights bucket and the state bucket belong to no layer, so they stay and are billed for
storage until they are deleted by hand.

Emptying the results bucket is a separate command on purpose. With `force_destroy` on the
bucket, a mistyped destroy could delete every result.

`make tf-destroy` refuses to destroy a layer while a later layer of the stage still has
resources. It doesn't check `base`. AWS refuses to delete a VPC that is in use, so destroying
`base` too early fails, but Terraform may already have deleted the NAT gateway and the image
repositories by then.

### Why it is split

- A release can't change the data or the network, because neither is in its state.
- A release's plan is small and fast, so it is easy to read.
- Each layer can have its own deploy permissions. The one released most often needs none on
  the VPC, the queue or the bucket.

The cost is more commands, and a later layer has to be planned again when an earlier one
changes. Until then its services keep the old values. After `served_model_name` changes in
`platform`, for example, they ask vLLM for the old name until `app` is applied.
