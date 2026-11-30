#!/usr/bin/env bash
# NetOps360 one-command install (docs/getting_started.md).
#
#   scripts/install.sh               # toolchain + Python env + sonic-vs image + checks
#   scripts/install.sh --lab         # ...then deploy the full fabric, validate it, start monitoring
#   scripts/install.sh --with-vm     # also the sonic-vm image (vrnetlab build) for full-gnmi
#   scripts/install.sh --with-vm --lab   # deploy full-gnmi (leaf3 = sonic-vm, gNMI mTLS) instead
#
# Needs (checked, never installed with sudo by this script): Linux x86_64, Docker
# with your user in the docker group, Containerlab >= 0.83, wget, git, make, python3.
# Internet access with wget to: astral.sh / github.com (uv, if missing),
# sonic-build.azurewebsites.net + Azure blob storage (SONiC images), Docker Hub
# (alpine, Prometheus/Grafana images), github.com/srl-labs/vrnetlab (--with-vm).
set -euo pipefail

UV_VERSION="0.13.10"
CLAB_MIN="0.83.0"
lab=0 with_vm=0 accept_unpinned=()
for a in "$@"; do
    case "$a" in
        --lab) lab=1 ;;
        --with-vm) with_vm=1 ;;
        --accept-unpinned) accept_unpinned=(--accept-unpinned) ;;
        -h | --help) sed -n '2,14p' "$0"; exit 0 ;;
        *) echo "unknown option: $a (see --help)" >&2; exit 2 ;;
    esac
done

cd "$(dirname "${BASH_SOURCE[0]}")/.."
say() { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
die() { printf '\n\033[1;31minstall: %s\033[0m\n' "$*" >&2; exit 1; }
missing=()

say "1/6 checking the host"
[[ "$(uname -s)/$(uname -m)" == "Linux/x86_64" ]] || die "Linux x86_64 required (found $(uname -s)/$(uname -m))"
for tool in wget git make python3 sha256sum; do command -v "$tool" >/dev/null || missing+=("$tool"); done
if ! command -v docker >/dev/null; then
    missing+=("docker")
elif ! docker info >/dev/null 2>&1; then
    die "Docker is installed but $(id -un) cannot use it. Run: sudo usermod -aG docker $(id -un)  (then log out and back in)"
fi
if ! command -v containerlab >/dev/null; then
    missing+=("containerlab")
else
    v=$(containerlab version 2>/dev/null | sed -n 's/^ *version: *//p' | head -1)
    [[ "$(printf '%s\n%s\n' "$CLAB_MIN" "${v:-0}" | sort -V | head -1)" == "$CLAB_MIN" ]] \
        || die "Containerlab ${v:-unknown} found; >= $CLAB_MIN required (see docs/getting_started.md)"
fi
if [[ ${#missing[@]} -gt 0 ]]; then
    die "missing: ${missing[*]}
  Install them first (needs sudo; docs/getting_started.md step 1), e.g. on Ubuntu/Debian:
    sudo apt-get install -y wget git make python3
    wget -qO- https://get.docker.com | sudo sh && sudo usermod -aG docker \$USER
    wget -qO- https://get.containerlab.dev | sudo bash
  On an EVE-NG host read adr/0002 first (Docker's iptables FORWARD policy)."
fi
echo "host ok: $(docker --version | cut -d, -f1), containerlab $v"

say "2/6 uv (Python toolchain, user-local, no sudo)"
UV=$(command -v uv || true)
[[ -n "$UV" ]] || UV="$HOME/.local/bin/uv"
if [[ ! -x "$UV" ]]; then
    wget -qO- "https://astral.sh/uv/${UV_VERSION}/install.sh" | env UV_NO_MODIFY_PATH=1 sh \
        || die "uv install failed: is astral.sh / github.com reachable?"
    UV="$HOME/.local/bin/uv"
fi
echo "uv: $("$UV" --version)"
PATH="$(dirname "$UV"):$PATH"
export PATH

say "3/6 Python environment from the lockfile"
make setup UV="$UV"

say "4/6 SONiC images (download, SHA-256 check, docker load)"
vm_args=()
[[ $with_vm -eq 1 ]] && vm_args=(--vm)
scripts/fetch-sonic-images.sh "${vm_args[@]}" "${accept_unpinned[@]}"

say "5/6 offline checks (intent, generated artifacts, host resources)"
make intent-validate UV="$UV"
"$UV" run --locked netops generate --env all --check
make doctor || echo "(doctor reported warnings above; review before deploying)"

env_name=full
[[ $with_vm -eq 1 ]] && env_name=full-gnmi
if [[ $with_vm -eq 1 ]]; then
    # Lab-only secrets for the sonic-vm node (never committed; secrets/ is gitignored).
    mkdir -p secrets && chmod 700 secrets
    if [[ ! -f secrets/sonic_vm_credentials ]]; then
        # vrnetlab/containerlab sonic-vm defaults (public: containerlab.dev sonic-vm kind).
        "$UV" run --locked python -c 'from pathlib import Path; from netops360.transports.ssh import write_credentials_file as w; w(Path("secrets/sonic_vm_credentials"), "admin", "admin")'
        echo "created secrets/sonic_vm_credentials (0600, lab default login)"
    fi
    [[ -d secrets/pki ]] || make pki-init UV="$UV"
fi

if [[ $lab -eq 0 ]]; then
    say "6/6 installed. Next:"
    if [[ $with_vm -eq 1 ]]; then
        echo "  make lab-up-gnmi && make gnmi-tls          # deploy full-gnmi (leaf3 = sonic-vm)"
    else
        echo "  make lab-up                                # deploy + bootstrap the full fabric"
    fi
    echo "  make lab-health LAB_ENV=$env_name && make telemetry-up LAB_ENV=$env_name"
    if [[ $with_vm -eq 1 ]]; then echo "  (or re-run: scripts/install.sh --with-vm --lab)"; else echo "  (or re-run: scripts/install.sh --lab)"; fi
    exit 0
fi

say "6/6 deploying the $env_name fabric, validating, starting monitoring"
uptime
if [[ $with_vm -eq 1 ]]; then
    make lab-up-gnmi UV="$UV"
    make gnmi-tls UV="$UV"
else
    make lab-up UV="$UV"
fi
"$UV" run --locked netops lab validate --env "$env_name" --no-bypass
make telemetry-up LAB_ENV="$env_name" UV="$UV"

cat <<EOF

NetOps360 is up ($env_name).
  Grafana:    http://127.0.0.1:3000   user admin, password: grep GRAFANA_ADMIN_PASSWORD .env
  Prometheus: http://127.0.0.1:9090
  From another machine: ssh -L 3000:127.0.0.1:3000 -L 9090:127.0.0.1:9090 $(id -un)@<this-host>
  Status:     make lab-health LAB_ENV=$env_name     Tear down: make lab-down LAB_ENV=$env_name
EOF
