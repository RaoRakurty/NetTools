# NetOps360 performance and scale tests

What the spec asks for (`docs/project_spec.md` "Performance/scale tests"): 5/50/500 synthetic inventory generation, bounded concurrent collection, modest API load, worker restart recovery, alert burst dedup and a metric cardinality budget, with CPU, RAM, duration and failures recorded. Nothing here measures ASIC forwarding, line rate, or hardware convergence.

- **Reference run:** `artifacts/evidence/perf/20261129T090734Z/` (`results.json`, `results.md`, `measurements.json`, `pytest.log`).
- **Run date:** 2026-11-29, 09:07 to 09:13 UTC.
- **Outcome:** 18 passed, 1 xfailed (a known defect, see [Findings](#findings)), 0 failed. Live timing: 5/5 runs exit 0.
- **Earlier run:** `20261129T085819Z` produced the same timings. Its generation RSS column is wrong (the `ru_maxrss` fork+exec artefact described under "Method"), so it is superseded.
- **Evidence is local:** `artifacts/evidence/*` is git-ignored except curated folders. Copy the run into `artifacts/evidence/milestones/` if it should be committed.

## How to run

```bash
make perf                                   # sizes 5,50,500, offline (simulated devices), ~5 min
make perf PERF_ARGS=--live                  # + 5x read-only `netops telemetry exporter --once` on the full lab
make perf PERF_SIZES=5,50                   # quicker
.venv/bin/pytest -m perf tests/perf         # the tests alone (NETOPS360_PERF_SIZES=..., NETOPS360_PERF_OUT=dir)
```

`netops perf run` (in `src/netops360/perf/runner.py`) does the following:

1. Records host facts.
2. Runs `pytest -m perf tests/perf` in a subprocess.
3. Optionally times the live exporter.
4. Writes `results.json` and `results.md` to `artifacts/evidence/perf/<UTC ts>/`.

The fakes stay in `tests/perf/`, which is clearly named and offline-only. Live code never imports them.

**Gating.** Perf tests carry `perf` + `slow` (+ `offline`) and are skipped unless selected with `-m perf` or `NETOPS360_PERF=1` (`tests/perf/conftest.py`). As a result:

- `make test-unit` never selects them.
- `make test` and `ci-local` only collect-and-skip them.

## Host

| CPUs | load 1/5/15 at start → end | RAM total / available | Python | git |
|---|---|---|---|---|
| 4 (EVE-NG host, shared with other labs) | 0.45 / 0.92 / 1.13 → 1.37 / 1.20 / 1.21 | 31.3 / 27.7 GiB | 3.12.16 | `cda55ad` + 13 uncommitted files (this work) |

The full lab (5 sonic-vs and 3 hosts), the telemetry stack, the exporter and the API were running during the run. The live timing needs them. They also add background load to every offline number.

## Results

### 1. Synthetic inventory: validate + derive + render

The generator is `tests/perf/perf_synthetic.py`. It builds valid intents with these shapes:

- spines: 2 / 4 / 8;
- every leaf to every spine;
- one host per leaf;
- no overlapping addresses.

Each size runs in **two fresh interpreters** with `PYTHONHASHSEED=1` and `2`. The manifest SHA-256 must match across them. CPU comes from `getrusage` of the child, and peak RSS from the child's own `VmHWM`.

| switches | spines/leaves/hosts | schema s | validate s | derive model s | derive expectations s | render (`render_environment`) s | pipeline s | CPU s | peak RSS MB | files | output MB | deterministic |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 5 | 2/3/3 | 0.001 | 0.001 | 0.001 | 0.000 | 0.006 | 0.007 | 0.17 | 34 | 24 | 0.04 | yes |
| 50 | 4/46/46 | 0.004 | 0.052 | 0.011 | 0.052 | 0.173 | 0.23 | 0.46 | 48 | 202 | 1.73 | yes |
| 500 | 8/492/492 | 0.082 | **15.9** | 0.50 | **10.9** | **17.7** | **33.7** | 44.8 | **1552** | 1998 | **190.4** | yes |

"Pipeline" is schema + validate + `render_environment`, which is what `netops generate` does. `render_environment` re-derives the model and the expectations internally. CPU and peak RSS cover the whole child process, which also ran the separately timed derive stages.

### 2. Bounded concurrent collection (simulated switches, injected latency)

The real `Poller`, `collect_device` and `DeadlineTransport` run against `LatencyTransport` fakes. Each fake answers the exporter's reads after a 10 ms delay and honours the per-command timeout like a subprocess timeout would.

Targets come from the real derivation (`build_environment` + `build_expectations` + `targets_from_generated`), and the fakes are in sync with intent, so every device validates. The asserted bound is list scheduling: `max(Σd/c, max d) ≤ cycle ≤ Σd/c + max d + slack`.

| switches | workers | reads/cycle | max reads/device | cycle s | bound s | peak in-flight |
|---|---|---|---|---|---|---|
| 5 | 4 | 35 | 7 | 0.144 | 0.089..0.666 | 4 |
| 5 | 16 | 35 | 7 | 0.073 | 0.072..0.595 | 5 |
| 50 | 4 | 614 | 50 | 1.649 | 1.60..2.70 | 4 |
| 50 | 16 | 614 | 50 | 0.822 | 0.53..1.47 | 16 |
| 500 | 4 | 10,364 | 496 | 37.5 | 37.3..44.8 | 4 |
| 500 | 16 | 10,364 | 496 | 13.6 | 11.0..17.2 | 16 |

Peak in-flight never exceeded the configured worker count, and it reached that count whenever there were more devices than workers.

**Per-device timeout.** Settings: 16 workers, 1 s budget, 2 ms per read. Every 10th switch is "slow": `supervisorctl` answers normally, then every later read takes 5 s.

| switches | slow | slowest slow device s | others complete | wide switches that timed out | cycle s | bound s |
|---|---|---|---|---|---|---|
| 5 | 1 | 1.000 | 4/4 | 0/0 | 1.001 | ≤ 1.57 |
| 50 | 5 | 1.000 | 45/45 | 0/0 | 1.052 | ≤ 1.90 |
| 500 | 50 | 1.087 | 442/450 | **8/8** | 7.0 | ≤ 8.1 |

Each slow device was marked `timeout`, stayed `up`, stopped at its budget (at most 1.087 s against the asserted 1.3 s), and blocked no other device. The 8 timed-out "wide" devices are the 492-port spines (see [Findings](#findings)).

### 3. Modest API load

Setup:

- The real FastAPI app runs under uvicorn on 127.0.0.1, in its **own process**, with a temp SQLite DB and the simulated 5-switch fabric (`tests/perf/api_server.py`).
- The load generator (httpx, asyncio) runs in the test process with N requests in flight.
- Each level issues max(100, 4N) GETs, rotating over `/api/v1/devices`, `/topology`, `/devices/leaf1/bgp`, `/incidents`, `/health` and `/metrics`, plus max(10, N/5) `POST /api/v1/plans`.

| clients | GETs | GET p50 / p95 ms | plan POSTs | POST p50 / p95 ms | 5xx | req/s | server CPU s | server peak RSS MB |
|---|---|---|---|---|---|---|---|---|
| 5 | 100 | 51.5 / 61.5 | 10 | 112 / 212 | 0 | 82.9 | 1.07 | 59 |
| 50 | 200 | 167.5 / 675.7 | 10 | 239 / 443 | 0 | 156.7 | 1.14 | 65 |
| 500 | 2000 | 3,337 / 12,600 | 100 | 1,593 / 2,941 | 0 | 94.3 | 5.42 | 97 |

Every GET returned 200 and every POST returned 201. Each POST persisted exactly one plan.

Throughput tops out around 150 req/s. Beyond that, extra concurrency only adds queueing latency: at 500 clients the p95 is 12.6 s. Sync endpoints run in the anyio threadpool, and the plan POSTs serialize on SQLite writes and on the simulated fabric's lock.

### 4. Worker restart recovery (extends the unit SIGKILL test)

1. A child worker hangs inside the leaf1 FRR write (`write_phase=in-flight`) and is killed with SIGKILL.
2. A survivor with the **real clock** polls `recover_orphans()` every 100 ms.
3. Settings: lease 5 s (the settings minimum), heartbeat 1 s. Three runs.

| detect (kill → classified) s, min / median / max | classifying call s (max) | verdict |
|---|---|---|
| 4.87 / 4.94 / 4.97 | 0.118 | `recovery-required` in all 3 runs; devices held; never re-claimed |

Detection time is the remaining lease. With the lab profile's `worker_lease_s: 30` it would be up to about 30 s. The detection time is derived from the configured lease; it was not measured with that profile.

### 5. Alert burst dedup

The burst is 1,000 Alertmanager-v4 alerts in 100 deliveries of 10, sent to the real webhook in sequential phases:

| phase | content | count |
|---|---|---|
| 1 | new firings | 200 |
| 2 | the same alerts re-grouped (different body) | 200 |
| 3 | byte-identical replays of phase 1 | 200 |
| 4 | resolutions | 100 |
| 5 | resolved-before-firing (out of order) | 100 |
| 6 | the late firings for phase 5 | 100 |
| 7 | older-episode stragglers | 100 |

Asserted, exactly:

- 200 incidents;
- outcomes: new_firing 200, duplicate 200, resolved 100, resolved_without_firing 100, stale_firing_after_resolved 100, stale_firing_older_episode 100;
- 80 accepted + 20 replay deliveries;
- `webhook_received_total` 100;
- `webhook_deduplicated_total` 700.

**Rate limiter.** The per-source token bucket defaults to 2 deliveries/s with a burst of 30. The throughput test raises it through Settings (`webhook_rate_per_s=10000`, `webhook_burst=10000`), the same way a profile file would. A second test keeps the **defaults** and checks that the burst is clipped.

| deliveries in flight | incidents | dedup total | counts exact | HTTP 5xx | wall s | alerts/s | delivery p50 / p95 ms | server CPU s |
|---|---|---|---|---|---|---|---|---|
| 1 (serial) | 200 | 700 | yes | 0 | 31.7 | 31.5 | 328 / 672 | 21.9 |
| 32 | 200 | 700 | yes | **5** | 19.9 | 50.2 | 1,903 / 5,333 | 57.1 |

**Default limiter:** 100 deliveries sent at once → 31 accepted, 69 rejected with 429 (in 2.4 s). The test also asserts that `webhook_received_total` equals the accepted count, so no rejected delivery was ingested.

### 6. Metric cardinality budget

One real polling cycle (drift stage included) runs against in-sync fakes, then the real `NetOpsCollector` exposition is parsed. The asserted budget per switch is `6·intent_ports + intended_peers + 40`; today the exact count is `6·ports + peers + 32`, and the test asserts that too. Process metrics (6 series) are excluded.

| switches | series | budget | per switch: leaf / spine | samples/s at 15 s scrape | exposition |
|---|---|---|---|---|---|
| 5 | **265** | 302 | 52 / 53 | 17.7 | 21 KB |
| 50 | 4,455 | 4,852 | 66 / 354 | 297 | 345 KB |
| 500 | 74,059 | 78,056 | 94 / 3,476 | 4,937 | 6.0 MB |

The 5-switch synthetic fabric has the full lab's shape, and its 265 series match the **265 `netops_*` series observed live** (`tests/unit/test_telemetry_exporter.py` budget note).

**Extrapolation.** Series grow with ports + peers. A spine carries one port and one peer per leaf, so spine series grow linearly with the leaf count and total series grow with spines × leaves. At 500 switches one scrape is 6 MB of text every 15 s.

### 7. Live read-only collection timing (real lab, real `docker exec`)

`netops telemetry exporter --env full --once` was run 5 times (4 workers, drift stage on). It only reads.

| run | process wall s | cycle s | slowest device s | devices up |
|---|---|---|---|---|
| 1 | 2.005 | 1.549 | 0.947 | 5/5 |
| 2 | 1.973 | 1.520 | 0.916 | 5/5 |
| 3 | 2.194 | 1.657 | 0.949 | 5/5 |
| 4 | 2.620 | 1.804 | 1.284 | 5/5 |
| 5 | 2.011 | 1.562 | 0.941 | 5/5 |

- Cycle: median 1.562 s (1.520 to 1.804).
- Per device: median 0.914 s over 25 samples.
- A switch issues 9 reads per cycle (supervisorctl, 3 port reads, link stats, BGP summary, route table, CONFIG_DB, FRR running config), so a live `docker exec` read costs about **0.1 s**. That is 10× the 10 ms injected in section 2.

## Findings

1. **Defect: concurrent webhook deliveries can return HTTP 500.** Found by the `concurrent32` burst (5 of 100 deliveries; in the other runs 6 and 8).
   - **Cause:** `reconcile_all` (`src/netops360/incidents/service.py`) reads incident state, then transitions it, outside one transaction. Two requests reconcile the same incident: one moves it OPEN → RESOLVED → CLOSED, and the other then attempts RESOLVED and raises `IncidentTransitionError(CLOSED -> RESOLVED)`. `reconcile_all` catches only `IncidentConflictError`/`NotFoundError`.
   - **Impact:** the transition guard keeps the data correct, and all counts above stay exact. The alerts were already committed, and Alertmanager's retry would be a harmless replay. Still, a 5xx on the alert path is wrong.
   - **Fix (not made here, outside this task's scope):** catch the transition error in `reconcile_all`, or re-check the state inside the store transaction.
   - The test is marked `xfail(strict=False)` with this explanation, so it turns into an XPASS when fixed.
2. **Webhook cost grows with the number of open incidents.** Serial throughput is about 32 alerts/s (328 ms p50 per 10-alert delivery). Byte-identical replays, which are a no-op ingest, also cost about 350 ms each with 200 incidents open. Every delivery runs `reconcile_all` over all active incidents. That is fine for the lab (a handful of incidents) but quadratic in a real storm.
3. **Validation and expectations are O(n²).** At 500 switches:
   - `_check_overlaps` compares every pair of subnets (about 3,000 objects, 16 s);
   - `build_expectations` builds per-leaf route expectations (leaves² × spines) and every host pair (121k reachability entries), taking 11 s and producing a **181 MB `expectations.json`** out of 190 MB total;
   - peak RSS is 1.55 GB.

   Fine at lab scale (0.23 s at 50 switches). A sweep-line overlap check and a compact expectations format would be needed beyond about 100 switches.
4. **Per-port reads do not scale on wide switches.** The exporter reads APPL_DB `PORT_TABLE` with one `docker exec` per port.
   - A 492-port spine issues 496 reads. At the live ~0.1 s per read that is about 50 s, far beyond the 10 s per-device timeout, so such a spine would never complete a poll. The simulated run reproduces this: 8/8 spines timed out at 2 ms per read with a 1 s budget.
   - The whole 500-switch fabric needs 10,364 reads per cycle, about 65 s at 16 workers and 0.1 s per read. That exceeds the 15 s scrape interval. A batched read (one `redis-cli` pipeline or `HGETALL` loop per device) is the obvious fix if the design ever leaves lab scale.
5. **The collector itself is not the bottleneck at lab scale.** Collector CPU was 0.2 s per cycle at 50 switches and 7.6 to 16.6 s at 500. The cycle stays within the list-scheduling bound, so the concurrency limit and the deadlines behave as designed.

## Method notes and limitations

- **Virtual and single-host.** Everything ran on one 4-core host shared with EVE-NG and the running lab. The numbers are indicative of this host, not of a deployment. They are single runs, apart from the 3 recovery runs, 5 live runs and 2 processes per generation size.
- **Simulated devices for scale.** Collection, cardinality, API and alert tests use offline fakes (`tests/perf/perf_fakes.py`, `tests/sim_fabric.py`). The injected 10 ms or 2 ms is a parameter, not a measurement of SONiC or `docker exec`; section 7 is the only live measurement. The synthetic 50/500-switch fabrics exist only as data and were never deployed. sonic-vs at that size would not fit on this host.
- **API.** The server is a separate process, but the client still runs on the same host and competes for the same 4 cores. Device reads go to the simulated fabric, so there is no device latency in these numbers.
- **Process CPU and RSS.** In-process tests (collection, cardinality) report the pytest process's CPU delta. Their RSS would be cumulative, so it is not reported. Generation and API server numbers come from dedicated child processes.
  - `VmHWM` is used instead of `ru_maxrss` because on Linux `ru_maxrss` survives fork+exec. The first run reported 965 MB for the 5-switch child because the pytest parent held the 500-switch targets when it forked.
- **Worker recovery** uses the minimum lease (5 s). The detection time scales with `worker_lease_s`.
- **No forwarding claims.** Nothing here says anything about ASIC hashing, line rate, QoS/PFC/ECN, optics or hardware convergence.
