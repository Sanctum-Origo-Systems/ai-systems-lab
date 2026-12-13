# One way to start, stop and test every workstream.
#   make up WS=00 [OBS=1]   start a workstream's stack
#   make test-deps          start the test Postgres used by the pg_url fixture
#   make tf-plan WS=base    plan a Terraform root; make tf-apply WS=base applies that plan
#   make tf-plan WS=NN LAYER=x   the same for one layer of a stage split into several roots,
#                           deploy/terraform/NN-x. deploy/terraform/layers.toml has the order:
#                           plan and apply go first to last, tf-destroy last to first.
# Requires GNU make.

SHELL := /usr/bin/env bash
.DEFAULT_GOAL := help

WS ?=
OBS ?=
LAYER ?=

STUB_MSG := not yet: arrives with workstream 01 / 00 Task 11
TEST_COMPOSE := docker compose -f deploy/compose/test.yaml
TEST_S3_COMPOSE := docker compose -f deploy/compose/test-s3.yaml
# macOS ships bash 3.2; check-bash32 runs the scripts under it. Pinned by digest (bash:3.2).
BASH32_IMAGE := bash:3.2@sha256:2556c2da19c32c1614d318645c73a7bf64d38be21cf69e98e3ca51f053983719

.PHONY: help verify check-bash32 serve up down clean test-deps test-deps-down test-s3-live bench push tf-plan tf-apply tf-destroy loop-report

# Compose files for WS: 00 is the shared base (plus obs with OBS=1); any other
# workstream uses its own <WS>-<name>/compose.yaml.
ifeq ($(WS),00)
  COMPOSE_FILES := -p ai-systems-lab -f deploy/compose/base.yaml$(if $(filter 1,$(OBS)), -f deploy/compose/obs.yaml --profile obs)
else ifneq ($(WS),)
  WS_COMPOSE := $(firstword $(wildcard $(WS)-*/compose.yaml))
  COMPOSE_FILES := $(if $(WS_COMPOSE),-f $(WS_COMPOSE))
endif

# Expanded inside a recipe, so the checks fire under `make -n` too.
check_ws = $(if $(WS),,$(error WS is required, e.g. make up WS=00))$(if $(COMPOSE_FILES),,$(error no compose.yaml for workstream $(WS) yet))
check_env = test -f .env || { echo "missing .env: run 'cp .env.example .env' first" >&2; exit 1; }
COMPOSE = docker compose --env-file .env $(COMPOSE_FILES)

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
check_tfplan = $(if $(wildcard $(TF_DIR)/tfplan),,$(error no saved plan $(TF_DIR)/tfplan: run make tf-plan WS=$(WS)$(if $(LAYER), LAYER=$(LAYER)) first))

help: ## List targets
	@grep -E '^[a-z][a-z0-9-]*:.*## ' $(firstword $(MAKEFILE_LIST)) \
	  | awk -F':.*## ' '{ printf "  %-15s %s\n", $$1, $$2 }'

verify: ## Run the lint, format and test gate
	./scripts/verify.sh

check-bash32: ## Check the shell scripts under bash 3.2 (the macOS bash)
	docker run --rm --network none -v "$(CURDIR):/repo:ro" -w /repo $(BASH32_IMAGE) sh scripts/check_bash32.sh

serve: ## Run the admission service locally (fake backend by default)
	uv run --locked python -m lab_serving.admission

up: ## Start workstream WS (OBS=1 adds observability for WS=00)
	$(check_ws)@$(check_env)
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

bench: ## Run the workstream benchmark (stub)
	@echo "$(STUB_MSG)" >&2; exit 1

push: ## Push images to the registry (stub)
	@echo "$(STUB_MSG)" >&2; exit 1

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

# The Jev report needs OPENROUTER_API_KEY. The key is tested at make level with
# $(value ...), so the recipe (and `make -n`) changes with it but never contains it.
loop-report: ## Publish EVAL.md, then JEV.md (skipped without OPENROUTER_API_KEY)
	autoloop eval --publish --pr
	$(if $(strip $(value OPENROUTER_API_KEY)),autoloop jev-report --publish --pr,@echo "OPENROUTER_API_KEY is not set: skipping the Jev report (JEV.md)" >&2)
