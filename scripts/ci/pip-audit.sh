#!/usr/bin/env bash
# Audit every locked Python dependency (runtime + all groups) against the PyPI/OSV
# advisory databases. Uses the frozen uv.lock export with hashes, so pip-audit
# neither resolves nor installs anything (--disable-pip --require-hashes).
#
# Usage: scripts/ci/pip-audit.sh [extra pip-audit args...]
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=scripts/ci/tool-versions.sh
source "$here/tool-versions.sh"
UV=${UV:-$(command -v uv || echo "$HOME/.local/bin/uv")}

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
"$UV" export --frozen --all-groups --no-emit-project --format requirements.txt \
    --output-file "$work/requirements-all.txt" --quiet
# pip-audit itself comes from the hash-locked `audit` dependency group (threat model
# T36/F18): exported with hashes and installed into a throwaway venv with
# --require-hashes, so neither the tool nor its transitive deps float.
"$UV" export --frozen --only-group audit --no-emit-project --format requirements.txt \
    --output-file "$work/requirements-audit.txt" --quiet
"$UV" venv --quiet --python 3.12 "$work/venv"
"$UV" pip install --quiet --python "$work/venv/bin/python" --require-hashes --no-deps \
    -r "$work/requirements-audit.txt"
installed=$("$work/venv/bin/pip-audit" --version | awk '{print $2}')
[[ "$installed" == "$PIP_AUDIT_VERSION" ]] \
    || { echo "pip-audit $installed in uv.lock != PIP_AUDIT_VERSION $PIP_AUDIT_VERSION" >&2; exit 1; }
"$work/venv/bin/pip-audit" --strict --disable-pip --require-hashes \
    --progress-spinner off -r "$work/requirements-all.txt" "$@"
