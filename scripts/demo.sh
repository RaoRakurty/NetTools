#!/usr/bin/env bash
# NetOps360 guided demo (`make demo`): the 25 items of docs/project_spec.md
# "Final demo", in order, running the real commands and recording a transcript +
# evidence bundle under artifacts/evidence/demo/<UTC timestamp>/.
#
# NON-DISRUPTIVE BY DEFAULT. Every live step is read-only (or writes only to the
# local SQLite DB / evidence dir), except the optional no-op reapply in step 14,
# which runs the worker on a plan with 0 operations (0 device writes).
#
# Disruptive items run live only when BOTH are set:
#     DEMO_DISRUPTIVE=1 NETOPS360_ALLOW_FAULTS=1 make demo
#   - 7  full-env bypass proof (fabric-isolation scenario: both leaf1 uplinks shut, restored)
#   - 8/10-12/14b  a harmless, reversible intent change (deny TEST-NET-2 198.51.100.0/24
#     on import; no intended prefix is affected) -> plan -> approve -> canary deploy,
#     then reverted through a second plan/approve/deploy
#   - 18/19  controlled link failure (uplink-failure leaf1/spine1, measured, restored)
#   - 20-24  alert -> incident -> remediation plan -> approval -> execution (config-drift-port)
# Item 3 (minimal lab) needs the full lab destroyed first, so it additionally needs
#     DEMO_REBUILD_LAB=1
# Without the flags those steps print what they would do and show the milestone
# evidence that already proves them, clearly labelled SHOWN FROM RECORDED EVIDENCE.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 2

UV="${UV:-$(command -v uv || echo "$HOME/.local/bin/uv")}"
"$UV" sync --locked --quiet || { echo "uv sync failed" >&2; exit 2; }
NETOPS=.venv/bin/netops
PY=.venv/bin/python
LAB=netops360-full
export NETOPS360_PROFILE="${PROFILE:-lab}"
DISRUPTIVE=0
if [[ "${DEMO_DISRUPTIVE:-0}" == "1" ]]; then
  if [[ "${NETOPS360_ALLOW_FAULTS:-0}" != "1" ]]; then
    echo "DEMO_DISRUPTIVE=1 also needs NETOPS360_ALLOW_FAULTS=1 (explicit fault authorization)" >&2
    exit 4
  fi
  DISRUPTIVE=1
fi
REBUILD=0
[[ "$DISRUPTIVE" == "1" && "${DEMO_REBUILD_LAB:-0}" == "1" ]] && REBUILD=1
TS="$(date -u +%Y%m%dT%H%M%SZ)"
OUT="artifacts/evidence/demo/$TS"
mkdir -p "$OUT" tmp
WORK="$(mktemp -d tmp/demo-work.XXXXXX)"  # scratch outside the bundle (tmp/ is git-ignored)
STARTED="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
MS=artifacts/evidence/milestones
WORKER_STARTED_BY_DEMO=0
INTENT_CHANGED=0
MAINT_ID=""

# --------------------------------------------------------------------------- helper (python)
cat >"$WORK/helper.py" <<'PYEOF'
"""Demo helper: evidence excerpts, remediation hand-off, Grafana listing, bundle manifest."""
import glob, hashlib, json, os, subprocess, sys, time, urllib.request, base64
from datetime import datetime, timezone
from pathlib import Path


def excerpt(bundle):
    b = Path(bundle)
    m = json.loads((b / "manifest.json").read_text())
    print(f"  bundle      {b}")
    print(f"  operation   {m.get('operation')}  status {m.get('status')}  env {m.get('environment')}"
          f"  platform {m.get('platform')}")
    print(f"  finished    {m.get('finished_utc')}  git {str(m.get('git', {}).get('revision'))[:12]}"
          + (f"  authorization: {m['authorization']}" if m.get("authorization") else ""))
    r = b / "results.json"
    if r.is_file():
        res = json.loads(r.read_text())
        checks = res.get("checks", [])
        if checks:
            ok = sum(1 for c in checks if c.get("passed"))
            print(f"  checks      {ok}/{len(checks)} passed")
            bad = [f"{c.get('device')}:{c.get('check')}" for c in checks if not c.get("passed")]
            if bad:
                print(f"  failed      {bad[:6]}")
    for f in sorted(b.glob("snapshots/measurements/*/measurements.json")):
        d = json.loads(f.read_text())
        keys = ("spine_detection_s", "leaf_local_converged_s", "failure_converged_s",
                "restore_converged_s", "intent_restored_after_s", "escalated_after_s")
        got = {k: d[k] for k in keys if k in d}
        if got:
            print(f"  measured    {got}")
        for pair, p in sorted((d.get("pings") or {}).items()):
            fp = p.get("failure_phase") if isinstance(p, dict) else None
            if fp:
                print(f"  pings       {pair}: failure phase lost {fp.get('lost')}/{fp.get('sent')}"
                      f", worst gap {fp.get('max_window_s')} s")
        if d.get("timeline"):
            print(f"  timeline s  {d['timeline']}")
        pl = d.get("pipeline") or d.get("pipeline_at_escalation")
        if pl:
            print(f"  incident    {pl.get('correlation_key')} cause {pl.get('cause')} action "
                  f"{pl.get('action')} state {pl.get('state')} job {pl.get('job_state')}")


def await_remediation(since, timeout):
    from netops360.config import load_settings
    from netops360.incidents.store import IncidentStore
    from netops360.jobs.store import JobStore
    store = JobStore(load_settings(Path.cwd(), os.environ.get("NETOPS360_PROFILE")).db).init()
    inc = IncidentStore(store)
    deadline = time.monotonic() + float(timeout)
    last = None
    while time.monotonic() < deadline:
        for row in inc.list_incidents(None, 20):
            if row["created_at"] < since:
                continue
            full = inc.get(row["incident_id"])
            if full["state"] != last:
                last = full["state"]
                print(f"  [{datetime.now(timezone.utc):%H:%M:%S}] incident "
                      f"{full['incident_id'][:8]} {full['correlation_key']} -> {full['state']}",
                      file=sys.stderr)
            if full["plan_id"] and full["job_id"]:
                job = store.get_job(full["job_id"])
                if str(job.state) == "WAITING_APPROVAL":
                    plan = store.get_plan(full["plan_id"])
                    print(full["incident_id"], plan.plan_id, plan.digest)
                    return 0
            if full["state"] in ("ESCALATED", "CLOSED"):
                print(f"  incident ended {full['state']} without a plan to approve", file=sys.stderr)
                return 3
        time.sleep(3)
    return 2


def active_incidents():
    from netops360.config import load_settings
    from netops360.incidents.store import IncidentStore
    from netops360.jobs.store import JobStore
    store = JobStore(load_settings(Path.cwd(), os.environ.get("NETOPS360_PROFILE")).db).init()
    rows = [r for r in IncidentStore(store).list_incidents(None, 200) if r["state"] != "CLOSED"]
    print(len(rows))


def grafana():
    env = {}
    for line in Path(".env").read_text().splitlines():
        k, _, v = line.partition("=")
        env[k.strip()] = v.strip().strip('"')
    tok = base64.b64encode(f"admin:{env['GRAFANA_ADMIN_PASSWORD']}".encode()).decode()
    req = urllib.request.Request("http://127.0.0.1:3000/api/search?type=dash-db",
                                 headers={"Authorization": f"Basic {tok}"})
    with urllib.request.urlopen(req, timeout=10) as r:  # local only
        for d in json.loads(r.read()):
            print(f"  dashboard uid={d['uid']:<22} {d['title']}")


def finalize(out, status, started, mode):
    from netops360.evidence.redact import redact
    out = Path(out)
    t = out / "transcript.txt"
    if t.is_file():
        t.write_text(redact(t.read_text(errors="replace")))
    rev = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    dirty = bool(subprocess.run(["git", "status", "--porcelain"], capture_output=True,
                                text=True).stdout.strip())
    files = [{"path": p.relative_to(out).as_posix(),
              "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
             for p in sorted(out.rglob("*")) if p.is_file() and p.name != "manifest.json"]
    manifest = {
        "bundle_version": 1, "run_id": out.name, "operation": "demo",
        "started_utc": started,
        "finished_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "git": {"revision": rev or "unknown", "dirty": dirty}, "environment": "full",
        "platform": "sonic-vs", "status": status, "mode": mode, "files": files,
        "limitations": [
            "virtual switch: no ASIC hashing, line-rate, QoS/PFC/ECN, optics or platform claims",
            "steps marked RECORDED show milestone evidence; they were not re-run in this demo",
        ],
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    fn, args = sys.argv[1], sys.argv[2:]
    sys.exit(globals()[fn.replace("-", "_")](*args) or 0)
PYEOF
helper() { "$PY" "$WORK/helper.py" "$@"; }

# --------------------------------------------------------------------------- step plumbing
N=0
STEP_T0=0
STEP_MODE=""
STEP_STATUS=ok
STEP_EVID=""
FAILED_STEPS=()
printf "step\ttitle\tmode\tstatus\tseconds\tevidence\n" >"$OUT/steps.tsv"

step() {
  N="$1"; shift
  STEP_TITLE="$*"; STEP_T0=$SECONDS; STEP_MODE=LIVE; STEP_STATUS=ok; STEP_EVID=""
  echo
  echo "=============================================================================="
  printf "[%02d/25] %s    (%s)\n" "$N" "$STEP_TITLE" "$(date -u +%H:%M:%SZ)"
  echo "=============================================================================="
}
# collect_bundles FILE: every evidence bundle path printed by a netops command. The CLI
# prints one consistent "evidence bundle: <path>" line; the older "evidence: <path>"
# form (jobs show before the hardening pass) is still accepted.
collect_bundles() {
  grep -oE "(^|[[:space:]])evidence( bundle)?: [^ {][^ ]*" "$1" | awk '{print $NF}' || true
}
expect() { echo "EXPECTED: $*"; }
note() { echo "-- $*"; }
# run CMD...: echo, execute, keep output in $WORK/last.out, record failure (does not abort)
run() {
  echo "\$ $*"
  "$@" 2>&1 | tee "$WORK/last.out"
  local rc=${PIPESTATUS[0]}
  echo "[exit $rc]"
  if ((rc != 0)); then STEP_STATUS=fail; fi
  collect_bundles "$WORK/last.out" >>"$WORK/bundles.txt"
  return "$rc"
}
# run_expect_fail CMD...: a refusal is the expected outcome
run_expect_fail() {
  echo "\$ $*    # expected to be REFUSED"
  "$@" 2>&1 | tee "$WORK/last.out"
  local rc=${PIPESTATUS[0]}
  echo "[exit $rc]"
  if ((rc == 0)); then STEP_STATUS=fail; echo "!! expected a refusal, got success"; fi
}
recorded() {  # recorded "<why not live>" bundle...
  local why="$1"; shift
  STEP_MODE=$([[ "$STEP_MODE" == "LIVE" && "${STEP_HAS_LIVE:-0}" == "1" ]] && echo LIVE+RECORDED || echo RECORDED)
  echo
  echo ">>> SHOWN FROM RECORDED EVIDENCE (not executed live in this demo): $why"
  for b in "$@"; do
    "$NETOPS" evidence verify "$b" || STEP_STATUS=fail
    helper excerpt "$b"
    STEP_EVID="$STEP_EVID ${b#"$MS/"}"
  done
  echo "<<< end of recorded evidence"
}
live() { STEP_HAS_LIVE=1; }
end_step() {
  local secs=$((SECONDS - STEP_T0))
  [[ "$STEP_STATUS" == ok ]] || FAILED_STEPS+=("$N")
  printf "%s\t%s\t%s\t%s\t%s\t%s\n" "$N" "$STEP_TITLE" "$STEP_MODE" "$STEP_STATUS" "$secs" \
    "${STEP_EVID# }" >>"$OUT/steps.tsv"
  printf -- "--> step %02d %s [%s] in %ss\n" "$N" "$STEP_STATUS" "$STEP_MODE" "$secs"
  STEP_HAS_LIVE=0
}
plan_field() { awk -v k="$1" '$1 == k {print $2; exit}' "$WORK/last.out"; }
ops_count() { awk '$1 == "operations" {print $2; exit}' "$WORK/last.out"; }

worker_up() {
  if scripts/netops-ctl.sh status worker >/dev/null 2>&1; then return 0; fi
  run env PROFILE="$NETOPS360_PROFILE" scripts/netops-ctl.sh start worker && WORKER_STARTED_BY_DEMO=1
}
worker_down() {
  if [[ "$WORKER_STARTED_BY_DEMO" == "1" ]]; then
    run scripts/netops-ctl.sh stop worker && WORKER_STARTED_BY_DEMO=0
  fi
}

# --------------------------------------------------------------------------- intent change (disruptive)
POLICIES=intent/policies.yml
intent_change_apply() {
  cp "$POLICIES" "$WORK/policies.yml.orig"
  INTENT_CHANGED=1
  "$PY" - "$POLICIES" <<'PYEOF'
import sys
p = sys.argv[1]
s = open(p).read()
anchor = "  - name: DEFAULT_ROUTE\n    entries:\n      - { prefix: 0.0.0.0/0 }\n"
assert anchor in s, "DEFAULT_ROUTE prefix set not found"
s = s.replace(anchor, anchor + "  - name: DEMO_TEST_NET # DEMO ONLY (reverted): TEST-NET-2, never used\n"
              "    entries:\n      - { prefix: 198.51.100.0/24 }\n", 1)
i = s.index("name: FABRIC-IMPORT")
rule = "      - { seq: 20, action: deny, match_prefix_set: DEFAULT_ROUTE }\n"
j = s.index(rule, i) + len(rule)
s = s[:j] + "      - { seq: 25, action: deny, match_prefix_set: DEMO_TEST_NET }\n" + s[j:]
open(p, "w").write(s)
PYEOF
}
# shellcheck disable=SC2329  # invoked from cleanup (trap)
intent_change_revert() {
  if [[ "$INTENT_CHANGED" == "1" && -f "$WORK/policies.yml.orig" ]]; then
    cp "$WORK/policies.yml.orig" "$POLICIES"
    "$NETOPS" generate --env all >/dev/null
    INTENT_CHANGED=0
  fi
}
# shellcheck disable=SC2329  # invoked via trap
cleanup() {
  # Safety net only: restore the intent file + generated tree if the demo aborted mid-change.
  if [[ "$INTENT_CHANGED" == "1" ]]; then
    echo "!! demo aborted during the intent change: restoring $POLICIES and regenerating." >&2
    echo "!! Devices may still carry the demo deny rule: run 'make plan' and deploy to converge." >&2
    intent_change_revert
  fi
  [[ -n "$MAINT_ID" ]] && "$NETOPS" maintenance end "$MAINT_ID" >/dev/null 2>&1
  [[ "$WORKER_STARTED_BY_DEMO" == "1" ]] && scripts/netops-ctl.sh stop worker >/dev/null 2>&1
  return 0
}
deploy_plan() {  # deploy_plan <label>: plan -> diff -> approve -> execute (worker) -> wait
  local label="$1"
  run "$NETOPS" plan --env full --target all || return 1
  local pid digest ops
  pid="$(plan_field plan)"; digest="$(plan_field digest)"; ops="$(ops_count)"
  echo "-- plan $pid digest $digest operations $ops"
  run "$NETOPS" diff --plan "$pid"
  if [[ "$ops" != "0" ]]; then
    run "$NETOPS" approve "$pid" --digest "$digest" --reason "demo: $label" || return 1
  fi
  worker_up || return 1
  run "$NETOPS" execute "$pid" --wait --timeout 1800 || return 1
  local jid
  jid="$(grep -oE "job [0-9a-f]{32}" "$WORK/last.out" | head -1 | awk '{print $2}')"
  [[ -n "$jid" ]] && run "$NETOPS" jobs show "$jid"
  return 0
}

# =========================================================================== demo
main() {
# main runs in a pipeline subshell (| tee), so its state and its EXIT trap live here
trap cleanup EXIT
echo "NetOps360 demo  run $TS  mode: $([[ $DISRUPTIVE == 1 ]] && echo DISRUPTIVE || echo non-disruptive)$([[ $REBUILD == 1 ]] && echo ' +rebuild')"
echo "git $(git rev-parse --short HEAD) dirty=$([[ -n "$(git status --porcelain)" ]] && echo yes || echo no)  host load: $(cut -d' ' -f1-3 /proc/loadavg)"
echo "evidence: $OUT"

step 1 "doctor"
expect "read-only host checks (uv, python, docker, containerlab, RAM, disk, load) all OK or WARN with reason"
run make -s doctor
end_step

step 2 "pinned SONiC build identity"
expect "intent pins docker-sonic-vs:202511; every switch reports branch 202511, build 1290417, asic vs"
run grep -nE "switch_image(_id|_digest)?:" intent/fabric.yml
run docker image inspect --format '{{.Id}} {{.RepoTags}}' docker-sonic-vs:202511
for sw in spine1 spine2 leaf1 leaf2 leaf3; do
  echo "\$ docker exec clab-$LAB-$sw cat /etc/sonic/sonic_version.yml | grep -E 'branch|build_number|build_date|commit_id|asic_type'"
  printf "%-7s " "$sw"
  docker exec "clab-$LAB-$sw" cat /etc/sonic/sonic_version.yml \
    | grep -E "^(branch|build_number|build_date|commit_id|asic_type|sonic_os_version):" | tr '\n' ' ' || STEP_STATUS=fail
  echo
done
end_step

step 3 "minimal lab"
if [[ "$REBUILD" == "1" ]]; then
  expect "full lab destroyed, minimal lab (1 spine, 2 leaves) deployed + bootstrapped + validated, full lab restored"
  run make lab-down LAB_ENV=full
  run make lab-up-minimal
  run "$NETOPS" lab validate --env minimal
  run make lab-down LAB_ENV=minimal
  run make lab-up
else
  expect "minimal lab: 1 spine, 2 leaves, 2 hosts; bootstrap, idempotent re-run, 31/31 gate incl. bypass test"
  note "would run: make lab-down LAB_ENV=full; make lab-up-minimal; netops lab validate --env minimal;"
  note "           make lab-down LAB_ENV=minimal; make lab-up   (needs DEMO_DISRUPTIVE=1 DEMO_REBUILD_LAB=1)"
  note "the minimal and full labs share the management subnet, so they cannot run side by side"
  recorded "destroying the running full lab is out of scope for a non-disruptive demo" \
    "$MS/slice-b/20261129T053100Z-6d72a3ba8995" "$MS/slice-b/20261129T053255Z-b930b88a1bc1" \
    "$MS/slice-b/20261129T053334Z-4cf56231eecf"
fi
end_step

step 4 "full lab"
expect "8 containers running (2 spines, 3 leaves, 3 hosts); services RUNNING and BGP Established on all 5 switches"
run "$NETOPS" lab status --env full
run "$NETOPS" lab health --env full
end_step

step 5 "six BGP adjacencies"
expect "each spine has 3 Established eBGP neighbors (one per leaf): 6 adjacencies = 12 device-side views"
for s in spine1 spine2; do
  run docker exec "clab-$LAB-$s" vtysh -c "show bgp ipv4 unicast summary"
done
est="$(curl -s http://172.31.250.1:9180/metrics | awk '/^netops_bgp_neighbor_up\{/ {n += $2} END {print n+0}')"
echo "-- exporter: sum(netops_bgp_neighbor_up) = $est (expected 12)"
[[ "$est" == "12" ]] || STEP_STATUS=fail
end_step

step 6 "host connectivity"
expect "every host pair pings across the fabric (data interfaces only, never mgmt eth0)"
run docker exec "clab-$LAB-host1" ping -c 3 -W 2 192.168.20.10
run docker exec "clab-$LAB-host1" ping -c 3 -W 2 192.168.30.10
run docker exec "clab-$LAB-host2" ping -c 3 -W 2 192.168.30.10
end_step

step 7 "bypass negative test"
expect "host default route points at its leaf (eth1); with the leaf's uplinks shut, host pings FAIL 100%"
live
run docker exec "clab-$LAB-host1" ip route
if [[ "$DISRUPTIVE" == "1" ]]; then
  run "$NETOPS" scenario run fabric-isolation --env full --param leaf=leaf1
else
  note "would run: NETOPS360_ALLOW_FAULTS=1 netops scenario run fabric-isolation --env full --param leaf=leaf1"
  recorded "the full-env proof shuts both leaf1 uplinks (disruptive)" \
    "$MS/slice-c/20261129T061250Z-7099a63c9fe5"
fi
end_step

step 8 "intent change"
if [[ "$DISRUPTIVE" == "1" ]]; then
  expect "policies.yml gains a deny for unused TEST-NET-2 on import: FRR config changes on 5 switches, no intended prefix affected"
  # Declared first: until the canary rollout finishes, the exporter correctly reports
  # running != intended, NetOpsConfigDrift may fire (for: 2m) and diagnosis must say
  # MAINTENANCE (no remediation of a change in progress).
  run "$NETOPS" maintenance add --devices spine1,spine2,leaf1,leaf2,leaf3 --duration 3600 --reason "demo intent change"
  MAINT_ID="$(grep -oE "maintenance [0-9a-f]{32}" "$WORK/last.out" | head -1 | awk '{print $2}')"
  intent_change_apply
  run git diff -- "$POLICIES"
  run "$NETOPS" intent validate --env all
  run "$NETOPS" generate --env all
  run git diff --stat -- artifacts/generated
else
  expect "an intent change is a reviewed Git diff that only changes intent/ + regenerated artifacts"
  note "would: add prefix set DEMO_TEST_NET (198.51.100.0/24) + 'deny seq 25' to FABRIC-IMPORT, regenerate"
  live
  run git show --stat --format='%h %s' 495af72
  recorded "the real intent change (ADR-0015 BGP timers 3/9) was deployed in Slice D" \
    "$MS/slice-d/20261129T065544Z-3d7c55dfa5e440fab8910d122fc22f8f"
fi
end_step

step 9 "deterministic generation"
expect "generate --check finds no drift; two independent renders are byte-identical (same manifest sha256)"
run "$NETOPS" generate --env all --check
run "$NETOPS" generate --env full --output-dir "$WORK/gen-a"
run "$NETOPS" generate --env full --output-dir "$WORK/gen-b"
run diff -r "$WORK/gen-a/full" "$WORK/gen-b/full"
run sha256sum "$WORK/gen-a/full/manifest.json" "$WORK/gen-b/full/manifest.json" artifacts/generated/full/manifest.json
rm -rf "$WORK/gen-a" "$WORK/gen-b"
end_step

step 10 "plan/diff"
if [[ "$DISRUPTIVE" == "1" ]]; then
  expect "plan: frr-apply on 5 switches, canary leaf first, spines in separate stages; diff shows only the new prefix-list + route-map entry"
else
  expect "plan of intent vs live state: 0 operations (fabric already at intended state), approval: none"
fi
run "$NETOPS" plan --env full --target all
PID="$(plan_field plan)"; DIGEST="$(plan_field digest)"; OPS="$(ops_count)"
echo "-- plan $PID digest $DIGEST operations $OPS"
run "$NETOPS" diff --plan "$PID"
run "$NETOPS" plans verify "$PID"
end_step

step 11 "approval"
expect "approval binds to the exact plan digest: a wrong digest is REFUSED"
live
run_expect_fail "$NETOPS" approve "$PID" --digest "$(printf '0%.0s' {1..64})" --reason "demo: wrong digest"
if [[ "$DISRUPTIVE" == "1" && "$OPS" != "0" ]]; then
  run "$NETOPS" approve "$PID" --digest "$DIGEST" --reason "demo: harmless TEST-NET-2 deny (reverted later)"
else
  note "this plan has 0 operations, so it needs no approval (PLANNED -> APPROVED automatically)"
  recorded "a real approval (and a stale-plan rejection) of a non-empty plan" \
    "$MS/slice-d/20261129T065544Z-3d7c55dfa5e440fab8910d122fc22f8f" \
    "$MS/slice-d/20261129T064851Z-5d7349950c1a4d6ab95c6e48a70b29ca"
fi
end_step

step 12 "canary"
if [[ "$DISRUPTIVE" == "1" && "$OPS" != "0" ]]; then
  expect "worker: canary leaf first, postchecks pass, then remaining leaves, then spines one at a time; SUCCEEDED"
  worker_up
  run "$NETOPS" execute "$PID" --wait --timeout 1800
  JID="$(grep -oE "job [0-9a-f]{32}" "$WORK/last.out" | head -1 | awk '{print $2}')"
  [[ -n "$JID" ]] && run "$NETOPS" jobs show "$JID"
else
  expect "canary leaf changes first; a failing canary rolls back and blocks every other device (0 writes)"
  note "would run: netops execute <plan> --wait (worker deploys canary leaf -> batches -> spines serially)"
  recorded "deploying a change is disruptive" \
    "$MS/slice-d/20261129T064650Z-68b0657c3f3f4f618577a59912b941a1" \
    "$MS/slice-d/20261129T065544Z-3d7c55dfa5e440fab8910d122fc22f8f"
fi
end_step

step 13 "validation"
expect "non-disruptive full suite: 50/50 (identity, mapping, services, IPs, 12 BGP views, routes FRR/kernel/APPL_DB/ASIC_DB ECMP, host pairs, running=intended, saved=running)"
run "$NETOPS" validate --suite full --env full
end_step

step 14 "no-op reapply"
expect "re-planning the same intent yields 0 operations; executing it writes nothing (idempotent)"
run "$NETOPS" plan --env full --target all
PID2="$(plan_field plan)"; OPS2="$(ops_count)"
echo "-- plan $PID2 operations $OPS2"
if [[ "$OPS2" == "0" ]]; then
  worker_up
  run "$NETOPS" execute "$PID2" --wait --timeout 600
  JID2="$(grep -oE "job [0-9a-f]{32}" "$WORK/last.out" | head -1 | awk '{print $2}')"
  [[ -n "$JID2" ]] && run "$NETOPS" jobs show "$JID2"
else
  STEP_STATUS=fail
  note "plan is NOT empty ($OPS2 operations): the fabric is not at intended state; not executing"
fi
live
recorded "the Slice D no-op second apply for comparison" \
  "$MS/slice-d/20261129T065912Z-bfc8d6e9cbaf497ca2f5d8d46287649b"
if [[ "$DISRUPTIVE" == "1" && "$INTENT_CHANGED" == "1" ]]; then
  echo
  echo "--- 14b: revert the demo intent change through the same pipeline ---"
  cp "$WORK/policies.yml.orig" "$POLICIES"
  run "$NETOPS" generate --env all
  run git diff --exit-code --stat -- intent artifacts/generated
  INTENT_CHANGED=0
  deploy_plan "revert demo TEST-NET-2 deny" || STEP_STATUS=fail
  run "$NETOPS" validate --suite full --env full
  [[ -n "$MAINT_ID" ]] && run "$NETOPS" maintenance end "$MAINT_ID" && MAINT_ID=""
fi
worker_down
end_step

step 15 "telemetry"
expect "exporter polls 5/5 switches; Prometheus targets up; device_up=1, 3/2 established neighbors, drift 0"
run "$NETOPS" telemetry status
curl -s http://172.31.250.1:9180/metrics \
  | grep -E '^netops_(device_up|bgp_established_neighbors|config_drift|collection_cycle_duration_seconds)' \
  || STEP_STATUS=fail
end_step

step 16 "Prometheus"
expect "every scrape target up; 12 BGP views up; recording/alert rules loaded; no firing alerts"
echo "\$ curl -s 127.0.0.1:9090/api/v1/targets | jq ..."
curl -s http://127.0.0.1:9090/api/v1/targets | jq -r '.data.activeTargets[] | "  \(.labels.job)\t\(.health)\t\(.lastScrapeDuration)s"' || STEP_STATUS=fail
for q in 'count(netops_bgp_neighbor_up == 1)' 'sum(netops_config_drift)' 'count(ALERTS{alertstate="firing"}) or vector(0)'; do
  echo "\$ promql: $q"
  curl -s --get http://127.0.0.1:9090/api/v1/query --data-urlencode "query=$q" | jq -r '.data.result[] | "  = \(.value[1])"' || STEP_STATUS=fail
done
echo "\$ curl -s 127.0.0.1:9090/api/v1/rules | jq (rule count)"
curl -s http://127.0.0.1:9090/api/v1/rules | jq -r '"  rule groups \(.data.groups | length), rules \([.data.groups[].rules[]] | length)"' || STEP_STATUS=fail
end_step

step 17 "Grafana"
expect "Grafana healthy; 5 provisioned dashboards with stable UIDs (admin credential read from the git-ignored .env, never printed)"
run curl -s http://127.0.0.1:3000/api/health
echo "\$ (python) GET /api/search?type=dash-db with basic auth from .env"
helper grafana || STEP_STATUS=fail
end_step

step 18 "controlled link failure"
if [[ "$DISRUPTIVE" == "1" ]]; then
  expect "leaf1 Ethernet0 (to spine1) shut: leaf converges in ~2.6 s, spine detects within the 9 s hold time, ECMP 2->1->2, restored"
  run "$NETOPS" scenario run uplink-failure --env full --param leaf=leaf1 --param spine=spine1
  b="$(tail -1 "$WORK/bundles.txt" 2>/dev/null)"
  [[ -n "$b" ]] && helper excerpt "$b"
else
  expect "measured, not targeted: spine-side detection bounded by BGP hold 9 s (ADR-0015)"
  note "would run: NETOPS360_ALLOW_FAULTS=1 netops scenario run uplink-failure --env full --param leaf=leaf1 --param spine=spine1"
  recorded "shutting a fabric link is disruptive" \
    "$MS/slice-c-timers/20261129T070123Z-93ca80fcf68a" "$MS/slice-c-timers/20261129T070305Z-27750b0c1630"
fi
end_step

step 19 "redundant forwarding"
expect "every remote prefix has 2 equal next hops (one per spine) in FRR; one uplink loss keeps reachability"
live
run docker exec "clab-$LAB-leaf1" vtysh -c "show ip route 192.168.30.0/24"
run docker exec "clab-$LAB-leaf1" ip route show 192.168.30.0/24
if [[ "$DISRUPTIVE" == "1" ]]; then
  note "the step 18 bundle above holds the ping loss measured during the live failure"
else
  recorded "pings during a live uplink failure (0/2764 lost when flows ride the other spine)" \
    "$MS/slice-c/20261129T060519Z-ae7843867037"
fi
end_step

DRILL_BUNDLE=""
DRILL_OK=0
if [[ "$DISRUPTIVE" == "1" ]]; then
  step 20 "alert"
  expect "config-drift-port (leaf1 port to spine1 shut out of band): NetOpsInterfaceDownUnexpected + NetOpsBgpNeighborDown fire"
  # incidents left by the intent-change window must be closed first, or the drill's
  # link alerts would join them instead of opening a fresh incident
  active="$(helper active-incidents)"
  for _ in $(seq 1 60); do [[ "$active" == "0" ]] && break; sleep 10; active="$(helper active-incidents)"; done
  echo "-- active incidents before the drill: $active"
  worker_up
  SINCE="$(date -u +%Y-%m-%dT%H:%M:%S)"
  echo "\$ $NETOPS scenario run config-drift-port --env full --param leaf=leaf1 --param spine=spine1 &"
  "$NETOPS" scenario run config-drift-port --env full --param leaf=leaf1 --param spine=spine1 \
    >"$WORK/drill.out" 2>&1 &
  DRILL_PID=$!
  note "waiting for the incident to reach AWAITING_APPROVAL (alert -> incident -> diagnosis -> plan)"
  if helper await-remediation "$SINCE" 600 >"$WORK/await.out"; then
    read -r IID RPLAN RDIGEST <"$WORK/await.out"
    echo "-- incident $IID remediation plan $RPLAN digest $RDIGEST"
    DRILL_OK=1
  else
    STEP_STATUS=fail
  fi
  run curl -s http://127.0.0.1:9093/api/v2/alerts
  end_step

  step 21 "incident"
  expect "one incident for link spine1-leaf1 (alerts from both ends correlated), diagnosed CONFIG_DRIFT"
  if [[ "$DRILL_OK" == "1" ]]; then run "$NETOPS" incidents show "$IID"; else STEP_STATUS=fail; fi
  end_step

  step 22 "remediation plan"
  expect "allowlisted action restore-port-admin-state on leaf1, immutable plan waiting for approval"
  if [[ "$DRILL_OK" == "1" ]]; then run "$NETOPS" plans show "$RPLAN"; else STEP_STATUS=fail; fi
  end_step

  step 23 "approval/execution where appropriate"
  expect "operator approves the exact digest; worker executes; job SUCCEEDED; link-carrier-loss would be refused (ESCALATED)"
  if [[ "$DRILL_OK" == "1" ]]; then
    run "$NETOPS" remediation approve "$RPLAN" --digest "$RDIGEST" --reason "demo: restore intended admin state"
    run "$NETOPS" remediation execute "$RPLAN" --wait --timeout 900
  else
    STEP_STATUS=fail
  fi
  echo "-- waiting for the drill to finish (restore -> RESOLVED -> CLOSED)"
  wait "$DRILL_PID"; drc=$?
  cat "$WORK/drill.out"
  collect_bundles "$WORK/drill.out" >>"$WORK/bundles.txt"
  DRILL_BUNDLE="$(collect_bundles "$WORK/drill.out" | tail -1)"
  echo "[drill exit $drc]"
  ((drc == 0)) || STEP_STATUS=fail
  [[ -n "$DRILL_BUNDLE" ]] && helper excerpt "$DRILL_BUNDLE"
  live
  recorded "refusal case: carrier loss is escalated, never auto-remediated" \
    "$MS/slice-g/20261129T081750Z-07a64a896c61"
  end_step
else
  step 20 "alert"
  expect "no alert is firing now; the alert path itself is proven by the recorded drill"
  live
  run curl -s http://127.0.0.1:9093/api/v2/alerts
  note "would run (needs API + worker): NETOPS360_ALLOW_FAULTS=1 netops scenario run config-drift-port --env full --param leaf=leaf1 --param spine=spine1"
  recorded "injecting drift is disruptive" "$MS/slice-g/20261129T080526Z-41d6f33d7170"
  end_step

  step 21 "incident"
  expect "incident history: past drills CLOSED; none open now"
  live
  run "$NETOPS" incidents list --limit 8
  recorded "the incident of the config-drift-port drill" "$MS/slice-g/20261129T080526Z-41d6f33d7170"
  end_step

  step 22 "remediation plan"
  expect "CONFIG_DRIFT -> allowlisted restore-port-admin-state plan (immutable, needs approval)"
  recorded "a remediation plan needs a live incident" \
    "$MS/slice-g/20261129T080754Z-4024608400f642049607bbff9ba8b564" "$MS/slice-g/20261129T081059Z-ccec507e6cec"
  end_step

  step 23 "approval/execution where appropriate"
  expect "approved remediation executes via the worker; LINK_FAILURE (carrier loss) is ESCALATED with no plan"
  recorded "approval/execution needs a live incident" \
    "$MS/slice-g/20261129T080754Z-4024608400f642049607bbff9ba8b564" "$MS/slice-g/20261129T081750Z-07a64a896c61"
  end_step
fi

step 24 "recovery validation"
expect "fabric at intended state: drift 0 on every switch, full suite 50/50, no open incidents"
curl -s http://172.31.250.1:9180/metrics | grep -E '^netops_config_drift' || STEP_STATUS=fail
if [[ "$DISRUPTIVE" == "1" ]]; then
  run "$NETOPS" validate --suite full --env full
  worker_down
else
  note "step 13 ran the full live suite in this demo; showing current drift + health instead of re-running it"
  run "$NETOPS" lab health --env full
fi
echo "\$ (python) active incidents"
active="$(helper active-incidents)"
if [[ "$DISRUPTIVE" == "1" ]]; then
  # alerts of the drills resolve -> Alertmanager sends 'resolved' -> incidents close
  for _ in $(seq 1 60); do [[ "$active" == "0" ]] && break; sleep 10; active="$(helper active-incidents)"; done
fi
echo "  active incidents: $active"
[[ "$active" == "0" ]] || STEP_STATUS=fail
live
recorded "post-drill validation 50/50 (Slice G)" "$MS/slice-g/20261129T082621Z-ca993eb5788f"
end_step

step 25 "evidence verification"
expect "every bundle written by this demo and every milestone bundle verifies (SHA-256 of each file)"
sort -u "$WORK/bundles.txt" 2>/dev/null >"$WORK/bundles.uniq" || true
while read -r b; do [[ -d "$b" ]] && run "$NETOPS" evidence verify "$b"; done <"$WORK/bundles.uniq"
for b in "$MS"/*/2*/; do run "$NETOPS" evidence verify "${b%/}"; done
end_step

echo
echo "=============================================================================="
echo "SUMMARY  run $TS"
column -t -s $'\t' "$OUT/steps.tsv"
if ((${#FAILED_STEPS[@]})); then echo "FAILED steps: ${FAILED_STEPS[*]}"; else echo "all 25 steps ok"; fi
echo "end state: worker $(scripts/netops-ctl.sh status worker 2>/dev/null | awk '{print $2, $3}'), intent diff vs HEAD: $(git diff --quiet -- intent && echo none || echo PRESENT)"
((${#FAILED_STEPS[@]} == 0))
}

main 2>&1 | tee "$OUT/transcript.txt"
RC=${PIPESTATUS[0]}
cp "$WORK/bundles.uniq" "$OUT/bundles.txt" 2>/dev/null || true
STATUS=$([[ $RC == 0 ]] && echo passed || echo failed)
MODE=$([[ $DISRUPTIVE == 1 ]] && echo disruptive || echo non-disruptive)
helper finalize "$OUT" "$STATUS" "$STARTED" "$MODE"
"$NETOPS" evidence verify "$OUT"
rm -rf "$WORK"
echo "demo $STATUS ($MODE): $OUT"
exit "$RC"
