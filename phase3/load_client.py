#!/usr/bin/env python3
"""
Load client  (Phase 2 - Challenge 3: request coalescing)
-------------------------------------------------------
Fires N concurrent requests for one or more files at a single edge server and
reports what each request experienced. It is the client side of the challenge-3
measurements; the edge-side counters come from GET /stats on that edge.

The point of this tool is that the requests must be genuinely CONCURRENT: all
threads are released at the same instant by a threading.Barrier, so they hit
the edge before the first origin fetch has had time to finish. Without that,
the second request would simply get a cache hit and there would be nothing to
coalesce.

Usage:
    # 20 concurrent requests for one uncached file
    python3 load_client.py --controller-host 10.0.0.10 --edge edge1 \
        --file A.txt --concurrency 20

    # different files at the same time: 20xA, 15xB, 10xC
    python3 load_client.py --controller-host 10.0.0.10 --edge edge1 \
        --files A.txt:20 B.txt:15 C.txt:10
"""

import argparse
import json
import sys
import threading
import time

import requests


def resolve_edge(controller_host, controller_port, edge_name):
    """Ask the controller where an edge lives, so the load client goes through
    the real CDN flow instead of hardcoding addresses."""
    resp = requests.get(f"http://{controller_host}:{controller_port}/edges", timeout=5)
    resp.raise_for_status()
    edges = resp.json()
    if edge_name not in edges:
        raise SystemExit(f"Edge '{edge_name}' is not healthy. Healthy: {list(edges)}")
    return edges[edge_name]["host"], edges[edge_name]["port"]


def worker(barrier, results, lock, index, url, filename, timeout, offset, length):
    params = {}
    if offset is not None:
        params = {"offset": offset, "length": length}

    barrier.wait()                      # release every thread at the same instant
    start = time.time()
    record = {"index": index, "file": filename}
    try:
        resp = requests.get(f"{url}/file/{filename}", params=params, timeout=timeout)
        record["status"] = resp.status_code
        record["bytes"] = len(resp.content)
        record["cache"] = resp.headers.get("X-Cache")
        record["request_id"] = resp.headers.get("X-Request-Id")
        record["error"] = resp.headers.get("X-Error")
    except requests.RequestException as exc:
        record["status"] = None
        record["bytes"] = 0
        record["error"] = type(exc).__name__
    record["elapsed_ms"] = round((time.time() - start) * 1000, 2)

    with lock:
        results.append(record)


def percentile(values, p):
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(round((p / 100.0) * (len(ordered) - 1))))
    return round(ordered[idx], 2)


def run_burst(url, plan, timeout, offset, length):
    """plan is a list of (filename, count)."""
    total = sum(count for _, count in plan)
    barrier = threading.Barrier(total)
    results, lock, threads = [], threading.Lock(), []

    index = 0
    for filename, count in plan:
        for _ in range(count):
            t = threading.Thread(target=worker,
                                 args=(barrier, results, lock, index, url,
                                       filename, timeout, offset, length))
            t.start()
            threads.append(t)
            index += 1

    for t in threads:
        t.join()
    return results


def print_report(results, edge_stats):
    ok = [r for r in results if r["status"] == 200]
    failed = [r for r in results if r["status"] != 200]
    times = [r["elapsed_ms"] for r in ok]

    print("\n" + "=" * 66)
    print(" CLIENT-SIDE RESULTS")
    print("=" * 66)
    print(f"  requests sent            {len(results)}")
    print(f"  succeeded / failed       {len(ok)} / {len(failed)}")
    if times:
        print(f"  avg response time        {round(sum(times) / len(times), 2)} ms")
        print(f"  p95 response time        {percentile(times, 95)} ms")
        print(f"  min / max response time  {min(times)} / {max(times)} ms")
    by_cache = {}
    for r in ok:
        by_cache[r["cache"]] = by_cache.get(r["cache"], 0) + 1
    print(f"  X-Cache breakdown        {by_cache}")
    if failed:
        reasons = {}
        for r in failed:
            reasons[r.get("error")] = reasons.get(r.get("error"), 0) + 1
        print(f"  failure reasons          {reasons}")

    if edge_stats:
        print("\n" + "=" * 66)
        print(" EDGE-SIDE COUNTERS (GET /stats)")
        print("=" * 66)
        interesting = [
            "coalescing", "client_request_count", "origin_fetch_count",
            "origin_fetch_failed_count", "collapsed_request_count",
            "collapsed_request_failed_count", "collapse_ratio",
            "average_wait_time_ms", "p95_wait_time_ms", "max_wait_time_ms",
            "average_response_time_ms", "p95_response_time_ms",
            "average_leader_response_time_ms", "average_collapsed_response_time_ms",
            "cache_hit_after_collapse_count",
            "max_waiters_per_file", "cache_hits", "cache_misses",
            "cache_hit_ratio", "distinct_files_fetched_from_origin",
        ]
        for key in interesting:
            if key in edge_stats:
                print(f"  {key:<34} {edge_stats[key]}")
    print("=" * 66 + "\n")


def main():
    parser = argparse.ArgumentParser(description="Concurrent load generator")
    parser.add_argument("--controller-host", default=None,
                        help="Resolve the edge address through the controller")
    parser.add_argument("--controller-port", type=int, default=9001)
    parser.add_argument("--edge", default="edge1", help="Which edge to hit")
    parser.add_argument("--edge-host", default=None,
                        help="Bypass the controller and use this address directly")
    parser.add_argument("--edge-port", type=int, default=8001)
    parser.add_argument("--file", default=None, help="Single file to request")
    parser.add_argument("--concurrency", type=int, default=20,
                        help="Number of concurrent requests for --file")
    parser.add_argument("--files", nargs="*", default=None,
                        help="Several files at once, as name:count "
                             "(e.g. A.txt:20 B.txt:15)")
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--offset", type=int, default=None,
                        help="Request a chunk instead of the whole file")
    parser.add_argument("--length", type=int, default=65536)
    parser.add_argument("--reset-metrics", action="store_true",
                        help="Reset the edge's counters before the burst")
    parser.add_argument("--json-out", default=None,
                        help="Write the raw per-request records to this file")
    args = parser.parse_args()

    if args.edge_host:
        host, port = args.edge_host, args.edge_port
    elif args.controller_host:
        host, port = resolve_edge(args.controller_host, args.controller_port, args.edge)
    else:
        raise SystemExit("Give either --controller-host or --edge-host")

    url = f"http://{host}:{port}"

    if args.files:
        plan = []
        for item in args.files:
            name, _, count = item.partition(":")
            plan.append((name, int(count or 1)))
    elif args.file:
        plan = [(args.file, args.concurrency)]
    else:
        raise SystemExit("Give either --file or --files")

    if args.reset_metrics:
        try:
            requests.post(f"{url}/metrics/reset", timeout=5)
        except requests.RequestException as exc:
            print(f"[load_client] could not reset metrics: {exc}")

    total = sum(c for _, c in plan)
    print(f"[load_client] firing {total} concurrent requests at {args.edge} "
          f"({url}): {plan}")

    t0 = time.time()
    results = run_burst(url, plan, args.timeout, args.offset, args.length)
    wall = round((time.time() - t0) * 1000, 2)
    print(f"[load_client] whole burst took {wall} ms")

    edge_stats = None
    try:
        edge_stats = requests.get(f"{url}/stats", timeout=5).json()
    except requests.RequestException as exc:
        print(f"[load_client] could not read /stats: {exc}")

    print_report(results, edge_stats)

    if args.json_out:
        with open(args.json_out, "w") as f:
            json.dump({"requests": results, "edge_stats": edge_stats,
                       "burst_wall_ms": wall}, f, indent=2)
        print(f"[load_client] raw records written to {args.json_out}")

    sys.exit(0 if all(r["status"] == 200 for r in results) else 2)


if __name__ == "__main__":
    main()
