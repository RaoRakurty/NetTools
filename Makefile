# NetOps360 -- make targets are the project interface (see CLAUDE.md).
# Targets marked "(not yet implemented -- Slice X)" print that and exit 2.

SHELL := /bin/bash
.DEFAULT_GOAL := help

UV ?= $(shell command -v uv 2>/dev/null || echo $(HOME)/.local/bin/uv)
RUN := $(UV) run --locked
ENV ?= all
LAB_ENV ?= minimal
BUNDLE ?=
DOCTOR_ARGS ?=

.PHONY: help setup lint format typecheck test test-unit intent-validate generate doctor clean

help: ## List targets
	@echo "NetOps360 make targets:"
	@grep -E '^[a-zA-Z_-]+:.*## ' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*## "}; {printf "  %-18s %s\n", $$1, $$2}'
	@echo
	@echo "Variables: ENV=minimal|full|all (default all), LAB_ENV=minimal (lab targets),"
	@echo "           BUNDLE=<evidence dir> (evidence-verify; default newest), UV=$(UV)"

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

validate: ## Live validation suite + evidence bundle, then live pytest (LAB_ENV)
	$(RUN) netops lab validate --env $(LAB_ENV)
	NETOPS360_LAB_ENV=$(LAB_ENV) $(RUN) pytest -m requires_lab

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
	lab-up test-integration test-failure plan snapshot validate-pre validate-post api-up \
	worker-up telemetry-up telemetry-down telemetry-status demo

lab-up: ## (not yet implemented -- Slice C)
	$(call not_implemented,Slice C)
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
telemetry-up: ## (not yet implemented -- Slice E)
	$(call not_implemented,Slice E)
telemetry-down: ## (not yet implemented -- Slice E)
	$(call not_implemented,Slice E)
telemetry-status: ## (not yet implemented -- Slice E)
	$(call not_implemented,Slice E)
demo: ## (not yet implemented -- Slice H)
	$(call not_implemented,Slice H)
