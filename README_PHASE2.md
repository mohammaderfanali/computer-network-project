# Phase 2 — Challenge 1: Session Migration and Seamless Failover

This document is the run guide and the design write-up for Challenge 1.
Everything is built on top of the existing Phase 1 code (Python + Flask +
Mininet); the file layout is unchanged.

---

## 1. Summary of changes relative to Phase 1

| File | What changed |
|---|---|
| `origin_server.py` | New endpoint `GET /meta/<filename>` returning the `size` and `sha256` of the master copy. A large sample file (`large_file.bin`) is now generated automatically. |
| `edge_server.py` | The cache stores `bytes` instead of `str`; `GET /file/<name>` accepts `?offset=&length=` and returns only that byte range; new response headers `X-Cache`, `X-File-Size`, `X-Chunk-Offset`, `X-Chunk-Length`; test hook `--simulate-truncate-after`. |
| `controller.py` | New endpoint `GET /file-info?filename=`; `HEALTH_TIMEOUT` became the `--health-timeout` argument (default 3s). |
| `client.py` | Rewritten: download session, chunk-by-chunk transfer, three failure-detection modes, retries, migration to a healthy edge, resume from the last good offset, SHA256 verification, metrics table. |
| `topology.py` | Added `edge3` (10.0.0.4) — scenario 4 needs two consecutive failures, which is impossible with only two edges. Services are now started with `sys.executable` so the project also works from a virtualenv. |
| `scenarios.py` | **New file**: runs each test scenario end to end and injects the failure at the right moment. |

---

## 2. Design of the session migration

### 2.1 Download session

`DownloadSession` in `client.py` holds:

```
session_id      unique id (sess-xxxxxxxx)
filename        file being downloaded
file_size       authoritative size (from the controller)
expected_sha256 checksum of the master copy (from the controller)
chunk_size      chunk size (default 65536)
offset          last successful byte offset  <- the core of the recovery
current_edge    edge currently being used
state           created | downloading | migrating | done | failed
```

Session state lives **only on the client**. Edge servers stay stateless, and
that is exactly what makes migration possible: any healthy edge can serve any
chunk without knowing anything about the ongoing session.

### 2.2 Chunk and offset format

```
GET /file/<filename>?offset=<byte_offset>&length=<chunk_size>
```

- `offset` is a byte offset from the start of the file, not a chunk index.
- Expected size of each chunk: `expected_size = min(chunk_size, file_size - offset)`
  (the last chunk is usually smaller).
- The offset advances **only** after a chunk arrives completely and correctly.
- Without the `offset` parameter the Phase 1 behaviour (whole file in one
  response) is preserved, so nothing from Phase 1 breaks.

### 2.3 Failure detection on the client

All three cases required by the project brief are implemented in `fetch_chunk`:

| Case | How it is detected | Log tag |
|---|---|---|
| Timeout | `requests.exceptions.Timeout` using `--chunk-timeout` | `reason=timeout` |
| Connection error | `requests.exceptions.ConnectionError` (port closed, process dead, link cut) | `reason=connection_error` |
| Incomplete chunk | `len(data) != expected_size` | `reason=incomplete_chunk` |

In all three cases the offset does not advance. The same chunk is re-requested
from the same edge up to `--max-retries` times (default 2). If it still fails,
that edge is declared failed, added to the client's blacklist, and migration
begins.

### 2.4 Role of the controller

The controller keeps the Phase 1 `GET /edges` endpoint. The important subtlety
is that the controller still considers a dead edge "healthy" until
`--health-timeout` seconds have passed without a heartbeat. Therefore the
client:

1. keeps a **local blacklist** and ignores edges it has itself seen fail;
2. if the controller currently offers no healthy edge outside that blacklist,
   polls again every 0.4s until `--edge-search-timeout` (default 25s).

If no healthy edge appears within that window, the client logs
`NO_HEALTHY_EDGE_LEFT` and exits with status 2 — it never blocks forever.

### 2.5 File integrity check

When the download finishes, the client computes the SHA256 of the file it
wrote to disk and compares it with the value the controller obtained from the
origin server, logging either `CHECKSUM_OK` or `CHECKSUM_MISMATCH`.

---

## 3. Installation and setup

Prerequisites (Ubuntu/Debian, system-wide, no virtualenv):

```bash
sudo apt update
sudo apt install -y mininet openvswitch-switch openvswitch-testcontroller \
                    python3-flask python3-requests iproute2 net-tools

# The testcontroller daemon auto-starts and occupies port 6653, which stops
# Mininet's own OVSController from binding. The binary is needed, the daemon
# is not:
sudo systemctl stop openvswitch-testcontroller
sudo systemctl disable openvswitch-testcontroller
sudo systemctl enable --now openvswitch-switch

# Sanity check
sudo mn -c
sudo mn --test pingall
```

Manual run (opens the Mininet CLI):

```bash
sudo python3 topology.py
```

On the first run the origin server generates `origin_files/large_file.bin`
(8 MiB); wait about 5 seconds before sending client requests.

Inside the Mininet CLI:

```
mininet> client python3 /path/to/client.py --file large_file.bin \
             --controller-host 10.0.0.10 --out /tmp/received.bin
mininet> link edge1 s1 down      # simulate an edge failure
mininet> link edge1 s1 up
```

Logs for every component are written to `logs/`.

---

## 4. Running the test scenarios (recommended)

`scenarios.py` builds the network, starts the services, runs the client in the
background and injects the failure **in the middle of the download**. A fresh
network is built for every scenario so that caches and link states do not leak
from one scenario into the next.

```bash
sudo python3 scenarios.py --scenario 1     # normal download, no failure
sudo python3 scenarios.py --scenario 2     # edge fails mid-download
sudo python3 scenarios.py --scenario 3     # migration to an edge without the file cached
sudo python3 scenarios.py --scenario 4     # two consecutive failures
sudo python3 scenarios.py --scenario 5     # no healthy edge left
sudo python3 scenarios.py --scenario 6     # incomplete-chunk detection
sudo python3 scenarios.py --scenario all   # all of the above, back to back
```

Each run leaves its output in `logs/client_scenarioN.log` and the numeric
metrics in `logs/metrics.json`.

### What to show from the logs

| Scenario | What must be visible in the logs |
|---|---|
| 1 | Only `CHUNK_OK` with monotonically increasing offsets, `migrations=0`, `CHECKSUM_OK` |
| 2 | `CHUNK_FAIL ... reason=timeout` → `EDGE_FAILED edge=edge1` → `MIGRATE to_edge=edge2 resume_offset=X` → `RECOVERED` → `CHECKSUM_OK`. The offset after migration **does not reset to zero** |
| 3 | All of the above, plus `CACHE_MISS` and `CACHE_STORE` in `logs/edge2.log` — the new edge fetched the file from the origin |
| 4 | Two `EDGE_FAILED` and two `MIGRATE` lines (`edge1 -> edge2 -> edge3`), offset still continuous |
| 5 | Several `WAITING_FOR_EDGE` lines, then `NO_HEALTHY_EDGE_LEFT` and a clean exit (no deadlock) |
| 6 | `CHUNK_FAIL ... reason=incomplete_chunk got=32768 expected=65536` followed by a migration |

Scenario 2 kills the edge by **cutting its link** (the `timeout` path) while
scenario 4 kills the first edge by **terminating the process** (the
`connection_error` path), so all three detection paths are exercised across the
scenario suite.

---

## 5. Metrics and how they are measured

The client prints the following table at the end of a run and also writes it to
`--metrics-file`:

| Metric | Definition / measurement method |
|---|---|
| `recovery_time` | `time(first_successful_chunk_from_new_edge) − time(edge_failure_detected)`. "Failure detected" is the moment retries on the current edge are exhausted and the edge is declared failed (the `EDGE_FAILED` line). Recovery is the `RECOVERED` line. |
| `success_rate` | `completed_downloads / total_download_attempts`. Use `--repeat N` to run several downloads and report the ratio. |
| `total_download_time` | From the first chunk request until the file is complete. Compare scenario 1 (no failure) with scenario 2 (failure + migration). |
| `retries_on_same_edge` | Number of retries on the same edge before migrating (the repeat ratio). |
| `chunks_ok / chunks_failed` | Successful and failed chunk counts. |
| `file_integrity_ok` | Result of the SHA256 comparison against the master copy. |

**Table template for the report** (fill in the numbers from your own runs):

| Scenario | migrations | recovery_time | total_time | checksum |
|---|---|---|---|---|
| 1 — no failure | 0 | — | ... s | OK |
| 2 — one failure | 1 | ... s | ... s | OK |
| 3 — migration to a cold edge | 1 | ... s | ... s | OK |
| 4 — two failures | 2 | ... s / ... s | ... s | OK |

Analytical note worth including: `recovery_time` has two components — the time
the client needs to be sure the edge is gone (`chunk_timeout × (max_retries+1)`)
and the time to obtain a new edge from the controller. Because the client keeps
its own blacklist, the second component is typically under 100 ms and the
client does not have to wait for the controller to mark the edge `DOWN` on its
own. This is a deliberate design decision and is worth explaining in the
report.

---

## 6. Implementation limitations

1. **On a cache miss the edge fetches the whole file from the origin**, not
   just the requested range. This is what the project brief suggests, but it
   means the first chunk served by a cold edge is slow for very large files.
2. **The cache is in-memory and has no capacity limit** (same as Phase 1).
   Eviction policy is the subject of Challenge 4, not this one.
3. **Migration happens at the HTTP request level, not the TCP connection
   level.** If a chunk is cut off mid-transfer, that whole chunk is re-fetched
   from the new edge, so at most `chunk_size` bytes are re-transmitted.
4. **Chunks are fetched sequentially** (no parallelism). This keeps the offset
   and recovery logic simple and provable, but does not maximise bandwidth
   usage.
5. **The client's blacklist persists for the lifetime of the session.** If an
   edge comes back mid-download it will not be reused within that session.
6. **Integrity is verified only at the end** (SHA256 over the whole file);
   there is no per-chunk checksum.