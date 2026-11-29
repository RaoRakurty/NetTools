# CI/CD for NetOps360: Git, GitHub, pull requests and the automation chain

This is a training guide that sits alongside `docs/topology.md` (the network) and `docs/architecture.md` (the software). It explains the basics first, then how this repository chains the pieces together, then what happened in the first real runs. It ends with interview questions. The trust-boundary decision is ADR-0014, and the full workflow reference is `.github/README-ci.md`.

---

## 1. The basics

### Git vs GitHub

| | **Git** | **GitHub** |
|---|---|---|
| What it is | A version-control program on your machine | A hosting service built around Git repositories |
| Where | `.git/` inside the project folder | `github.com/RaoRakurty/NetTools` |
| What it does | Records snapshots (commits), keeps branches, shows history and diffs | Sharing plus collaboration and automation: pull requests, Actions, code scanning, Dependabot, releases, branch protection |
| Needs network? | No | Yes |

| Term | Meaning |
|---|---|
| **Commit** | A snapshot of the files with an ID (e.g. `75bef30`), author, date and message. History is a chain of commits. |
| **Branch** | A movable label on a line of commits. `main` is the official line. Work happens on side branches (`feat/...`, `docs/...`) so `main` stays clean. |
| **Push / fetch** | Copy commits to GitHub / download new commits from it. |
| **Tag** | A fixed, named pointer to one commit, used for releases (`v0.1.0`). |
| **Merge / rebase** | Bring a branch's commits into another branch. |

### Pull request (PR)
A **pull request** is a GitHub proposal: *"take the commits on my branch into `main`."* It is where change control happens:
- **Files changed:** the exact diff.
- **Reviews and conversations:** comments on lines, from people and from bots such as CodeQL.
- **Checks:** results of automated jobs, attached to the PR's latest commit.
- **Merge button:** enabled only when the branch-protection rules are satisfied.

### CI and CD
- **CI (continuous integration):** every change is automatically built and tested *before* it is integrated into `main`. On GitHub this is **GitHub Actions**: YAML workflows in `.github/workflows/` that run on **runners**, which are fresh throwaway VMs hosted by GitHub.
- **CD (continuous delivery/deployment):** what passes CI is automatically packaged and released (here: `release.yml`). It can also drive real infrastructure (here: `live-lab.yml`, which runs the live fabric validation on the lab host through an on-demand self-hosted runner, after the owner approves).

A workflow has a **trigger** (`on:`), which says *when* it runs, and **jobs → steps**, which say *what* runs. Every job reports a **check** (✅/❌) on the commit.

---

## 2. How the pieces chain together in this repo

```mermaid
flowchart TB
  subgraph Local["Your machine (Git)"]
    E[edit files] --> C[git commit] --> P[git push]
  end
  P --> BR["branch on GitHub"]
  BR --> PR["Pull request into main"]
  PR -- "on: pull_request" --> CI["ci.yml: 10 jobs<br/>lint · mypy · tests · generate --check ·<br/>pip-audit · gitleaks · promtool/amtool ·<br/>actionlint/zizmor · SBOM"]
  PR -- "on: pull_request" --> CQ["codeql.yml<br/>security analysis"]
  CQ --> AL["code-scanning alerts<br/>+ bot review comments"]
  CI --> CH{{"required checks"}}
  CQ --> CH
  AL --> CONV{{"conversations resolved?"}}
  CH --> BP["Branch protection on main"]
  CONV --> BP
  BP -- "all green" --> M["Rebase and merge (human)"]
  BP -- "any red" --> BLK["Merging is blocked"]
  M --> MAIN["main updated"]
  MAIN -- "on: push main" --> CI2["ci.yml + codeql.yml again"]
  MAIN -- "dependabot.yml active" --> DB["Dependabot: weekly update PRs"]
  DB --> PR
  MAIN --> TAG["git tag v0.1.0 + push"]
  TAG -- "on: push tags v*" --> REL["release.yml<br/>build · SBOM · checksums ·<br/>signed provenance attestation"]
  REL -- "artifacts verified, then published" --> GHR["GitHub Release (assets)"]
  WD["Run workflow (manual)"] -- "on: workflow_dispatch" --> APR{{"lab environment:<br/>owner approves"}}
  APR --> LL["live-lab.yml on the ephemeral<br/>self-hosted runner (lab host)"]
  LL --> EVD["live validation + evidence artifact"]
```

**In one sentence:** commit → push → PR → **triggers** start workflows → workflows produce **checks** → **branch protection** reads the checks and either allows or blocks the merge → merging to `main` **triggers** the next round (CI on `main`, Dependabot) → a **tag** triggers the release.

### Workflows and triggers

| Workflow | Trigger | Runs on | Token | Purpose |
|---|---|---|---|---|
| `ci.yml` | `pull_request`, push to `main` | GitHub-hosted `ubuntu-24.04` | `contents: read` | The 10 quality and security jobs below |
| `codeql.yml` | `pull_request`, push to `main`, weekly (Mon 04:17 UTC) | GitHub-hosted | read + `security-events: write` (analysis job) | Static security analysis → code-scanning alerts |
| `release.yml` | push of a tag `v*` | GitHub-hosted | `contents: read`; attest job adds `id-token` + `attestations: write` | Offline gate, build wheel/sdist, SBOM, checksums, Sigstore-signed provenance |
| `live-lab.yml` | `workflow_dispatch` (manual) only | self-hosted `netops360-lab` | `contents: read` | Validate the real fabric: gates, offline checks, lab health, the 50 live checks, live pytest, evidence upload. Runs only after the owner approves the `lab` environment, on a runner started on demand (`scripts/ci/lab-runner.sh run-once`) (ADR-0014, T9/T24) |
| `dependabot.yml` (config, not a workflow) | weekly, Monday, 7-day cooldown | GitHub | n/a | Grouped update PRs for Actions and Python (uv) |

### The 10 required checks (`ci.yml`)

| Check | Catches |
|---|---|
| lint (ruff) | style, common bugs, formatting drift |
| typecheck (mypy --strict) | type errors |
| tests (unit, contract, offline) | ~980 tests: logic, parsers against captured real SONiC output, policies |
| intent validation + deterministic generation | invalid intent; **generated configs that differ from intent** (exit 3) |
| dependency audit (pip-audit, frozen lock) | known-vulnerable Python dependencies |
| secret scan (gitleaks) | committed credentials |
| promtool + amtool config checks | broken Prometheus rules / Alertmanager config, failing rule unit tests |
| workflow lint (actionlint, zizmor) | broken or insecure workflow YAML (e.g. template injection, unpinned actions) |
| SBOM (CycloneDX) | produces the software bill of materials |
| analyze (python), from `codeql.yml` | the CodeQL analysis job itself |

### Branch protection on `main`

| Rule | Setting | Why |
|---|---|---|
| Required status checks | the 10 above, **strict** (branch must be up to date with `main`) | nothing untested reaches `main` |
| Pull request required | yes, 0 approvals | changes go through a PR. With one maintainer, a required approval would lock the owner out (GitHub forbids self-approval); a team would set ≥1 plus CODEOWNERS review |
| Conversation resolution | required | bot findings and review comments cannot be ignored silently |
| Linear history | required; merge methods: squash or rebase only | readable history, no merge bubbles |
| Force-push / deletion | blocked | history on `main` cannot be rewritten |
| Enforce for admins | off | emergency bypass for the sole owner (documented trade-off) |

Repository security features: Dependabot alerts and security updates, secret scanning, and **push protection** (a push containing a recognizable token is rejected before it lands).

---

## 3. Trust model: why the design looks like this

```mermaid
flowchart LR
  subgraph U["Untrusted: PR code"]
    PRc["any PR"] --> GH["GitHub-hosted runner<br/>read-only token · no secrets · thrown away after the job"]
  end
  subgraph T["Trusted: release / deploy"]
    TG["tag v*"] --> RL["release: OIDC to Sigstore, attestation"]
    MAN["manual dispatch + approval"] -.-> SH["self-hosted lab runner<br/>(root-equivalent host)"]
  end
  U -. "can never reach" .-x SH
```

- **PR code is untrusted.** It runs only on disposable GitHub VMs with a read-only token and no secrets, so a malicious PR can read public code and nothing else.
- **Pinned everything.**
  - Each Action is pinned to a full commit SHA, not `@v4`. A moved or hijacked tag cannot swap code in, and a policy test enforces this.
  - Python dependencies come from a hashed `uv.lock` (`--locked`), and tool images are pinned by digest.
- **Least privilege per job.** Only the attest job may request an OIDC token, and only to sign the provenance.
- **The lab host is root-equivalent and shares a kernel with EVE-NG.** That is why live-lab is manual-only, gated by approval, limited to one exact SHA, and served by a runner that exists only for one job at a time. With a public repo, the residual risk is accepted by the owner for this lab (T24). In production: private repo, Enterprise runner groups, vault-issued credentials.
- **Humans make the decisions:** merging, dismissing security alerts, tagging releases and running live-lab. When an AI assistant tried to bulk-dismiss CodeQL alerts, the permission system blocked it until the owner explicitly authorized it.

---

## 4. What happened in the first real runs (2026-11-29)

| Step | What happened | Lesson |
|---|---|---|
| **PR #1**, the whole project into `main` | All 10 required checks passed on the first run. The optional **CodeQL** results check was ❌: 61 alerts, 2 high. | Required vs optional checks: the merge was allowed, but the right move is triage. |
| CodeQL triage | 8 alerts were real tidy-ups, fixed in a new commit and closed automatically by the re-scan. 53 were false positives or won't-fix, dismissed **by the owner's decision**, each with a written reason. The 2 highs were false positives: an SSH_ASKPASS helper must print the password to ssh's pipe, and Jinja autoescape doesn't apply to YAML/FRR output. | Fix what's real, dismiss with justification, keep the audit trail. |
| Merge blocked by "conversations" | CodeQL's review comments were unresolved threads. Resolving them (same decision as the dismissals) unblocked the PR. | Bot comments count as conversations. |
| Merge (rebase) | `ci` and `codeql` re-ran on `main`, both green. `dependabot.yml` became active; its first scans opened no PRs (all pins current, 7-day cooldown). | Merging to `main` triggers the next round of automation. |
| **PR #2**, failure demo | A hand edit of generated `leaf1/frr.conf` (BGP timers 3/9 → 10/30) failed **two** required checks: `generate --check` exit 3 (drift) and the tests (they refuse stale artifacts). Merge blocked. A revert commit turned it green, and the PR was closed unmerged. | Intent is the single source of truth, with defense in depth. The real fix is to edit `intent/`, run `make generate`, and commit both. |
| **v0.1.0** | Tag pushed → `release.yml` (run 46284326537): offline gate, build, SBOM, checksums, SLSA v1 provenance signed via Sigstore (one attestation per asset, recorded in the Rekor transparency log). The workflow does not publish a Release itself (least privilege: no `contents: write`), so the owner downloaded the artifacts, re-checked `SHA256SUMS` and the attestations, and created the [GitHub Release](https://github.com/RaoRakurty/NetTools/releases/tag/v0.1.0). | CD: a tag turns verified code into versioned, traceable artifacts, and provenance proves where they came from. |
| **live-lab**, first run on the lab host | Run [46293664522](https://github.com/RaoRakurty/NetTools/actions/runs/46293664522), dispatched at `main`@`2eaf10b`, target `full-gnmi`, read-only. It waited at the `lab` environment until the owner approved, then the ephemeral runner on this server took the job: gates, checkout verified, secrets linked from the host, offline gate, lab health, **50/50 live checks**, live pytest **17 passed / 7 skipped** (faults off, no worker running, Grafana password not in the job's checkout). It uploaded 2 evidence bundles (lab-validate, and a no-op change job with all 5 devices unchanged); both re-verified after download. Job time 3m34s. The runner then deregistered itself. | CD to real infrastructure: a human approval gate, one exact commit, a runner that exists for one job only. |
| Finding from that run | Both bundles recorded `git.dirty: true`. Cause: `.gitignore` had `secrets/`, and a trailing slash matches directories only, so the job's `secrets` **symlink** showed as untracked. Fix: add `/secrets`; the gate now fails closed if linking leaves the checkout dirty; a unit test reproduces it. The runner wrapper also gained signal traps and `lab-runner.sh clean` for a leftover run dir. | Read your own evidence: a green run can still record something wrong. |
| **live-lab**, second run | Run [46315211567](https://github.com/RaoRakurty/NetTools/actions/runs/46315211567) at `main`@`3b312bc`, started by the owner from their own terminal: 50/50 checks, 17 passed / 7 skipped, and both evidence bundles now record `git.dirty: false`. But the run dir was left behind **again**, so the first explanation (the AI session's launcher) was wrong. Real cause: `run_dir` was `local` to `cmd_run_once`, and the EXIT trap fires after that function returns, so under `set -u` the trap died with "unbound variable" (exit 1) before deleting anything. Fix: a global `RUN_DIR`; checked with a stubbed simulation (old: exit 1 + leftover; fixed: exit 0, nothing left) and a regression test. | Bash traps run in the scope of the exit, not of the function that set them. Verify a root cause by reproducing it, not by a plausible story. |

---

## 5. Common commands

```bash
git switch -c feat/my-change          # new branch
git add -p && git commit              # commit
git push -u origin feat/my-change     # publish branch
gh pr create --base main              # open PR
gh pr checks <n>                      # check status
gh run view <run-id> --log-failed     # logs of failed steps
gh attestation verify <file> --repo RaoRakurty/NetTools   # needs gh >= 2.49 (the lab host has 2.4; the API route
                                      # /repos/<o>/<r>/attestations/sha256:<digest> works on any version)
make ci-local                         # run the PR checks locally before pushing
git tag -a v0.2.0 -m "..." && git push origin v0.2.0   # release (version must match pyproject)
```

---

## 6. Interview questions

1. **CI vs CD?** CI integrates and tests every change before it is merged. CD packages, releases or deploys what passed. Here: `ci.yml`/`codeql.yml` vs `release.yml` and `live-lab.yml`.
2. **What makes a check "required"?** Branch protection lists the check names. GitHub blocks the merge until those exact checks succeed on the PR's latest commit. Other checks are advisory.
3. **Why pin Actions to a SHA instead of `@v4`?** Tags can be moved or hijacked; a SHA is immutable. It's a supply-chain control.
4. **Why `pull_request` and never `pull_request_target`?** `pull_request_target` runs with the base repo's token and secrets while touching PR content, which is a classic way to compromise a repository.
5. **How do you stop someone deploying a hand-edited device config?** Generated configs are derived and hash-manifested. CI regenerates and compares byte for byte, and the check is required (PR #2).
6. **What is a provenance attestation, and what does it not prove?** It is a signed statement that *this* artifact was built by *this* workflow from *this* commit. It proves where something came from, not that the code is secure.
7. **A security scanner flags a "high" finding you believe is wrong. What do you do?** Reproduce it, reason about the data flow, then dismiss it as a false positive with a written justification that others can audit. Never silently.
8. **Why not run CI on your lab host?** Docker access there is root-equivalent, and PR code is untrusted. Use disposable hosted runners for PRs. The lab runner is reserved for manual, approved, exact-SHA runs.
9. **What happens if CI is green but the network is broken?** Offline CI can't see devices. That is the job of the live layers: `netops lab validate`, the change pipeline's pre/post-checks, and telemetry alerts (`docs/architecture.md` §4).
