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

## Revisit triggers
First push to GitHub; a runner is registered; org-level policies.
