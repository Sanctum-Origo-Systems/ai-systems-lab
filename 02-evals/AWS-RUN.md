# 02 on AWS: the run, step by step

The commands for the maintainer's run of the evals against stage 01 on AWS (#282), in order.
Round 1 asks the `test` questions of a model on Amazon Bedrock. Round 2 asks them of
Qwen3.5-9B on vLLM on a `g6.xlarge`. This page says what to run, what to expect, how to
check it and what to send back.

Only answering happens on AWS. Stage 02 adds no Terraform and no AWS resources: it reuses the
stacks of [01's AWS-RUN.md](../01-inference-serving/AWS-RUN.md), rounds 1 and 2. This machine
asks the questions through 01's SSM tunnel, then scores the answers and prints the report
after the tunnel is closed. A laptop without a GPU is enough. Nothing here needs Docker
beyond what 01's steps need, and nothing needs Ollama: see [No judge here](#no-judge-here).

Every step but the preflight runs while 01's stack costs money. [Cost](#cost) has the
estimate.

## How the questions reach the model

```mermaid
flowchart LR
  subgraph laptop["This machine"]
    profile["AWS profile:<br/>Terraform and the tunnel only"]
    runner["make eval-run,<br/>later eval-score and eval-report"]
    file[("run file in<br/>02-evals/results/")]
    port["127.0.0.1:8080"]
    runner -- "POST /v1/generate" --> port
    runner -- "writes" --> file
    profile -. "opens" .-> port
  end
  subgraph aws["AWS: stage 01, private subnets"]
    alb["internal load balancer"]
    adm["admission,<br/>ECS Fargate"]
    bedrock["Amazon Bedrock,<br/>Qwen3 32B"]
    gpu["vLLM on a g6.xlarge,<br/>Qwen3.5-9B"]
    weights[("weights bucket, S3")]
    alb -- "port 80" --> adm
    adm -- "round 1: its task role" --> bedrock
    adm -- "round 2: port 8000 of the load balancer" --> gpu
    weights -- "copied at boot" --> gpu
  end
  port -- "SSM tunnel, through the admission task" --> alb
```

The runner asks each question on `127.0.0.1:8080`, which 01's SSM tunnel carries to the
internal load balancer, and stage 01's admission service passes it to Bedrock in round 1 or to
vLLM in round 2. Only admission's task role calls Bedrock. This machine's AWS profile runs
Terraform and opens the tunnel, and never calls a model. The answers come back the same way,
and the run file is written here.

## How to read each step

- **Run** is the commands, from the repository root, in bash.
- **Expect** is what a good run prints.
- **Check** is a command whose output proves the step worked.
- **If it fails, send back** the command, its exit status and the last 30 lines of output.
  Replace every account id, ARN, bucket name, IP address, email address and home folder path
  with `<redacted>` before posting anything. Then stop: later steps assume the earlier ones
  worked.

Steps written as "01's R1.5" run as that guide says, from the same shell. Keep both pages
open.

Set 01's variables, from the top of [its guide](../01-inference-serving/AWS-RUN.md#how-to-read-each-step),
in every shell. This guide adds one helper. Define it in the shell that runs the evals:

```bash
# Prints a run file's setup, its answers by status and how many stopped at max_tokens.
run_info() {
  python3 - "$1" <<'EOF'
import collections, json, sys
run = json.load(open(sys.argv[1]))
info = run["info"]
for key in ("split", "model", "model_revision", "quantization", "engine",
            "engine_version", "sampling", "settings", "commit"):
    print(f"{key}: {info[key]}")
print("answers:", dict(collections.Counter(a["status"] for a in run["answers"])))
ok = [a for a in run["answers"] if a["status"] == "ok"]
print("cut off at max_tokens:", sum(a["finish_reason"] == "length" for a in ok))
EOF
}
```

**Use a profile whose credentials renew themselves,** as
[01's guide](../01-inference-serving/AWS-RUN.md#how-to-read-each-step) warns. A round takes hours
from the first apply, and the teardown comes last. Static keys, or keys exported from an assumed
role, can expire in the middle of the run or the destroy: on the first run they did. An IAM
Identity Center profile (`aws sso login --profile <profile>` before you start) or a profile
with a `credential_process` renews itself. Run `aws sts get-caller-identity` before the teardown,
and sign in again first if it fails.

## E0. Preflight on this machine: read-only

Nothing in this section touches AWS.

**E0.1 Tools and a clean tree.**

```bash
git status --porcelain     # nothing
uv --version
make --version | head -1   # GNU Make
python3 --version
```

Expect a version from each, and nothing from `git status`. The run file records the commit it
was asked from, with `-dirty` if anything is uncommitted, so a dirty tree makes a run nobody
can reproduce. 01's `.tfvars` and `backend.hcl` files are git-ignored and don't count, and
neither do run files in `02-evals/results/` or grading files in `02-evals/grading/`: they are
what the commands write, not code. macOS's `.DS_Store` files are git-ignored too.

**E0.2 The questions.**

```bash
uv run --locked python -m lab_evals check-cases --complete
```

Expect a table with `clean` and `noisy` equal to `complete` on every line, 400 `test` questions
and their 400 noisy twins, and last
`test dataset_sha256 fbaac85ba51aede92951977ce05c0c63a0077f05305af2907c14ff916ec43777`. A
different hash means the questions differ from those of every other run on `main`: stop and
send back the table.

**E0.3 The commands.**

```bash
make eval-run ARGS="--help"
```

Expect the usage of `run`, with `--url` defaulting to `http://127.0.0.1:8080`, the port 01's
tunnel opens. The first call installs the workspace's packages with `uv`, so it can take a
minute.

**E0.4 Port 8080 is free.**

```bash
lsof -nP -iTCP:8080 -sTCP:LISTEN   # nothing
```

01's tunnel needs it. Stop `make serve` and `make up WS=01` first if either is running.

**Send back** E0 as one block: each step's number and `ok`, or its output redacted.

## Round 1: Bedrock

Qwen3 32B on Bedrock answers. Its result is reported on its own and never compared with a vLLM
run: it is another model, and stage 01's Bedrock backend sends only `maxTokens`, so the
provider's default sampling applies.

**E1.1 The stack.** In [01's guide](../01-inference-serving/AWS-RUN.md): the preflight, steps 1
to 7, the shared setup, steps 1.1 to 1.5, then R1.1 to R1.6. Skip R1.7 to R1.9: traces, the
public-endpoint check and the benchmark are 01's experiments. Leave the R1.5 tunnel open in its
own terminal.

Expect what 01 says for each. Write down whether R1.1 printed a `reasoningContent` block: it
explains answers cut off in E1.3.

Optional: R1.4 and R2.4 set `enable_tracing = true`, so each question of an eval run is one
trace in X-Ray. 01's R1.7 command counts them, and the CloudWatch console lists them under
Traces. X-Ray bills per trace, and 800 questions are about 800 traces. To record fewer, set the sampling variables
of [01's Tracing](../01-inference-serving/README.md#tracing) in `admission_env` and
`worker_env`.

**E1.2 The service names its backend.** `run` reads it from `/metrics` and records it.

```bash
curl -s http://127.0.0.1:8080/readyz
curl -s http://127.0.0.1:8080/metrics | grep -o 'backend="[a-z]*"' | sort -u
```

Expect `{"status":"ok"}` and exactly one line, `backend="bedrock"`.

**E1.3 Ask the questions.** 800 questions, the 400 and their noisy twins, 4 at a time. The
first run took about 5 minutes.

```bash
RUN_BEDROCK="$(make -s eval-run ARGS="--split test --label aws-bedrock --model $BEDROCK_MODEL_ID \
  --model-revision provider-managed --quantization provider-managed \
  --engine bedrock --engine-version provider-managed \
  --sampling temperature=provider-default --setting where=aws")"
echo "$RUN_BEDROCK"
```

Expect `answered 80/800` and so on to `answered 800/800`, then `0 of 800 answers failed`, and
a path that ends in `-aws-bedrock.json`. The path holds your home folder: send back only the
file name.

The pass criteria:

- **0 failed answers** is what to expect. The admission cap on Bedrock is 32 and the run
  sends 4 at once, so no answer should fail for lack of capacity.
- **Up to 8 failed with `503`**, 1% of the questions, is throttling by Bedrock. Note the count
  and go on: a failed answer counts as a failed answer in the pass rate, which is what a user
  would get.
- **More than 8, or any other status** (`429`, `504`, `error`): stop and send back the stderr
  lines and `aws logs tail /ai-systems-lab-01/admission --since 30m | tail -30`.
- **A few `error` answers right at the start, after the stack sat idle for more than about
  6 minutes**, were a bug in stage 01, fixed by #327: the first calls went out on pooled
  connections the NAT gateway had dropped. They fail with `error_code` `ConnectionClosedError`
  or `SSLError`. An admission image built from a later commit retries both and logs
  `backend call retried`. One built from #328's merge retries only `ConnectionClosedError`,
  so an `SSLError` can still fail there. With an older image, rebuild and redeploy
  `app` (the steps are in the pull request that closes #327), or record the failures as
  they are: they are what a user got.

If the command exits with an error before `answered`, nothing was asked or written. Its one
line says why, for example `the service is not ready`: check the tunnel.

**Check:**

```bash
run_info "$RUN_BEDROCK"
```

Expect `split: test`, `model:` the id in `BEDROCK_MODEL_ID`, `provider-managed` for the
revision, quantization and engine version, `engine: bedrock`,
`sampling: {'temperature': 'provider-default'}`,
`settings: {'backend': 'bedrock', 'where': 'aws'}`, a commit without `-dirty`, and
`answers: {'ok': 800}`, or the 503s counted above. Note the cut-off count. If R1.1 showed
`reasoningContent`, the model's thinking counts against each question's `max_tokens` and can
cut answers off. Don't raise `max_tokens` for one backend: the count is the result.

**E1.4 Close the tunnel,** with Ctrl-C in its terminal. Then:

- **Round 2 today,** and `02-evals/baseline.json` exists (see Round 2): keep the stack, go on
  to Round 2, and do E1.5 and E1.6 after it.
- **Otherwise,** tear down now, as [Teardown](#teardown) says. Round 2 then starts again from
  01's preflight.

Scoring and the report need no stack, so they can wait until the stack is gone.

**E1.5 Score.**

```bash
make -s eval-score ARGS="$RUN_BEDROCK"
```

Expect a table with `passed/total` for `extract` (160), `math` (160), `format` (120),
`grounded` (100), `unanswerable` (60) and `total` (600), each question and its twin, then
`Answers with no reply:` with the failed count from E1.3, and
`Open answers waiting for the judge:` with 200 less any open question that failed. The scores are saved into the run file. No pass rate is expected: this is the first
measurement of this model on these questions.

**E1.6 Report.**

```bash
make -s eval-report ARGS="$RUN_BEDROCK" > bedrock-report.md
```

Expect a Markdown file with six sections: `Setup`, `Pass rate` with each category's 95% range,
`Clean and noisy` with each category's twins against their clean questions, `Answers that never
came`, with the row `cut off at max_tokens`, `Pass rate by answer length`
and `Failures`. Until the judge has graded the open answers, the row
`open, graded by the AI judge` shows `-`, `open, not judged yet (not in the rate)` counts them,
and the length section says `too few`. It names no prompt and no answer text, only ids. `bedrock-report.md` is not in the
repository: delete it once it is sent.

## Round 2: vLLM on a g6.xlarge

**Start only after round 1 has passed and `02-evals/baseline.json` exists** on `main`. The
baseline is the run of the same model on the 4090 at home, which #249 approves. Without it
there is nothing to compare with, and the `run` flags below can't be copied from it.

The result says whether serving on the L4 changes the grades more than the noise floor does.
It approves nothing and never becomes the baseline.

**E2.1 The baseline.**

```bash
git pull --ff-only && git status --porcelain   # nothing, or only round 1's run file
cat 02-evals/baseline.json
BASELINE_RUN="02-evals/$(python3 -c 'import json; print(json.load(open("02-evals/baseline.json"))["run"])')"
run_info "$BASELINE_RUN"
```

If `git pull` refuses because round 1's run file would be overwritten, that file is now on
`main`: remove your copy and pull again. Then expect
`{"run": "results/<run id>.json", "approved": ..., "reason": ...}`, then the baseline's
setup: `split: test`, `model_revision:` the same as `MODEL_REVISION`, `engine: vllm`,
`sampling: {'temperature': '0'}` and `settings:` with `'backend': 'vllm'`. Write down its
`model`, `model_revision`, `quantization`, `engine`, `engine_version` and `sampling`: E2.5
copies them. No `baseline.json`: stop, #249 hasn't run.

**E2.2 The stack, with two changes.** In 01's guide: if the stack is gone, the preflight,
the shared setup and R1.2. Define `write_platform` from R1.3, without applying it. Then R2.1 to
R2.6. With the stack from round 1 still up, start at R2.1. If the weights bucket is still there
and R2.1's check passes, skip its upload.

The two changes, both for this run only:

- **R2.3, temperature 0.** Right after `write_platform vllm "$VLLM_DIGEST"`, before the plan,
  set it on the engine, as the runs at home do:

  ```bash
  echo 'vllm_extra_args = ["--language-model-only", "--default-chat-template-kwargs.enable_thinking=false", "--override-generation-config.temperature=0"]' \
    >> deploy/terraform/01-platform/terraform.tfvars
  ```

  The first two entries are the variable's default, and the third passes its checks in
  `deploy/terraform/01-platform/gpu.tf`. It reaches only a GPU server that starts after the
  apply, which the R2.4 change below does. It goes into the launch template's `user_data`, which the plan
  shows only in base64. With the stack from round 1, the plan changes in place, as R2.3 says.
  From an empty stack it only adds.

- **R2.4, the GPU server pinned on.** In the `terraform.tfvars` R2.4 writes, the autoscaler's
  map gets a second key:

  ```hcl
  autoscaler_env = { LAB_AUTOSCALER_COOLDOWN_S = "1800", LAB_AUTOSCALER_MIN_REPLICAS = "1" }
  ```

  At 4 questions at once on a server that runs 8, nothing waits and the KV cache stays low,
  so the autoscaler sees an idle server and its cooldown could stop it in the middle of E2.5.
  A stop and a cold start in the middle of the run would also add noise to the very
  comparison it measures. With a minimum of 1 the autoscaler never asks for fewer than 1. The
  maximum is still `gpu_max_size`, 1 by default, which the app layer sets itself.

  **This changes R2.5.** The autoscaler sets the group to 1 on its first decision, about 15
  seconds after its task starts in R2.4, so the GPU server starts during R2.4, not when R2.5's
  job arrives. In R2.5 the first check prints `1 0` or `1 1`, not `0 0`. The job still waits in
  the queue until vLLM is up, so it still proves the server works, but the time from submitted
  to done is no longer a cold start. The phase times are optional here: if you take them,
  measure from the instance's `LaunchTime`, as R2.5 does.

  The price: the server runs, at $0.82 an hour, until `platform` is destroyed. Destroying `app`
  alone stops the autoscaler but leaves the group at 1. Tear down right after E2.5.

Expect what 01 says for each step, apart from R2.5's first check. R2.5's job proves the server
is up. Two things in it look like faults and aren't:

- **R2.4's plan destroys two Bedrock policies,** `aws_iam_role_policy.bedrock["admission"]` and
  `aws_iam_role_policy.bedrock["worker"]`, both named `invoke-bedrock-model`. They exist only
  for the Bedrock backend of round 1. Any other destroy or replace: stop, as 01 says.
- **The GPU server can wait for capacity.** With the server pinned on, the group asks for it
  during R2.4, and AWS may have no `g6.xlarge` to give in the stack's two zones for a while:
  one run waited about 18 minutes. R2.5's job then stays `queued`. After 15 minutes with no
  instance, ask the group why, as 01's R2.5 says, and wait up to 30 minutes from the first
  capacity message. Only the stack bills meanwhile.

**E2.3 The service names its backend.**

```bash
curl -s http://127.0.0.1:8080/metrics | grep -o 'backend="[a-z]*"' | sort -u
```

Expect exactly one line, `backend="vllm"`.

**E2.4 Temperature 0 applies.** The same prompt asked 10 times, one after another:

```bash
for i in $(seq 10); do
  curl -sN http://127.0.0.1:8080/v1/generate -H 'Content-Type: application/json' \
    -d '{"prompt": "Invent a fictitious lighthouse and describe it in one sentence.", "max_tokens": 60}' |
    python3 -c 'import json,sys; print("".join(e.get("text","") for e in (json.loads(l[6:]) for l in sys.stdin if l.startswith("data: ")) if e["type"]=="token"))'
done | sort | uniq -c
```

Expect one line, with the count 10 and one sentence. More than one line means the engine
doesn't sample at temperature 0, and the run can't be compared with the baseline: stop and send
back the output and `grep vllm_extra_args deploy/terraform/01-platform/terraform.tfvars`.

**E2.5 Ask the questions.** Copy every value from E2.1 into its flag, exactly as the baseline
has it. Use one `--sampling KEY=VALUE` for each entry of its `sampling`. The image is the same
one, so the two files differ only where the setup does. About 40 to 80 minutes.

```bash
RUN_VLLM="$(make -s eval-run ARGS="--split test --label aws-l4-qwen3.5-9b-16bit --model <model> \
  --model-revision <model_revision> --quantization <quantization> --engine <engine> \
  --engine-version <engine_version> --sampling temperature=0 \
  --setting where=aws --setting gpu=g6.xlarge")"
echo "$RUN_VLLM"
```

Expect `answered 800/800`, then `0 of 800 answers failed`, and a path that ends in
`-aws-l4-qwen3.5-9b-16bit.json`. **Any failed answer is a fault here:** the admission cap is 12,
the engine runs 8 at once, and the run sends 4. Stop and send back the stderr lines and
`aws logs tail /ai-systems-lab-01/admission --since 30m | tail -30`.

**Check** that it matches the baseline:

```bash
run_info "$RUN_VLLM"
python3 - "$BASELINE_RUN" "$RUN_VLLM" <<'EOF'
import json, sys
base, new = (json.load(open(path))["info"] for path in sys.argv[1:])
for key in ("split", "dataset_sha256", "model", "model_revision", "quantization",
            "engine", "engine_version", "sampling", "samples"):
    print(key, "same" if base[key] == new[key] else f"DIFFERS: {base[key]!r} vs {new[key]!r}")
EOF
```

Expect `settings: {'backend': 'vllm', 'gpu': 'g6.xlarge', 'where': 'aws'}`, a commit without
`-dirty`, `answers: {'ok': 800}`, and `same` on all nine lines. A `DIFFERS` line on a flag you
typed means a typo: ask again with the right value, since run files are never edited. Note the
cut-off count.

**E2.6 Close the tunnel and tear down now,** right after E2.5 and before scoring, as
[Teardown](#teardown) says. The GPU server is pinned on and bills until `platform` is
destroyed. The rest needs no stack.

**E2.7 Score and report,** as E1.5 and E1.6:

```bash
make -s eval-score ARGS="$RUN_VLLM"
make -s eval-report ARGS="$RUN_VLLM" > vllm-report.md
```

Expect the same shape as in round 1.

**E2.8 The gate,** against the baseline that `baseline.json` names. It is run directly, not
through make, so its exit status stays visible:

```bash
uv run --locked python -m lab_evals gate "$RUN_VLLM"; echo "exit $?"
```

Expect the comparison in Markdown, with `Questions compared: 600`, the p-value
`over 300 groups: a question and its noisy twin are one`, ending in `**Verdict: pass.**` and
`exit 0`. Without a trusted judge, the 200 open questions are left out, and the line
`Open questions: 200 left out of every number above` says so: the verdict is on the 600
code-graded questions, the 300 and their twins.

- **pass**, exit 0: the L4 grades as the 4090 does, within 5 points. Expected: same model,
  revision, image and temperature.
- **can't tell**, exit 3: the interval reaches a drop of 5 points, but the difference could be
  luck. Possible if the hardware flips more answers than a restart does at home, the noise
  floor that #249 measured. It is a result, not an error: send it back.
- **fail**, exit 1: a real drop, or a `must_pass` question failed. Something differs that
  shouldn't, such as temperature not applied or answers cut off. Send it back with
  `run_info` of both runs.
- **exit 2**, one line: the runs can't be compared. The line names the difference. If it says a
  question was graded by one scorer version in the baseline and another in the candidate, a
  `git pull` brought a new scorer version and its rescored baseline: run E2.7's
  `make -s eval-score ARGS="$RUN_VLLM"` again, then the gate. Scoring asks the model nothing.

## No judge here

The 200 open questions, 100 and their twins, stay unjudged in both run files. They are judged
later, on the machine with the judge that #251 picks and checks against grades a person gave by
hand. `gate` counts judge grades only under the exact judge name that `judge-check` trusted, so
a judge model run on this machine would grade under a name that nothing trusts. The run file
keeps the answers, so judging later loses nothing. No hand grades are needed for this run: the
kappa bar of 0.6 belongs to the judge, not to a run.

## Privacy

Run files are committed. They hold no URL, and `settings` holds only what the flags above set.
Before sending them, check both:

```bash
grep -n -o -E 'arn:aws[^"]*|[0-9]{12}|([0-9]{1,3}\.){3}[0-9]{1,3}|(i|vpc|subnet|sg|vpce|nat)-[0-9a-f]{8,17}|[a-z0-9.-]+\.(internal|amazonaws\.com)|/(Users|home)/[^"/]+' \
  "$RUN_BEDROCK" "$RUN_VLLM"
```

Expect nothing. The answers are model text, so a hit can be harmless, such as a long number in
a math answer. Read each one: an account id, ARN, resource id, IP address or host name must not
be sent. Say which hits you found and why they are harmless.

## Send back

For #282, as one message:

- E0 to E2.8 as `ok`, or their redacted output.
- The two run files, scored. Their names are enough to tell them apart.
- The output of both `eval-score` runs, both reports, and the gate's output and exit status.
- The failed answers by status and the cut-off count of each run, from `run_info`.
- Whether R1.1 showed `reasoningContent`.
- The time each round took, from the first `make tf-apply` to the end of the teardown, and the
  cost from Cost Explorer once it shows the day.
- The teardown checks.

## Teardown

As [01's Teardown](../01-inference-serving/AWS-RUN.md#teardown), with its checks that nothing is
left. Stage 02 adds nothing to destroy. After round 2, the check that matters most is 01's
`aws ec2 describe-instances` line, which must print `0`: R2.4 pins the GPU server on, so only
destroying `platform` stops it. Use `make tf-destroy-all`, which destroys `app` and `platform`
together, not `app` alone. Between round 1 and a round 2 on another day, tear down
everything, `base` included: the stack without a GPU costs about $2.80 a day, and round 2 may
be days away. Keep the state bucket. If a weights bucket is left from 01's run, keep it until
round 2: it costs $0.44 a month and saves R2.1's upload.

## Cost

From the prices in [01's Cost](../01-inference-serving/AWS-RUN.md#cost), read on 2026-12-14.

The stack without a GPU costs $0.118 an hour: the NAT gateway and its address $0.050, the load
balancer $0.031 and the Fargate tasks $0.037. A running GPU server adds $0.816: the
`g6.xlarge` $0.805 and its volume $0.011.

**Round 1, about $0.85 at most.** About 3.5 hours of stack, from 01's preflight to the end of
the teardown: $0.41. The 800 questions allow at most 651,680 output tokens in all, the sum of
their `max_tokens`, so Bedrock's output costs at most $0.39 at $0.60 per 1M; most answers stop
well before their limit. Their prompts are 405,865 characters, about 101,000 tokens, $0.02 at
$0.15 per 1M. Logs and NAT traffic add a few cents. The first run wrote 127,593 output tokens in
all, $0.08 of Bedrock output.

**Round 2, about $2.15.** About 4.25 hours of stack: $0.50. The GPU server up for about 2
hours, $1.63: it starts during R2.4, boots in about 15 minutes, and runs through E2.3 and
E2.4, E2.5's 40 to 80 minutes, and the teardown. Storage and logs add a few cents. A
forgotten teardown costs $0.82 an hour more, until `platform` is destroyed.

**Time.** If 01's teardown removed `base` and the weights, round 2 starts with 01's shared
setup and R2.1 and R2.2 again. The weights are the slow part: 19.3 GB through this machine,
about 26 minutes at 100 Mbit/s each way. The image copy goes from registry to registry and
takes a few minutes. Both rounds on one day save the second preflight and shared setup.
