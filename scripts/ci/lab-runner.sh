#!/usr/bin/env bash
# On-demand, single-job (ephemeral) GitHub Actions runner for live-lab.yml.
#
# Design (ADR-0014 addendum, threat model T9/T24):
#   * Pinned runner version, verified against a pinned SHA-256 before extraction.
#   * Ephemeral: registers, takes exactly ONE job, deregisters. Nothing listens
#     between runs. Each run gets a fresh copy of the runner in its own directory.
#   * The registration token is fetched with `gh` (owner's login), passed to the
#     runner via the environment (never argv), and is short-lived (1 h).
#   * The runner runs as the invoking user (docker + clab_admins: root-equivalent
#     on this host; accepted by the owner for this lab, see the threat model).
#   * Host-side secrets stay on the host: the job links NETOPS360_LAB_SECRETS_DIR
#     (set in the runner's .env, written here) into its checkout as secrets/.
#
# Usage:
#   scripts/ci/lab-runner.sh install    # download + verify the pinned runner
#   scripts/ci/lab-runner.sh run-once   # register, run one job, deregister
#   scripts/ci/lab-runner.sh status     # runners registered on the repo
#   scripts/ci/lab-runner.sh clean      # remove stale run dirs (deregistered runners only)
set -euo pipefail

RUNNER_VERSION="2.338.2"
RUNNER_SHA256="baebf204307bac6193480852732f0aba2ae97b6c5597c244f4d5558390147c40"
REPO="${NETOPS360_GH_REPO:-RaoRakurty/NetTools}"
RUNNER_HOME="${NETOPS360_RUNNER_HOME:-$HOME/.local/share/netops360-runner}"
SECRETS_DIR="${NETOPS360_LAB_SECRETS_DIR:-}"
LABEL="netops360-lab"
TARBALL="actions-runner-linux-x64-${RUNNER_VERSION}.tar.gz"
DIST="$RUNNER_HOME/dist/$TARBALL"
# Global, not local: the EXIT trap runs after cmd_run_once has returned.
RUN_DIR=""

die() { echo "lab-runner: $*" >&2; exit 1; }

cmd_install() {
    mkdir -p "$RUNNER_HOME/dist"
    chmod 700 "$RUNNER_HOME"
    if [[ ! -f "$DIST" ]]; then
        curl -fsSL --proto '=https' --tlsv1.2 -o "$DIST.part" \
            "https://github.com/actions/runner/releases/download/v${RUNNER_VERSION}/${TARBALL}"
        mv "$DIST.part" "$DIST"
    fi
    echo "${RUNNER_SHA256}  ${DIST}" | sha256sum --check --strict --quiet \
        || { mv "$DIST" "$DIST.rejected"; die "checksum mismatch: $DIST rejected"; }
    echo "runner v${RUNNER_VERSION} verified: $DIST"
}

preflight() {
    command -v gh >/dev/null || die "gh CLI not found"
    gh auth status >/dev/null 2>&1 || die "gh is not logged in (run: gh auth login)"
    docker info >/dev/null 2>&1 || die "no docker access for $(id -un) (needs the docker group)"
    [[ -x "$HOME/.local/bin/uv" ]] || command -v uv >/dev/null || die "uv not found"
    [[ -n "$SECRETS_DIR" ]] || die "set NETOPS360_LAB_SECRETS_DIR to the host's lab secrets directory"
    [[ "$SECRETS_DIR" == /* && -d "$SECRETS_DIR" && -O "$SECRETS_DIR" ]] \
        || die "NETOPS360_LAB_SECRETS_DIR must be an absolute directory owned by $(id -un)"
    [[ "$(stat -c %a "$SECRETS_DIR")" == 700 ]] || die "$SECRETS_DIR must be mode 700"
    echo "${RUNNER_SHA256}  ${DIST}" | sha256sum --check --strict --quiet 2>/dev/null \
        || die "runner not installed or checksum mismatch (run: $0 install)"
}

cmd_run_once() {
    preflight
    RUN_DIR=$(mktemp -d "$RUNNER_HOME/run-XXXXXXXX")
    # Only ever remove the directory this invocation created.
    cleanup() {
        if [[ -f "$RUN_DIR/.runner" ]]; then
            ACTIONS_RUNNER_INPUT_TOKEN=$(gh api -X POST "repos/$REPO/actions/runners/remove-token" -q .token) \
                "$RUN_DIR/config.sh" remove >/dev/null 2>&1 || true
        fi
        case "$RUN_DIR" in "$RUNNER_HOME"/run-*) rm -rf -- "$RUN_DIR" ;; esac
    }
    trap cleanup EXIT
    # Signals (terminal closed, Ctrl-C, kill) exit through the EXIT trap too.
    trap 'exit 129' HUP
    trap 'exit 130' INT
    trap 'exit 143' TERM
    tar -xzf "$DIST" -C "$RUN_DIR"
    # Job environment: uv on PATH, and where the host keeps the lab secrets.
    umask 077
    printf 'PATH=%s\nNETOPS360_LAB_SECRETS_DIR=%s\n' \
        "$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin" "$SECRETS_DIR" >"$RUN_DIR/.env"
    local name
    name="netops360-lab-$(hostname -s)-$(date -u +%Y%m%dT%H%M%SZ)"
    (
        cd "$RUN_DIR"
        ACTIONS_RUNNER_INPUT_TOKEN=$(gh api -X POST "repos/$REPO/actions/runners/registration-token" -q .token)
        export ACTIONS_RUNNER_INPUT_TOKEN
        ./config.sh --unattended --url "https://github.com/$REPO" --name "$name" \
            --labels "$LABEL" --ephemeral --disableupdate --work _work --replace
    )
    echo "runner $name registered (ephemeral): waiting for ONE live-lab job..."
    (cd "$RUN_DIR" && ./run.sh)
    echo "runner $name finished its job and deregistered"
}

cmd_clean() {
    # A run dir whose runner is still configured (.runner present) may be live: keep it.
    local d n=0
    for d in "$RUNNER_HOME"/run-*; do
        [[ -d "$d" && ! -L "$d" ]] || continue
        if [[ -f "$d/.runner" ]]; then echo "keeping $d (runner still configured)"; continue; fi
        rm -rf -- "$d" && n=$((n + 1)) && echo "removed $d"
    done
    echo "cleaned $n stale run dir(s)"
}

cmd_status() {
    gh api "repos/$REPO/actions/runners" \
        -q '.runners[] | "\(.name)  status=\(.status) busy=\(.busy) labels=\([.labels[].name]|join(","))"'
}

case "${1:-}" in
    install) cmd_install ;;
    run-once) cmd_run_once ;;
    status) cmd_status ;;
    clean) cmd_clean ;;
    *) echo "usage: $0 install|run-once|status|clean" >&2; exit 2 ;;
esac
