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

## Revisit triggers
Multi-approver policies; signed approvals (stretch); external identity provider.
