# Threat model

Scope: NetOps360 as deployed in this lab: a single EVE-NG host running Docker, Containerlab, community SONiC (sonic-vs) and the NetOps360 Python package, API and worker. Later: GitHub-hosted CI and an optional self-hosted lab runner.
Method: assets → actors and trust boundaries → STRIDE-style threats → mitigations, each linked to a test where one can exist.
Status per mitigation: IMPLEMENTED / PLANNED (slice) / ACCEPTED-RISK.

## Trust boundaries

```mermaid
flowchart LR
  subgraph DEV["Developer workstation = lab host (EVE-NG)"]
    CC["Claude Code process"]
    CLI["netops CLI / Ansible"]
    API["FastAPI (127.0.0.1)"]
    WRK["Worker + SQLite WAL"]
    DOCKER[["Docker daemon (root)"]]
    subgraph LAB["Containerlab lab (root-created netns)"]
      SW["SONiC switches<br/>mgmt plane: docker exec"]
      HOSTS["Linux test hosts"]
    end
    MON["Prometheus / Grafana / Alertmanager"]
  end
  GH["GitHub-hosted CI (untrusted PR code)"]
  RUN["Self-hosted lab runner (trusted, deploy only)"]
  CC -- "permission policy + hooks" --> CLI
  CLI -- "docker exec (argv)" --> DOCKER --> SW
  API -- "creates durable jobs" --> WRK --> DOCKER
  MON -- "scrape (read-only)" --> API
  MON -- "webhook (authn)" --> API
  GH -. "no access to lab" .-x LAB
  RUN -- "environment-protected, exact SHA" --> CLI
```

**Boundary notes**
- **Docker socket is root.** Membership of `docker` or `clab_admins` is root-equivalent. Only `rao` holds it, by explicit user decision (ADR-0002). No project container mounts the socket.
- **The SONiC management plane is reached only via `docker exec` (argv lists),** not via SSH or exposed ports. gNMI is absent on sonic-vs.
- **The API binds to 127.0.0.1 by default.** Writes go through durable jobs, never the request thread.

## Assets

| Asset | Where | Sensitivity |
|---|---|---|
| Network credentials | none today (docker exec as root inside containers); later SSH/gNMI creds | High |
| gNMI certs/keys | future lab PKI (`secrets/`, git-ignored) | High |
| API credentials / tokens | env vars / `secrets/`; never in Git | High |
| GitHub tokens | GitHub Actions `GITHUB_TOKEN` (least privilege) | High |
| Intended state | `intent/` in Git | Integrity-critical |
| Backups | `backups/` (git-ignored), evidence bundles | Medium (may embed config) |
| Approval records / job DB | SQLite WAL file | Integrity-critical |
| Audit / evidence bundles | `artifacts/evidence/` | Integrity-critical |
| Docker daemon / socket | host | Critical (root) |
| Self-hosted runner | future | Critical |

## Threats and mitigations

| # | Threat | Vector | Mitigation | Test / evidence | Status |
|---|---|---|---|---|---|
| T1 | Command injection | device or interface names reaching subprocess | subprocess **argv lists only**, no `shell=True`; names validated against intent (regex + allowlist) | unit tests on transport input validation | IMPLEMENTED (Slice B transport) |
| T2 | Template injection | intent strings rendered by Jinja/FRR renderer | Pydantic-typed fields (IP/ASN/enum types); `StrictUndefined`; no user-controlled template paths | negative schema tests (bad names/prefixes rejected) | IMPLEMENTED (Slice A) |
| T3 | Path traversal | plan/bundle IDs used as paths | IDs are generated UUID/ULIDs; bundle paths resolved and checked to be under `artifacts/evidence/` | unit test with `../` ids | IMPLEMENTED (D) |
| T4 | Unsafe shell expansion in Make/Ansible | variables in recipes | Make targets call `netops` with fixed args; Ansible uses modules, never `shell` with templated strings | review | PLANNED (D) |
| T5 | Malicious PR content | CI executes PR code | PR CI on GitHub-hosted runners only; no secrets; `pull_request` (never `pull_request_target`); live lab only on a protected environment with an exact SHA | workflow lint check in CI | IMPLEMENTED (H, not yet run on GitHub) |
| T6 | Compromised dependency/action/image | supply chain | `uv.lock` with hashes; actions pinned by SHA; images pinned by ID/digest (compatibility matrix); SONiC artifact SHA-256 recorded; Containerlab .deb checksum-verified; Docker apt key fingerprint-checked | `uv sync --locked`; checksum logs | IMPLEMENTED (locks, SHA pins, SBOM, pip-audit; image SBOMs pending) |
| T7 | Credential exfiltration | logs, evidence, exceptions | central redaction function applied to all captured outputs; `.env*`, `*.key`, `*.pem`, `secrets/` git-ignored; secrets never passed as argv | unit tests for redaction | IMPLEMENTED (B redaction) |
| T8 | Docker socket compromise | container with socket mount | no socket mounts in compose; monitoring reads via exporter only | compose lint test (no `/var/run/docker.sock`) | IMPLEMENTED (E) |
| T9 | Over-privileged runner | self-hosted runner reused for PRs | separate runner, ephemeral preferred, labels restricted to deploy workflow | workflow review | IMPLEMENTED (H design; runner not registered) |
| T10 | Replayed approval | reuse of an old approval | approval binds plan digest + expiry + single use (consumed on execute) | failure test: replay rejected | IMPLEMENTED (D) |
| T11 | Stale approval / TOCTOU | state changes between approve and apply | revalidate git SHA, intent digest, artifact digest, target set, current-state snapshot digest immediately before apply → STALE | failure test: changed state after approval | IMPLEMENTED (D) |
| T12 | Duplicate/replayed webhook | Alertmanager retries, attacker replay | shared-secret auth, body-size limit, fingerprint + status + startsAt dedup key, idempotent transitions | failure tests: duplicate, out-of-order | IMPLEMENTED (G: dedup/replay/out-of-order matrix live-tested) |
| T13 | Concurrent conflicting writes | two jobs on one device | per-device lease with monotonically increasing fencing token checked before each write | failure test: lock loss | IMPLEMENTED (D) |
| T14 | Stale worker after lease expiry | GC pause, crash | fencing token validated at write time; heartbeat; expired lease → abort before next op | failure test: worker restart | IMPLEMENTED (D) |
| T15 | Partial configuration success | GCU rc≠0 but landed (observed race); FRR partial apply | readiness gate; postcondition verification after every write; uncertain → RECOVERY_REQUIRED; no blind retry; GCU checkpoint before change | probe evidence `gcu2-sa.txt`; failure test partial apply | IMPLEMENTED (B+D) |
| T16 | Telemetry spoof/staleness | stale data presented as healthy | `netops_telemetry_last_success_timestamp_seconds` + stale alerts; dashboards show no-data honestly; exporter binds to localhost | stale-data test | IMPLEMENTED (E) |
| T17 | Data-plane bypass | tests succeed via mgmt network | host default route via leaf; mgmt subnet never advertised (schema `MGMT_LEAK`); negative test with uplink shut | Slice B negative test | IMPLEMENTED (A+B+C) |
| T18 | Secret leakage in backups | config backups with creds | backups git-ignored; redaction; bounded retention | retention test | IMPLEMENTED (D, backups git-ignored) |
| T19 | Second config writer | CONFIG_DB BGP tables or hand FRR edits | ADR-0007 single writer; validator flags BGP_* keys in CONFIG_DB and unowned FRR constructs as drift | drift test | PLANNED (B/D) |
| T20 | Lab escapes into host networking | Docker FORWARD DROP breaking EVE-NG; lab subnets colliding | `ip-forward-no-drop`; address pool 172.31/16; collision checks recorded | `host-baseline/` evidence | IMPLEMENTED |
| T22 | Unauthenticated plaintext gNMI | sonic-vm default `telemetry --noTLS --allow_no_client_auth` on `*:8080` | mutual TLS from the lab CA, client-cert auth with a read-only role; verified that plaintext and unauthorized clients are refused | `probe-gnmi-2026-11-29/{plaintext-before-tls,after-tls-negative}.txt` | IMPLEMENTED (F) |
| T23 | Credential leakage via launcher logs | vrnetlab writes the node password into `docker logs`; sshd accepts the default password | key-only SSH transport after bootstrap; credentials file 0600; docker logs readable only by the docker group (AR1); rotate the default password | probe evidence (values withheld) | PARTIAL (rotation not automated) |
| T21 | AI agent overreach | Claude Code running destructive commands | permission policy (deny destructive git, prune, firewall), hooks, approvals for privileged actions; never `--dangerously-skip-permissions` | `.claude/settings.json` (proposed) | PLANNED (awaiting user review) |

## Accepted risks (lab scope)
- **AR1:** `rao` has root-equivalent group membership (docker, clab_admins) on a single-user lab box.
- **AR2:** The lab root password was shared with the assistant in-session for setup. The user should rotate it after the build.
- **AR3:** sonic-vs offers no management-plane authentication beyond host access, because `docker exec` is root. That's acceptable for the virtual lab and not representative of production.
