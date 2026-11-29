#!/usr/bin/env bash
# Collect the evidence bundles written during this run (directories under
# artifacts/evidence/ newer than the start marker), verify each bundle's hashes
# with `netops evidence verify`, and stage them in one directory for upload.
#
# Usage: scripts/ci/collect-evidence.sh <start-marker-file> <out-dir>
set -euo pipefail
marker=${1:?start marker file}
out=${2:?output dir}
UV=${UV:-$(command -v uv || echo "$HOME/.local/bin/uv")}

mkdir -p "$out"
mapfile -t bundles < <(find artifacts/evidence -mindepth 1 -maxdepth 1 -type d -newer "$marker" | sort)
if [[ ${#bundles[@]} -eq 0 ]]; then
    echo "::error::no evidence bundle was written during this run" >&2
    exit 1
fi
rc=0
for b in "${bundles[@]}"; do
    # Copy even a failing bundle: it is the forensic record of the run.
    cp -a "$b" "$out/"
    if ! "$UV" run --locked netops evidence verify "$b"; then
        echo "::error::evidence bundle failed verification: $b" >&2
        rc=1
    fi
done
exit "$rc"
