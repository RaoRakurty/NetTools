# shellcheck shell=bash
# Pinned versions of the Python CLI tools CI runs through `uv tool run` (uvx).
# Single place to bump them; sourced by the other scripts in scripts/ci/.
# Note: uvx pins the tool itself, not its transitive dependencies (no lockfile);
# accepted residual risk for CI-only tooling (threat model T6).
export PIP_AUDIT_VERSION="2.10.1"
export CYCLONEDX_BOM_VERSION="9.0.0"
export ZIZMOR_VERSION="1.33.1"
export ACTIONLINT_VERSION="1.7.12"
export SHELLCHECK_PY_VERSION="0.11.0.1"
