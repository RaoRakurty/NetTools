#!/usr/bin/env bash
# CycloneDX SBOM (JSON, spec 1.6) of the netops360 *runtime* Python dependencies,
# built from the frozen uv.lock (no resolution, no install). Reproducible: no
# timestamp/serial unless SOURCE_DATE_EPOCH is set.
#
# Usage: scripts/ci/sbom.sh [output.cdx.json]   (default artifacts/sbom/netops360-python.cdx.json)
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=scripts/ci/tool-versions.sh
source "$here/tool-versions.sh"
UV=${UV:-$(command -v uv || echo "$HOME/.local/bin/uv")}
out=${1:-artifacts/sbom/netops360-python.cdx.json}

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
"$UV" export --frozen --no-dev --no-emit-project --format requirements.txt \
    --output-file "$work/requirements-runtime.txt" --quiet
mkdir -p "$(dirname "$out")"
"$UV" tool run --from "cyclonedx-bom==${CYCLONEDX_BOM_VERSION}" cyclonedx-py requirements \
    --pyproject pyproject.toml --mc-type application --spec-version 1.6 \
    --output-reproducible --output-format JSON --output-file "$out" \
    "$work/requirements-runtime.txt"
echo "SBOM written: $out ($(grep -c '"bom-ref"' "$out") bom-refs)"
