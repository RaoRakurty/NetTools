# Threat model

Scope: NetOps360 as deployed in this lab: a single EVE-NG host running Docker, Containerlab, community SONiC (sonic-vs) and the NetOps360 Python package, API and worker. Later: GitHub-hosted CI and an optional self-hosted lab runner.
Method: assets → actors and trust boundaries → STRIDE-style threats → mitigations, each linked to a test where one can exist.
Status per mitigation: IMPLEMENTED / PLANNED (slice) / ACCEPTED-RISK / USER-ACTION (needs a GitHub or host setting only the user can change).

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
| T7 | Credential exfiltration | logs, evidence, exceptions, API responses | central redaction (text regexes + structured `redact_obj`: secret keys incl. `passkey`/`auth_key`/`key`, JSON-patch values by path, SNMP community names) applied to captured outputs, evidence results/manifest/snapshots, job steps/results/audit details at the store boundary, and every diff/detail the API serves; viewers get step names only; device command errors are not echoed to clients (F7, F16); `.env*`, `*.key`, `*.pem`, `secrets/` git-ignored; secrets never passed as argv | `test_security_hardening.py::test_redaction_bgp_password_tacacs_passkey_snmp_community`, `::test_step_details_redacted_at_store_and_hidden_from_viewers`, `::test_evidence_results_and_manifest_are_redacted`, `::test_device_errors_are_not_echoed_to_clients` | IMPLEMENTED (B; extended by the security review) |
| T8 | Docker socket compromise | container with socket mount | no socket mounts in compose; monitoring reads via exporter only | compose lint test (no `/var/run/docker.sock`) | IMPLEMENTED (E) |
| T9 | Over-privileged runner | self-hosted runner reused for PRs | dedicated label `netops360-lab`; **ephemeral, on-demand** runner (`scripts/ci/lab-runner.sh run-once`: pinned v2.338.2, SHA-256 verified, one job, then deregistered; fresh directory per run; token via env, never argv) | `test_ci_policy.py`; live run evidence | IMPLEMENTED (on demand; see T24 for the residual risk) |
| T10 | Replayed approval | reuse of an old approval | approval binds plan digest + expiry + single use (consumed on execute) | failure test: replay rejected | IMPLEMENTED (D) |
| T11 | Stale approval / TOCTOU | state changes between approve and apply, or between revalidation and a late batch's write | revalidate git SHA, intent digest, artifact digest, target set, current-state snapshot digest immediately before apply → STALE; **per-device diff binding (F2):** before a device's first write the delta recomputed from live state must equal the approved `plan.diff[device]` (canonical JSON), and the GCU/FRR apply steps re-check it atomically with the write; a mismatch writes nothing to that device (STALE if nothing was changed yet, else rollback of the changed devices) | `test_executor.py::test_changed_state_after_approval_is_stale_nothing_written`, `::test_live_state_shift_between_precheck_and_apply_is_stale_with_zero_writes`, `::test_drift_on_later_device_mid_job_never_writes_it_and_rolls_back`, `::test_drift_between_check_and_apply_is_caught_by_the_apply_step`; `test_security_hardening.py::test_apply_steps_refuse_a_delta_other_than_the_approved_one` | IMPLEMENTED (D; F2) |
| T12 | Duplicate/replayed webhook | Alertmanager retries, attacker replay | shared-secret auth, body-size limit, fingerprint + status + startsAt dedup key, idempotent transitions | failure tests: duplicate, out-of-order | IMPLEMENTED (G: dedup/replay/out-of-order matrix live-tested) |
| T13 | Concurrent conflicting writes | two jobs on one device | per-device lease with monotonically increasing fencing token checked before each write; `ip` classified by subcommand (only `addr/link/route/neigh/rule` with no verb or show/list/get are reads, F13) | failure test: lock loss; `test_security_hardening.py::test_ip_commands_are_classified_by_subcommand` | IMPLEMENTED (D). ACCEPTED-RISK: fencing is check-then-write with wall-clock expiry (one worker per DB, ADR-0011); the device cannot verify a token |
| T14 | Stale worker after lease expiry | GC pause, crash, DB contention | fencing token validated at write time; heartbeat (transient DB errors tolerated until the lease could expire, F5); expired lease → abort before next op; `set_write_phase`, `add_step` and `finish` are lease-guarded (F13) | failure test: worker restart; `test_worker.py::test_heartbeat_tolerates_transient_errors_until_the_lease_could_expire`; `test_security_hardening.py::test_write_phase_steps_and_finish_are_lease_guarded` | IMPLEMENTED (D; F5/F13) |
| T15 | Partial configuration success | GCU rc≠0 but landed (observed race); FRR partial apply | readiness gate; postcondition verification after every write; uncertain → RECOVERY_REQUIRED; no blind retry; GCU checkpoint before change | probe evidence `gcu2-sa.txt`; failure test partial apply | IMPLEMENTED (B+D) |
| T16 | Telemetry spoof/staleness | stale data presented as healthy | `netops_telemetry_last_success_timestamp_seconds` + stale alerts; dashboards show no-data honestly; exporter binds to localhost | stale-data test | IMPLEMENTED (E) |
| T17 | Data-plane bypass | tests succeed via mgmt network | host default route via leaf; mgmt subnet never advertised (schema `MGMT_LEAK`); negative test with uplink shut | Slice B negative test | IMPLEMENTED (A+B+C) |
| T18 | Secret leakage in backups | config backups with creds | backups git-ignored, 0600/0700; every file redacted on disk incl. `config_db.running.json`/`config_db.startup.json` (F7; the raw copy stays in memory only, for the running == backup check); bounded retention | retention test; `test_security_hardening.py::test_backup_files_are_redacted_but_memory_copy_is_not` | IMPLEMENTED (D; F7) |
| T19 | Second config writer | CONFIG_DB BGP tables or hand FRR edits | ADR-0007 single writer; validator flags BGP_* keys in CONFIG_DB and unowned FRR constructs as drift | drift test | PLANNED (B/D) |
| T20 | Lab escapes into host networking | Docker FORWARD DROP breaking EVE-NG; lab subnets colliding | `ip-forward-no-drop`; address pool 172.31/16; collision checks recorded | `host-baseline/` evidence | IMPLEMENTED |
| T22 | Unauthenticated plaintext gNMI | sonic-vm default `telemetry --noTLS --allow_no_client_auth` on `*:8080` | mutual TLS from the lab CA, client-cert auth with a read-only role; verified that plaintext and unauthorized clients are refused | `probe-gnmi-2026-11-29/{plaintext-before-tls,after-tls-negative}.txt` | IMPLEMENTED (F) |
| T23 | Credential leakage via launcher logs | vrnetlab writes the node password into `docker logs`; sshd accepts the default password | key-only SSH transport after bootstrap; credentials file 0600; docker logs readable only by the docker group (AR1); rotate the default password | probe evidence (values withheld) | PARTIAL (rotation not automated). F15: ACCEPTED-RISK, see T38 |
| T21 | AI agent overreach | Claude Code running destructive commands | project permission policy `.claude/settings.json` (allow read/test/lint; ask for docker/containerlab mutation, push, `gh`, installs, sudo; deny destructive git, prune, firewall, host network, secrets reads); the harness also refuses unapproved outward actions (observed: alert dismissal and new PR blocked until the owner approved); never `--dangerously-skip-permissions` | `.claude/settings.json` | IMPLEMENTED (permissions; the proposed guard/format hooks were not adopted) |
| T24 | Untrusted code on the self-hosted lab runner (F4) | a branch or approved fork PR adds `runs-on: [self-hosted, netops360-lab]`; the label-policy test runs inside the PR it polices; runner groups restricted to one repo/workflow are not available on personal accounts | runner online **only** while the owner runs `lab-runner.sh run-once` (no idle listener); `lab` environment with the owner as required reviewer and deployment limited to protected branches (`main`); fork PR workflows from outside contributors need approval; default `GITHUB_TOKEN` read-only; dispatch-only workflow with exact-SHA and target allowlist gates before checkout; secrets stay on the host (linked from a 0700 dir named in the runner's `.env`) | `.github/README-ci.md`, `test_ci_policy.py`, environment/runner settings via API | ACCEPTED-RISK (owner decision 2026-11-29: public repo + on-demand runner in a lab. A job that does run gets docker = root-equivalent on the EVE-NG host) |
| T25 | Self-asserted identity / caller-chosen approval policy (F3) | `netops approve --actor bob` or `--profile lab` defeats separation of duties | the self-approval policy is **pinned in the job DB** by the server processes (`netops api serve`, `netops worker run`) from their profile, audited (`policy.self-approval`, flag `SELF_APPROVAL_ENABLED`); every approval path reads it from the DB, never from the request or the approving command's `--profile`; API approver = token identity (request bodies are `extra=forbid`); CLI identity = the OS account from the real uid, `--actor`/`NETOPS360_ACTOR` may only restate it (also for `recovery resolve --force`). The CLI opens the DB directly and stays a trusted-admin path | `test_security_hardening.py::test_cli_identity_is_the_os_user`, `::test_cli_approve_ignores_the_callers_profile_policy`, `::test_api_pins_policy_from_server_config_and_approver_from_token`; `test_job_store.py::test_self_approval_refused_by_default_and_flagged_when_allowed` | IMPLEMENTED. ACCEPTED-RISK: `make`/`netops-ctl.sh` default `PROFILE=lab` (single-engineer lab) pins "allowed"; use `PROFILE=default` with more than one engineer |
| T26 | Unauthenticated DB growth / worker starvation (F5) | bad-token floods from any container on the bridge write audit rows and take `BEGIN IMMEDIATE` locks | per-client-IP token bucket drained only by failures: when empty → 429 **before any token check or DB write**; at most one `api.authn` audit row per client per window carrying the suppressed count; webhook rejection counter bumped in the same bounded way; in-memory `netops_api_auth_failures_total{outcome}`; worker heartbeat tolerates transient DB errors until the lease could expire | `test_security_hardening.py::test_unauthenticated_flood_is_throttled_with_bounded_audit`, `::test_auth_guard_window_reports_suppressed_counts`, `::test_webhook_bad_tokens_do_not_write_per_request`; `test_worker.py::test_heartbeat_*` | IMPLEMENTED |
| T27 | Token sniffing / readiness disclosure on the bridge (F6) | bearer tokens in cleartext HTTP on 172.31.250.0/24; `/ready` returned exception text and the token count | `/ready` returns only `{"ready": bool}` without a valid token (details without exception text otherwise) | `test_security_hardening.py::test_ready_details_need_a_valid_token`, `test_api.py::test_unauthenticated_endpoints` | `/ready`: IMPLEMENTED. TLS on the API / iptables allowlist on `br-netops-tel`: USER-ACTION (host firewall change; the lab CA exists). `/metrics` unauthenticated (no secrets, bridge-only): ACCEPTED-RISK |
| T28 | Evidence re-hashing (F8) | anyone who can edit a bundle can recompute its manifest; the verifier followed symlinks | the manifest SHA-256 is recorded on the job row (`evidence_manifest_sha256`) and in the `job.finish` audit event; `netops evidence verify` cross-checks it when a job recorded the bundle and refuses symlinks anywhere in the bundle | `test_security_hardening.py::test_verify_refuses_symlinks_and_rehashed_bundles`; `test_executor.py::test_unexpected_exception_after_write_is_recovery_required_and_keeps_locks` | IMPLEMENTED. ACCEPTED-RISK: no signature (whoever can write the DB can rewrite both) |
| T29 | Body-limit race (F9) | the limit was stored on the shared middleware instance | per-request local limit | `test_security_hardening.py::test_body_limit_is_per_request_under_concurrency` | IMPLEMENTED |
| T30 | Webhook storage / parser abuse (F10) | 256 KiB raw bodies per unique delivery in an append-only table; deeply nested JSON → uncaught `RecursionError` (500) | only a bounded prefix (`webhook_raw_body_store_bytes`, default 16 KiB) is stored, marked truncated (the full body's SHA-256 and the parsed alerts are kept); `RecursionError` → 422 | `test_security_hardening.py::test_webhook_deep_nesting_is_422_and_raw_body_is_capped` | IMPLEMENTED |
| T31 | Cross-caller idempotency replay (F11) | keys were global: B reusing A's key got A's plan | API keys scoped to (identity, endpoint); the store compares the request (plan creator/env/targets/kind; executing identity; validation suite/env/identity) and returns 409 on mismatch | `test_security_hardening.py::test_idempotency_keys_are_scoped_and_compared`, `::test_store_rejects_reused_keys_for_different_requests` | IMPLEMENTED |
| T32 | Token/identity hygiene (F12) | `alert-ingest` combinable with other roles; reserved identities issuable; no expiry; token-file mode unchecked | `alert-ingest` exclusive (refused at creation, reduced to itself on load); reserved identities (`system`, `worker`, `netops-worker`, `system-auto-remediation`, `anonymous`, `api`, ...) refused and never authenticated; optional `--expires-days` honoured; the token file must be a regular file owned by the API user with no group/world bits, else auth fails closed (503) | `test_security_hardening.py::test_token_hygiene` | IMPLEMENTED (expiry optional, default none: ACCEPTED-RISK for the lab's three tokens) |
| T33 | gNMI TLS patch swap (F14) | patch staged at predictable `/tmp/netops360/gnmi-tls.patch.json` before `sudo config apply-patch` | staged in the root-owned 0700 `/etc/sonic/gnmi` under a random name, mode 0600, removed after the apply | `test_gnmi.py::test_install_tls_sends_key_only_on_stdin` | IMPLEMENTED (offline; not re-run live: TLS is already installed on leaf3) |
| T34 | Error detail leakage (F16) | `CommandError`/`TransportError` text (argv, device stderr) returned to any authenticated role | generic message with the error type and request id; details go to the server log (redacted) | `test_security_hardening.py::test_device_errors_are_not_echoed_to_clients` | IMPLEMENTED |
| T35 | Stuck and poison work (F17); unclassified exceptions (F1) | validation runs left `running` forever; a plan failing digest verification crash-looped the worker; a non-`NetOps360Error` after a write released the locks and left the job RUNNING | abandoned runs end `error` (never re-queued); an unstartable job goes STALE; the executor classifies any exception (write began → RECOVERY_REQUIRED with locks held, else FAILED), never releases locks in a non-terminal state, and the worker survives and continues | `test_worker.py::test_worker_survives_unexpected_exception_and_processes_next_job`, `::test_unstartable_job_goes_stale_instead_of_crash_looping`, `::test_escaped_exception_keeps_locks_and_hands_job_to_restart_classification`, `::test_abandoned_validation_run_is_reaped_not_requeued`; `test_executor.py::test_unexpected_exception_after_write_is_recovery_required_and_keeps_locks`, `::test_unexpected_exception_before_write_fails_and_releases_locks` | IMPLEMENTED |
| T36 | CI residue (F18) | `pip-audit` was fetched by `uv tool run` (version pin, no hash); the attest job re-verifies checksums from the same build job; live-lab uploads redacted configs as artifacts | pinning pip-audit by hash means adding it to the hash-locked dev dependencies (a package install: needs the user's go-ahead); attestation is a provenance record, not an independent rebuild; evidence is now redacted structurally before upload | review | pip-audit hash: IMPLEMENTED 2026-11-29 (owner approved the install): `audit` dependency group in `uv.lock`, installed with `--require-hashes` by `scripts/ci/pip-audit.sh`. Attestation and redaction parts: ACCEPTED-RISK |
| T37 | Monitoring stack hardening (F19) | Grafana gid 0; Grafana admin password in the container environment; no memory/pid limits; Alertmanager/Prometheus unauthenticated on the bridge | `mem_limit` + `pids_limit` on every service; Grafana runs as `472:472` | `test_telemetry_stack.py::test_compose_has_no_docker_socket_or_privileges` | Limits + gid: IMPLEMENTED (takes effect at the next `make telemetry-up`; the gid change is not yet verified live). Grafana password env (readable only by docker-group users, AR1) and unauthenticated Prometheus/Alertmanager on the project bridge (any telemetry container could inject alerts that Alertmanager forwards with its token; ingested alerts can only open incidents, and remediation needs approval): ACCEPTED-RISK |
| T38 | SSH first contact (F15) | `StrictHostKeyChecking=accept-new` plus password bootstrap sends the default password to whoever answers first on the lab management network | the management network is a host-local Docker bridge reachable only by root-equivalent users (AR1); key-only SSH after bootstrap | review | ACCEPTED-RISK. USER-ACTION for stricter setups: pin the host key from the console/`docker logs` before bootstrap |

## Accepted risks (lab scope)
- **AR1:** `rao` has root-equivalent group membership (docker, clab_admins) on a single-user lab box.
- **AR2:** The lab root password was shared with the assistant in-session for setup. The user should rotate it after the build.
- **AR3:** sonic-vs offers no management-plane authentication beyond host access, because `docker exec` is root. That's acceptable for the virtual lab and not representative of production.
- **AR4 (security review, 2026-11-29):** the CLI and the worker open the SQLite job DB directly. Anyone who can write that file (the lab user) can bypass every API control, so the CLI is a trusted-admin path; the controls in T25 stop accidents and self-asserted identities, not a malicious local admin.

## Security review 2026-11-29 (F1-F19): finding map
| Finding | Row(s) | Status |
|---|---|---|
| F1 unexpected exception releases locks | T35 | IMPLEMENTED |
| F2 approved diff not what is applied | T11 | IMPLEMENTED; exercised live by real changes (jobs 28b7180c, 1bcaed17; `milestones/f2-timer-change/`) |
| F3 caller-selected self-approval / actor | T25 | IMPLEMENTED (lab default profile: ACCEPTED-RISK) |
| F4 self-hosted runner boundary | T9, T24 | IMPLEMENTED (ephemeral on-demand runner, `lab` environment approval) + ACCEPTED-RISK (public repo, owner decision); live runs 46293664522, 46315211567 |
| F5 unauthenticated DB writes / heartbeat | T26, T14 | IMPLEMENTED |
| F6 cleartext tokens, `/ready` detail | T27 | `/ready` IMPLEMENTED; TLS/firewall USER-ACTION |
| F7 redaction coverage | T7, T18 | IMPLEMENTED |
| F8 evidence tamper-evidence | T28 | IMPLEMENTED (unsigned: ACCEPTED-RISK) |
| F9 body-limit race | T29 | IMPLEMENTED |
| F10 webhook storage/parsing | T30 | IMPLEMENTED |
| F11 global idempotency keys | T31 | IMPLEMENTED |
| F12 role/identity hygiene | T32 | IMPLEMENTED |
| F13 advisory fencing, `ip` classification | T13, T14 | IMPLEMENTED (wall-clock fencing: ACCEPTED-RISK) |
| F14 gNMI TLS patch staging | T33 | IMPLEMENTED |
| F15 SSH accept-new | T38, T23 | ACCEPTED-RISK / USER-ACTION |
| F16 error detail leakage | T34 | IMPLEMENTED |
| F17 stuck/poison work | T35 | IMPLEMENTED |
| F18 CI residue | T36 | pip-audit hash-locked: IMPLEMENTED; rest ACCEPTED-RISK |
| F19 compose hardening | T37 | limits/gid IMPLEMENTED; rest ACCEPTED-RISK |
