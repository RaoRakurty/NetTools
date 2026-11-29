# ADR-0014: CI runner trust boundary

- **Status:** Accepted (workflows written and statically verified; **not yet exercised on GitHub**)
- **Date:** 2026-11-29

## Context
PR code is untrusted. The lab host is root-equivalent (Docker group) and shares a kernel with EVE-NG, so untrusted code must never reach it (threat model T5, T9).

## Decision
**PR trust domain:** `ci.yml` and `codeql.yml`.
- Triggered by `pull_request` and push to main, on **GitHub-hosted** ephemeral runners.
- Top-level `permissions: contents: read`, elevated per job only where needed (CodeQL `security-events: write`).
- No secrets, and never `pull_request_target`.
- Jobs: lint, types, unit/contract/offline tests, deterministic generation, pip-audit, gitleaks, promtool/amtool in digest-pinned images, CycloneDX SBOM.

**Release domain:** `release.yml`, on `v*` tags.
- Build, SBOM, checksums, and `attest-build-provenance` (`id-token`/`attestations: write` on that job only).
- An attestation proves build origin, not security.

**Deploy domain:** `live-lab.yml`.
- `workflow_dispatch` only, on `runs-on: [self-hosted, netops360-lab]` behind the `lab` environment with required reviewers.
- Verifies the requested SHA equals `github.sha`; the environment must be on an allowlist (`minimal|full`).
- Non-disruptive by default (`--no-bypass`, `NETOPS360_ALLOW_FAULTS=0`). Disruptive validation runs only when explicitly requested.
- Uploads the evidence bundle.

**Supply chain:**
- Every third-party action is pinned to a full commit SHA, enforced by `tests/unit/test_ci_policy.py`. actionlint and zizmor run on the workflows.
- Dependabot (github-actions + uv) runs weekly with a cooldown.

## Consequences
The owner must create the `lab` environment, register an ephemeral runner, and set default token permissions to read-only (`.github/README-ci.md`). Until pushed, none of this has run. The status stays TESTED_OFFLINE.

## Verification evidence
Policy test 33/33 (it catches all 6 violation classes on a bad sample). actionlint clean. zizmor: 0 findings (1 justified ignore). pip-audit: 0 vulnerabilities. gitleaks history clean. `make telemetry-check` passes (after adding a tmpfs `/tmp` fix for `promtool test rules`).

## Addendum (2026-11-29): live-lab runner enabled on demand
The owner chose to enable the self-hosted runner on the lab host even though the repository is public, and accepted the residual risk (threat model T24). To keep that risk small:
- **No idle listener.** `scripts/ci/lab-runner.sh run-once` registers an *ephemeral* runner (pinned v2.338.2, SHA-256 verified, `--disableupdate`), takes exactly one job, deregisters, and deletes its own directory. Outside a run, there is nothing for a malicious workflow to land on.
- **Human gate.** The `lab` environment requires the owner's approval and only deploys from protected branches (`main`). A dispatched run waits in "Waiting for review" until approved.
- **Inputs gated before any repository code runs.** The run must be at the exact 40-hex SHA, and the target must be on the allowlist (`minimal|full|full-gnmi`; `full-gnmi` added for the sonic-vm leaf).
- **Secrets stay on the host.** The runner's `.env` names a 0700 secrets directory, which the gate links into the checkout as `secrets/` after validating it. Nothing secret is stored in GitHub.
- **Repository settings:** fork PR workflows from outside contributors need approval, and the default workflow token is read-only.

A production equivalent would be a private repo in an Enterprise org, with runner groups restricted to this workflow, autoscaled ephemeral runners, and credentials from a vault via OIDC.

## Revisit triggers
First push to GitHub; a runner is registered; org-level policies.
