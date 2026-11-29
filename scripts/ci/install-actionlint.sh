#!/usr/bin/env bash
# Download the pinned actionlint release binary and verify it against the
# release's checksums file before use. Linux amd64 only (CI + lab host).
#
# Usage: scripts/ci/install-actionlint.sh [dest_dir]   (default tmp/tools)
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=scripts/ci/tool-versions.sh
source "$here/tool-versions.sh"
dest=${1:-tmp/tools}
v=$ACTIONLINT_VERSION
tarball="actionlint_${v}_linux_amd64.tar.gz"
base="https://github.com/rhysd/actionlint/releases/download/v${v}"

mkdir -p "$dest"
dest=$(cd "$dest" && pwd)
if [[ -x "$dest/actionlint" ]] && "$dest/actionlint" -version | head -1 | grep -qx "$v"; then
    echo "actionlint $v already at $dest/actionlint"
    exit 0
fi
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
curl -fsSL --proto '=https' -o "$work/$tarball" "$base/$tarball"
curl -fsSL --proto '=https' -o "$work/checksums.txt" "$base/actionlint_${v}_checksums.txt"
expected=$(awk -v f="$tarball" '$2 == f {print $1}' "$work/checksums.txt")
[[ "$expected" =~ ^[0-9a-f]{64}$ ]] || { echo "no checksum for $tarball" >&2; exit 1; }
echo "$expected  $work/$tarball" | sha256sum --check --strict -
tar -xzf "$work/$tarball" -C "$work" actionlint
install -m 0755 "$work/actionlint" "$dest/actionlint"
"$dest/actionlint" -version | head -1
