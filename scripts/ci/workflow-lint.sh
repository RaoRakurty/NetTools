#!/usr/bin/env bash
# Lint GitHub Actions workflows and CI scripts:
#   actionlint (checksum-verified release binary) with shellcheck on run: blocks,
#   ShellCheck over scripts/ci/*.sh, and zizmor (Actions security audits; offline,
#   no GitHub token; auditor persona so even pedantic findings must be fixed or
#   explicitly ignored inline with a justification).
#
# Usage: scripts/ci/workflow-lint.sh
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=scripts/ci/tool-versions.sh
source "$here/tool-versions.sh"
UV=${UV:-$(command -v uv || echo "$HOME/.local/bin/uv")}

"$here/install-actionlint.sh" tmp/tools
sc=$("$UV" tool run --quiet --from "shellcheck-py==${SHELLCHECK_PY_VERSION}" \
    python -c 'import shutil; print(shutil.which("shellcheck") or "")')
[[ -x "$sc" ]] || { echo "shellcheck not found via shellcheck-py" >&2; exit 1; }

tmp/tools/actionlint -shellcheck "$sc"
echo "actionlint: OK"
"$sc" -x scripts/ci/*.sh
echo "shellcheck scripts/ci: OK"
"$UV" tool run "zizmor@${ZIZMOR_VERSION}" --offline --persona auditor \
    .github/workflows .github/dependabot.yml
