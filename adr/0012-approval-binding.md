# ADR-0012: Approval-binding model

- **Status:** Accepted (Slice D, 2026-11-29: plan digest + tamper detection, stale (0 writes), replay 409, expiry and self-approval refusals; `milestones/slice-d/`)
- **Date:** 2026-11-29

## Context
An approval must authorize exactly one immutable change. A replayed, stale, or out-of-scope approval must never cause a write (threat model T10, T11).

## Decision
**ChangePlan digest.** SHA-256 over canonical JSON (sorted keys, no whitespace) of:
- `git_sha`, `git_dirty`, `intent_sha256`, `generated_manifest_sha256`, `targets` (sorted)
- `current_state_snapshot_digest`: managed CONFIG_DB scope plus owned FRR constructs per target
- `diff` and `diff_digest`, `precheck_result_digest`
- `risk`, `blast_radius`, `recovery_strategy`, `operations` (ordered), `expires_at`

The plan row is immutable once created. The DB stores the digest, and any later read recomputes and compares it.

**Approval** = {approval_id, plan_id, plan_digest, approver, approved_at, expires_at (≤ plan expiry), reason/scope}.
- Approval is refused if the plan is expired or not in WAITING_APPROVAL.
- **Self-approval** is refused by default. The lab profile may enable `allow_self_approval: true`, and every such approval is audit-flagged. A single-engineer lab needs this; it remains visibly an exception.
- **Single use:** executing consumes the approval atomically (`UPDATE … SET consumed_at WHERE consumed_at IS NULL`). A replay finds it consumed and is rejected.

**Revalidation immediately before apply** (inside the job, after acquiring locks):
1. Recompute git SHA/dirty, intent digest, manifest digest and target membership.
2. Take a fresh state snapshot and recompute its digest.
3. Re-run prechecks and recompute their digest.

Any mismatch with the approved plan moves the job to **STALE**. Nothing is written; the operator must re-plan and re-approve.

## Consequences
Any drift between approve and execute, even a benign one, forces a re-plan. That's intended (fail closed). Plans should therefore be short-lived (default expiry 30 min, configurable).

## Verification evidence (to collect)
Failure tests: replayed approval, expired approval, state changed after approval (inject a CONFIG_DB change on the live lab, which must give STALE with no write), intent changed after approval, self-approval refused by default.

## Addendum (security review F2/F3, 2026-11-29)
**Per-device diff binding (F2).** Whole-plan revalidation runs once, before stage 1, so drift on a late-batch device could be written under an approval that never showed it. Now:
1. Before a device's **first write** (the GCU checkpoint, or the first config write) the executor recomputes its CONFIG_DB patch and owned-FRR delta from live state and compares them with the approved `plan.diff[device]` as canonical JSON (sorted keys, no whitespace). An uncomputable diff counts as a mismatch.
2. `apply_config_db` / `apply_frr` take the approved patch/delta and re-check it against the delta they compute at write time, **before** staging or writing anything (`DiffMismatchError`). This closes the window between step 1 and the write.
3. On a mismatch nothing more is written to that device. If no device's configuration has been changed yet, the job goes **STALE** (re-plan). If earlier devices were already changed, the job rolls them back (ROLLBACK_REQUIRED → ROLLING_BACK → ROLLED_BACK, with `stale_reasons` and `approved_diff_mismatch` in the result), because the RUNNING → STALE edge is guarded "no write has started". A device whose only write was the GCU checkpoint (the race window in step 2) is left out of the rollback, so the out-of-band change is not reverted to an older backup; its checkpoint file is left in place and recorded as a limitation.
4. The whole-plan STALE revalidation is unchanged. A passing binding is recorded per device as the `approved-diff-binding` check in the evidence.

**Self-approval policy and identity (F3).** The policy is no longer an argument of `approve()`. The server processes (`netops api serve`, `netops worker run`) pin `allow_self_approval` from their profile into the job DB (`meta`), audited as `policy.self-approval` with flag `SELF_APPROVAL_ENABLED`; unpinned means refused. Every approval path (API, CLI, remediation) reads the pinned value, so neither a request body nor the approving command's `--profile` can change it. The API approver is the token identity. The CLI identity is the OS account (real uid); `--actor`/`NETOPS360_ACTOR` may only restate it. The CLI still opens the DB directly and is documented as a trusted-admin path (threat model AR4).

Tests: `test_executor.py::test_live_state_shift_between_precheck_and_apply_is_stale_with_zero_writes`, `::test_drift_on_later_device_mid_job_never_writes_it_and_rolls_back`, `::test_drift_between_check_and_apply_is_caught_by_the_apply_step`, `::test_approved_diff_binding_is_recorded_on_success`; `test_security_hardening.py::test_apply_steps_refuse_a_delta_other_than_the_approved_one`, `::test_cli_identity_is_the_os_user`, `::test_cli_approve_ignores_the_callers_profile_policy`, `::test_api_pins_policy_from_server_config_and_approver_from_token`.

## Revisit triggers
Multi-approver policies; signed approvals (stretch); external identity provider.
