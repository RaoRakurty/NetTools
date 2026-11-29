# NetOps360 perf/scale run 20261129T090734Z

Simulated devices for scale; nothing here measures ASIC forwarding. See docs/performance.md for method and limitations.

## Host

| cpu_count | load 1/5/15 (start) | mem total GiB | mem avail GiB | python | git revision | dirty files |
|---|---|---|---|---|---|---|
| 4 | 0.45 / 0.92 / 1.13 | 31.3 | 27.7 | 3.12.16 | cda55ad832e3 | 13 |

pytest: exit 0, {'passed': 18, 'xfailed': 1}, wall 310.1 s

**Expected failures (known defects):**

- `XFAIL tests/perf/test_perf_alert_burst.py::test_alert_burst_dedup_is_exact[concurrent32] - known defect: concurrent reconcile_all race returns 500 (see comment)`

## Synthetic inventory: validate + derive + render

| switches | spines/leaves/hosts | schema s | validate s | derive model s | derive expectations s | render_environment s | pipeline s | process CPU s | peak RSS MB | files | output MB | deterministic |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 5 | 2/3/3 | 0.001 | 0.001 | 0.001 | 0.000 | 0.006 | 0.007 | 0.173 | 34.0 | 24 | 0.040 | yes |
| 50 | 4/46/46 | 0.004 | 0.052 | 0.011 | 0.052 | 0.173 | 0.230 | 0.463 | 48.1 | 202 | 1.730 | yes |
| 500 | 8/492/492 | 0.082 | 15.9 | 0.497 | 10.9 | 17.7 | 33.7 | 44.8 | 1552.4 | 1998 | 190.4 | yes |

## Bounded concurrent collection (simulated devices, injected latency)

| switches | workers | latency/cmd s | commands | max cmds/device | cycle s | bound low..high s | peak in-flight | CPU s |
|---|---|---|---|---|---|---|---|---|
| 5 | 4 | 0.010 | 35 | 7 | 0.144 | 0.089..0.666 | 4 | 0.004 |
| 5 | 16 | 0.010 | 35 | 7 | 0.073 | 0.072..0.595 | 5 | 0.005 |
| 50 | 4 | 0.010 | 614 | 50 | 1.649 | 1.6..2.696 | 4 | 0.190 |
| 50 | 16 | 0.010 | 614 | 50 | 0.822 | 0.527..1.469 | 16 | 0.145 |
| 500 | 4 | 0.010 | 10364 | 496 | 37.5 | 37.308..44.813 | 4 | 16.6 |
| 500 | 16 | 0.010 | 10364 | 496 | 13.6 | 10.956..17.231 | 16 | 7.572 |

### Per-device timeout

| switches | timeout s | slow devices | slowest slow device s | fast devices complete | wide (>500 reads) timed out | cycle s | bound high s |
|---|---|---|---|---|---|---|---|
| 5 | 1.000 | 1 | 1.000 | 4 | 0/0 | 1.001 | 1.566 |
| 50 | 1.000 | 5 | 1.000 | 45 | 0/0 | 1.052 | 1.899 |
| 500 | 1.000 | 50 | 1.087 | 442 | 8/8 | 6.996 | 8.143 |

## Modest API load (uvicorn on 127.0.0.1, temp SQLite, simulated fabric)

| clients | GETs | GET p50 ms | GET p95 ms | plan POSTs | POST p50 ms | POST p95 ms | 5xx rate | req/s | server CPU s | server peak RSS MB |
|---|---|---|---|---|---|---|---|---|---|---|
| 5 | 100 | 51.5 | 61.5 | 10 | 112.0 | 212.4 | 0.000 | 82.9 | 1.074 | 59.0 |
| 50 | 200 | 167.5 | 675.7 | 10 | 239.2 | 442.8 | 0.000 | 156.7 | 1.139 | 64.8 |
| 500 | 2000 | 3336.8 | 12600.2 | 100 | 1593.2 | 2941.2 | 0.000 | 94.3 | 5.419 | 96.6 |

## Worker restart recovery (SIGKILL mid-write)

| runs | lease s | detect s (min/median/max) | classify call s (max) | verdict |
|---|---|---|---|---|
| 3 | 5 | 4.866 / 4.937 / 4.969 | 0.118 | recovery-required |

## Alert burst dedup (1,000 alerts, 100 deliveries)

| in flight | incidents | dedup total | counts exact | HTTP 5xx | wall s | alerts/s | delivery p50 ms | delivery p95 ms | server CPU s |
|---|---|---|---|---|---|---|---|---|---|
| 1 | 200 | 700 | yes | 0 | 31.7 | 31.5 | 327.9 | 672.1 | 21.9 |
| 32 | 200 | 700 | yes | 5 | 19.9 | 50.2 | 1903.2 | 5333.1 | 57.1 |

Default limiter ({'webhook_burst': 30, 'webhook_rate_per_s': 2.0}): 100 sent -> 31 accepted, 69 rejected 429 in 2.409 s; rejected deliveries never ingested.

## Metric cardinality (exporter, in-sync simulated switches)

| switches | series | budget | per switch (mean) | leaf series | spine series | samples/s @15 s | exposition KB |
|---|---|---|---|---|---|---|---|
| 5 | 265 | 302 | 52.4 | 52 | 53 | 17.7 | 21.2 |
| 50 | 4455 | 4852 | 89.0 | 66 | 354 | 297.0 | 344.5 |
| 500 | 74059 | 78056 | 148.1 | 94 | 3476 | 4937.3 | 6033.4 |

## Live read-only collection timing (full lab, real docker exec)

| run | exit | process wall s | cycle s | devices up | slowest device s |
|---|---|---|---|---|---|
| 1 | 0 | 2.005 | 1.549 | 5/5 | 0.947 |
| 2 | 0 | 1.973 | 1.520 | 5/5 | 0.916 |
| 3 | 0 | 2.194 | 1.657 | 5/5 | 0.949 |
| 4 | 0 | 2.620 | 1.804 | 5/5 | 1.284 |
| 5 | 0 | 2.011 | 1.562 | 5/5 | 0.941 |

cycle s: {'n': 5, 'min': 1.52, 'median': 1.562, 'max': 1.804}; per-device s: {'n': 25, 'min': 0.645, 'median': 0.914, 'max': 1.284}

