# NetOps360 perf/scale run 20261129T100602Z

Simulated devices for scale; nothing here measures ASIC forwarding. See docs/performance.md for method and limitations.

## Host

| cpu_count | load 1/5/15 (start) | mem total GiB | mem avail GiB | python | git revision | dirty files |
|---|---|---|---|---|---|---|
| 4 | 1.63 / 1.5 / 1.66 | 31.3 | 27.6 | 3.12.16 | c2fd42ef3a10 | 45 |

pytest: exit 0, {'passed': 19, 'deselected': 4}, wall 268.0 s

## Synthetic inventory: validate + derive + render

| switches | spines/leaves/hosts | schema s | validate s | derive model s | derive expectations s | render_environment s | pipeline s | process CPU s | peak RSS MB | files | output MB | deterministic |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 5 | 2/3/3 | 0.001 | 0.001 | 0.001 | 0.000 | 0.006 | 0.007 | 0.186 | 34.0 | 24 | 0.040 | yes |
| 50 | 4/46/46 | 0.004 | 0.052 | 0.011 | 0.052 | 0.173 | 0.230 | 0.462 | 48.1 | 202 | 1.730 | yes |
| 500 | 8/492/492 | 0.143 | 16.6 | 0.499 | 10.6 | 18.0 | 34.7 | 45.5 | 1552.3 | 1998 | 190.4 | yes |

## Bounded concurrent collection (simulated devices, injected latency)

| switches | workers | latency/cmd s | commands | max cmds/device | cycle s | bound low..high s | peak in-flight | CPU s |
|---|---|---|---|---|---|---|---|---|
| 5 | 4 | 0.010 | 25 | 5 | 0.103 | 0.064..0.618 | 4 | 0.003 |
| 5 | 16 | 0.010 | 25 | 5 | 0.052 | 0.051..0.568 | 5 | 0.003 |
| 50 | 4 | 0.010 | 250 | 5 | 0.700 | 0.671..1.264 | 4 | 0.144 |
| 50 | 16 | 0.010 | 250 | 5 | 0.209 | 0.164..0.732 | 16 | 0.049 |
| 500 | 4 | 0.010 | 2500 | 5 | 17.1 | 16.84..18.525 | 4 | 14.1 |
| 500 | 16 | 0.010 | 2500 | 5 | 7.403 | 7.224..9.025 | 16 | 7.085 |

### Per-device timeout

| switches | timeout s | slow devices | slowest slow device s | fast devices complete | wide (>500 reads) timed out | cycle s | bound high s |
|---|---|---|---|---|---|---|---|
| 5 | 1.000 | 1 | 1.000 | 4 | 0/0 | 1.001 | 1.566 |
| 50 | 1.000 | 5 | 1.000 | 45 | 0/0 | 1.035 | 1.853 |
| 500 | 1.000 | 50 | 1.130 | 450 | 0/0 | 6.348 | 7.309 |

## Modest API load (uvicorn on 127.0.0.1, temp SQLite, simulated fabric)

| clients | GETs | GET p50 ms | GET p95 ms | plan POSTs | POST p50 ms | POST p95 ms | 5xx rate | req/s | server CPU s | server peak RSS MB |
|---|---|---|---|---|---|---|---|---|---|---|
| 5 | 100 | 50.3 | 64.3 | 10 | 123.7 | 368.9 | 0.000 | 79.9 | 1.093 | 59.3 |
| 50 | 200 | 165.9 | 721.8 | 10 | 232.0 | 351.2 | 0.000 | 156.8 | 1.045 | 65.7 |
| 500 | 2000 | 3634.3 | 11913.8 | 100 | 1989.0 | 3763.1 | 0.000 | 92.1 | 5.546 | 96.7 |

## Worker restart recovery (SIGKILL mid-write)

| runs | lease s | detect s (min/median/max) | classify call s (max) | verdict |
|---|---|---|---|---|
| 3 | 5 | 4.891 / 4.973 / 4.973 | 0.141 | recovery-required |

## Alert burst dedup (1,000 alerts, 100 deliveries)

| in flight | incidents | dedup total | counts exact | HTTP 5xx | wall s | alerts/s | delivery p50 ms | delivery p95 ms | server CPU s |
|---|---|---|---|---|---|---|---|---|---|
| 1 | 200 | 700 | yes | 0 | 18.1 | 55.3 | 180.0 | 355.7 | 10.7 |
| 32 | 200 | 700 | yes | 0 | 15.8 | 63.2 | 1312.3 | 3359.2 | 14.2 |

Default limiter ({'webhook_burst': 30, 'webhook_rate_per_s': 2.0}): 100 sent -> 31 accepted, 69 rejected 429 in 2.161 s; rejected deliveries never ingested.

## Metric cardinality (exporter, in-sync simulated switches)

| switches | series | budget | per switch (mean) | leaf series | spine series | samples/s @15 s | exposition KB |
|---|---|---|---|---|---|---|---|
| 5 | 265 | 302 | 52.4 | 52 | 53 | 17.7 | 21.2 |
| 50 | 4455 | 4852 | 89.0 | 66 | 354 | 297.0 | 344.5 |
| 500 | 74059 | 78056 | 148.1 | 94 | 3476 | 4937.3 | 6033.4 |

