# Runbook: evidence verification

How to check that an evidence bundle is intact and what to do when it is not.

Facts (`src/netops360/evidence/bundle.py`):

- Every live run (bootstrap, validate, plan, snapshot, change job, remediation, scenario, gNMI probe) writes `artifacts/evidence/<UTC timestamp>-<run id>/` containing `manifest.json`, `operations.jsonl`, `results.json` and `snapshots/`.
- `manifest.json` records `bundle_version`, `environment`, `operation`, `platform` (`sonic-vs`, `sonic-vm`, `mock`, `hardware`), `status`, start/finish UTC, git revision, `intent_sha256`, `generated_manifest_sha256`, `sonic_build`, `targets`, `limitations`, a results summary, and a SHA-256 for every file.
- `netops evidence verify <bundle>` recomputes every hash. Problems it reports: `manifest.json missing`, invalid JSON, `manifest lacks key ...`, `unsupported bundle_version`, `unsafe path in manifest`, `missing file`, `hash mismatch`, `unlisted file`. Exit 0 when clean, 1 otherwise.
- Limits: the manifest is not signed and does not hash itself. Verification proves the bundle is internally consistent, not who produced it or that it was not regenerated wholesale. Committed bundles (`artifacts/evidence/milestones/`, `probe-*`, `host-baseline/`) get their anchor from Git history; routine bundles are git-ignored and local.
- Captured output passes through redaction before it is stored.

## Symptoms

- `netops evidence verify <bundle>` or `make evidence-verify` exits 1 and lists problems.
- A job, incident or runbook step needs evidence and the path in `netops jobs show` / `netops incidents show` does not exist.
- A bundle's `status` is `failed` or `recovery-required` (this is a truthful record of a failed run, not a broken bundle).
- A reviewer questions a number (timing, check count) in a milestone README.
- No alert relates to evidence.

## Safe diagnostics

Everything here is read-only.

```bash
netops evidence verify artifacts/evidence/<bundle>          # one bundle
make evidence-verify                                        # newest bundle under artifacts/evidence/2*
make evidence-verify BUNDLE=artifacts/evidence/milestones/slice-d/20261129T070027Z-e2df57f56ad4

# All milestone bundles
for b in artifacts/evidence/milestones/*/2*; do .venv/bin/netops evidence verify "$b" >/dev/null || echo "FAIL $b"; done

# What a bundle claims
python3 -c "import json,sys;m=json.load(open(sys.argv[1]+'/manifest.json'));print({k:m[k] for k in ('operation','environment','platform','status','started_utc','finished_utc','intent_sha256','results_summary')});print(m['git']);print(m['limitations'])" artifacts/evidence/<bundle>
python3 -m json.tool artifacts/evidence/<bundle>/results.json | head -60
head -n 5 artifacts/evidence/<bundle>/operations.jsonl      # every command run, with its result

# Tie it to the job / plan / repository state
netops jobs show <job_id>                 # prints 'evidence: <path>'
netops plans verify <plan_id>             # plan digest recomputed from the stored body (exit 4 if tampered)
git log -1 --format=%H ; git status --short artifacts/evidence/milestones
( cd artifacts/evidence/probe-gnmi-2026-11-29 && sha256sum -c SHA256SUMS )      # the gNMI probe directory has its own checksum file
```

## Decisions

| Observation | Meaning | Next step |
|---|---|---|
| Exit 0 | Files match the manifest | Check that `platform`, `git` and `intent_sha256` are what the claim needs, then use it |
| `hash mismatch` or `missing file` on a local, uncommitted bundle | Edited, truncated or partially copied after the run | Do not use it as proof; re-run the operation to produce a new bundle |
| `unlisted file` | Something was added to the directory later (notes, editor backup) | Remove nothing yourself in a committed bundle; for a local one, move the extra file out and verify again |
| Any problem on a **committed** milestone bundle | Integrity incident or a bad checkout | `git status`, `git diff --stat` on the bundle; restore from Git with the owner; escalate if Git itself shows the change |
| `unsupported bundle_version` | Bundle written by a different code version | Verify with the matching revision; do not edit the manifest |
| Bundle verifies, `status: failed` | The run failed and says so | Use it as evidence of the failure |
| `platform` is `sonic-vs`/`sonic-vm`, claim is about hardware behaviour | Out of scope for virtual evidence | Reject the claim; state the limitation |
| `git.dirty` true in the manifest | Run was made from an uncommitted tree | Weaker provenance; re-run from a clean commit for anything formal |
| Path from `jobs show` missing | Bundle deleted or the run happened on another checkout | Evidence lost; the job's `result` in the DB remains; re-run validation to re-establish current state |

## Recovery

1. A damaged bundle is never repaired: there is no command to re-hash or re-sign, and editing `manifest.json` would defeat the purpose.
2. Produce fresh evidence for the current state with a read-only run: `netops snapshot create --env full` and `netops validate --suite full --env full`. Past events cannot be re-recorded; say so.
3. Committed bundle damaged in the working tree only: restore the files from Git (ask the owner; do not use `git reset --hard`).
4. To promote a routine bundle to a milestone, copy the whole directory unchanged into `artifacts/evidence/milestones/<slice>/`, verify it there, and reference it by its full directory name in the README. Commit only when asked.
5. Retention of routine bundles is unbounded today; there is no prune command. Removing old bundles is mass deletion and needs the owner.

## Stop / escalation conditions

- A committed bundle fails verification and Git shows it changed.
- A secret is visible in any evidence file (stop sharing it; [credential-cert-rotation](credential-cert-rotation.md)).
- Evidence for a `RECOVERY_REQUIRED` or rollback event is missing or fails verification: do not run `netops recovery resolve` on the strength of it.
- A plan fails `netops plans verify` (tampered plan body).

## Evidence

- The verify command's output and exit code for each bundle used, with the full bundle directory name.
- The manifest fields `platform`, `git`, `intent_sha256`, `generated_manifest_sha256`, `status` quoted next to any number taken from the bundle.
- Unit coverage of the verifier: `tests/unit/test_evidence.py` (tampered, missing and unlisted files; exit codes; redaction).
