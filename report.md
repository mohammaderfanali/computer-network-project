# Challenge 3 — Request Coalescing: measured results

Generated from `/home/mohammadreza/sharif_univercity/term6/CN/project/computer-network-project/logs` — 8 burst(s).

## 1. Every burst at a glance

| scenario | burst | edge | coalescing | sent | ok/fail | origin_fetches | collapsed | collapse_ratio | avg rt (ms) | p95 rt (ms) |
|---|---|---|---|---|---|---|---|---|---|---|
| scenario_1 | c3_s1 | edge1 | on | 20 | 20/0 | 1 | 19 | 0.95 | 3347.96 | 3361.59 |
| scenario_2 | c3_s2 | edge1 | on | 45 | 45/0 | 3 | 42 | 0.933 | 3349.77 | 3378.81 |
| scenario_3 | c3_s3 * | edge1 | on | 10 | 10/0 | 1 | 9 | 0.9 | 86.62 | 94.55 |
| scenario_4 | c3_s4a | edge1 | on | 20 | 0/20 | 1 | 19 | 0.95 | — | — |
| scenario_4 | c3_s4b | edge2 | on | 10 | 0/10 | 1 | 9 | 0.9 | — | — |
| scenario_5 | c3_s5 | edge1 | on | 15 | 15/0 | 1 | 14 | 0.933 | 3343.78 | 3352.49 |
| scenario_6 | c3_s6_baseline | edge3 | off | 20 | 20/0 | 20 | 0 | 0 | 3373.75 | 3388.72 |
| scenario_6 | c3_s6_coalesced | edge1 | on | 20 | 20/0 | 1 | 19 | 0.95 | 3344.9 | 3359.12 |

`*` = this burst ran without `--reset-metrics`, so the edge-side columns are cumulative since the previous reset, not per-burst. `sent` and the response times are always per-burst (they come from the client side).

## 2. Required metrics, per burst

The metric names follow the project brief; the values are read straight from each edge's `GET /stats` snapshot.

| metric | scenario_1/c3_s1 | scenario_2/c3_s2 | scenario_3/c3_s3 * | scenario_4/c3_s4a | scenario_4/c3_s4b | scenario_5/c3_s5 | scenario_6/c3_s6_baseline | scenario_6/c3_s6_coalesced |
|---|---|---|---|---|---|---|---|---|
| client_request_count | 20 | 45 | 20 | 20 | 10 | 15 | 20 | 20 |
| origin_fetch_count | 1 | 3 | 1 | 1 | 1 | 1 | 20 | 1 |
| collapsed_request_count | 19 | 42 | 9 | 19 | 9 | 14 | 0 | 19 |
| collapse_ratio | 0.95 | 0.933 | 0.9 | 0.95 | 0.9 | 0.933 | 0 | 0.95 |
| average_wait_time_ms | 3249.69 | 3218.92 | 3253.06 | 3240.29 | 1821.68 | 3251.77 | — | 3247.22 |
| p95_wait_time_ms | 3260.51 | 3238.33 | 3262.04 | 3250.13 | 1828.14 | 3261.31 | — | 3259.37 |
| max_wait_time_ms | 3263.42 | 3242.15 | 3262.04 | 3252.66 | 1828.14 | 3263.39 | — | 3259.67 |
| average_response_time_ms | 3256.75 | 3239.17 | 1631.24 | 3247.22 | 1826.98 | 3258.86 | 3279.01 | 3254.73 |
| p95_response_time_ms | 3268.9 | 3263.1 | 3264.92 | 3257.44 | 1830.8 | 3270.46 | 3294.29 | 3268 |
| cache_hits | 0 | 0 | 10 | 0 | 0 | 0 | 0 | 0 |
| cache_misses | 20 | 45 | 10 | 20 | 10 | 15 | 20 | 20 |
| cache_hit_ratio | 0 | 0 | 0.5 | 0 | 0 | 0 | 0 | 0 |
| cache_hit_after_collapse_count | 0 | 0 | 10 | 0 | 0 | 0 | 0 | 0 |
| collapsed_request_failed_count | 0 | 0 | 0 | 19 | 9 | 0 | 0 | 0 |
| origin_fetch_failed_count | 0 | 0 | 0 | 1 | 1 | 0 | 0 | 0 |
| max_waiters_per_file | A.txt=19 | A.txt=19, B.txt=14, C.txt=9 | A.txt=9 | missing.dat=19 | B.txt=9 | C.txt=14 | — | A.txt=19 |

## 3. origin_fetch_reduction (baseline vs coalescing)

| baseline burst | coalesced burst | origin fetches (base) | origin fetches (coalesced) | origin_fetch_reduction | avg rt base (ms) | avg rt coalesced (ms) | response time improvement |
|---|---|---|---|---|---|---|---|
| scenario_6/c3_s6_baseline | scenario_6/c3_s6_coalesced | 20 | 1 | 0.95 | 3373.75 | 3344.9 | 0.009 |

`origin_fetch_reduction = (baseline − coalesced) / baseline`

## 4. Does a collapsed request pay more than the leader?

| burst | avg leader rt (ms) | avg collapsed rt (ms) | difference | avg wait (ms) | p95 wait (ms) |
|---|---|---|---|---|---|
| scenario_1/c3_s1 | 3261.67 | 3256.49 | -5.18 | 3249.69 | 3260.51 |
| scenario_2/c3_s2 | 3262.06 | 3237.53 | -24.53 | 3218.92 | 3238.33 |
| scenario_3/c3_s3 | 3264.92 | 3259.69 | -5.23 | 3253.06 | 3262.04 |
| scenario_5/c3_s5 | 3265.85 | 3258.36 | -7.49 | 3251.77 | 3261.31 |
| scenario_6/c3_s6_baseline | 3279.01 | — | — | — | — |
| scenario_6/c3_s6_coalesced | 3263.88 | 3254.25 | -9.63 | 3247.22 | 3259.37 |

A follower waits for the *remainder* of a fetch that the leader waits for in full, so the difference should be small and can even be negative for followers that arrived late.

## 5. Failure paths

| burst | sent | failed | client-side reasons | origin_fetch_failed | collapsed_request_failed |
|---|---|---|---|---|---|
| scenario_4/c3_s4a | 20 | 20 | http_404=20 | 1 | 19 |
| scenario_4/c3_s4b | 10 | 10 | timeout=10 | 1 | 9 |

The point to make in the write-up: `failed` equals `sent` while `origin_fetch_failed` stays at 1. One real attempt, one real failure, and every waiter told about it — nobody hangs.

## 6. Origin load as concurrency grows

| burst | concurrent requests | origin fetches | origin_fetch / client_request |
|---|---|---|---|
| scenario_1/c3_s1 | 20 | 1 | 0.05 |
| scenario_2/c3_s2 | 45 | 3 | 0.067 |
| scenario_3/c3_s3 | 10 | 1 | 0.1 |
| scenario_4/c3_s4a | 20 | 1 | 0.05 |
| scenario_4/c3_s4b | 10 | 1 | 0.1 |
| scenario_5/c3_s5 | 15 | 1 | 0.067 |
| scenario_6/c3_s6_coalesced | 20 | 1 | 0.05 |

Re-run scenario 1 with `--concurrency 10`, `20` and `50` to fill this table with the three data points the brief asks for.

## 7. Per-key isolation

| burst | max waiters per file | distinct files fetched from origin |
|---|---|---|
| scenario_1/c3_s1 | A.txt=19 | 1 |
| scenario_2/c3_s2 | A.txt=19, B.txt=14, C.txt=9 | 3 |
| scenario_3/c3_s3 | A.txt=9 | 1 |
| scenario_4/c3_s4a | missing.dat=19 | 1 |
| scenario_4/c3_s4b | B.txt=9 | 1 |
| scenario_5/c3_s5 | C.txt=14 | 1 |
| scenario_6/c3_s6_coalesced | A.txt=19 | 1 |

Each file's waiters attach only to that file's leader, which is what makes coalescing per file key rather than global.
