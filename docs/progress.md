# Progress log

Newest entry first. Each entry covers: current slice, completed work, test results, blockers, next smallest step, uncommitted work.

## 2026-11-30 — one-command install for forks

- **`make install`** (`scripts/install.sh`): host checks (never runs sudo; prints the exact install commands for anything missing), uv (pinned, user-local), `make setup`, SONiC image, intent/generate/doctor checks.
  - `INSTALL_ARGS=--lab` also deploys `full`, validates (50 checks) and starts monitoring.
  - `--with-vm` builds sonic-vm and uses `full-gnmi`: lab credentials file + lab CA, `lab-up-gnmi`, `gnmi-tls`.
- **`make images`** (`scripts/fetch-sonic-images.sh`): `wget --https-only` from the SONiC build server, SHA-256 check against build 1290417, `docker load` + tag, image-ID check. It fails closed when upstream has moved to a newer build (`--accept-unpinned` to override). `--vm` builds the vrnetlab image at the pinned commit; `--from-dir` for offline files.
- **Tested here:**
  - `make install` end to end, with the image skipped because it was already loaded.
  - The verify + `docker load` path with the real file under a temporary tag: tested image ID.
  - The SHA-mismatch refusal.
  - Not tested: a real download from upstream (the owner declined the network probe) and `--with-vm` from scratch.
- **Docs:** `docs/getting_started.md` (requirements, the sources wget must reach, flags, hash-mismatch handling, Grafana login, troubleshooting); README quick start.
- **Also:** `make doctor` shows Containerlab's `version:` line instead of its ASCII banner; a policy test keeps the script's pins in line with the compatibility matrix and intent.

## 2026-11-30 — MVP complete, v0.2.0

- **Merged today:**
  - PR #5–#7: live-lab first runs, runner cleanup, hash-locked pip-audit (F18).
  - PR #8: sonic-vm `lab redeploy-node`, plus the FEATURE readiness fix it found live.
  - PR #9: held change locks count as maintenance in diagnosis.
  - PR #10: hold-timer increase rollouts.
- **Live proofs:**
  - leaf3 redeploy 254 s.
  - Real changes 9→12→9 s, both SUCCEEDED.
  - Two live-lab runs from GitHub.
- **Final regression:** 50/50 live checks; live pytest 21 passed / 3 skipped (fault-gated); 1030 offline tests; CI green.
- **Open by design:** see `docs/implementation_status.md` "Overall".
- **Next smallest step (optional):** pick a license; run a disruptive `make validate LAB_ENV=full-gnmi` before a demo.


## 2026-11-30 — BGP timer increase rollout fixed (TESTED_LIVE_VS + VM)

- **Live re-run with the fix (`milestones/f2-timer-change/`):**
  - 9 → 12 s, job `28b7180c`: SUCCEEDED, 31 writes, spine-side resets in batch-2/3, 12/12 session views at 12000/12000.
  - 12 → 9 s, job `1bcaed17`: SUCCEEDED, 31 writes, leaf-side resets, back to 9000/9000.
  - These are the first real non-empty changes since F2: the per-device approved-diff binding was checked live on every write.
  - During the rollout, drift alerts on devices not yet changed opened 2 incidents. They closed with no plan proposed (PR #9 rule).

- **Live finding:** job b7beda6a raised the hold timer 9 → 12 s on all 5 switches. It was ROLLED_BACK at the canary leaf1 postcheck (`bgp-hold-time`); the rollback validated and the other devices got 0 writes.
  - Root cause: the expectation was min(both ends' *intended* hold), but mid-rollout the peer still runs its old value.
  - Second defect: resets were always planned from the leaf. For an increase, the session only renegotiates upward once the later end, the spine, has changed.
- **Fix (ADR-0015 addendum):**
  - Expectation: min(local intended, the peer's live configured hold); fail closed when the peer is unreadable.
  - Planner: simulates each session's configured holds across the stages and places a reset wherever the negotiated value changes, issued from the end changed in that stage. Increase → spine-side resets (guarded, one at a time). Decrease → leaf-side, as before. Partial rollouts reset only when the value actually changes.
  - Executor: the reset no-op test uses the live peer value and refuses on a mismatch with the plan.
  - Rollback: adds `bgp-hold-consistent`.
- **Simulator:** gained `initial_timers`, `gen_with_timers`, renegotiation when a session comes back up, and a log of clears. The old sim was not wrong about min(); it was only ever exercised with decreases.
- **Tests:** 1028 passed offline (13 new in `test_bgp_timer_rollout.py`). One existing test was updated for the new `plan_session_resets(..., stages)` signature. Ruff and mypy clean.
- **Next smallest step:** re-plan the 9 → 12 s change live. Expect the resets in batch-2/batch-3, issued from the spines.

## 2026-11-30 — `lab redeploy-node` handles sonic-vm (TESTED_LIVE_VM)

- **Live on `full-gnmi` leaf3:**
  - **First attempt** failed closed: RECOVERY_REQUIRED at persist. A freshly booted node still had a templated `FEATURE|teamd|state` that SONiC rendered just after `config save`; the FRR delta was empty. Fix: readiness requires no templated FEATURE state (`sonic-cfggen -d --var-json FEATURE`, verified on vs and vm), plus 2 unit tests.
  - **Second attempt** passed: recreate 61.8 s, rekey 0.5 s, bootstrap done at 197.2 s, gNMI mTLS 22.2 s (cert reused), 50/50, total 254.2 s.
  - Both bundles were copied to `milestones/slice-f-fabric/`, verified, and gitleaks-clean.
- **What it does:** for a sonic-vm target (`full-gnmi` leaf3) the command adds steps around the existing ones. Before any change it runs a precheck: `ssh`/`ssh-keygen` installed, valid credentials file, lab CA present, and a reusable server cert or the CA key. After the reconcile: forget the node's pinned host key, wait for sshd (`--vm-ssh-wait-s`, default 600) and install the project key, bootstrap, re-install gNMI mTLS (reusing the server cert when it is still valid), validate. sonic-vs is unchanged.
- **Failure semantics:** an SSH rekey failure is RECOVERY_REQUIRED (exit 5). A TLS failure is exit 1, with validation skipped.
- **Refactor:** the `ssh bootstrap` and `telemetry gnmi-tls` CLI bodies moved into library functions (`transports.ssh.bootstrap_key_auth`/`retry_connect`, `telemetry.gnmi_device.enable_mutual_tls`) so the CLI and redeploy share them. New `LabPki.server_cert_problem`/`ensure_server`; new module `lab/redeploy_vm.py`.
- **Tests:** 1015 passed offline (30 new), ruff and mypy clean. ADR-0008 addendum, Slice F row and runbooks updated.
- **reset-bgp-session:** ADR-0016 addendum explains why it stays simulated-only. With FRR's 30 s connect-retry, no realistic fault leaves a session stuck in a way a clear can fix.
- **Next smallest step:** a real non-empty change live (F2 binding), then a final status pass.

## 2026-11-29 (night, last) — second live-lab run; runner cleanup fixed

- **Run 46315211567** at `main`@`3b312bc` (PR #5 merged), owner-run runner, `full-gnmi`.
  - 50/50 checks; live pytest 17 passed / 7 skipped.
  - Both bundles verified, with `git.dirty: false`: the symlink fix works.
- **Run dir left again.** The earlier diagnosis (session launcher) was wrong.
  - Root cause: the EXIT trap read a `local` variable after `cmd_run_once` had returned, so `set -u` aborted it with "unbound variable" (exit 1) before `rm`.
  - Fix: a global `RUN_DIR`.
  - Proved with a stubbed run-once simulation (old: exit 1 + leftover; new: exit 0, clean).
  - Regression test `test_lab_runner_cleanup_trap_uses_a_global_run_dir`.
  - The leftover dir was removed with `lab-runner.sh clean`.

## 2026-11-29 (night, later) — live-lab ran from GitHub on the lab host

- **Runner enabled on demand** (owner decision, T24 ACCEPTED-RISK; PR #4): `scripts/ci/lab-runner.sh run-once` is a pinned, checksum-verified, ephemeral runner (one job, then it deregisters).
- **First live-lab run:** 46293664522 at `main`@`2eaf10b`, target `full-gnmi`, read-only.
  - The owner approved the `lab` environment, and the runner took the job.
  - All steps green; `make validate` was skipped (disruptive off).
  - 50/50 live checks; live pytest 17 passed / 7 skipped (faults off, no worker running, Grafana password not in the job's checkout).
  - Evidence artifact `evidence-full-gnmi-46293664522` (447 KB, 2 bundles), downloaded and re-verified with `netops evidence verify`.
  - Runner deregistered from GitHub afterwards.
- **Finding and fix:** the bundles recorded `git.dirty: true` because `secrets/` in `.gitignore` does not match the job's `secrets` symlink.
  - Added `/secrets`.
  - `live-lab-gate.sh --link-secrets` now fails closed on a dirty checkout.
  - Regression test `test_linked_secrets_symlink_keeps_checkout_clean` (fails without the fix).
  - Gate checked end-to-end in throwaway clones, with and without the fix.
- **Runner wrapper:**
  - The run dir was left behind because the session's pty/`su` launcher stopped reading after 10 idle minutes; that launcher is not part of the project.
  - Hardening anyway: HUP/INT/TERM traps route through cleanup, and the new `lab-runner.sh clean` removed the leftover dir.
- **Tests:** 984 passed offline, ruff, mypy, shellcheck, actionlint and zizmor clean.
- **Next smallest step:** optional. Give live-lab jobs the telemetry `.env` and a running worker so the 4 non-fault skips also run.

## 2026-11-29 (late night) — On GitHub: CI/CD live, v0.1.0 released

- **GitHub:** the branch was pushed; PR #1 merged (rebase) after all 10 required checks passed and the CodeQL triage (8 fixed in code, 53 dismissed with reasons by the owner). PR #2 demonstrated a drift block and was closed. PR #3 added `docs/cicd.md`. Commits carry only the owner's identity.
- **Repo settings:**
  - branch protection on `main`: 10 strict required checks, PR required, conversation resolution, linear history, no force-push or deletion;
  - Dependabot alerts and security updates;
  - secret scanning with push protection.
- **Release `v0.1.0`:** `release.yml` run 46284326537 built the artifacts with SLSA v1 provenance per asset, verified locally (checksums + attestation API), then published as a GitHub Release.
- **Final regression** (live, `full-gnmi`):
  - validation 50/50, evidence verified;
  - live pytest passing after fixing a regression from F6 (`test_live_incidents` read `/ready` detail without a token);
  - telemetry stack recreated with compose limits; Grafana runs as 472:472 with no permission errors; 6/6 targets up, only Watchdog firing.
- **Not enabled by choice:** live-lab self-hosted runner and the `lab` environment (F4).
- **Housekeeping (owner decisions):**
  - `.claude/settings.json` adopted (permissions only; hooks not adopted);
  - passwords: owner's call, no action;
  - demo API tokens kept;
  - leftover job `f12d934c…` had already expired to STALE by itself;
  - merged and stale local branches deleted.
- **Open:** nothing blocking. The live-lab runner is optional (F4).

## 2026-11-29 (night) — Slice F in-fabric done; security fixes in progress

- **Commits since the last entry:**
  - `c2fd42e` runbooks/SLOs/perf/demo
  - `02f618a` operational hardening
  - `8f86c18` Slice F in-fabric: leaf3 as sonic-vm in `full-gnmi`
- **Verified independently on `full-gnmi`:**
  - 917 unit and 47 contract tests; lint, mypy, generate --check and dashboards --check clean;
  - live validation 50/50, evidence verified;
  - 6/6 Prometheus targets UP (including `netops-gnmi`), 5/5 devices up, `netops:gnmi_interface_*` series present, only Watchdog firing.
- **sonic-vm findings** (ADR addenda 0007–0010):
  - bgpcfgd must be stopped, and it comes back with the bgp container (2-line drift, detected);
  - sonic-gnmi serves one stream per connection;
  - SAMPLE on COUNTERS refreshes only the last port.
- **Security review** (F1–F19, no high severity; F1 lock release mid-write and F2 apply-what-was-approved confirmed): an Opus agent is fixing them. F4 (self-hosted runner) needs GitHub settings.
- **Next:** verify the security fixes, then the final regression (`make ci-local`, `make telemetry-check`, `make perf`, live validate, evidence verify).
- **Needs the user:** same list as below, plus cancelling the leftover APPROVED empty job `f12d934c…`.

## 2026-11-29 (night) — Security review fixes (F1–F19)

- **Current slice:** hardening after the read-only security review (findings F1–F19 at 02f618a).
- **Completed (uncommitted):**
  - F1: the executor classifies every exception (write began → RECOVERY_REQUIRED with locks held; else FAILED); locks never released in a non-terminal state; the worker survives anything, poison jobs go STALE, abandoned validation runs end `error`.
  - F2: per-device approved-diff binding before each device's first write plus an atomic re-check in the GCU/FRR apply steps.
  - F3: DB-pinned self-approval policy (API/worker pin from their profile, audited), CLI identity = OS account.
  - F5: pre-auth throttle and bounded authn audit; heartbeat tolerates transient DB errors.
  - F6–F17, F19: code/config fixes. F4, F15, F18 and parts of F6/F19 recorded as USER-ACTION / ACCEPTED-RISK in `docs/threat_model.md` (finding map, T24–T38). ADR-0011/0012/0013 addenda.
  - Integration tests honour `NETOPS360_LAB_ENV=full-gnmi`.
- **Tests:** ruff + format clean; mypy clean; 951 unit, 47 contract, offline suite 983 passed; `generate --env all --check` up to date; `make telemetry-check` OK.
- **Live (`full-gnmi`):**
  - `lab validate` 50/50 (`20261129T120032Z-ac11d5bbc9f0`).
  - API restarted the same way (lab profile, 172.31.250.1:8000, `--env full-gnmi`) on the new code.
  - No-op change via API → worker: job `bb48ca34…` SUCCEEDED, 0 writes, manifest SHA recorded and cross-checked (`20261129T120204Z-bb48ca344c96430299c425d001002569`).
  - Worker stopped again; no locks; no incidents opened.
- **Behaviour changes:**
  - `--actor` must equal the OS user.
  - Self-approval follows the pinned policy, not the approving command's `--profile`.
  - Bad-token clients get 429 after 20 failures.
  - `/ready` is terse without a token.
  - Viewers no longer see step details.
  - Idempotency keys are per identity.
  - Token files must be 0600 and owned by the API user.
- **Next smallest step:** review and commit; at the next `make telemetry-up`, confirm Grafana starts as 472:472 with the new limits.

## 2026-11-29 (evening) — All slices A–H meet their gates

- **Commits** on `feat/netops360-foundation` (local only):
  - `7c1dd35` A+B
  - `d390b8e` C+E
  - `495af72` timers intent
  - `0527d72` D+H
  - `cda55ad` F+G
- **Verified independently after each agent report:**
  - offline (851 tests, lint, mypy, generate --check, ci-local pieces);
  - live (50/50 full validation, 12 views at hold 9000 ms, drift 0, no alerts, 5 Prometheus targets UP, incidents all CLOSED).
- **Notable fixes found during verification:** the `promtool test rules` read-only `/tmp` bug in the CI script; the intent-digest change caused by Slice F (approvals correctly go STALE).
- **In progress:** runbooks + SLOs (Fable); perf/scale tests + `make demo` + `docs/demo.md` (Opus).
- **Deferred:** leaf3-as-sonic-vm inside the full fabric (`full-gnmi`, generated but not deployed).
- **Needs the user:**
  - push/PR;
  - GitHub `lab` environment + runner;
  - `.claude/settings.json` review;
  - password rotation;
  - deleting the demo API tokens in `secrets/`.

## 2026-11-29 (later) — Slices A and B done; C and E in progress

- **Completed and verified independently:**
  - **Slice A (TESTED_OFFLINE):** lockfile install, lint and strict mypy clean, 117 unit tests (now 205), deterministic generation.
  - **Slice B (TESTED_LIVE_VS):** real SONiC 202511/1290417 on every switch; interface mapping; 4 BGP views; host1↔host2 ping; bypass negative proof; evidence bundles verify.
  - Committed locally as `7c1dd35` on `feat/netops360-foundation` (not pushed).
- **Key findings** (ADR-0007/0008):
  - No bgpcfgd/frrcfgd in docker-sonic-vs, so netops360 is the FRR-native single writer.
  - The image's `switch_type=switch` breaks GCU until normalized via `apply-patch -i`.
  - `docker restart` kills a node.
  - Readiness gate plus postcondition verification is mandatory.
- **Full fabric:** first bring-up passed 47/47 (12 BGP views, all host pairs).
- **In progress:** Slice C (ASIC_DB ECMP check, fault-scenario framework, measured uplink failure, full-env bypass) and Slice E (exporter, compose stack, alerts, dashboards), each with a dedicated agent and no overlapping files.
- **Next smallest step:** verify C and E, commit, then Slice D (plan/approval/jobs/API) per ADR-0011..0013.
- **Uncommitted:** docs updates since `7c1dd35`, plus C/E work in progress.

## 2026-11-29 — Slice 0 (discovery)

- **Current slice:** 0, discovery and project scaffolding docs.
- **Completed:** read-only host/repo discovery (`docs/environment.md`); spec saved (`docs/project_spec.md`); `CLAUDE.md`; status, traceability and progress docs; initial ADRs 0001–0005; upstream research delegated (results go to `docs/research_sources.md`, `docs/compatibility_matrix.md`).
- **User directives:** build all network devices on this server (EVE-NG host). Subagent routing: Fable for research, Opus at high effort for coding.
- **Tests:** none yet (no code).
- **Blockers:** ENV-1..ENV-5 in `docs/implementation_status.md`. Docker, Containerlab, uv and SONiC images are all absent, and sudo needs a password.
- **Next smallest step:** with approval, install `uv` user-locally → Slice A (pyproject, lockfile, intent schema, offline tests).
- **Uncommitted:** all files from this session (nothing committed; committing needs the user's go-ahead).
