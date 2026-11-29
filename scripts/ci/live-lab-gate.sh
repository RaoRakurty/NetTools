#!/usr/bin/env bash
# Trust gate for the live-lab workflow (runs on the self-hosted lab runner BEFORE
# any project code). Inputs come from the environment, never from ${{ }}
# interpolation into the script text:
#   INPUT_SHA     exact 40-hex commit the operator approved
#   INPUT_TARGET  lab environment; allowlist: minimal | full
#   GITHUB_SHA    commit the workflow run was dispatched at (set by Actions)
# After checkout, the caller re-runs this with --verify-checkout to confirm HEAD.
set -euo pipefail
: "${INPUT_SHA:?}" "${INPUT_TARGET:?}" "${GITHUB_SHA:?}"

[[ "$INPUT_SHA" =~ ^[0-9a-f]{40}$ ]] || { echo "::error::sha must be a full 40-hex commit SHA" >&2; exit 1; }
case "$INPUT_TARGET" in
    minimal | full) ;;
    *) echo "::error::target '$INPUT_TARGET' not in allowlist (minimal|full)" >&2; exit 1 ;;
esac
if [[ "$INPUT_SHA" != "$GITHUB_SHA" ]]; then
    echo "::error::input sha $INPUT_SHA != dispatched commit $GITHUB_SHA (dispatch the workflow at that exact commit)" >&2
    exit 1
fi
if [[ "${1:-}" == "--verify-checkout" ]]; then
    head=$(git rev-parse HEAD)
    [[ "$head" == "$INPUT_SHA" ]] || { echo "::error::checked-out HEAD $head != $INPUT_SHA" >&2; exit 1; }
    [[ -z "$(git status --porcelain --untracked-files=no)" ]] || { echo "::error::checkout is dirty" >&2; exit 1; }
fi
echo "gate OK: sha=$INPUT_SHA target=$INPUT_TARGET"
