# CDN on Mininet — Computer Networks Course Project

A small content delivery network built with Python and Mininet: an origin
server, several edge servers with in-memory caches, a controller that tracks
edge health over UDP heartbeats, and a client.

The repository is organised as three pieces of work:

| Part | What it adds | Branch |
|---|---|---|
| **Phase 1** | The base CDN: edge selection, caching, health tracking, purge | `main` |
| **Phase 2 — Challenge 1** | Session migration and seamless failover (chunked, resumable downloads) | `phase2-challenge1` |
| **Phase 2 — Challenge 3** | Request coalescing (collapsing concurrent cache misses) | `phase2-challenge3` |

Each phase-2 branch is a self-contained implementation on top of Phase 1, with
its own scenario runner and its own detailed README. The two challenges are
independent and do not conflict: they touch different parts of the request
path, so they compose if merged.

---

## Architecture

```
                    ┌────────────┐
                    │ controller │  UDP heartbeats in, HTTP API out
                    │ 10.0.0.10  │  /edges  /cache  POST /purge
                    └─────┬──────┘
                          │
        ┌─────────────────┼─────────────────┐
        │                 │                 │
   ┌────┴────┐       ┌────┴────┐       ┌────┴────┐
   │  edge1  │       │  edge2  │       │  edge3  │   in-memory cache
   │10.0.0.2 │       │10.0.0.3 │       │10.0.0.4 │   + UDP heartbeat
   └────┬────┘       └────┬────┘       └────┬────┘
        └─────────────────┼─────────────────┘
                          │  cache miss
                    ┌─────┴──────┐
                    │   origin   │  master copy of every file
                    │  10.0.0.1  │  link delay 200 ms
                    └────────────┘

   client 10.0.0.20 ── asks the controller for an edge, then talks to it
```

All hosts sit on a single OVS switch (`s1`) with per-link bandwidth and delay
set through `TCLink`. The origin link is deliberately slow, so that the
benefit of caching — and the cost of a cache miss — is measurable rather than
theoretical.

### Components

| File | Role |
|---|---|
| `origin_server.py` | Flask server holding the master copy of every file. `GET /files/<name>` |
| `edge_server.py` | Flask server with an in-memory cache. Serves clients, fetches from the origin on a miss, sends UDP heartbeats. `GET /file/<name>`, `GET /stats`, `POST /purge/<name>` |
| `controller.py` | Tracks edge health from heartbeats, marks an edge DOWN after `--health-timeout`. `GET /edges`, `GET /cache`, `POST /purge` |
| `client.py` | Asks the controller for a healthy edge, then downloads from it |
| `topology.py` | Builds the Mininet topology and starts every service |

---

## Setup

Tested on Ubuntu/Debian. Mininet must run as root, and its Python module is
installed system-wide — it does not live in a virtualenv.

```bash
sudo apt update
sudo apt install -y mininet openvswitch-switch openvswitch-testcontroller \
                    python3-flask python3-requests iproute2 net-tools
```

The `openvswitch-testcontroller` package starts a daemon that occupies port
6653, which prevents Mininet's own `OVSController` from binding. The binary is
needed; the daemon is not:

```bash
sudo systemctl stop openvswitch-testcontroller
sudo systemctl disable openvswitch-testcontroller
sudo systemctl enable --now openvswitch-switch
```

Verify:

```bash
sudo mn -c
sudo mn --test pingall          # expect "0% dropped"
sudo python3 -c "import mininet, flask, requests; print('ok')"
```

### Running inside a virtualenv (optional)

If you prefer a virtualenv, it must be able to see the system-installed
`mininet` module:

```bash
python3 -m venv --system-site-packages myenv
source myenv/bin/activate
pip install flask requests
sudo $(pwd)/myenv/bin/python3 topology.py     # note the absolute path
```

`sudo python3` would fall back to the system interpreter, so the full path
matters. `topology.py` starts every service with `sys.executable`, so the
services inherit whichever interpreter launched it.

---

## Quick start

```bash
sudo python3 topology.py
```

This builds the network, starts the controller, the origin and the edges, and
drops you into the Mininet CLI. Logs for every component appear under `logs/`.

```
mininet> client python3 /full/path/client.py --file A.txt --controller-host 10.0.0.10
mininet> link edge1 s1 down      # simulate an edge failure
mininet> link edge1 s1 up
```

Because Mininet runs as root, files under `logs/` end up root-owned. The
scenario runners hand them back to the invoking user automatically; if you
ever hit a permission error, run:

```bash
sudo chown -R $USER:$USER logs origin_files
```

---

## Phase 1 — the base CDN

What the base system does:

- The client asks the controller for a healthy edge and downloads from it.
- An edge serves from its cache, or fetches the whole file from the origin,
  caches it, and then answers.
- Edges send UDP heartbeats; the controller marks an edge DOWN when no
  heartbeat arrives within `--health-timeout` seconds, and stops offering it.
- `POST /purge` on the controller removes a file from every edge cache.

Manual verification:

```
# caching: first request MISS, second request HIT
mininet> client python3 .../client.py --file A.txt --controller-host 10.0.0.10
mininet> client python3 .../client.py --file A.txt --controller-host 10.0.0.10

# health tracking
mininet> link edge1 s1 down      # controller logs EDGE_DOWN, stops offering edge1
mininet> link edge1 s1 up

# purge
mininet> client python3 -c "import requests; requests.post( \
             'http://10.0.0.10:9001/purge', json={'file':'A.txt'})"
```

---

## Phase 2 — Challenge 1: session migration and seamless failover

**Problem.** In Phase 1 a download is one HTTP request for a whole file. If the
edge dies mid-transfer, there is no partial state to resume from and the
download restarts from zero.

**Solution.** Downloads become chunked and resumable, and the client can move
to a different edge without losing progress.

- `GET /file/<name>?offset=<byte>&length=<n>` returns a byte range.
- The client keeps a session: file size, checksum, and the last successful
  **byte offset**. The offset advances only after a chunk arrives complete.
- Three failure modes are detected: timeout, connection error, and short
  chunk. Each is retried on the same edge before migrating.
- On migration the client asks the controller for a healthy edge, excluding
  the ones it has seen fail, and resumes **from the same offset**.
- The finished file is verified against the SHA256 of the master copy.

The design point worth knowing: offsets are absolute byte positions, not chunk
indices. `"bytes 131072..196607"` means the same thing to every edge without
any shared knowledge of how the previous edge chunked the file. Edges stay
stateless, and that is exactly what makes migration possible.

Run the scenarios:

```bash
sudo python3 scenarios.py --scenario 1     # normal download
sudo python3 scenarios.py --scenario 2     # edge fails mid-download
sudo python3 scenarios.py --scenario 3     # migration to an edge without the file cached
sudo python3 scenarios.py --scenario 4     # two consecutive failures
sudo python3 scenarios.py --scenario 5     # no healthy edge left
sudo python3 scenarios.py --scenario 6     # incomplete-chunk detection
sudo python3 scenarios.py --scenario all
```

Metrics land in `logs/metrics.json`: recovery time, success rate, total
download time, retries, and the checksum result. Full design notes, the
timeout model, and the limitations are in **`README_PHASE2.md`** on that
branch.

---

## Phase 2 — Challenge 3: request coalescing

**Problem.** In Phase 1, N concurrent requests for the same uncached file cause
N separate origin fetches — the classic thundering herd.

**Solution.** Concurrent cache misses for the same file key are collapsed onto
a single origin fetch.

- An `InFlightRegistry` maps file key → in-flight fetch state.
- The first miss becomes the **leader** and fetches; every concurrent miss for
  the same file becomes a **collapsed** request and waits on the leader's
  result.
- The check-and-insert happens under a single lock, so two threads that miss
  at the same instant cannot both become leaders.
- Failures propagate: if the leader's fetch fails, every waiter is answered
  with an error. Waiters also have their own timeout, so nothing blocks
  forever.
- A purge arriving mid-fetch is honoured: waiters are still served, but the
  object is not cached.

Run the scenarios:

```bash
sudo python3 scenarios.py --scenario 1     # N concurrent requests, one uncached file
sudo python3 scenarios.py --scenario 2     # concurrent requests for three different files
sudo python3 scenarios.py --scenario 3     # requests after the cache is warm
sudo python3 scenarios.py --scenario 4     # origin failure and origin timeout
sudo python3 scenarios.py --scenario 5     # purge while a fetch is in flight
sudo python3 scenarios.py --scenario 6     # baseline (coalescing off) vs coalescing on
sudo python3 scenarios.py --scenario all
```

Measured on a local run with a 2 s origin delay:

| | requests | origin fetches | avg response |
|---|---|---|---|
| baseline (`--coalescing off`) | 20 | **20** | 2032 ms |
| coalescing on | 20 | **1** | 2034 ms |
| second burst, cache warm | 10 | **0** | **9 ms** |

`origin_fetch_reduction = (20 − 1) / 20 = 0.95`.

Aggregate every run into one Markdown report:

```bash
python3 report.py          # reads ./logs, writes ./logs/report.md
```

Full design notes, the log vocabulary, and the trade-off discussion are in
**`README.md`** on that branch.

---

## Repository layout

Common to every branch:

```
├── topology.py         Mininet topology + service startup
├── controller.py       heartbeats, health tracking, purge, cache stats
├── origin_server.py    master copy of every file
├── edge_server.py      cache + heartbeat (this is where challenge 3 lives)
├── requirements.txt
├── origin_files/       sample files, created automatically
└── logs/               per-service logs, created automatically
```

Added by challenge 1:

```
├── client.py           chunked, resumable, migrating client
├── scenarios.py        six failover scenarios
└── README_PHASE2.md    design notes
```

Added by challenge 3:

```
├── load_client.py      concurrent load generator (threading.Barrier)
├── scenarios.py        six coalescing scenarios
├── report.py           aggregates all runs into one Markdown report
└── README.md           design notes
```

---

## Notes and known limitations

- The cache is in-memory with no capacity limit; eviction policy was not part
  of the chosen challenges.
- On a cache miss an edge fetches the **whole** file from the origin, even for
  a single-chunk request. This is what the assignment suggests, and it keeps
  cache entries whole.
- Coalescing is per edge, not global — three edges missing the same file
  concurrently still produce three origin fetches.
- Migration happens at the HTTP request level, not the TCP connection level:
  an interrupted chunk is re-fetched in full, so at most `chunk_size` bytes
  are re-transmitted.
- Test scenarios deliberately slow the origin (`--artificial-delay-ms`) so
  that concurrent behaviour is observable. Without it the effects are real but
  too fast to measure.
