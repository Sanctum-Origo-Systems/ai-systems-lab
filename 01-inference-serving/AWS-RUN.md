# 01 on AWS: the run, step by step

The commands for the maintainer's run of experiments 5 and 6 on AWS (#108), in order. Round 1
serves a model on Amazon Bedrock and starts no GPU server. Round 2 serves Qwen3.5-9B with vLLM on
a `g6.xlarge`, with the weights in a private S3 bucket. The design is in
[Deploying to AWS](README.md#deploying-to-aws). This page says what to run, what to expect, how
to check it and what to send back.

Every step but the preflight changes the account and costs money. [Cost](#cost) has the
estimate.

## How to read each step

- **Run** is the commands, from the repository root, in bash.
- **Expect** is what a good run prints.
- **Check** is a command whose output proves the step worked.
- **If it fails, send back** the command, its exit status and the last 30 lines of output.
  Replace every account id, ARN, bucket name, IP address and email address with `<redacted>`
  before posting anything. Then stop: later steps assume the earlier ones worked.

Set these once per shell. Every command below reads them:

```bash
export AWS_PROFILE=<profile>
export AWS_REGION=us-east-1
export ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
export LAB_ECR_REGISTRY="$ACCOUNT.dkr.ecr.$AWS_REGION.amazonaws.com"
export STATE_BUCKET=<globally unique name for the Terraform state>
export WEIGHTS_BUCKET=<globally unique name for the model weights>
export BEDROCK_MODEL_ID=qwen.qwen3-32b-v1:0   # see preflight step 4
export MODEL_REVISION=c202236235762e1c871ad0ccb60c8ee5ba337b9a
export CLUSTER=ai-systems-lab-01
tf_out() { terraform -chdir="deploy/terraform/$1" output -raw "$2"; }
```

`us-east-1` is the default of every root. Another region needs `region` and `azs` in `base`,
`aws_region` in `01-data`, and the region in every `backend.hcl`.

**Use a profile whose credentials renew themselves.** The run takes hours, and the teardown
comes last. Keys exported from an assumed role usually last an hour, and when they expire in
the middle of a destroy, the destroy stops halfway. An IAM Identity Center profile (run
`aws sso login --profile <profile>` before you start) lasts as long as its sign-in session, and
a profile with a `credential_process` asks for new keys whenever it needs them. Run
`aws sts get-caller-identity` before the teardown: if it fails, sign in again first.

## 0. Preflight: read-only

Nothing in this section changes the account or costs money.

**1. Tools.**

```bash
terraform version          # 1.17.x: every root requires ~> 1.17.0
aws --version              # aws-cli/2.x
session-manager-plugin --version
docker buildx version
docker info --format '{{.ServerVersion}}'   # the daemon runs: make push builds with it
make --version | head -1   # GNU Make
uv --version
git status --porcelain     # nothing: make push refuses a dirty tree
df -Pk . | awk 'NR==2 {printf "%.0f GB free\n", $4 * 1024 / 1e9}'
```

Expect each to print a version, `git status` to print nothing, and enough free space. `docker
buildx version` passes even with the Docker daemon stopped, so the `docker info` line is the
one that proves Docker can build. On macOS with Docker Desktop, also pull the serving image's
base once, so that a Keychain prompt from Docker's credential helper shows up now and not as a
`make push` in step 1.4 that seems to hang:

```bash
docker pull --platform linux/amd64 python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
```

Expect it to finish without waiting. If a Keychain dialog appears, allow it. The `docker login`
in step 1.4 can ask once more. Without `session-manager-plugin`, install it with
`brew install --cask session-manager-plugin` on macOS, or on Linux with the package from
[AWS's instructions](https://docs.aws.amazon.com/systems-manager/latest/userguide/install-plugin-linux-overview.html),
for example on Debian or Ubuntu:
`curl -fsSLo session-manager-plugin.deb https://s3.amazonaws.com/session-manager-downloads/plugin/latest/ubuntu_64bit/session-manager-plugin.deb && sudo dpkg -i session-manager-plugin.deb`.

**Disk space.** The way this guide goes by default, little is stored on this machine: R2.1
streams the weights from Hugging Face straight to S3, and R2.2 copies the vLLM image from
registry to registry. Building the serving image in step 1.4 needs under 1 GB in Docker's
storage. The local routes need about 30 GB more: 19.3 GB for the weights folder that
`fetch_model.py` fills, and room in Docker's storage for the vLLM image, about 9 GB to
download and more once unpacked. Docker Desktop keeps images in its own disk, whose size is
in its settings, not in the `df` above.

**2. Identity and region.**

```bash
aws sts get-caller-identity --query Arn --output text
aws ec2 describe-availability-zones --region "$AWS_REGION" \
  --query 'AvailabilityZones[?State==`available`].ZoneName' --output text
```

Expect the role you meant to use, and a list that holds `us-east-1a` and `us-east-1b`, the two
zones `base` uses by default.

**3. Organization policies.** First, whether the account is in an organization:

```bash
aws organizations describe-organization --query Organization.FeatureSet --output text
```

`AWSOrganizationsNotInUseException` means no service control policies apply. `ALL` means they
may. Either way, ask the IAM policy simulator about the actions the run needs. It takes the
role, not the session, so turn an assumed-role ARN into the role's own:

```bash
caller="$(aws sts get-caller-identity --query Arn --output text)"
case "$caller" in
  *:assumed-role/*)
    role="${caller#*:assumed-role/}"
    PRINCIPAL="$(aws iam get-role --role-name "${role%%/*}" --query Role.Arn --output text)" ;;
  *) PRINCIPAL="$caller" ;;
esac

aws iam simulate-principal-policy --policy-source-arn "$PRINCIPAL" \
  --context-entries "ContextKeyName=aws:RequestedRegion,ContextKeyValues=$AWS_REGION,ContextKeyType=string" \
  --action-names \
    s3:CreateBucket s3:PutBucketPolicy s3:PutBucketPublicAccessBlock s3:PutAccountPublicAccessBlock \
    s3:GetAccountPublicAccessBlock s3:PutBucketVersioning s3:PutEncryptionConfiguration \
    s3:PutBucketOwnershipControls s3:PutBucketTagging s3:PutLifecycleConfiguration \
    s3:PutObject s3:GetObject s3:DeleteObject s3:ListBucket \
    ec2:CreateVpc ec2:CreateSubnet ec2:CreateInternetGateway ec2:CreateNatGateway ec2:AllocateAddress \
    ec2:CreateRouteTable ec2:CreateVpcEndpoint ec2:CreateFlowLogs ec2:CreateSecurityGroup \
    ec2:AuthorizeSecurityGroupIngress ec2:CreateLaunchTemplate ec2:RunInstances ec2:CreateTags \
    autoscaling:CreateAutoScalingGroup autoscaling:SetDesiredCapacity \
    elasticloadbalancing:CreateLoadBalancer elasticloadbalancing:CreateTargetGroup \
    elasticloadbalancing:CreateListener \
    ecs:CreateCluster ecs:RegisterTaskDefinition ecs:CreateService ecs:ExecuteCommand \
    ecr:CreateRepository ecr:PutLifecyclePolicy ecr:GetAuthorizationToken ecr:PutImage \
    iam:CreateRole iam:PutRolePolicy iam:PassRole iam:CreateInstanceProfile \
    iam:AddRoleToInstanceProfile iam:CreateServiceLinkedRole \
    sqs:CreateQueue sqs:SetQueueAttributes aps:CreateWorkspace aps:QueryMetrics \
    logs:CreateLogGroup logs:PutRetentionPolicy budgets:ModifyBudget \
    ssm:StartSession ssm:GetParameter \
    bedrock:InvokeModel bedrock:InvokeModelWithResponseStream bedrock:GetFoundationModelAvailability \
    xray:GetTraceSummaries \
  --query 'EvaluationResults[?EvalDecision!=`allowed`].[EvalActionName,EvalDecision,OrganizationsDecisionDetail.AllowedByOrganizations]' \
  --output text
```

Expect no output. Each line is an action that would be refused. `False` in the last column
means an organization policy refuses it, which only the organization's administrators can
change. Anything else is the role's own policies. The simulator checks the actions against
every resource, so a policy that allows only some names or tags can still refuse at apply time.

`s3:PutAccountPublicAccessBlock` matters more than it looks. `bootstrap-state.sh` turns on all
four S3 Block Public Access settings **for the whole account**, not only for the state bucket,
and stops if it can't. In a shared account, decide that before step 1.1.

**4. Bedrock model.** Round 1 uses Qwen3 32B, the Qwen model on Bedrock closest to the one in
round 2 that runs on demand in `us-east-1`.

```bash
aws bedrock list-foundation-models --region "$AWS_REGION" \
  --query "modelSummaries[?starts_with(modelId, 'qwen.')].[modelId,join(',',inferenceTypesSupported),responseStreamingSupported]" \
  --output text
aws bedrock get-foundation-model-availability --model-id "$BEDROCK_MODEL_ID" --region "$AWS_REGION"
```

Expect `qwen.qwen3-32b-v1:0` with `ON_DEMAND` and `True`, and then `AVAILABLE`,
`AUTHORIZED`, `AVAILABLE`, `AVAILABLE`. If the id differs, set `BEDROCK_MODEL_ID` to the one
listed. The stack's role may invoke only the single model named by `bedrock_model_arn`. A model
offered only through a cross-region inference profile won't work, because that also needs
permission on the model in every region of the profile.

**5. Quotas and capacity.**

```bash
aws service-quotas get-service-quota --service-code ec2 --quota-code L-DB2E81BA \
  --query Quota.Value --output text   # Running On-Demand G and VT instances, in vCPUs
aws ec2 describe-instance-type-offerings --location-type availability-zone \
  --filters Name=instance-type,Values=g6.xlarge --query 'InstanceTypeOfferings[].Location' --output text
aws ec2 describe-vpcs --query 'length(Vpcs)'          # base adds one; the default limit is 5
aws ec2 describe-addresses --query 'length(Addresses)' # base adds one; the default limit is 5
```

Expect at least `4.0` vCPUs, both `us-east-1a` and `us-east-1b` among the zones, and room for
one more VPC and one more Elastic IP. A quota of 0 needs a request in Service Quotas, which can
take a day. If `g6.xlarge` misses a zone, set `azs` in `base` to two zones that have it.

**6. GPU image.** The GPU server needs an AMI with Docker, the NVIDIA driver and container
toolkit, and AWS CLI v2, with its root device at `/dev/xvda`. The AWS Deep Learning Base AMI on
Amazon Linux 2023 has all of them:

```bash
export GPU_AMI="$(aws ssm get-parameter \
  --name /aws/service/deeplearning/ami/x86_64/base-oss-nvidia-driver-gpu-amazon-linux-2023/latest/ami-id \
  --query Parameter.Value --output text)"
aws ec2 describe-images --image-ids "$GPU_AMI" \
  --query 'Images[0].[Name,RootDeviceName,Architecture]' --output text
```

Expect a name with `Amazon Linux 2023`, then `/dev/xvda` and `x86_64`. The vLLM image needs a
driver from the 580 series or later. Step R2.5 checks it on the server.

**7. Nothing left from before.**

```bash
aws resourcegroupstaggingapi get-resources --tag-filters Key=project,Values=ai-systems-lab \
  --query 'ResourceTagMappingList[].ResourceARN' --output text
```

Expect nothing, or only a state bucket from an earlier run. Reuse that bucket: set
`STATE_BUCKET` to its name. Anything else listed is left from an earlier run and costs money:
see [Teardown](#teardown) before going on.

**Send back** the preflight as one block: each step's number and `ok`, or its output redacted.

## 1. Shared setup

**1.1 State bucket.** Once per account. It also sets account-wide Block Public Access, see
preflight step 3.

```bash
deploy/terraform/bootstrap-state.sh "$STATE_BUCKET" "$AWS_REGION"
```

Expect the last line `state bucket <name> ready in us-east-1`. A bucket kept from an earlier
run is fine: the script prints `bucket <name> exists; re-applying settings` and puts the same
settings on it again. Check:

```bash
aws s3api get-bucket-versioning --bucket "$STATE_BUCKET" --query Status --output text  # Enabled
```

**1.2 Backend and variable files.** All of them are git-ignored.

```bash
for root in base 01-data 01-platform 01-app; do
  sed "s/example-ai-systems-lab-tfstate/$STATE_BUCKET/" \
    "deploy/terraform/$root/backend.hcl.example" > "deploy/terraform/$root/backend.hcl"
done
git status --porcelain   # still nothing
```

Files from an earlier run are overwritten: this loop replaces every `backend.hcl`, and 1.3,
R1.2, R1.3 and R1.4 replace each `terraform.tfvars` the same way, so none of their old values
carry over. Two things from an earlier run do:

- **The state in the bucket.** If that run was destroyed, each layer's state is empty and every
  plan below only adds. A plan that changes or destroys something means resources were left:
  stop and send back the plan's summary lines.
- **A root's `.terraform` folder.** If it was initialised against another bucket, `terraform
  init` stops with `Backend configuration changed`. Point it at this one with
  `terraform -chdir=deploy/terraform/<root> init -reconfigure -backend-config=backend.hcl`.
  That doesn't move any state, so do it only if the earlier bucket's state was destroyed.

**1.3 base.** It holds the VPC, the NAT gateway, both image repositories and the budget alert.
Set `ttl` to the day the run should be gone.

```bash
cat > deploy/terraform/base/terraform.tfvars <<EOF
ttl                 = "<YYYY-MM-DD>"
monthly_budget_usd  = 25
budget_alert_emails = ["<your address>"]
enable_nat_gateway  = true
ecr_repositories    = ["ai-systems-lab/serving", "lab/vllm"]
EOF
make tf-plan WS=base
make tf-apply WS=base
```

Expect a plan that only adds, and `Apply complete!`. Check:

```bash
aws ec2 describe-nat-gateways --filter Name=tag:project,Values=ai-systems-lab Name=state,Values=available \
  --query 'length(NatGateways)'                                         # 1
aws ecr describe-repositories --query 'repositories[].repositoryName' --output text  # both names
```

**1.4 Serving image.** `make push` builds from the commit that is checked out.

```bash
make push WS=01
export SERVING_DIGEST=<the sha256:... after the @ in the last line>
```

Expect the last line `<registry>/ai-systems-lab/serving@sha256:<64 hex>`. Pushing the same
commit twice fails on ECR's immutable tags. The image is then already there: take its digest
from `aws ecr describe-images --repository-name ai-systems-lab/serving`.

**1.5 Collector image digest.** The app layer pins the ADOT collector by digest:

```bash
export ADOT_DIGEST="$(docker buildx imagetools inspect public.ecr.aws/aws-observability/aws-otel-collector:latest \
  | awk '/^Digest:/ {print $2; exit}')"
echo "$ADOT_DIGEST"   # sha256:<64 hex>
```

## Round 1: Bedrock, no GPU server

**R1.1 One call with your own role.** It proves the model answers in this account before the
stack depends on it, and costs a fraction of a cent.

```bash
aws bedrock-runtime converse --region "$AWS_REGION" --model-id "$BEDROCK_MODEL_ID" \
  --messages '[{"role":"user","content":[{"text":"Name a fictitious lighthouse."}]}]' \
  --inference-config maxTokens=32 --query '[output.message.content, usage]'
```

Expect a short answer and `inputTokens` and `outputTokens`. A `reasoningContent` block means the
model thinks before it answers. The service drops those blocks, but Bedrock bills them as
output tokens, so note it for experiment 5.

**R1.2 data.**

```bash
echo 'ttl = "<YYYY-MM-DD>"' > deploy/terraform/01-data/terraform.tfvars
make tf-plan WS=01 LAYER=data
make tf-apply WS=01 LAYER=data
```

Expect only adds: the queue and its dead-letter queue, the results bucket and the Prometheus
workspace. Check: `tf_out 01-data jobs_queue_url` prints a URL.

**R1.3 platform, for Bedrock.** The vLLM values must pass validation but aren't used. The AMI
must be real, because AWS checks it when it creates the Auto Scaling group.

```bash
# Arguments: the backend and the vLLM image digest. R2.3 calls it again.
write_platform() {
  cat > deploy/terraform/01-platform/terraform.tfvars <<EOF
ttl                     = "<YYYY-MM-DD>"
inference_backend       = "$1"
vpc_id                  = "$(terraform -chdir=deploy/terraform/base output -raw vpc_id)"
private_subnet_ids      = $(terraform -chdir=deploy/terraform/base output -json private_subnet_ids)
gpu_ami_id              = "$GPU_AMI"
vllm_ecr_repository_url = "$LAB_ECR_REGISTRY/lab/vllm"
vllm_ecr_repository_arn = "arn:aws:ecr:$AWS_REGION:$ACCOUNT:repository/lab/vllm"
vllm_image_digest       = "$2"
weights_bucket_name     = "$WEIGHTS_BUCKET"
weights_prefix          = "models/qwen3.5-9b"
model_revision          = "$MODEL_REVISION"
served_model_name       = "qwen3.5-9b"
EOF
}
write_platform bedrock sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
make tf-plan WS=01 LAYER=platform
make tf-apply WS=01 LAYER=platform
```

Expect only adds, and an Auto Scaling group with a maximum of 0. Check:

```bash
aws autoscaling describe-auto-scaling-groups --auto-scaling-group-names "$(tf_out 01-platform gpu_asg_name)" \
  --query 'AutoScalingGroups[0].[MinSize,MaxSize,DesiredCapacity]' --output text   # 0 0 0
```

**R1.4 app.** The service maps carry `deploy/env/aws-bedrock.env`. ECS Exec is on for the tunnel,
and tracing is on for this run only.

```bash
cat > deploy/terraform/01-app/terraform.tfvars <<EOF
ttl                    = "<YYYY-MM-DD>"
ecr_repository_arn     = "arn:aws:ecr:$AWS_REGION:$ACCOUNT:repository/ai-systems-lab/serving"
ecr_repository_url     = "$LAB_ECR_REGISTRY/ai-systems-lab/serving"
serving_image_digest   = "$SERVING_DIGEST"
adot_image_digest      = "$ADOT_DIGEST"
bedrock_model_arn      = "arn:aws:bedrock:$AWS_REGION::foundation-model/$BEDROCK_MODEL_ID"
enable_tracing         = true
admission_exec_enabled = true
admission_env = {
  LAB_BEDROCK_MODEL_ID           = "$BEDROCK_MODEL_ID"
  LAB_BEDROCK_MAX_CONTEXT_TOKENS = "8192"
  LAB_ADMISSION_POLICY           = "token_budget"
  LAB_TOKEN_BUDGET_TOKENS        = "32768"
  LAB_TOKEN_BUDGET_CONCURRENCY   = "32"
  LAB_DISPATCH_CONCURRENCY       = "16"
}
worker_env     = { LAB_BEDROCK_MODEL_ID = "$BEDROCK_MODEL_ID" }
autoscaler_env = { LAB_BEDROCK_MODEL_ID = "$BEDROCK_MODEL_ID" }
EOF
make tf-plan WS=01 LAYER=app
make tf-apply WS=01 LAYER=app
aws ecs wait services-stable --cluster "$CLUSTER" \
  --services $CLUSTER-admission $CLUSTER-worker $CLUSTER-autoscaler
```

Expect the wait to return within 10 minutes with no output. Check:

```bash
aws ecs describe-services --cluster "$CLUSTER" \
  --services $CLUSTER-admission $CLUSTER-worker $CLUSTER-autoscaler \
  --query 'services[].[serviceName,runningCount,desiredCount]' --output text   # 1 1 on each line
```

If it fails, send back the services' latest events, why the last tasks stopped, and the log:

```bash
aws ecs describe-services --cluster "$CLUSTER" --services $CLUSTER-admission $CLUSTER-worker $CLUSTER-autoscaler \
  --query 'services[].events[:3].message' --output text
aws ecs describe-tasks --cluster "$CLUSTER" \
  --tasks $(aws ecs list-tasks --cluster "$CLUSTER" --desired-status STOPPED --query 'taskArns[:3]' --output text) \
  --query 'tasks[].[group,stoppedReason,containers[].reason]' --output text
aws logs tail /ai-systems-lab-01/admission --since 15m | tail -30
```

A `SettingsError` in the log names the variable that is wrong.

**R1.5 Tunnel.** It runs on the admission task and reaches the internal load balancer's port 80.
Leave it open in a second terminal, with the same variables set.

```bash
task="$(aws ecs list-tasks --cluster "$CLUSTER" --service-name "$CLUSTER-admission" --query 'taskArns[0]' --output text)"
runtime="$(aws ecs describe-tasks --cluster "$CLUSTER" --tasks "$task" \
  --query "tasks[0].containers[?name=='admission'].runtimeId | [0]" --output text)"
alb="$(tf_out 01-platform vllm_base_url | sed -e 's|^http://||' -e 's|:8000$||')"
aws ssm start-session --target "ecs:${CLUSTER}_${task##*/}_${runtime}" \
  --document-name AWS-StartPortForwardingSessionToRemoteHost \
  --parameters "{\"host\":[\"$alb\"],\"portNumber\":[\"80\"],\"localPortNumber\":[\"8080\"]}"
```

Expect `Waiting for connections...`. Port 8080 on this machine must be free: stop `make serve`
and `make up WS=01` first. `TargetNotConnected` means the task started before ECS Exec was on,
or its agent isn't up yet. Wait a minute, or run
`aws ecs update-service --cluster "$CLUSTER" --service "$CLUSTER-admission" --force-new-deployment`.

**R1.6 Both paths.**

```bash
curl -s http://127.0.0.1:8080/readyz
curl -sN http://127.0.0.1:8080/v1/generate -H 'Content-Type: application/json' \
  -d '{"prompt": "Describe a fictitious lighthouse.", "max_tokens": 50}'
job="$(curl -s http://127.0.0.1:8080/v1/jobs -H 'Content-Type: application/json' \
  -d '{"prompt": "Name three fictitious islands.", "max_tokens": 40}' | python3 -c 'import json,sys; print(json.load(sys.stdin)["job_id"])')"
curl -s -o /dev/null -w '%{http_code}\n' "http://127.0.0.1:8080/v1/jobs/$job"   # 200 while queued (#194)
until curl -s "http://127.0.0.1:8080/v1/jobs/$job" | grep -q '"status":"done"'; do sleep 2; done
curl -s "http://127.0.0.1:8080/v1/jobs/$job"
```

Expect `{"status":"ok"}`, `data:` lines ending in `usage` and `done`, `200`, and a job with
`"status":"done"`. A job stuck in `queued` for more than a minute points at the worker:
`aws logs tail /ai-systems-lab-01/worker --since 10m`.

**R1.7 Traces.** Give X-Ray a minute, then:

```bash
now="$(date +%s)"
aws xray get-trace-summaries --start-time "$((now - 900))" --end-time "$now" \
  --query 'length(TraceSummaries)'
```

Expect more than 0.

**R1.8 No public endpoint.**

```bash
vpc="$(terraform -chdir=deploy/terraform/base output -raw vpc_id)"
aws ec2 describe-network-interfaces --filters Name=vpc-id,Values="$vpc" \
  --query 'NetworkInterfaces[?Association.PublicIp].InterfaceType' --output text
aws elbv2 describe-load-balancers --query "LoadBalancers[?VpcId=='$vpc'].Scheme" --output text
```

Expect `nat_gateway` alone on the first, and `internal` alone on the second.

**R1.9 Experiment 5, Bedrock side.** The same prompts and levels as the GPU side in R2.8:

```bash
uv run --locked python -m lab_serving.bench --url http://127.0.0.1:8080 \
  --out 01-inference-serving/results/aws/ --concurrency 1,4,8,16,32 --requests 50 \
  --setting where=aws --setting model="$BEDROCK_MODEL_ID" --setting admission_policy=token_budget
```

Expect one path on stdout, `...-bedrock.json`. Failed requests are data, but if most of them are
`503`, Bedrock is throttling: note it, and send back the counts.

The results folder is tracked, so from here on `git status` lists the new file and `make push`
refuses the tree. Leave the file where it is: it is committed with the write-up in
`RESULTS.md`. The rest of the run needs no `make push`. Commit both results files after the
teardown, on the branch for the write-up. If an image has to be pushed again before then, set
them aside for the push and bring them back afterwards:

```bash
git stash push --include-untracked -- 01-inference-serving/results/aws
make push WS=01
git stash pop
```

## Round 2: vLLM on a g6.xlarge

Keep `base` and `data`. If round 2 is on another day, tear down `app` and `platform` in between
to stop paying for the load balancer and the tasks.

**R2.1 Weights bucket.** Private, in the stack's region, with S3's default encryption. A KMS
key of your own would need `kms:Decrypt` for the GPU server's role, which it doesn't have. The
lifecycle rule clears out the parts of an upload that was interrupted, which S3 otherwise
keeps, and bills, without listing them as objects.

```bash
aws s3api create-bucket --bucket "$WEIGHTS_BUCKET" --region "$AWS_REGION"
aws s3api put-public-access-block --bucket "$WEIGHTS_BUCKET" --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws s3api put-bucket-tagging --bucket "$WEIGHTS_BUCKET" \
  --tagging 'TagSet=[{Key=project,Value=ai-systems-lab},{Key=workstream,Value=01},{Key=ttl,Value=<YYYY-MM-DD>}]'
aws s3api put-bucket-lifecycle-configuration --bucket "$WEIGHTS_BUCKET" --lifecycle-configuration \
  '{"Rules":[{"ID":"abort-incomplete-uploads","Status":"Enabled","Filter":{"Prefix":""},"AbortIncompleteMultipartUpload":{"DaysAfterInitiation":1}}]}'
```

Outside `us-east-1`, `create-bucket` also needs
`--create-bucket-configuration LocationConstraint=$AWS_REGION`.

Then the weights, 19.3 GB, by one of two routes. Both put the same 15 objects into the bucket:
the 14 files the manifest lists, and `SHA256SUMS`, the list the GPU server checks them against.
The server reads nothing else.

**Streaming, the default: nothing on this machine.** `scripts/stream_model_to_s3.sh` reads each
file from Hugging Face and pipes it to S3, computing its SHA-256 on the way. It uploads each
file to a staging key, `<revision>.incoming/<name>`, and moves it to its real name only when
the checksum matches. A file that doesn't match is deleted, and the script stops. `SHA256SUMS`
goes up last. Every byte passes through this machine once in each direction, so the slower of
the two links sets the pace: about 26 minutes at 100 Mbit/s each way.

```bash
scripts/stream_model_to_s3.sh 01-inference-serving/services/vllm/qwen3.5-9b.sha256 \
  "s3://$WEIGHTS_BUCKET/models/qwen3.5-9b/$MODEL_REVISION"
```

Expect a `streaming` and an `ok` line per file, and last `14 files in s3://... match
qwen3.5-9b.sha256`. The script refuses a destination that doesn't end in the manifest's
revision. If it stops, run it again: it uploads every file again, and a file already in place
is only ever replaced by one whose checksum matched. Stopped with Ctrl-C, it deletes its
staging object; if it says it couldn't, delete the `<revision>.incoming/` key it names.

**Local copy: the folder `fetch_model.py` fills.** Use it if that folder exists already, from
running vLLM on a local GPU. Otherwise fetch it first: 19.3 GB, about 26 minutes at
100 Mbit/s, into a folder outside the repository with that much free space.

```bash
model_dir=<model folder>   # the one LAB_ENGINE_MODEL_DIR names in .env, if it is set
uv run --locked python scripts/fetch_model.py \
  01-inference-serving/services/vllm/qwen3.5-9b.sha256 "$model_dir"
(cd "$model_dir" && shasum -a 256 --check --strict --quiet SHA256SUMS) && echo local-ok
aws s3 sync "$model_dir" "s3://$WEIGHTS_BUCKET/models/qwen3.5-9b/$MODEL_REVISION/" \
  --exclude '.*' --exclude '*.part'
```

Expect `14 files in <model folder> match qwen3.5-9b.sha256`, `local-ok`, then one `upload:`
line per file. A folder that is already complete is only checked, not downloaded again.
`*.part` is a download that `fetch_model.py` didn't finish; it never belongs in the bucket.

Check, after either route:

```bash
aws s3 ls "s3://$WEIGHTS_BUCKET/models/qwen3.5-9b/$MODEL_REVISION/" --recursive --summarize | tail -2
aws s3api get-public-access-block --bucket "$WEIGHTS_BUCKET" \
  --query 'PublicAccessBlockConfiguration' --output text   # True four times
```

Expect `Total Objects: 15` and `Total Size: 19329315736`: the 14 files, 19,329,314,448 bytes,
and `SHA256SUMS`, 1,288 bytes. Another count means another file is in the folder: the GPU
server ignores it, but find out what it is. The GPU server checks every file against
`SHA256SUMS` before vLLM starts, so a damaged upload fails there and not silently.

**R2.2 vLLM image.** The same image `make up WS=01 BACKEND=gpu` runs, copied to `lab/vllm`. The
source is a multi-platform index, and only its `linux/amd64` image runs on the `g6.xlarge`.
`docker buildx imagetools create` copies that one image from registry to registry, so nothing
is downloaded to this machine and the platform of this machine doesn't matter:

```bash
src=vllm/vllm-openai@sha256:c1c9f6fd5c109ba7f0546a59f5b2f15fb87f64c77782e90a27b648b42a8e67c3
tag="$LAB_ECR_REGISTRY/lab/vllm:compose-c1c9f6fd5c10"
aws ecr get-login-password --region "$AWS_REGION" | docker login --username AWS --password-stdin "$LAB_ECR_REGISTRY"
docker buildx imagetools create --platform linux/amd64 -t "$tag" "$src"
export VLLM_DIGEST="$(aws ecr describe-images --repository-name lab/vllm \
  --image-ids imageTag=compose-c1c9f6fd5c10 --query 'imageDetails[0].imageDigest' --output text)"
echo "$VLLM_DIGEST"   # sha256:<64 hex>
docker buildx imagetools inspect "$LAB_ECR_REGISTRY/lab/vllm@$VLLM_DIGEST" | grep 'Platform:'
```

Expect `linux/amd64` and no other platform. An `unknown/unknown` line beside it is an
attestation that describes that image, not another image. The tag now names a new index
that lists only that image, so `VLLM_DIGEST` is the digest of that index, the one the tag
points at and the one the GPU server pulls. It differs from the digest in `compose.yaml`, but
the image in it is the same.

Without `buildx`, pull the `linux/amd64` image explicitly, about 9 GB to download. Without
`--platform`, an arm64 machine may pull its own variant:

```bash
docker pull --platform linux/amd64 "$src"
docker image inspect --format '{{.Os}}/{{.Architecture}}' "$src"   # linux/amd64
docker tag "$src" "$tag"
docker push "$tag"
```

Then the same `VLLM_DIGEST` lines as above: they read the digest the tag points at in ECR,
whatever Docker pushed, and that is what the GPU server pulls. The run used the `buildx`
route, not this one.

**R2.3 platform, for vLLM.** The same file as in R1.3, with the backend and the real digest.
The engine limits keep their defaults: 8 requests at once.

```bash
write_platform vllm "$VLLM_DIGEST"   # defined in R1.3; GPU_AMI must still be set
make tf-plan WS=01 LAYER=platform
make tf-apply WS=01 LAYER=platform
```

Expect changes in place, chiefly the group's maximum from 0 to 1 and a new version of the
launch template. If the plan destroys or replaces anything, send back its summary lines before
applying. `gpu_desired` stays 0, so no GPU server starts yet. Check: the R1.3 check prints
`0 1 0`.

**R2.4 app, for vLLM.** The maps carry `deploy/env/aws-ec2.env` with two changes. The admission
cap is 12: the 8 that run plus 4 that wait. The 32 in that file is too high for 8. And a
30-minute scale-down cooldown, so the server isn't stopped between two measurements. Without
a backlog the autoscaler stops it after the cooldown.

```bash
cat > deploy/terraform/01-app/terraform.tfvars <<EOF
ttl                    = "<YYYY-MM-DD>"
ecr_repository_arn     = "arn:aws:ecr:$AWS_REGION:$ACCOUNT:repository/ai-systems-lab/serving"
ecr_repository_url     = "$LAB_ECR_REGISTRY/ai-systems-lab/serving"
serving_image_digest   = "$SERVING_DIGEST"
adot_image_digest      = "$ADOT_DIGEST"
enable_tracing         = true
admission_exec_enabled = true
admission_env = {
  LAB_ADMISSION_POLICY         = "token_budget"
  LAB_TOKEN_BUDGET_TOKENS      = "32768"
  LAB_TOKEN_BUDGET_CONCURRENCY = "12"
  LAB_DISPATCH_CONCURRENCY     = "16"
}
autoscaler_env = { LAB_AUTOSCALER_COOLDOWN_S = "1800" }
EOF
make tf-plan WS=01 LAYER=app
make tf-apply WS=01 LAYER=app
aws ecs wait services-stable --cluster "$CLUSTER" \
  --services $CLUSTER-admission $CLUSTER-worker $CLUSTER-autoscaler
```

Expect new task definitions with `LAB_INFERENCE_BACKEND=vllm`, `LAB_VLLM_BASE_URL` and
`LAB_AUTOSCALER_ACTUATOR=asg` in the plan, and stable services. The admission task is
replaced, so open the R1.5 tunnel again.

Coming from round 1, the plan also destroys `aws_iam_role_policy.bedrock["admission"]` and
`aws_iam_role_policy.bedrock["worker"]`, both named `invoke-bedrock-model`. That is expected:
they exist only while `inference_backend` is `bedrock`. Any other destroy or replace: stop and
send back the plan's summary lines.

**R2.5 Experiment 6: cold start.** The group is at 0. One job is the only backlog the
autoscaler acts on from 0: a stream needs a running engine to queue in.

```bash
asg="$(tf_out 01-platform gpu_asg_name)"
aws autoscaling describe-auto-scaling-groups --auto-scaling-group-names "$asg" \
  --query 'AutoScalingGroups[0].[DesiredCapacity,length(Instances)]' --output text   # 0 0
t0="$(date -u +%FT%TZ)"
job="$(curl -s http://127.0.0.1:8080/v1/jobs -H 'Content-Type: application/json' \
  -d '{"prompt": "Name three fictitious islands.", "max_tokens": 40}' | python3 -c 'import json,sys; print(json.load(sys.stdin)["job_id"])')"
until curl -s "http://127.0.0.1:8080/v1/jobs/$job" | grep -q '"status":"done"'; do sleep 5; done
t_done="$(date -u +%FT%TZ)"; echo "submitted $t0, done $t_done"
```

Expect `done` within about 15 minutes. The worker doesn't take a job until vLLM passes its
health check, so the job stays `queued` while the server starts and uses none of its attempts.

If the group still has no instance after 15 minutes, ask it why:

```bash
aws autoscaling describe-scaling-activities --auto-scaling-group-name "$asg" --max-items 3 \
  --query 'Activities[].StatusMessage' --output text
```

A message that there is insufficient `g6.xlarge` capacity means AWS has none to give in the
stack's two zones right now. That is not a fault of the stack: the group keeps trying by
itself, the job keeps waiting in the queue, and only the stack bills meanwhile. Wait up to 30
minutes from the first such message. Still none: stop and send back the messages. Any other
message: stop and send it back.
A `failed` job means vLLM came up and then failed it: send back
`aws logs tail /ai-systems-lab-01/worker --since 30m | tail -30`. Then find where the time went:

```bash
iid="$(aws autoscaling describe-auto-scaling-groups --auto-scaling-group-names "$asg" \
  --query 'AutoScalingGroups[0].Instances[0].InstanceId' --output text)"
aws ec2 describe-instances --instance-ids "$iid" --query 'Reservations[0].Instances[0].LaunchTime' --output text
aws ssm start-session --target "$iid"
```

On the server:

```bash
sudo journalctl -b -o short-iso -u cloud-final | sed -n '1p;/: OK$/p' | sed -n '1p;$p'  # user data starts; last weight file checked
sudo docker inspect -f '{{.Created}}' vllm                                             # image pulled, container created
sudo docker logs -t vllm 2>&1 | grep -m1 'Application startup complete'                # vLLM ready
nvidia-smi --query-gpu=name,driver_version,memory.total --format=csv,noheader          # NVIDIA L4, 580 or later
```

The phases, in order: the launch time to the first journal line is the boot. From there to
the last `OK` is copying and checking the weights. From there to the container's creation is
the image pull. From there to `Application startup complete` is loading the weights onto the
GPU. The rest, up to `t_done`, is the target becoming healthy, the worker's next health check
and the job itself.

If vLLM never starts, send back `sudo journalctl -b -u cloud-final | grep vllm-user-data` and
`sudo docker logs vllm 2>&1 | tail -30`. Both say why and quote no secrets, but redact the
bucket name.

**R2.6 Both paths on vLLM.** Run R1.6 again. Expect the same results.

**R2.7 vLLM's metrics in Prometheus.**

```bash
uvx awscurl --service aps --region "$AWS_REGION" \
  "$(tf_out 01-data amp_query_endpoint)/api/v1/query?query=up%7Bjob%3D%22vllm%22%7D"
```

Expect a result whose value is `"1"`. It is `"0"` while no GPU server runs, which is normal.

**R2.8 Experiment 5, GPU side.**

```bash
uv run --locked python -m lab_serving.bench --url http://127.0.0.1:8080 \
  --out 01-inference-serving/results/aws/ --concurrency 1,4,8,16,32 --requests 50 \
  --setting where=aws --setting model=qwen3.5-9b --setting gpu=g6.xlarge \
  --setting admission_policy=token_budget --setting vllm_max_num_seqs=8
```

Expect one path, `...-vllm.json`. At 16 and 32 the cap of 12 rejects some requests with 503.
That is the admission layer working, not a failure. On the server, `nvidia-smi` during the run
shows the L4's power, for the record.

The cost per 1M output tokens is the hourly price divided by the measured output tokens per
second times 3,600, times 1,000,000. On Bedrock it is the price list's per-token rate, plus input.

## Teardown

Close the tunnel, and check that the credentials still work: `aws sts get-caller-identity`.
Empty the results bucket first: `data` can't be destroyed while it holds objects, and no
destroy empties it, so a mistyped one can't delete results. Then destroy the stage and `base`
with one command:

```bash
bucket="$(terraform -chdir=deploy/terraform/01-data output -raw results_bucket_name)" &&
  aws s3 rm "s3://$bucket" --recursive
make tf-destroy-all WS=01 INCLUDE_BASE=1
```

It plans the destroy of `app`, `platform`, `data` and then `base`, prints each plan, and lists
them, with `base` last and marked as shared by every stage. Then it asks for `yes` once. Only
after that does it apply the saved plans in that order, each after the same check as
`make tf-destroy`, that no later layer still has resources. Anything but `yes` destroys
nothing. Leave out `INCLUDE_BASE=1` to keep `base`. Expect `Apply complete!` with only
destroys four times, then `destroyed:` and the four roots. Destroying `platform` also
terminates a GPU server that is still running. The image repositories go with `base`, images
and all.

The same, one layer at a time, each asking for `yes`:

```bash
make tf-destroy WS=01 LAYER=app
make tf-destroy WS=01 LAYER=platform
make tf-destroy WS=01 LAYER=data
make tf-destroy WS=base
```

**If a destroy stops halfway,** most often because the credentials expired, sign in again and
run the same command again. `make tf-destroy-all` names the layer it stopped at and plans
again from what is left, skipping the layers that are already empty; the layers after the one
that failed were not touched. A single layer reruns with its `make tf-destroy` line. Two
messages need a step first:

- `Error acquiring the state lock`: the run that stopped still holds the lock. Once you are
  sure nothing else is running, `terraform -chdir=deploy/terraform/<root> force-unlock <ID>`,
  with the ID from the message.
- `Failed to persist state` and a saved `errored.tfstate`: Terraform couldn't write the state
  back. Push it first, `terraform -chdir=deploy/terraform/<root> state push errored.tfstate`,
  so the rerun knows what is already gone.

The weights bucket and the state bucket belong to no layer. Delete the weights when they are no
longer needed. Keep the state bucket until every destroy has succeeded:

```bash
aws s3 rm "s3://$WEIGHTS_BUCKET" --recursive && aws s3api delete-bucket --bucket "$WEIGHTS_BUCKET"
```

**Check that nothing is left.** The tagging API keeps listing deleted resources for a while,
so it is only a first look:

```bash
aws resourcegroupstaggingapi get-resources --tag-filters Key=project,Values=ai-systems-lab \
  --query 'ResourceTagMappingList[].ResourceARN' --output text
```

Expect the state bucket, and the weights bucket if it was kept. Anything else it lists may be
gone already. The direct checks decide; each prints `0`, or nothing where it says so:

```bash
aws ec2 describe-nat-gateways --filter Name=tag:project,Values=ai-systems-lab \
  Name=state,Values=pending,available,deleting --query 'length(NatGateways)'          # 0
aws ec2 describe-instances --filters Name=tag:project,Values=ai-systems-lab \
  Name=instance-state-name,Values=pending,running,shutting-down,stopping,stopped \
  --query 'length(Reservations[].Instances[])'                                         # 0
aws ec2 describe-volumes --filters Name=tag:project,Values=ai-systems-lab \
  --query 'length(Volumes)'                                                            # 0
aws ec2 describe-vpc-endpoints --filters Name=tag:project,Values=ai-systems-lab \
  Name=vpc-endpoint-state,Values=pendingAcceptance,pending,available,deleting,failed \
  --query 'length(VpcEndpoints)'                                                       # 0
aws ec2 describe-addresses --filters Name=tag:project,Values=ai-systems-lab \
  --query 'length(Addresses)'                                                          # 0
aws amp list-workspaces --alias "$CLUSTER" --query 'workspaces[].status.statusCode' \
  --output text                                                                        # nothing
aws elbv2 describe-load-balancers \
  --query "length(LoadBalancers[?LoadBalancerName=='$CLUSTER-admission'])"             # 0
aws ecs describe-clusters --clusters "$CLUSTER" --query 'clusters[?status==`ACTIVE`] | length(@)'  # 0
aws ecr describe-repositories --query 'repositories[].repositoryName' --output text   # neither name
aws logs describe-log-groups --log-group-name-prefix /ai-systems-lab-01 --query 'length(logGroups)' # 0
```

These are what bills by the hour: the NAT gateway and its Elastic IP, a GPU server and its
volume, the load balancer, and interface endpoints if `base` had them. A NAT gateway or an
endpoint in `deleting` counts as `1` for a few minutes: run the check again. `DELETING` from
the Prometheus check means the workspace is on its way out. Terminated instances, deleted NAT
gateways and deleted endpoints stay visible for a while in their final state, which the
filters leave out. A `1` that stays means a destroy left something: send back the check and
its output.

**Send back** for #108: R1.6 to R1.9 and R2.5 to R2.8 as `ok` or their redacted output, the
two results files, the phase times of R2.5, and the teardown checks.

## Cost

These are estimates, from AWS's on-demand prices for `us-east-1` read on 2026-12-14: the price
list files for Amazon Bedrock (published 2026-12-11), Fargate (2026-12-10), Elastic Load
Balancing, Amazon VPC and Amazon Managed Service for Prometheus, the EC2 on-demand page data
for `g6.xlarge`, and the pricing pages for NAT gateways, EBS and ECR. Taxes, free tiers and
credits aren't counted.

| Item | Price | While the stack is up |
|---|---|---|
| NAT gateway, plus its public IPv4 address | $0.045/h + $0.005/h; $0.045/GB processed | $0.050/h |
| Internal load balancer | $0.0225/h + $0.008 per LCU-hour, about 1 LCU | $0.031/h |
| Fargate, 3 tasks of 0.25 vCPU and 0.5 GB | $0.04048 per vCPU-hour, $0.004445 per GB-hour | $0.037/h |
| `g6.xlarge`, only while a GPU server runs | $0.8048/h | $0.805/h |
| Its 100 GB gp3 root volume | $0.08 per GB-month | $0.011/h |
| Qwen3 32B on Bedrock | $0.15 per 1M input tokens, $0.60 per 1M output tokens | per use |
| Weights, 19.3 GB in S3 Standard | $0.023 per GB-month | $0.44/month |
| Images in ECR, about 10 GB | $0.10 per GB-month | about $1/month, until `base` is destroyed |
| Prometheus | first 40M samples free, then $0.90 per 10M | $0 at this size |

Image and weight downloads inside the VPC go through the S3 gateway endpoint, which is free,
not through the NAT gateway. Logs, flow logs and X-Ray traces add cents at this size.

**For the run:** the stack without a GPU costs about $0.12 an hour, $2.80 a day. Round 1 over 3
hours and round 2 over 5 hours, with the GPU server up for 3 of them, comes to about **$4**:
$0.95 for the stack, $2.45 for the GPU, under $0.10 for Bedrock, since a benchmark of 250
requests writes at most about 35,000 tokens, and under $0.50 for storage, logs and NAT
traffic. A day between the rounds with everything up adds $2.80.

**If teardown is forgotten:** about $85 a month for the stack, and about $590 a month more for
a GPU server that is left running. The budget alert in `base` mails at 80% of
`monthly_budget_usd` and on a forecast over it.

**Cost per 1M output tokens, before measuring:** Qwen3 32B on Bedrock bills $0.60 for output,
plus input. The `g6.xlarge` bills by the hour, so its cost per token falls as it is kept busy.
At 8 requests at once the 4090 wrote 406 tokens/s, and the L4 has about 30% of its memory
bandwidth, so roughly 120 tokens/s: about $1.85 per 1M. That is an estimate. R2.8 measures it.
