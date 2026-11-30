#!/usr/bin/env bash
# Download, verify and load the SONiC images NetOps360 runs on (ADR-0006).
#
#   scripts/fetch-sonic-images.sh            # sonic-vs  -> docker-sonic-vs:202511  (~210 MB)
#   scripts/fetch-sonic-images.sh --vm       # also sonic-vm (vrnetlab) for full-gnmi (~2.1 GB + build)
#   scripts/fetch-sonic-images.sh --from-dir DIR   # use files already downloaded into DIR
#
# Sources (must be reachable with wget from this host):
#   sonic-build.azurewebsites.net -> *.blob.core.windows.net / dev.azure.com (302 redirects)
#   github.com/srl-labs/vrnetlab (only with --vm)
#
# The tested build is 202511 / Azure build 1290417. The upstream URL serves the
# LATEST successful 202511 build, so once upstream moves on the SHA-256 will not
# match: the script then stops (fail closed). Re-run with --accept-unpinned to use
# the newer build anyway (untested; the hash is printed so you can record it).
set -euo pipefail

BRANCH="202511"
BUILD="1290417"
VS_SHA256="2534c8731ff397e355af7e0e971779c7066e0b80f938f6c60a9d9f59780dec4f"
VS_IMAGE_ID="sha256:917ac32e2840184dfcd05c2acdd90df0003ad84db4481ffd1eba27d81f5e04ee"
VS_TAG="docker-sonic-vs:${BRANCH}"
VM_SHA256="7245af32470b915e088e11b9406c06d53bc1c8e1441275ac134a55d4e0d88ea5"
VM_TAG="vrnetlab/sonic_sonic-vs:${BRANCH}-${BUILD}"
VRNETLAB_REPO="https://github.com/srl-labs/vrnetlab.git"
VRNETLAB_COMMIT="a1317788cc9b43e2bce69bf61f800f190584e971"
ARTIFACTS="https://sonic-build.azurewebsites.net/api/sonic/artifacts?branchName=${BRANCH}&platform=vs"
VS_URL="${SONIC_VS_URL:-${ARTIFACTS}&target=target/docker-sonic-vs.gz}"
VM_URL="${SONIC_VM_URL:-${ARTIFACTS}&target=target/sonic-vs.img.gz}"
CACHE="${NETOPS360_IMAGE_DIR:-$HOME/netops360-images/sonic-${BRANCH}-${BUILD}}"

want_vm=0 accept_unpinned=0 from_dir=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --vm) want_vm=1 ;;
        --accept-unpinned) accept_unpinned=1 ;;
        --from-dir) from_dir="${2:?--from-dir needs a directory}"; shift ;;
        -h | --help) sed -n '2,16p' "$0"; exit 0 ;;
        *) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
    esac
    shift
done

say() { printf '\033[1m==> %s\033[0m\n' "$*"; }
die() { echo "fetch-sonic-images: $*" >&2; exit 1; }

for tool in docker sha256sum; do command -v "$tool" >/dev/null || die "$tool not found"; done
docker info >/dev/null 2>&1 || die "no access to Docker (is your user in the docker group? log out/in after adding it)"
mkdir -p "$CACHE"

# fetch NAME URL SHA256 -> verified file path on stdout
fetch() {
    local name=$1 url=$2 sha=$3 dst="$CACHE/$1"
    if [[ -n "$from_dir" ]]; then
        [[ -f "$from_dir/$name" ]] || die "$from_dir/$name not found"
        dst="$from_dir/$name"
    elif [[ ! -f "$dst" ]]; then
        command -v wget >/dev/null || die "wget not found (apt install wget)"
        say "downloading $name from the SONiC build server (wget; the source must be reachable)" >&2
        wget --https-only --tries=3 --timeout=60 --progress=dot:giga -O "$dst.part" "$url" >&2 \
            || { rm -f "$dst.part"; die "download failed: is sonic-build.azurewebsites.net reachable?"; }
        mv "$dst.part" "$dst"
    fi
    local got
    got=$(sha256sum "$dst" | cut -d' ' -f1)
    if [[ "$got" != "$sha" ]]; then
        if [[ $accept_unpinned -eq 1 ]]; then
            echo "WARNING: $name sha256 $got != tested $sha (newer upstream build; UNTESTED)" >&2
        else
            die "$name sha256 $got does not match the tested build $BUILD ($sha).
  Upstream probably published a newer $BRANCH build. Either re-run with
  --accept-unpinned (untested build), or place the tested file in --from-dir."
        fi
    else
        echo "verified $name (sha256 matches build $BUILD)" >&2
    fi
    echo "$dst"
}

# --- sonic-vs (default environment: full, minimal) ---------------------------------
if [[ "$(docker image inspect -f '{{.Id}}' "$VS_TAG" 2>/dev/null)" == "$VS_IMAGE_ID" ]]; then
    say "$VS_TAG already loaded (tested image id) - skipping"
else
    f=$(fetch docker-sonic-vs.gz "$VS_URL" "$VS_SHA256")
    say "docker load $f"
    loaded=$(docker load -i "$f" | sed -n 's/^Loaded image: //p' | tail -1)
    [[ -n "$loaded" ]] || die "docker load did not report an image"
    docker tag "$loaded" "$VS_TAG"
    id=$(docker image inspect -f '{{.Id}}' "$VS_TAG")
    [[ "$id" == "$VS_IMAGE_ID" ]] && say "$VS_TAG = $id (tested image)" \
        || echo "NOTE: $VS_TAG = $id (not the tested image id $VS_IMAGE_ID)"
fi

# --- sonic-vm (only for the full-gnmi environment) ---------------------------------
if [[ $want_vm -eq 1 ]]; then
    if docker image inspect "$VM_TAG" >/dev/null 2>&1; then
        say "$VM_TAG already present - skipping the VM build"
    else
        for tool in git make gunzip; do command -v "$tool" >/dev/null || die "$tool not found (needed for --vm)"; done
        f=$(fetch sonic-vs.img.gz "$VM_URL" "$VM_SHA256")
        src="$CACHE/vrnetlab"
        if [[ ! -d "$src/.git" ]]; then
            say "cloning vrnetlab (pinned commit ${VRNETLAB_COMMIT:0:8})"
            git clone --quiet "$VRNETLAB_REPO" "$src"
        fi
        git -C "$src" fetch --quiet origin "$VRNETLAB_COMMIT" 2>/dev/null || true
        git -C "$src" checkout --quiet "$VRNETLAB_COMMIT"
        qcow="$src/sonic/sonic-vs-${BRANCH}-${BUILD}.qcow2"
        if [[ ! -f "$qcow" ]]; then
            say "unpacking the VM disk image"
            gunzip -c "$f" >"$qcow.part" && mv "$qcow.part" "$qcow"
        fi
        say "building $VM_TAG with vrnetlab (a few minutes)"
        make -C "$src/sonic" >/dev/null
        docker image inspect "$VM_TAG" >/dev/null 2>&1 \
            || die "vrnetlab build finished but $VM_TAG is missing (see: docker images | grep sonic)"
        say "$VM_TAG built (its local image id differs from the one recorded in intent; that is expected)"
    fi
fi
say "images ready"
