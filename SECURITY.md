# Security policy

NetOps360 is a **lab-bounded** automation, validation and telemetry platform for a
small community SONiC fabric running in Containerlab on a single lab host. It is not
production network software, and it is not hardened for multi-tenant or
internet-facing use. See `docs/threat_model.md` for the trust boundaries, threats
and accepted risks.

## Reporting a vulnerability

Report privately. Do **not** open a public issue or pull request for a security
problem.

- Preferred: GitHub **private vulnerability reporting** for this repository
  (Security tab, then "Report a vulnerability"). The repository owner must enable it under
  Settings > Code security.
- Include the affected commit SHA, the files or workflow, reproduction steps, and the
  impact you expect. Redact any secrets, tokens, or host details from logs and evidence.

This is a single-maintainer lab project, so responses are best effort. You can expect
an acknowledgement within 7 days. Fixes land on `main` and there are no backports.

## Scope

In scope:

- Code in `src/netops360/`, the CLI, and the `make` targets.
- Intent-to-artifact generation (`intent/` to `artifacts/generated/`), including
  approval and plan binding, locking, and fail-closed behaviour.
- CI/CD and supply chain: `.github/workflows/`, `scripts/ci/`, action, image and
  dependency pins, and the release SBOM, checksums and attestations.
- The monitoring stack configuration (`compose.yml`, `telemetry/`, `grafana/`),
  including privilege, network exposure, and secret handling.

Out of scope:

- Vulnerabilities in community SONiC, FRR, Containerlab, Docker, EVE-NG, or the
  upstream container images. Report those upstream. Pin or mitigation changes here
  are welcome.
- Findings that need an attacker who already has a shell on the lab host, or who
  already belongs to the `docker` or `clab_admins` group. The lab host is the trust
  root (threat model, accepted risks).
- Results from the virtual platform (`sonic-vs`/`sonic-vm`) presented as claims
  about real hardware.

## Secret handling

- No secrets in Git, logs, evidence bundles, or command lines. `.env.example` holds
  variable **names** only. The real `.env` and `telemetry/secrets/` are git-ignored
  and created locally with `uv run netops telemetry init-env` (mode 0600).
- PR CI uses **no repository secrets**. The automatic `GITHUB_TOKEN` is read-only
  (`permissions: contents: read`), and workflows never use `pull_request_target`.
- Secret scanning runs in CI (gitleaks over the PR's history) and optionally as a
  pre-commit hook (`.pre-commit-config.yaml`).
- If a secret is committed, **rotate it first**. Removing it in a later commit does
  not remove it from history. Then remove it from history in coordination with the
  owner. Force-pushes need explicit owner approval.

## Supply chain

- Python dependencies are locked with hashes in `uv.lock`. CI uses `uv sync --locked`
  and `pip-audit` on the frozen export.
- Every third-party GitHub Action is pinned by full commit SHA. Container images are
  pinned by digest. Dependabot proposes updates after a 7-day cooldown.
- Releases ship a CycloneDX SBOM, `SHA256SUMS`, and a GitHub build-provenance
  attestation. **An attestation proves where and how an artifact was built. It does
  not prove the artifact is secure.**
- Live-lab runs happen only through the manually dispatched `live-lab` workflow. It
  runs on a dedicated self-hosted runner, behind the protected `lab` environment, at an
  exact commit SHA. Pull requests never reach the lab.
