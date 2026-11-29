# NetOps360 -- make targets are the project interface (see CLAUDE.md).
# Targets marked "(not yet implemented -- Slice X)" print that and exit 2.

SHELL := /bin/bash
.DEFAULT_GOAL := help

UV ?= $(shell command -v uv 2>/dev/null || echo $(HOME)/.local/bin/uv)
RUN := $(UV) run --locked
ENV ?= all
LAB_ENV ?= minimal
SCENARIO_ENV ?= full
NAME ?=
PARAMS ?=
BUNDLE ?=
DOCTOR_ARGS ?=

.PHONY: help setup lint format typecheck test test-unit intent-validate generate doctor clean

help: ## List targets
	@echo "NetOps360 make targets:"
	@grep -E '^[a-zA-Z_-]+:.*## ' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*## "}; {printf "  %-18s %s\n", $$1, $$2}'
	@echo
	@echo "Variables: ENV=minimal|full|all (default all)"
	@echo "           LAB_ENV=minimal|full for lab-status/lab-health/lab-down/validate (default"
	@echo "             minimal, the cheaper lab; use LAB_ENV=full for the Slice C fabric)"
	@echo "           NAME=<scenario> PARAMS=\"k=v k=v\" SCENARIO_ENV=full (scenario target)"
	@echo "           BUNDLE=<evidence dir> (evidence-verify; default newest), UV=$(UV)"
	@echo "Disruptive targets: validate (shuts uplinks, always restores: bypass test),"
	@echo "           scenario (refuses unless NETOPS360_ALLOW_FAULTS=1 is set)"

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

lab-down: ## Destroy this project's lab only (LAB_ENV)
	$(RUN) netops lab down --env $(LAB_ENV)

lab-up: ## Deploy the FULL lab (2 spines, 3 leaves, 3 hosts) and bootstrap it to intent
	$(RUN) netops lab up --env full
	$(RUN) netops lab bootstrap --env full

validate: ## Live suite + evidence, then live pytest (LAB_ENV). DISRUPTIVE but restoring: --with-faults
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
	lab-up scenario scenario-list test-integration test-failure plan snapshot validate-pre validate-post api-up \
	worker-up telemetry-up telemetry-down telemetry-status demo

test-integration: ## (not yet implemented -- Slice D)
	$(call not_implemented,Slice D)
test-failure: ## (not yet implemented -- Slice D)
	$(call not_implemented,Slice D)
plan: ## (not yet implemented -- Slice D)
	$(call not_implemented,Slice D)
snapshot: ## (not yet implemented -- Slice D)
	$(call not_implemented,Slice D)
validate-pre: ## (not yet implemented -- Slice D)
	$(call not_implemented,Slice D)
validate-post: ## (not yet implemented -- Slice D)
	$(call not_implemented,Slice D)
api-up: ## (not yet implemented -- Slice D)
	$(call not_implemented,Slice D)
worker-up: ## (not yet implemented -- Slice G)
	$(call not_implemented,Slice G)
TELEMETRY_ENV ?= full
telemetry-up: ## Monitoring stack (compose, 127.0.0.1-bound) + host polling exporter (TELEMETRY_ENV)
	$(RUN) netops telemetry init-env
	docker compose up -d --wait
	ENV=$(TELEMETRY_ENV) UV=$(UV) telemetry/exporter-ctl.sh start
telemetry-down: ## Stop exporter and monitoring stack (keeps volumes)
	telemetry/exporter-ctl.sh stop
	docker compose down
telemetry-status: ## Exporter + Prometheus/Alertmanager/Grafana health
	$(RUN) netops telemetry status
demo: ## (not yet implemented -- Slice H)
	$(call not_implemented,Slice H)
