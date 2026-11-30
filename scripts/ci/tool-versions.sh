# shellcheck shell=bash
# Pinned versions of the CI tools. Single place to bump them; sourced by the other
# scripts in scripts/ci/. PIP_AUDIT_VERSION must match the hash-locked `audit` group
# in uv.lock (pip-audit.sh checks it). The others run through `uv tool run` (uvx),
# which pins the tool but not its transitive deps: accepted residual risk (T6).
export PIP_AUDIT_VERSION="2.10.1"
export CYCLONEDX_BOM_VERSION="9.0.0"
export ZIZMOR_VERSION="1.33.1"
export ACTIONLINT_VERSION="1.7.12"
export SHELLCHECK_PY_VERSION="0.11.0.1"
