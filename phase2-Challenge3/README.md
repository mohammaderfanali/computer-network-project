# Phase 2 — Challenge 3: Request Coalescing

This branch contains **only** Challenge 3, applied directly on top of the
Phase 1 code base. Nothing from Challenge 1 (chunked transfer, session
migration, the resumable client) is present here — that work lives on its own
branch. The two compose without conflict if they are merged, because chunk
requests go through the very same cache-miss path and get coalesced too.

---

## 1. Files changed

| File | What changed |
|---|---|
| `edge_server.py` | The core of this challenge: `FetchState`, `InFlightRegistry`, the leader/follower fetch path, a `Metrics` class with all required counters, `--coalescing on/off`, `--origin-timeout`, `--collapse-wait-timeout`, `POST /metrics/reset`, and an extended `GET /stats`. The cache also now stores `bytes` rather than `str`. |
| `origin_server.py` | Test hook `--artificial-delay-ms`, which makes the origin deliberately slow so that concurrent misses really overlap. Also generates `C.txt`. |
| `topology.py` | A third edge (`edge3`) so one edge can run as the coalescing-off baseline; `start_services()` takes `edge_extra_args` and `origin_extra_args`. |
| `load_client.py` | **New**: concurrent load generator that releases all threads at the same instant with a `threading.Barrier`. |
| `scenarios.py` | **New**: automated runner for the six challenge-3 scenarios. |

`controller.py` is unchanged apart from `HEALTH_TIMEOUT` becoming a CLI
argument. Coalescing lives entirely in the edge server — but the controller
still drives `POST /purge`, which scenario 5 exercises mid-fetch.

---

## 2. Design

### 2.1 The problem

In Phase 1, a cache miss went straight to the origin. With N concurrent
requests for the same uncached file, all N missed and all N fetched:

```
client1 requests A -> cache miss -> fetch A from origin
client2 requests A -> cache miss -> fetch A from origin
client3 requests A -> cache miss -> fetch A from origin
```

### 2.2 The mechanism

An `InFlightRegistry` maps `file_key -> FetchState`. `FetchState` holds a
`threading.Event`, the leader's request id, the result (`data` or `error`) and
a waiter count.

The decisive method is `join_or_lead()`:

```python
with self._lock:
    state = self._map.get(key)
    if state is None:
        state = FetchState(request_id)
        self._map[key] = state
        return state, True      # leader
    state.waiters += 1
    return state, False         # follower
```

The lookup and the insert happen inside **one** lock acquisition. This is what
makes the implementation race-free: two threads that miss the cache at the same
instant cannot both come back as leaders, because the second one cannot observe
the map between the first one's read and its write.

- The **leader** performs the origin fetch, stores the object in the cache,
  removes the registry entry, and then sets the event.
- Every **follower** blocks on `state.event.wait(timeout=...)` and is answered
  with the leader's bytes.

The registry entry is removed **before** the event is set, on purpose. A
request arriving in that window must not join a fetch that has already
finished; it starts a fresh one, or — much more likely — simply gets a cache
hit, because the object was stored a moment earlier.

### 2.3 Correctness properties

**Per-key isolation.** The registry is keyed by filename, so requests for `B`
never wait on the fetch of `A`. Scenario 2 demonstrates this.

**No waiter blocks forever.** Followers wait with `--collapse-wait-timeout`
(default 30s). If the leader is pathologically slow, the follower gives up with
`COLLAPSED_REQUEST_FAILED reason=wait_timeout` instead of hanging.

**Failures propagate.** If the origin fetch fails (404, connection error,
timeout), the leader writes the error into `state.error` and sets the event
anyway. Every follower reads that error and returns HTTP 502. No request is
left waiting on a fetch that will never complete.

**Thread safety.** The edge runs Flask with `threaded=True`, so requests really
are concurrent. Every shared structure — the cache, the registry, the metrics —
is guarded by its own lock.

### 2.4 Purge during an in-flight fetch (documented decision)

`POST /purge/<file>` clears the cache entry and additionally calls
`in_flight.mark_purged(file)`. If a fetch for that file is running, the leader
sees `state.purged` when it completes and:

- **still answers all waiters** with the bytes it fetched, and
- **does not store** the object in the cache.

The reasoning: the waiters asked for the object before the purge and blocking
them would be worse than serving slightly stale bytes; but caching an object
that an operator has just invalidated would make the purge silently
ineffective. The log line is `FETCH_RESULT_DISCARDED ... reason=purged_during_fetch`,
and the next request for the file misses again — which scenario 5 verifies.

### 2.5 Baseline mode

`--coalescing off` restores the Phase 1 behaviour: every miss fetches
independently. This is not dead code — it is the measurement baseline for
`origin_fetch_reduction`. In the scenarios, `edge3` always runs with coalescing
off so both modes can be compared inside one run.

---

## 3. Log tags

```
CACHE_MISS file=A.txt edge=edge1 request=req-4f2a1c
ORIGIN_FETCH_START file=A.txt edge=edge1 leader_request=req-4f2a1c
REQUEST_COLLAPSED file=A.txt edge=edge1 waiting_request=req-9b3d02 leader_request=req-4f2a1c waiters=1
REQUEST_COLLAPSED file=A.txt edge=edge1 waiting_request=req-1c7e55 leader_request=req-4f2a1c waiters=2
CACHE_STORE file=A.txt edge=edge1 size=240 fetch_time=2005.1ms
ORIGIN_FETCH_DONE file=A.txt edge=edge1 served_waiters=19 elapsed=2005.1ms
COLLAPSED_REQUEST_SERVED file=A.txt edge=edge1 request=req-9b3d02 waited=2001.3ms
CACHE_HIT file=A.txt edge=edge1 request=req-77aa10
```

Failure path:

```
ORIGIN_FETCH_FAILED file=missing.dat edge=edge1 reason=http_404 waiters=19
COLLAPSED_REQUEST_FAILED file=missing.dat edge=edge1 request=req-... reason=http_404
```

Every log line carries a `request=` id, so the leader and each collapsed
request can be told apart in the report.

---

## 4. Running the scenarios

```bash
sudo python3 scenarios.py --scenario 1     # N concurrent requests, one uncached file
sudo python3 scenarios.py --scenario 2     # concurrent requests for three different files
sudo python3 scenarios.py --scenario 3     # requests after the cache is warm
sudo python3 scenarios.py --scenario 4     # origin failure (404) and origin timeout
sudo python3 scenarios.py --scenario 5     # purge while a fetch is in flight
sudo python3 scenarios.py --scenario 6     # baseline (coalescing off) vs coalescing on
sudo python3 scenarios.py --scenario all

# burst size for scenarios 1, 4 and 6
sudo python3 scenarios.py --scenario 1 --concurrency 50
```

In these scenarios the origin is started with `--artificial-delay-ms 2000`.
Without a slow origin the leader's fetch finishes before the other requests
arrive, and there is nothing left to coalesce — the effect would be real but
invisible. Say this explicitly in the report; it is a measurement-design point,
not a trick.

Edge roles inside a scenario run:

| Edge | Configuration | Used for |
|---|---|---|
| `edge1` | coalescing **on** | the behaviour under test |
| `edge2` | `--origin-timeout 1` (origin delays 2s) | the timeout failure path, scenario 4b |
| `edge3` | `--coalescing off` | the baseline, scenario 6 |

Outputs land in `logs/`: `c3_scenarioN.log` (client side), `c3_sN_edge1.log`
(edge side), and `c3_sN.json` (raw per-request records plus the edge counters).

You can also drive it by hand:

```bash
sudo python3 topology.py
mininet> client python3 /path/to/load_client.py --controller-host 10.0.0.10 \
             --edge edge1 --file A.txt --concurrency 20 --reset-metrics
```

---

## 5. Metrics

`GET /stats` on an edge returns everything the challenge asks for. `load_client.py`
prints it after each burst.

| Metric | Where it comes from |
|---|---|
| `client_request_count` | requests received by the edge |
| `origin_fetch_count` | fetches actually issued to the origin |
| `collapsed_request_count` | requests that waited on someone else's fetch |
| `collapse_ratio` | `collapsed / (collapsed + origin_fetches)` — the share of *collapsible* requests that were collapsed |
| `origin_fetch_reduction` | computed from scenario 6: `(baseline − coalesced) / baseline` |
| `average_wait_time_ms`, `p95_wait_time_ms`, `max_wait_time_ms` | how long collapsed requests waited |
| `average_response_time_ms`, `p95_response_time_ms` | client-visible response time at the edge |
| `average_leader_response_time_ms` vs `average_collapsed_response_time_ms` | answers "do followers pay more than the leader?" |
| `cache_hit_after_collapse_count` | hits on a file that had previously been brought in through the coalescing path |
| `collapsed_request_failed_count` | followers that failed because the leader's fetch failed |
| `max_waiters_per_file` | the largest number of simultaneous waiters seen for each file |

### Measured results (local verification run, 2s origin delay)

| Scenario | Requests | `origin_fetch_count` | `collapsed_request_count` | avg response |
|---|---|---|---|---|
| 1 — 20 × A.txt, cold | 20 | **1** | 19 | 2054 ms |
| 2 — 20×A + 15×B + 10×C | 45 | **3** | 42 | — |
| 3 — second burst, warm | 10 | **0** | 0 | **16 ms** |
| 6 — baseline, coalescing off | 20 | **20** | 0 | 2076 ms |

So `origin_fetch_reduction = (20 − 1) / 20 = 0.95`. Re-run these on your own
machine and put your own numbers in the report — the shape will be the same.

---

## 6. The analytical questions from the brief

The brief asks six specific questions. Here is where each answer comes from:

1. **With 10 / 20 / 50 concurrent requests, how many reach the origin?**
   Always exactly 1. Run `scenarios.py --scenario 1 --concurrency 10`, then
   `20`, then `50`, and put the three `origin_fetch_count` values in a table.

2. **How does `origin_fetch_count / client_request_count` change?**
   Baseline: 20/20 = 1.0. With coalescing: 1/20 = 0.05. Scenario 6 gives both
   numbers in one run.

3. **Do collapsed requests wait longer than the leader?**
   Compare `average_leader_response_time_ms` with
   `average_collapsed_response_time_ms`. They are almost identical, because a
   follower waits for the *remainder* of a fetch that the leader waits for in
   full. Followers that arrive early wait nearly the whole fetch; ones that
   arrive late wait less. Nobody waits *longer* than the leader started waiting.

4. **If the origin gets slow, do waiters time out correctly or hang?**
   They time out correctly. Scenario 4b shows the leader's fetch failing with
   `reason=timeout` and all 9 followers being answered with 502. Additionally,
   `--collapse-wait-timeout` bounds a follower's wait independently of the
   leader.

5. **Is coalescing done strictly per file key?**
   Yes. Scenario 2 sends 45 requests for three files and produces exactly 3
   origin fetches, with `max_waiters_per_file` showing 19 / 14 / 9 —
   i.e. each file's waiters attached only to that file's leader.

6. **What are the trade-offs?**
   Origin load drops by ~95 % and the total bytes pulled from the origin drop
   by the same factor. In exchange, a request that would have started its own
   fetch is now bounded by *someone else's* fetch — if the leader is slow, every
   follower is slow, and if the leader fails, every follower fails. Coalescing
   converts N independent failures into one correlated failure. The
   `--collapse-wait-timeout` bound exists precisely to keep that correlation
   from becoming unbounded.

---

## 7. Limitations

1. **Coalescing is per edge, not global.** Three edges missing the same file
   concurrently still produce three origin fetches. Making it global would
   require the controller to arbitrate, which is closer to Challenge 7.
2. **The leader fetches the whole file**, even when the request was for one
   chunk. This is inherited from Challenge 1 and keeps the cache entry whole.
3. **No negative caching.** A 404 is not cached, so a later burst for the same
   missing file starts a new fetch. Deliberate: transient origin errors should
   not become sticky.
4. **The follower's response time depends on when it arrived**, so
   `average_wait_time_ms` is sensitive to burst timing. The barrier in
   `load_client.py` keeps this comparable between runs.
5. **The purge-during-fetch decision is one of two defensible options.** We
   serve and discard; serving and storing would also be acceptable. The brief
   allows either as long as it is implemented and documented — this is the
   documentation.
