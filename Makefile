# NetOps360 -- make targets are the project interface (see CLAUDE.md).
# Targets marked "(not yet implemented -- Slice X)" print that and exit 2.

SHELL := /bin/bash
.DEFAULT_GOAL := help

UV ?= $(shell command -v uv 2>/dev/null || echo $(HOME)/.local/bin/uv)
RUN := $(UV) run --locked
ENV ?= all
# The full fabric is the normally running lab. Every live target defaults to it
# (PLAN_ENV, TELEMETRY_ENV and SCENARIO_ENV follow LAB_ENV unless set). Targets
# that destroy or disrupt (lab-down, validate) refuse the implicit default and
# need LAB_ENV on the command line or in the environment.
LAB_ENV ?= full
PROFILE ?= lab
SCENARIO_ENV ?= $(LAB_ENV)
NAME ?=
PARAMS ?=
BUNDLE ?=
DOCTOR_ARGS ?=

.PHONY: help install images setup lint format typecheck test test-unit intent-validate generate doctor clean

help: ## List targets
	@echo "NetOps360 make targets:"
	@grep -E '^[a-zA-Z_-]+:.*## ' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*## "}; {printf "  %-18s %s\n", $$1, $$2}'
	@echo
	@echo "Variables: ENV=minimal|full|all (default all) for intent-validate/generate"
	@echo "           LAB_ENV=minimal|full for every live target (default full, the normally"
	@echo "             running lab); lab-down and validate require LAB_ENV explicitly"
	@echo "           PROFILE=lab (default) for plan/approve/worker/api/incident targets"
	@echo "           NAME=<scenario> PARAMS=\"k=v k=v\" SCENARIO_ENV=\$$LAB_ENV (scenario target)"
	@echo "           NODE=<switch> (lab-redeploy-node)"
	@echo "           BUNDLE=<evidence dir> (evidence-verify; default newest), UV=$(UV)"
	@echo "Disruptive targets: validate (shuts uplinks, always restores: bypass test),"
	@echo "           scenario (refuses unless NETOPS360_ALLOW_FAULTS=1 is set)"

install: ## ONE COMMAND: toolchain + env + SONiC image + checks (INSTALL_ARGS=--lab | --with-vm)
	scripts/install.sh $(INSTALL_ARGS)

images: ## Download (wget), verify SHA-256 and load the SONiC image(s) (IMAGE_ARGS=--vm)
	scripts/fetch-sonic-images.sh $(IMAGE_ARGS)

setup: ## Create .venv from the lockfile (uv sync --locked)
	$(UV) sync --locked

lint: ## Ruff lint + format check
	$(RUN) ruff check src tests
	$(RUN) ruff format --check src tests

format: ## Apply Ruff formatting and safe fixes
	$(RUN) ruff check --fix src tests
	$(RUN) ruff format src tests

typecheck: ## mypy --strict on src
	$(RUN) mypy

test: ## Run all tests
	$(RUN) pytest

test-unit: ## Run unit tests only
	$(RUN) pytest -m unit

test-contract: ## Contract tests against captured real sonic-vs outputs (offline)
	$(RUN) pytest -m contract

# ------------------------------------------------------------------- lab (Slice B)
# These need docker + containerlab access (user in groups docker, clab_admins).

lab-up-minimal: ## Deploy the minimal lab and bootstrap it to intent (writes evidence)
	$(RUN) netops lab up --env minimal
	$(RUN) netops lab bootstrap --env minimal

lab-status: ## Show lab containers (LAB_ENV)
	$(RUN) netops lab status --env $(LAB_ENV)

lab-health: ## Read-only services + BGP health (LAB_ENV)
	$(RUN) netops lab health --env $(LAB_ENV)

# Destructive/disruptive targets must not act on the implicit default lab.
# Expanded with the recipe, so it also refuses under `make -n` (nothing runs).
require_explicit_lab_env = $(if $(filter command% environment%,$(origin LAB_ENV)),,$(error \
	make $@: set LAB_ENV=minimal|full explicitly (destructive/disruptive target)))

lab-down: ## Destroy this project's lab only (LAB_ENV, required explicitly)
	$(require_explicit_lab_env)
	$(RUN) netops lab down --env $(LAB_ENV)

lab-redeploy-node: ## DISRUPTIVE: recreate one SONiC switch NODE in LAB_ENV, bootstrap it, validate
	@test -n "$(NODE)" || { echo "usage: make lab-redeploy-node NODE=leaf3 [LAB_ENV=full]" >&2; exit 2; }
	$(RUN) netops lab redeploy-node --env $(LAB_ENV) --node $(NODE) --profile $(PROFILE) --i-understand-this-is-disruptive

lab-up-gnmi: ## Deploy full-gnmi (leaf3 = sonic-vm): lab up, SSH key bootstrap (new host key), bootstrap
	$(RUN) netops lab up --env full-gnmi
	$(RUN) netops ssh forget --env full-gnmi --device $(GNMI_DEVICE)
	$(RUN) netops ssh bootstrap --env full-gnmi --device $(GNMI_DEVICE) --wait-s 300
	$(RUN) netops lab bootstrap --env full-gnmi

lab-up: ## Deploy the FULL lab (2 spines, 3 leaves, 3 hosts) and bootstrap it to intent
	$(RUN) netops lab up --env full
	$(RUN) netops lab bootstrap --env full

validate: ## Live suite + evidence, then live pytest (LAB_ENV required). DISRUPTIVE but restoring: --with-faults
	$(require_explicit_lab_env)
	$(RUN) netops lab validate --env $(LAB_ENV) --with-faults
	NETOPS360_LAB_ENV=$(LAB_ENV) $(RUN) pytest -m requires_lab

scenario: ## Run fault scenario NAME with PARAMS on SCENARIO_ENV (needs NETOPS360_ALLOW_FAULTS=1)
	@test -n "$(NAME)" || { echo "usage: NETOPS360_ALLOW_FAULTS=1 make scenario NAME=uplink-failure PARAMS='leaf=leaf1 spine=spine1'" >&2; exit 2; }
	$(RUN) netops scenario run $(NAME) --env $(SCENARIO_ENV) $(foreach p,$(PARAMS),--param $(p))

scenario-list: ## List fault scenario definitions (scenarios/*.yml; read-only)
	$(RUN) netops scenario list

evidence-verify: ## Verify an evidence bundle's hashes (BUNDLE=..., default newest)
	$(RUN) netops evidence verify $(or $(BUNDLE),$(lastword $(sort $(wildcard artifacts/evidence/2*))))

intent-validate: ## Validate intent (ENV=minimal|full|all)
	$(RUN) netops intent validate --env $(ENV)

generate: ## Render artifacts/generated/<env>/ (ENV=minimal|full|all)
	$(RUN) netops generate --env $(ENV)

doctor: ## Read-only host checks (uv, python, docker, containerlab, RAM, disk, load)
	@python3 -I src/netops360/cli/doctor.py $(DOCTOR_ARGS)

clean: ## Remove .venv, caches and artifacts/generated/ only
	rm -rf .venv .mypy_cache .pytest_cache .ruff_cache artifacts/generated
	find src tests -type d -name __pycache__ -prune -exec rm -rf {} +

# --------------------------------------------------------------- future slices
define not_implemented
	@echo "make $@: not implemented yet ($(1))" >&2; exit 2
endef

.PHONY: test-contract lab-up-minimal lab-status lab-health lab-down validate evidence-verify \
	lab-up lab-redeploy-node scenario scenario-list test-integration test-failure plan snapshot validate-pre validate-post api-up \
	api-down worker-up worker-down ansible-check ansible-site telemetry-up telemetry-down telemetry-status demo perf

# ------------------------------------------------------------------ change pipeline (Slice D)
PLAN_ENV ?= $(LAB_ENV)
TARGET ?= all
PLAN ?=
SNAPSHOT ?=
LISTEN ?= 127.0.0.1:8000
ANSIBLE_INV = artifacts/generated/$(PLAN_ENV)/ansible/inventory.yml
ANSIBLE = ANSIBLE_CONFIG=ansible/ansible.cfg $(RUN) ansible-playbook -i $(ANSIBLE_INV)

test-integration: ## Live integration tests (needs the full lab; API+worker started by the tests)
	NETOPS360_LAB_ENV=$(PLAN_ENV) $(RUN) pytest -m integration
test-failure: ## Failure-mode tests (offline simulations + live drills when the lab is up)
	$(RUN) pytest -m failure
plan: ## Build an immutable ChangePlan (PLAN_ENV, TARGET=all|leaf1,...; reads only)
	$(RUN) netops plan --env $(PLAN_ENV) --target $(TARGET) --profile $(PROFILE)
snapshot: ## Read-only fabric snapshot for later change validation (PLAN_ENV)
	$(RUN) netops snapshot create --env $(PLAN_ENV) --profile $(PROFILE)
validate-pre: ## Before a change: snapshot + full non-disruptive suite (PLAN_ENV)
	$(RUN) netops snapshot create --env $(PLAN_ENV) --profile $(PROFILE)
	$(RUN) netops validate --suite full --env $(PLAN_ENV) --profile $(PROFILE)
validate-post: ## After a change: full suite + before/after comparison (SNAPSHOT=, PLAN=)
	$(RUN) netops validate --suite change --env $(PLAN_ENV) --profile $(PROFILE) $(if $(SNAPSHOT),--before $(SNAPSHOT)) $(if $(PLAN),--plan $(PLAN))
api-up: ## Start the API (LISTEN=127.0.0.1:8000; 172.31.250.1:8000 for Prometheus), PROFILE
	PROFILE=$(PROFILE) LISTEN=$(LISTEN) ENV=$(PLAN_ENV) scripts/netops-ctl.sh start api
api-down: ## Stop the API
	scripts/netops-ctl.sh stop api
worker-up: ## Start the change worker (the only process that writes to devices), PROFILE
	PROFILE=$(PROFILE) scripts/netops-ctl.sh start worker
worker-down: ## Stop the worker (finishes the current job first)
	scripts/netops-ctl.sh stop worker
ansible-check: ## Ansible: precheck + plan + canary in check mode (no writes)
	$(ANSIBLE) ansible/playbooks/precheck.yml
	$(ANSIBLE) ansible/playbooks/plan.yml --check
	$(ANSIBLE) ansible/playbooks/deploy_canary.yml --check --diff
ansible-site: ## Ansible: full pipeline (deploys only approved per-host plans via the worker)
	$(ANSIBLE) ansible/playbooks/site.yml
TELEMETRY_ENV ?= $(LAB_ENV)
telemetry-up: ## Monitoring stack (compose, 127.0.0.1-bound) + host polling exporter (TELEMETRY_ENV)
	$(RUN) netops telemetry init-env
	docker compose up -d --wait
	ENV=$(TELEMETRY_ENV) UV=$(UV) telemetry/exporter-ctl.sh start
telemetry-down: ## Stop exporter and monitoring stack (keeps volumes)
	telemetry/exporter-ctl.sh stop
	docker compose down
telemetry-status: ## Exporter + Prometheus/Alertmanager/Grafana health
	$(RUN) netops telemetry status
demo: ## Guided 25-item demo + evidence (non-disruptive; DEMO_DISRUPTIVE=1 NETOPS360_ALLOW_FAULTS=1 for live faults)
	UV=$(UV) PROFILE=$(PROFILE) scripts/demo.sh
PERF_SIZES ?= 5,50,500
PERF_ARGS ?=
perf: ## Perf/scale tests (simulated devices) + report under artifacts/evidence/perf/<ts> (PERF_SIZES, PERF_ARGS=--live)
	$(RUN) netops perf run --sizes $(PERF_SIZES) $(PERF_ARGS)

# --- Supply chain / CI (Slice H) ---
.PHONY: sbom audit workflow-lint telemetry-check ci-local
sbom: ## CycloneDX SBOM of runtime deps (reproducible)
	UV=$(UV) scripts/ci/sbom.sh
audit: ## pip-audit the frozen lock
	UV=$(UV) scripts/ci/pip-audit.sh
workflow-lint: ## actionlint + shellcheck + zizmor on .github/workflows
	UV=$(UV) scripts/ci/workflow-lint.sh
telemetry-check: ## promtool/amtool checks in the pinned images (needs docker)
	scripts/ci/telemetry-check.sh
ci-local: lint typecheck ## Offline equivalent of PR CI
	$(RUN) pytest -m "unit or contract or offline"
	$(RUN) netops intent validate --env all
	$(RUN) netops generate --env all --check
	$(MAKE) audit workflow-lint sbom

# --- gNMI (Slice F) ---
.PHONY: pki-init gnmi-capabilities gnmi-probe gnmi-tls gnmic-up gnmic-down gnmic-status
pki-init: ## Lab CA + gNMI client cert (secrets/pki, keys 0600)
	$(RUN) netops pki init && $(RUN) netops pki client --cn netops360-collector
gnmi-capabilities: ## gNMI Capabilities over mTLS (GNMI_ENV, GNMI_DEVICE)
	$(RUN) netops telemetry capabilities --env $(GNMI_ENV) --device $(GNMI_DEVICE)
gnmi-probe: ## Slice F gate on a sonic-vm target (DISRUPTIVE on target: port flap + gNMI restart)
	$(RUN) netops telemetry probe --env $(GNMI_ENV) --device $(GNMI_DEVICE) --allow-disruptive
gnmi-tls: ## Lab bootstrap: server cert + mutual-TLS/client-cert gNMI on GNMI_DEVICE (writes, restarts gNMI)
	$(RUN) netops pki server --name $(GNMI_DEVICE) --ip $(GNMI_IP)
	$(RUN) netops telemetry gnmi-tls --env $(GNMI_ENV) --device $(GNMI_DEVICE) --i-understand-this-writes
gnmic-up: ## gNMI collector (gnmic host process) -> Prometheus scrape on 172.31.250.1:9273 (GNMI_ENV)
	ENV=$(GNMI_ENV) telemetry/gnmic-ctl.sh start
gnmic-down: ## Stop the gnmic collector
	telemetry/gnmic-ctl.sh stop
gnmic-status: ## gnmic collector process + metrics endpoint
	telemetry/gnmic-ctl.sh status
GNMI_ENV ?= full-gnmi
GNMI_DEVICE ?= leaf3
GNMI_IP ?= 172.30.100.23

# --- Incidents / remediation (Slice G) ---
.PHONY: incidents remediation-plan drill-config-drift test-incidents-live alertmanager-token
incidents: ## List incidents (PROFILE)
	$(RUN) netops incidents list --profile $(PROFILE)
remediation-plan: ## Propose a remediation plan: INCIDENT=<id>
	$(RUN) netops remediation plan $(INCIDENT) --profile $(PROFILE)
drill-config-drift: ## Slice G hand-off drill (needs API+worker; NETOPS360_ALLOW_FAULTS=1; disruptive)
	NETOPS360_PROFILE=$(PROFILE) $(RUN) netops scenario run config-drift-port --env $(LAB_ENV) --param leaf=leaf1 --param spine=spine1
test-incidents-live: ## Live Slice G end-to-end tests (disruptive)
	NETOPS360_LAB_ENV=full $(RUN) pytest -m integration tests/integration/test_live_incidents.py
alertmanager-token: ## (Re)create the alert-ingest token in place (git-ignored)
	$(RUN) netops api token create --identity alertmanager --roles alert-ingest --out-file telemetry/secrets/alertmanager_webhook_token
