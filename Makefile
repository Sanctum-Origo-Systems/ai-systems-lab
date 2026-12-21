# One way to start, stop and test every workstream.
#   make up WS=00 [OBS=1]   start a workstream's stack. OBS=gpu also watches an NVIDIA GPU
#   make up WS=01 BACKEND=x start 01 with the settings in deploy/env/local-x.env (default: fake)
#   make bench WS=01        run the benchmark against the running 01 service
#   make test-deps          start the test Postgres used by the pg_url fixture
#   make tf-plan WS=base    plan a Terraform root; make tf-apply WS=base applies that plan
#   make tf-plan WS=NN LAYER=x   the same for one layer of a stage split into several roots,
#                           deploy/terraform/NN-x. deploy/terraform/layers.toml has the order:
#                           plan and apply go first to last, tf-destroy last to first.
#   make tf-destroy-all WS=NN   destroy every layer of stage NN, last first, after one yes.
#                           INCLUDE_BASE=1 adds base, which every stage shares, at the end
#   make push WS=01         build the serving image and push it to ECR, tagged with the commit
#   make eval-run ARGS="..."   run one command of stage 02's evals with ARGS as its options.
#                           Also eval-score, eval-judge, eval-report, eval-gate, eval-grade-file,
#                           eval-grade-import, eval-judge-check, eval-push: see 02-evals/README.md
# Requires GNU make.

SHELL := /usr/bin/env bash
.DEFAULT_GOAL := help

WS ?=
OBS ?=
LAYER ?=
INCLUDE_BASE ?=
BACKEND ?= fake
ARGS ?=

TEST_COMPOSE := docker compose -f deploy/compose/test.yaml
TEST_S3_COMPOSE := docker compose -f deploy/compose/test-s3.yaml
# macOS ships bash 3.2; check-bash32 runs the scripts under it. Pinned by digest (bash:3.2).
BASH32_IMAGE := bash:3.2@sha256:2556c2da19c32c1614d318645c73a7bf64d38be21cf69e98e3ca51f053983719

.PHONY: help verify check-bash32 serve up down clean test-deps test-deps-down test-s3-live bench push tf-plan tf-apply tf-destroy tf-destroy-all loop-report eval-run eval-score eval-judge eval-report eval-gate eval-grade-file eval-grade-import eval-judge-check eval-push

# Compose files for WS: 00 is the shared base (plus obs with OBS=1 or OBS=gpu); any other
# workstream uses its own <WS>-<name>/compose.yaml.
ifeq ($(WS),00)
  COMPOSE_FILES := -p ai-systems-lab -f deploy/compose/base.yaml$(if $(filter 1 gpu,$(OBS)), -f deploy/compose/obs.yaml --profile obs)
else ifneq ($(WS),)
  WS_COMPOSE := $(firstword $(wildcard $(WS)-*/compose.yaml))
  COMPOSE_FILES := $(if $(WS_COMPOSE),-f $(WS_COMPOSE))
endif

# The GPU exporter has its own profile. down and clean name it for OBS=1 too, or it would be left.
ifeq ($(WS),00)
  ifneq ($(filter 1 gpu,$(OBS)),)
    up: PROFILES = $(if $(filter gpu,$(OBS)),obs-gpu)
    down clean: PROFILES = obs-gpu
  endif
endif

# Expanded inside a recipe, so the checks fire under `make -n` too.
check_ws = $(if $(WS),,$(error WS is required, e.g. make up WS=00))$(if $(COMPOSE_FILES),,$(error no compose.yaml for workstream $(WS) yet))
check_env = test -f .env || { echo "missing .env: run 'cp .env.example .env' first" >&2; exit 1; }
COMPOSE = $(strip docker compose $(addprefix --env-file ,$(ENV_FILES)) $(COMPOSE_FILES) $(addprefix --profile ,$(PROFILES)))
ENV_FILES := .env
PROFILES :=
check_backend :=

# BACKEND picks the preset that `make up WS=01` reads before .env, so .env wins. Only a name in
# BACKENDS is accepted, and $(value ...) keeps make from expanding what BACKEND contains.
# The vllm profile follows the preset's contents, not its name: it is added only if the preset
# points at the compose service, so a vLLM on another machine never starts one here.
ifeq ($(WS),01)
  BACKENDS := $(patsubst deploy/env/local-%.env,%,$(sort $(wildcard deploy/env/local-*.env)))
  PRESET = $(if $(filter 1,$(words $(value BACKEND))),$(patsubst %,deploy/env/local-%.env,$(filter $(BACKENDS),$(value BACKEND))))
  preset_value = $(firstword $(shell sed -n 's/^$(1)=//p' $(PRESET) | tail -n 1))
  PRESET_VLLM = $(and $(filter vllm,$(call preset_value,LAB_INFERENCE_BACKEND)),$(filter http://vllm:8000,$(call preset_value,LAB_VLLM_BASE_URL)))
  check_backend = $(if $(PRESET),,$(error unknown BACKEND '$(value BACKEND)': use one of: $(BACKENDS)))

up: ENV_FILES = $(PRESET) .env
up: PROFILES = serving $(if $(PRESET_VLLM),vllm)
# Every profile, whatever BACKEND is: without its profile a running container is left behind.
down clean: PROFILES = serving vllm
endif

# Terraform root for WS: base is deploy/terraform/base; NN is the single
# deploy/terraform/NN-* directory, or deploy/terraform/NN-x with LAYER=x.
ifeq ($(WS),base)
  TF_DIR := $(if $(LAYER),,deploy/terraform/base)
  TF_NO_DIR = LAYER can't be used with WS=base: it has no layers
else ifneq ($(WS),)
  TF_MATCHES := $(sort $(patsubst %/,%,$(wildcard deploy/terraform/$(WS)-*/)))
  ifneq ($(LAYER),)
    TF_DIR := $(filter $(TF_MATCHES),deploy/terraform/$(WS)-$(LAYER))
    TF_NO_DIR = no Terraform root deploy/terraform/$(WS)-$(LAYER)
  else
    TF_DIR := $(if $(filter 1,$(words $(TF_MATCHES))),$(TF_MATCHES))
    TF_NO_DIR = no single Terraform root deploy/terraform/$(WS)-* for workstream $(WS)$(if $(TF_MATCHES),: set LAYER to one of: $(patsubst deploy/terraform/$(WS)-%,%,$(TF_MATCHES)))
  endif
endif
TF = terraform -chdir=$(TF_DIR)
TF_INPUTS := backend.hcl terraform.tfvars
TF_LAYERS := uv run --locked python scripts/tf_layers.py

# Expanded inside a recipe, so the checks fire under `make -n` too.
check_tf = $(if $(WS),,$(error WS is required, e.g. make tf-plan WS=base))$(if $(TF_DIR),,$(error $(TF_NO_DIR)))$(foreach f,$(TF_INPUTS),$(if $(wildcard $(TF_DIR)/$(f)),,$(error missing $(TF_DIR)/$(f): copy $(TF_DIR)/$(f).example to $(TF_DIR)/$(f) and fill it in)))
# $(value ...) keeps make from expanding what INCLUDE_BASE contains.
check_destroy_all = $(if $(WS),,$(error WS is required, e.g. make tf-destroy-all WS=01))$(if $(filter base,$(WS)),$(error WS=base has no layers: use make tf-destroy WS=base, or INCLUDE_BASE=1 with a stage))$(if $(LAYER),$(error LAYER can't be used with tf-destroy-all: it destroys every layer of WS))$(if $(filter-out 1,$(value INCLUDE_BASE)),$(error INCLUDE_BASE must be 1 or unset))
check_tfplan = $(if $(wildcard $(TF_DIR)/tfplan),,$(error no saved plan $(TF_DIR)/tfplan: run make tf-plan WS=$(WS)$(if $(LAYER), LAYER=$(LAYER)) first))

# The one image so far, tagged with the commit it is built from. The registry is empty unless
# LAB_ECR_REGISTRY is exactly a registry host name, so nothing else can reach a command.
# $(value ...) and the quoting keep make and the shell from expanding what it contains.
PUSH_DOCKERFILE := 01-inference-serving/services/serving/Dockerfile
squote = '$(subst ','\'',$(1))'
PUSH_REGISTRY = $(shell LC_ALL=C; r=$(call squote,$(value LAB_ECR_REGISTRY)); re='^[0-9]{12}\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com$$'; [[ $$r =~ $$re ]] && printf %s "$$r")
PUSH_REGION = $(word 4,$(subst ., ,$(PUSH_REGISTRY)))
PUSH_COMMIT = $(shell git rev-parse --verify --short=12 HEAD)
PUSH_IMAGE = $(PUSH_REGISTRY)/ai-systems-lab/serving:$(PUSH_COMMIT)

# Expanded inside a recipe, so the checks fire under `make -n` too, before any command runs.
check_push_env = $(if $(filter-out 01,$(or $(WS),unset)),$(error WS must be 01, e.g. make push WS=01: no other workstream has an image yet))$(if $(value LAB_ECR_REGISTRY),,$(error LAB_ECR_REGISTRY is required: <12 digits>.dkr.ecr.<region>.amazonaws.com))$(if $(PUSH_REGISTRY),,$(error LAB_ECR_REGISTRY must be <12 digits>.dkr.ecr.<region>.amazonaws.com with nothing after it))$(if $(strip $(value AWS_PROFILE)),,$(error AWS_PROFILE is required: the profile that may push to LAB_ECR_REGISTRY))
check_push_tree = $(if $(wildcard $(PUSH_DOCKERFILE)),,$(error missing $(PUSH_DOCKERFILE)))$(if $(PUSH_COMMIT),,$(error not a git repository with a commit: the image tag is the commit))$(if $(shell git status --porcelain --untracked-files=normal || echo failed),$(error the git tree is dirty: commit or remove every change and untracked file, so the image tag matches a commit))

help: ## List targets
	@grep -E '^[a-z][a-z0-9-]*:.*## ' $(firstword $(MAKEFILE_LIST)) \
	  | awk -F':.*## ' '{ printf "  %-15s %s\n", $$1, $$2 }'

verify: ## Run the lint, format and test gate
	./scripts/verify.sh

check-bash32: ## Check the shell scripts under bash 3.2 (the macOS bash)
	docker run --rm --network none -v "$(CURDIR):/repo:ro" -w /repo $(BASH32_IMAGE) sh scripts/check_bash32.sh

serve: ## Run the admission service locally (fake backend by default)
	uv run --locked python -m lab_serving.admission

up: ## Start workstream WS (OBS=1 adds observability for WS=00, BACKEND picks a preset for WS=01)
	$(check_ws)$(check_backend)@$(check_env)
	$(COMPOSE) up -d --wait

down: ## Stop workstream WS
	$(check_ws)@$(check_env)
	$(COMPOSE) down

clean: ## Stop workstream WS and delete its volumes
	$(check_ws)@$(check_env)
	$(COMPOSE) down -v

test-deps: ## Start the test Postgres
	$(TEST_COMPOSE) up -d --wait

test-deps-down: ## Stop the test Postgres
	$(TEST_COMPOSE) down

test-s3-live: ## Run the live S3 contract suite against a throwaway server
	$(TEST_S3_COMPOSE) up -d --wait
	S3_ENDPOINT=http://127.0.0.1:57070 \
	S3_LIVE_ACCESS_KEY="$${TEST_S3_ACCESS_KEY:-example-test-only}" \
	S3_LIVE_SECRET_KEY="$${TEST_S3_SECRET_KEY:-example-test-only}" \
	uv run --locked pytest lib/live/tests -q; status=$$?; \
	$(TEST_S3_COMPOSE) down -v; exit $$status

bench: ## Run the benchmark of workstream WS (01) against its running service
	$(if $(filter-out 01,$(or $(WS),unset)),$(error WS must be 01, e.g. make bench WS=01: no other workstream has a benchmark yet))uv run --locked python -m lab_serving.bench --url http://127.0.0.1:8080 --out 01-inference-serving/results/

# Needs LAB_ECR_REGISTRY and AWS_PROFILE. The repository ai-systems-lab/serving must already
# exist: add it to ecr_repositories in the base stack's terraform.tfvars. ECR tags are
# immutable, so pushing the same commit twice can fail. That is fine: the image is already there.
# The last command prints the repository and digest; the digest goes into serving_image_digest.
# linux/amd64 because the ECS tasks run on x86. pipefail is set through SHELL, not .SHELLFLAGS,
# which the make 3.81 on macOS ignores: without it a failed `aws` goes unnoticed.
push: SHELL := /usr/bin/env bash -o pipefail
push: ## Build the image of workstream WS (01) and push it to ECR
	$(check_push_env)$(check_push_tree)
	docker build --platform linux/amd64 -f $(PUSH_DOCKERFILE) -t $(PUSH_IMAGE) .
	aws ecr get-login-password --region $(PUSH_REGION) | docker login --username AWS --password-stdin $(PUSH_REGISTRY)
	docker push $(PUSH_IMAGE)
	docker inspect --format '{{index .RepoDigests 0}}' $(PUSH_IMAGE)

tf-plan: ## Plan Terraform root WS (base or NN) into a saved tfplan
	$(check_tf)
	$(if $(LAYER),$(TF_LAYERS) handoff $(WS) $(LAYER))
	$(TF) init -backend-config=backend.hcl -input=false
	$(TF) plan -out=tfplan

# The saved plan is removed whether or not apply succeeds: once used, it is stale.
tf-apply: ## Apply the saved tfplan of Terraform root WS
	$(check_tf)$(check_tfplan)
	$(TF) apply tfplan; status=$$?; rm -f $(TF_DIR)/tfplan; exit $$status

tf-destroy: ## Destroy Terraform root WS (asks for confirmation)
	$(check_tf)
	$(if $(LAYER),$(TF_LAYERS) check-destroy $(WS) $(LAYER))
	$(if $(LAYER),$(TF_LAYERS) handoff $(WS) $(LAYER))
	$(TF) init -backend-config=backend.hcl -input=false
	$(TF) destroy

# One question for the whole stage, never skipped: tf_layers.py saves a destroy plan for
# every layer that holds resources, shows them, asks for yes once, then applies the saved plans
# last layer first, each after the check-destroy guard. It stops at the first failure. Empty the
# results bucket first, as for make tf-destroy WS=01 LAYER=data.
tf-destroy-all: ## Destroy every layer of stage WS, last first, after one yes (INCLUDE_BASE=1 adds base)
	$(check_destroy_all)
	$(TF_LAYERS) destroy-all $(WS)$(if $(filter 1,$(value INCLUDE_BASE)), --include-base)

# The Jev report needs OPENROUTER_API_KEY. The key is tested at make level with
# $(value ...), so the recipe (and `make -n`) changes with it but never contains it.
loop-report: ## Publish EVAL.md, then JEV.md (skipped without OPENROUTER_API_KEY)
	autoloop eval --publish --pr
	$(if $(strip $(value OPENROUTER_API_KEY)),autoloop jev-report --publish --pr,@echo "OPENROUTER_API_KEY is not set: skipping the Jev report (JEV.md)" >&2)

# Stage 02's evals, one target per command. ARGS goes to the command unquoted, because it holds
# several options, and in the user's own shell, as for the other targets. Each recipe is the
# command alone, so its exit code becomes make's: gate's 3, can't tell, shows as `Error 3`, and
# make itself then exits 2. Push needs the langfuse extra, which nothing else installs.
EVALS := uv run --locked python -m lab_evals
EVALS_LANGFUSE := uv run --locked --package lab-evals --extra langfuse python -m lab_evals
eval_args = $(if $(ARGS), $(ARGS))

eval-run: ## Ask every question of a split through stage 01 and write a run file
	$(EVALS) run$(eval_args)

eval-score: ## Grade a run file's answers in code
	$(EVALS) score$(eval_args)

eval-judge: ## Grade a run file's open answers with the local judge model
	$(EVALS) judge$(eval_args)

eval-report: ## Print a Markdown report of one or more run files
	$(EVALS) report$(eval_args)

eval-gate: ## Compare a run with the approved one: exit 0 pass, 1 fail, 3 can't tell
	$(EVALS) gate$(eval_args)

eval-grade-file: ## Write the file in which a person grades open answers by hand
	$(EVALS) grade-file$(eval_args)

eval-grade-import: ## Import the grades typed into that file
	$(EVALS) grade-import$(eval_args)

eval-judge-check: ## Check the AI judge against the grades given by hand
	$(EVALS) judge-check$(eval_args)

eval-push: ## Upload a scored run file to Langfuse on this machine
	$(EVALS_LANGFUSE) push$(eval_args)
