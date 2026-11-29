#!/usr/bin/env bash
# Audit every locked Python dependency (runtime + dev groups) against the PyPI/OSV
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
"$UV" tool run "pip-audit@${PIP_AUDIT_VERSION}" --strict --disable-pip --require-hashes \
    --progress-spinner off -r "$work/requirements-all.txt" "$@"
