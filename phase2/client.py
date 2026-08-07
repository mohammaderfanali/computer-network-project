#!/usr/bin/env python3
"""
Client  (Phase 2 - Challenge 1: session migration + seamless failover)
---------------------------------------------------------------------
Downloads a file from the CDN in fixed-size chunks. Every download is a
"session" with its own session_id. The client keeps the last successfully
received byte offset; if the edge it is talking to fails, the client asks the
controller for a healthy edge and resumes from that same offset instead of
starting over. At the end the assembled file is verified against the SHA256
of the master copy.

WHAT IS NEW COMPARED TO PHASE 1
  * Phase 1: one GET for the whole file, random edge, no recovery.
  * Phase 2: chunked GETs with ?offset=&length=, per-session state, three
    kinds of failure detection (timeout / connection error / short chunk),
    up to --max-retries retries on the current edge before migrating, then
    migration to a healthy edge and resumption from the last good offset.

Usage:
    python3 client.py --file large_file.bin --controller-host 10.0.0.10 \
        --out /tmp/received.bin --chunk-size 65536 --chunk-timeout 3
"""

import argparse
import hashlib
import json
import logging
import os
import random
import sys
import time
import uuid

import requests

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s.%(msecs)03d] [CLIENT] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("client")


# ---------------------------------------------------------------------------
# Download session: everything the client must remember to be able to resume
# ---------------------------------------------------------------------------
class DownloadSession:
    def __init__(self, filename, file_size, sha256, chunk_size):
        self.session_id = f"sess-{uuid.uuid4().hex[:8]}"
        self.filename = filename
        self.file_size = file_size
        self.expected_sha256 = sha256
        self.chunk_size = chunk_size
        self.offset = 0              # last successfully received byte offset
        self.current_edge = None     # (name, info) currently being used
        self.state = "created"       # created | downloading | migrating | done | failed

    def expected_chunk_size(self):
        return min(self.chunk_size, self.file_size - self.offset)

    def progress(self):
        if self.file_size == 0:
            return 100.0
        return 100.0 * self.offset / self.file_size


# ---------------------------------------------------------------------------
# Controller interaction
# ---------------------------------------------------------------------------
class Controller:
    def __init__(self, host, port):
        self.base = f"http://{host}:{port}"

    def file_info(self, filename):
        resp = requests.get(f"{self.base}/file-info",
                            params={"filename": filename}, timeout=5)
        resp.raise_for_status()
        return resp.json()

    def healthy_edges(self):
        resp = requests.get(f"{self.base}/edges", timeout=5)
        resp.raise_for_status()
        return resp.json()

    def wait_for_healthy_edge(self, exclude, timeout, poll_interval=0.4):
        """Ask the controller for a healthy edge that is NOT in `exclude`.

        The controller needs up to --health-timeout seconds to notice a dead
        edge, so we poll instead of giving up on the first answer.
        """
        deadline = time.time() + timeout
        attempt = 0
        while time.time() < deadline:
            attempt += 1
            try:
                edges = self.healthy_edges()
            except requests.RequestException as exc:
                log.error(f"CONTROLLER_UNREACHABLE attempt={attempt} err={exc}")
                edges = {}

            candidates = {n: i for n, i in edges.items() if n not in exclude}
            if candidates:
                name = random.choice(sorted(candidates.keys()))
                return name, candidates[name]

            log.info(f"WAITING_FOR_EDGE attempt={attempt} "
                     f"healthy={sorted(edges.keys())} excluded={sorted(exclude)}")
            time.sleep(poll_interval)
        return None, None


# ---------------------------------------------------------------------------
# One chunk request
# ---------------------------------------------------------------------------
def fetch_chunk(edge_info, session, connect_timeout, read_timeout):
    """Return (data, error_kind, elapsed).

    Two separate timeouts are used on purpose:

      * connect_timeout - how long we wait for the TCP handshake. A dead edge
        (link down, host gone) fails here, and it should fail FAST.
      * read_timeout - how long we wait for the answer once we are connected.
        A live edge that is busy fetching the whole file from the origin needs
        this to be generous, otherwise a perfectly healthy edge is mistaken
        for a dead one.

    error_kind is None on success, otherwise one of:
        "timeout"           - no answer in time
        "connection_error"  - refused / reset / unreachable
        "http_error"        - edge answered with a non-200 status
        "incomplete_chunk"  - fewer bytes than expected_size
    """
    url = f"http://{edge_info['host']}:{edge_info['port']}/file/{session.filename}"
    params = {"offset": session.offset, "length": session.expected_chunk_size()}
    expected = session.expected_chunk_size()

    start = time.time()
    try:
        resp = requests.get(url, params=params,
                            timeout=(connect_timeout, read_timeout))
    except requests.exceptions.Timeout:
        return None, "timeout", time.time() - start
    except requests.exceptions.ConnectionError:
        return None, "connection_error", time.time() - start
    except requests.RequestException:
        return None, "connection_error", time.time() - start

    elapsed = time.time() - start

    if resp.status_code != 200:
        return None, f"http_error_{resp.status_code}", elapsed

    data = resp.content
    if len(data) != expected:
        return data, "incomplete_chunk", elapsed

    return data, None, elapsed


# ---------------------------------------------------------------------------
# The download loop
# ---------------------------------------------------------------------------
def download(controller, filename, out_path, chunk_size, chunk_timeout,
             max_retries, start_edge, edge_search_timeout,
             connect_timeout=2.0, first_chunk_timeout=20.0):
    metrics = {
        "filename": filename,
        "chunks_ok": 0,
        "chunks_failed": 0,
        "retries": 0,
        "migrations": 0,
        "recovery_times_s": [],
        "edges_used": [],
        "failure_kinds": {},
        "completed": False,
        "checksum_ok": False,
        "total_time_s": None,
        "error": None,
    }

    info = controller.file_info(filename)
    session = DownloadSession(filename, info["size"], info["sha256"], chunk_size)

    log.info(f"SESSION_START session={session.session_id} file={filename} "
             f"size={session.file_size} chunk_size={chunk_size} "
             f"sha256={session.expected_sha256[:16]}...")

    # ---- pick the first edge ---------------------------------------------
    blacklist = set()
    edges = controller.healthy_edges()
    if not edges:
        metrics["error"] = "no healthy edge at start"
        log.error("NO_HEALTHY_EDGE at session start - aborting")
        return metrics

    if start_edge and start_edge in edges:
        edge_name = start_edge
    else:
        if start_edge:
            log.warning(f"Requested start edge '{start_edge}' is not healthy; picking randomly")
        edge_name = random.choice(sorted(edges.keys()))
    edge_info = edges[edge_name]
    session.current_edge = edge_name
    session.state = "downloading"
    metrics["edges_used"].append(edge_name)
    log.info(f"EDGE_SELECTED session={session.session_id} edge={edge_name} "
             f"addr={edge_info['host']}:{edge_info['port']}")

    attempts_on_edge = 0
    pending_recovery_from = None      # timestamp of the failure we are recovering from
    edge_has_served = False           # has the CURRENT edge answered at least once?
    t_start = time.time()

    with open(out_path, "wb") as out:
        while session.offset < session.file_size:
            expected = session.expected_chunk_size()
            # The first request to an edge may trigger a full origin fetch,
            # so it gets a much longer read timeout than the ones after it.
            read_timeout = chunk_timeout if edge_has_served else first_chunk_timeout
            data, err, elapsed = fetch_chunk(edge_info, session,
                                             connect_timeout, read_timeout)

            # ---------------- success ----------------
            if err is None:
                out.write(data)
                out.flush()
                session.offset += len(data)
                attempts_on_edge = 0
                edge_has_served = True
                metrics["chunks_ok"] += 1

                if pending_recovery_from is not None:
                    recovery = time.time() - pending_recovery_from
                    metrics["recovery_times_s"].append(recovery)
                    log.info(f"RECOVERED session={session.session_id} edge={edge_name} "
                             f"resumed_at_offset={session.offset - len(data)} "
                             f"recovery_time={recovery:.3f}s")
                    pending_recovery_from = None

                log.info(f"CHUNK_OK session={session.session_id} edge={edge_name} "
                         f"offset={session.offset - len(data)} len={len(data)} "
                         f"rt={elapsed * 1000:.1f}ms progress={session.progress():.1f}%")
                continue

            # ---------------- failure ----------------
            metrics["chunks_failed"] += 1
            metrics["failure_kinds"][err] = metrics["failure_kinds"].get(err, 0) + 1
            got = 0 if data is None else len(data)
            log.warning(f"CHUNK_FAIL session={session.session_id} edge={edge_name} "
                        f"offset={session.offset} expected={expected} got={got} "
                        f"reason={err} read_timeout={read_timeout}s "
                        f"(offset NOT advanced)")

            attempts_on_edge += 1
            if attempts_on_edge <= max_retries:
                metrics["retries"] += 1
                log.info(f"RETRY session={session.session_id} edge={edge_name} "
                         f"offset={session.offset} attempt={attempts_on_edge}/{max_retries}")
                continue

            # retries exhausted -> the edge is considered failed
            if pending_recovery_from is None:
                pending_recovery_from = time.time()
            session.state = "migrating"
            blacklist.add(edge_name)
            log.error(f"EDGE_FAILED session={session.session_id} edge={edge_name} "
                      f"after {attempts_on_edge} attempts at offset={session.offset}")

            new_name, new_info = controller.wait_for_healthy_edge(
                blacklist, edge_search_timeout)
            if new_name is None:
                session.state = "failed"
                metrics["error"] = "no healthy edge left"
                metrics["total_time_s"] = time.time() - t_start
                log.error(f"NO_HEALTHY_EDGE_LEFT session={session.session_id} "
                          f"aborting at offset={session.offset} "
                          f"({session.progress():.1f}% downloaded)")
                return metrics

            edge_name, edge_info = new_name, new_info
            session.current_edge = edge_name
            session.state = "downloading"
            attempts_on_edge = 0
            edge_has_served = False   # the new edge may also need an origin fetch
            metrics["migrations"] += 1
            metrics["edges_used"].append(edge_name)
            log.info(f"MIGRATE session={session.session_id} to_edge={edge_name} "
                     f"resume_offset={session.offset} "
                     f"(migration #{metrics['migrations']})")

    metrics["total_time_s"] = time.time() - t_start
    session.state = "done"
    metrics["completed"] = True
    log.info(f"DOWNLOAD_DONE session={session.session_id} bytes={session.offset} "
             f"time={metrics['total_time_s']:.3f}s migrations={metrics['migrations']}")

    # ---- integrity check --------------------------------------------------
    digest = hashlib.sha256()
    with open(out_path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(block)
    actual = digest.hexdigest()
    metrics["checksum_ok"] = (actual == session.expected_sha256)
    metrics["sha256_expected"] = session.expected_sha256
    metrics["sha256_actual"] = actual

    if metrics["checksum_ok"]:
        log.info(f"CHECKSUM_OK session={session.session_id} sha256={actual}")
    else:
        log.error(f"CHECKSUM_MISMATCH session={session.session_id} "
                  f"expected={session.expected_sha256} actual={actual}")

    return metrics


# ---------------------------------------------------------------------------
def print_report(runs):
    completed = [r for r in runs if r["completed"]]
    all_recoveries = [t for r in runs for t in r["recovery_times_s"]]

    print("\n" + "=" * 62)
    print(" METRICS")
    print("=" * 62)
    rows = [
        ("total_download_attempts", len(runs)),
        ("completed_downloads", len(completed)),
        ("success_rate", f"{len(completed) / len(runs) * 100:.1f}%"),
        ("total_migrations", sum(r["migrations"] for r in runs)),
        ("chunks_ok / chunks_failed",
         f"{sum(r['chunks_ok'] for r in runs)} / {sum(r['chunks_failed'] for r in runs)}"),
        ("retries_on_same_edge", sum(r["retries"] for r in runs)),
        ("avg_recovery_time",
         f"{sum(all_recoveries) / len(all_recoveries):.3f}s" if all_recoveries else "-"),
        ("max_recovery_time",
         f"{max(all_recoveries):.3f}s" if all_recoveries else "-"),
        ("avg_total_download_time",
         f"{sum(r['total_time_s'] for r in completed) / len(completed):.3f}s"
         if completed else "-"),
        ("file_integrity_ok",
         f"{sum(1 for r in completed if r['checksum_ok'])}/{len(completed)}"),
        ("edges_used", " -> ".join(runs[-1]["edges_used"])),
    ]
    for k, v in rows:
        print(f"  {k:<28} {v}")
    print("=" * 62 + "\n")


def main():
    parser = argparse.ArgumentParser(description="Chunked, resumable CDN client")
    parser.add_argument("--file", required=True)
    parser.add_argument("--controller-host", required=True)
    parser.add_argument("--controller-port", type=int, default=9001)
    parser.add_argument("--out", default="/tmp/received_file.bin",
                        help="Where to write the downloaded file")
    parser.add_argument("--chunk-size", type=int, default=65536)
    parser.add_argument("--chunk-timeout", type=float, default=3.0,
                        help="Read timeout for a chunk from an edge that has already "
                             "answered at least once")
    parser.add_argument("--first-chunk-timeout", type=float, default=20.0,
                        help="Read timeout for the FIRST chunk from an edge. This one "
                             "may trigger a full cache-miss fetch from the origin, "
                             "which is slow on a high-latency origin link")
    parser.add_argument("--connect-timeout", type=float, default=2.0,
                        help="TCP connect timeout. A dead edge fails here, quickly")
    parser.add_argument("--max-retries", type=int, default=2,
                        help="Retries on the SAME edge before migrating")
    parser.add_argument("--start-edge", default=None,
                        help="Force the first edge (makes test scenarios deterministic)")
    parser.add_argument("--edge-search-timeout", type=float, default=25.0,
                        help="How long to keep asking the controller for a healthy edge")
    parser.add_argument("--repeat", type=int, default=1,
                        help="Run the download N times (used for the success_rate metric)")
    parser.add_argument("--metrics-file", default=None,
                        help="Write the metrics of every run to this JSON file")
    args = parser.parse_args()

    controller = Controller(args.controller_host, args.controller_port)

    runs = []
    for i in range(args.repeat):
        if args.repeat > 1:
            log.info(f"----- download attempt {i + 1}/{args.repeat} -----")
        out_path = args.out if args.repeat == 1 else f"{args.out}.{i + 1}"
        try:
            runs.append(download(controller, args.file, out_path, args.chunk_size,
                                 args.chunk_timeout, args.max_retries,
                                 args.start_edge, args.edge_search_timeout,
                                 args.connect_timeout, args.first_chunk_timeout))
        except requests.RequestException as exc:
            log.error(f"Could not reach the controller: {exc}")
            sys.exit(1)

    print_report(runs)

    if args.metrics_file:
        with open(args.metrics_file, "w") as f:
            json.dump(runs, f, indent=2)
        log.info(f"Metrics written to {args.metrics_file}")

    ok = all(r["completed"] and r["checksum_ok"] for r in runs)
    sys.exit(0 if ok else 2)


if __name__ == "__main__":
    main()