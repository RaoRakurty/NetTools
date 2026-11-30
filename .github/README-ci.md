# NetOps360 CI/CD and supply chain (Slice H)

Status: ci.yml, codeql.yml and release.yml run on GitHub (first runs: PRs #1, #3, #4
and the v0.1.0 release; see `docs/cicd.md`). live-lab.yml runs on demand on the
lab host through an ephemeral runner (below).

## Workflows

| File | Trigger | Runner | Token | Purpose |
| --- | --- | --- | --- | --- |
| `workflows/ci.yml` | `pull_request`, push to `main` | `ubuntu-24.04` (GitHub-hosted) | `contents: read` (+`pull-requests: read` for gitleaks) | ruff, mypy, pytest `unit or contract or offline`, intent validate, `generate --check`, pip-audit, gitleaks, promtool/amtool, actionlint/shellcheck/zizmor, SBOM artifact |
| `workflows/codeql.yml` | PR, push `main`, weekly | GitHub-hosted | `security-events: write` on `analyze` only | CodeQL `security-and-quality` for Python (`build-mode: none`) |
| `workflows/release.yml` | tag `v*` | GitHub-hosted | build: read-only. attest: `id-token`+`attestations: write` | `uv build`, SBOM, `SHA256SUMS`, build-provenance attestation |
| `workflows/live-lab.yml` | `workflow_dispatch` only | `[self-hosted, netops360-lab]` + environment `lab` | read-only | exact-SHA, allowlisted-target lab health, read-only live suite, optional `make validate`, evidence upload |

## Trust separation (threat model T5, T9)

- **PR CI is untrusted.** Any PR's code runs on ephemeral GitHub-hosted runners with
  a read-only token and no secrets. Workflows never use `pull_request_target`.
- **Lab runs are trusted.** They need a manual dispatch (repository write access),
  approval through the protected `lab` environment, the exact commit SHA
  (`input sha == github.sha == HEAD`), and a target from the allowlist
  (`minimal|full|full-gnmi`). The runner label `netops360-lab` appears in no other workflow.
- `workflow_dispatch` runs the workflow file **from the chosen ref**, so the
  environment's branch rule (`main` only) plus reviewer approval is the real control.
  A gate written into the YAML can be edited away on a branch.
- The default live mode is read-only: `netops lab validate --no-bypass` and
  `pytest -m requires_lab -k "not bypass"` with faults disabled. `make validate`
  shuts uplinks (it restores them afterwards) and runs only with `disruptive: true`.

## GitHub settings (applied 2026-11-29)

1. Environment `lab`: the owner is the required reviewer; deployment limited to protected branches (`main`); no secrets.
2. Actions: workflow permissions "Read repository contents"; fork PR workflows from outside contributors need approval.
3. Branch protection on `main`: the 10 required checks (strict), PR required, conversation resolution, linear history, no force-push or deletion. Dependabot alerts and security updates, secret scanning and push protection are on.
4. Still open: confirm the license (`LICENSE` is an Apache-2.0 placeholder); private vulnerability reporting is optional.

## Running the live lab from GitHub

The runner exists only for one job at a time (ADR-0014 addendum, threat model T24):

```bash
scripts/ci/lab-runner.sh install                      # once: pinned runner, SHA-256 verified
NETOPS360_LAB_SECRETS_DIR=$PWD/secrets \
  scripts/ci/lab-runner.sh run-once                   # registers, waits for ONE job, deregisters
# in another terminal (or the Actions tab > live-lab > Run workflow):
gh workflow run live-lab.yml --ref main -f sha=$(git rev-parse origin/main) -f target=full-gnmi
# then approve the pending `lab` deployment on the run page
scripts/ci/lab-runner.sh clean                        # optional: remove run dirs left by an interrupted runner
```

Run it as a user in the `docker` and `clab_admins` groups. The runner's `.env` carries `NETOPS360_LAB_SECRETS_DIR`, and the job links that directory into its checkout as `secrets/`. Nothing secret goes to GitHub. `.gitignore` ignores `/secrets` (no trailing slash) so the symlink does not make the checkout dirty, and the gate fails closed if it does.

First run: 46293664522 (2026-11-29), green. See `docs/cicd.md` section 4.

## Pins (resolved from the GitHub API on 2026-11-29; all lightweight tags except CodeQL)

| Action | Tag | Commit |
| --- | --- | --- |
| actions/checkout | v7.0.1 | 3d3c42e5aac5ba805825da76410c181273ba90b1 |
| astral-sh/setup-uv | v10.4.0 | 1db35dd8eee11c5894872e0b383ae6c406cf738d |
| actions/upload-artifact | v7.0.2 | cf430e030ddbb5b0abf93d22962f4752f3646cd9 |
| actions/download-artifact | v8.0.2 | 9000827ccba6bdab643e8b6fd33ac0654aef8333 |
| gitleaks/gitleaks-action | v3.0.0 | e0c47f4f8be36e29cdc102c57e68cb5cbf0e8d1e |
| github/codeql-action (init, analyze) | v4.39.5 (annotated tag e274593e…, dereferenced) | 915412ff23e8b7659517e607487dbeae018f2934 |
| actions/attest-build-provenance | v4.2.2 | 4d101475d8b20a2381f78447822ac1eab6504dd8 |

CLI tool versions are pinned in `scripts/ci/tool-versions.sh`. **pip-audit** is
hash-locked: it lives in the `audit` dependency group of `uv.lock` (with its whole
dependency tree) and `scripts/ci/pip-audit.sh` installs that export into a throwaway
venv with `--require-hashes` (F18). The others (cyclonedx-bom, zizmor,
shellcheck-py) run through `uv tool run`, which pins only the tool, not its
transitive dependencies; we accept that residual risk for tools that only read.
`actionlint` is a release binary that is checked against the release's checksums
file. The container images for promtool/amtool are read by digest from
`compose.yml`.

gitleaks-action is under a non-OSI EULA. It is free for personal-account
repositories, but an organization repository needs `GITLEAKS_LICENSE`, which we do
not wire into PR CI. If the repository moves to an organization, replace the action
with the checksum-verified gitleaks binary (`gitleaks git`).

## Local equivalents

```bash
uv run --locked pytest -m unit tests/unit/test_ci_policy.py -q   # workflow policy
scripts/ci/workflow-lint.sh      # actionlint (+shellcheck) and zizmor
scripts/ci/pip-audit.sh          # audit of the frozen lock (all groups)
scripts/ci/sbom.sh               # -> artifacts/sbom/netops360-python.cdx.json (reproducible)
scripts/ci/telemetry-check.sh    # needs docker: promtool/amtool in the pinned images
```

The SBOM covers only the runtime Python dependencies. It is built from the
requirements export, so the dependency graph is flat. `uv export --format
cyclonedx1.5` keeps the graph but is still experimental in uv 0.13.10. Image SBOMs
(syft) are out of scope for now.
