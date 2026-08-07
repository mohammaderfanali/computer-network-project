#!/usr/bin/env python3
"""
Edge Server  (Phase 2 - Challenge 3: request coalescing)
--------------------------------------------------------
Handles client file requests. Serves from an in-memory cache when possible;
otherwise fetches the file from the origin server, caches it, and returns it.

CHANGES RELATIVE TO PHASE 1:
  * An InFlightRegistry tracks, per file key, whether an origin fetch is
    already running. The first cache miss becomes the LEADER and performs the
    fetch; every concurrent cache miss for the SAME file becomes a COLLAPSED
    request and waits for the leader's result instead of hitting the origin.
  * Coalescing is per file key: requests for different files never wait on
    each other.
  * Waiters are never blocked forever: they wait with a timeout, and a leader
    failure is propagated to every waiter.
  * --coalescing off restores the phase-1 behaviour (every miss fetches
    independently). That is the baseline for the origin_fetch_reduction metric.
  * A purge that arrives while a fetch is in flight marks the in-flight entry;
    the leader then still answers the waiters but does NOT store the object in
    the cache (documented decision - see README).

Usage:
    python3 edge_server.py --name edge1 --port 8001 --advertise-host 10.0.0.2 \
        --origin-host 10.0.0.1 --origin-port 8000 \
        --controller-host 10.0.0.10 --controller-udp-port 9000 \
        [--coalescing on|off] [--origin-timeout 10] [--collapse-wait-timeout 30]
"""

import argparse
import json
import logging
import socket
import threading
import time
import uuid

import requests
from flask import Flask, Response, jsonify, request


def make_logger(name):
    logging.basicConfig(
        level=logging.INFO,
        format=f"[%(asctime)s.%(msecs)03d] [EDGE:{name}] %(message)s",
        datefmt="%H:%M:%S",
    )
    return logging.getLogger(name)


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------
class Cache:
    """A very simple thread-safe in-memory cache. Values are bytes."""

    def __init__(self):
        self._store = {}
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get(self, key):
        with self._lock:
            if key in self._store:
                self.hits += 1
                return self._store[key]
            self.misses += 1
            return None

    def peek(self, key):
        """Look up without touching the hit/miss counters."""
        with self._lock:
            return self._store.get(key)

    def put(self, key, value):
        with self._lock:
            self._store[key] = value

    def purge(self, key):
        with self._lock:
            existed = key in self._store
            self._store.pop(key, None)
            return existed

    def size(self):
        with self._lock:
            return len(self._store)

    def bytes_used(self):
        with self._lock:
            return sum(len(v) for v in self._store.values())


# ---------------------------------------------------------------------------
# CHALLENGE 3: request coalescing
# ---------------------------------------------------------------------------
class FetchState:
    """Shared state of one in-flight origin fetch.

    The leader fills in `data` or `error` and then sets `event`; every waiter
    blocks on `event` and reads the result afterwards.
    """

    def __init__(self, leader_request_id):
        self.event = threading.Event()
        self.leader_request_id = leader_request_id
        self.data = None
        self.error = None
        self.waiters = 0          # how many requests collapsed onto this fetch
        self.purged = False       # a purge arrived while the fetch was running
        self.started_at = time.time()


class InFlightRegistry:
    """Maps file_key -> FetchState for fetches that are currently running."""

    def __init__(self):
        self._lock = threading.Lock()
        self._map = {}

    def join_or_lead(self, key, request_id):
        """Atomically either become the leader for `key`, or join the fetch that
        is already running for it.

        Returns (state, is_leader). The whole check-and-insert happens under a
        single lock, which is what makes this race-free: two threads that miss
        the cache at the same instant cannot both become leaders.
        """
        with self._lock:
            state = self._map.get(key)
            if state is None:
                state = FetchState(request_id)
                self._map[key] = state
                return state, True
            state.waiters += 1
            return state, False

    def finish(self, key, state):
        """Remove the entry so later requests do not join a finished fetch."""
        with self._lock:
            if self._map.get(key) is state:
                del self._map[key]

    def mark_purged(self, key):
        with self._lock:
            state = self._map.get(key)
            if state is not None:
                state.purged = True
                return True
            return False

    def snapshot(self):
        with self._lock:
            return {k: v.waiters for k, v in self._map.items()}


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------
class Metrics:
    """All counters required by the challenge-3 metrics table."""

    def __init__(self):
        self._lock = threading.Lock()
        self.client_request_count = 0
        self.origin_fetch_count = 0
        self.origin_fetch_failed_count = 0
        self.collapsed_request_count = 0
        self.collapsed_request_failed_count = 0
        self.cache_hit_after_collapse_count = 0
        self.bytes_served = 0
        self.max_waiters_per_file = {}
        self.wait_times_ms = []        # collapsed requests only
        self.response_times_ms = []    # every client request
        self.leader_response_times_ms = []
        self.collapsed_response_times_ms = []
        self.files_fetched_from_origin = set()

    def bump(self, field, amount=1):
        with self._lock:
            setattr(self, field, getattr(self, field) + amount)

    def record_wait(self, ms):
        with self._lock:
            self.wait_times_ms.append(ms)

    def record_response(self, ms, is_leader=False, is_collapsed=False):
        with self._lock:
            self.response_times_ms.append(ms)
            if is_leader:
                self.leader_response_times_ms.append(ms)
            if is_collapsed:
                self.collapsed_response_times_ms.append(ms)

    def record_waiters(self, filename, count):
        with self._lock:
            if count > self.max_waiters_per_file.get(filename, 0):
                self.max_waiters_per_file[filename] = count

    def note_origin_file(self, filename):
        with self._lock:
            self.files_fetched_from_origin.add(filename)

    def seen_from_origin(self, filename):
        with self._lock:
            return filename in self.files_fetched_from_origin

    @staticmethod
    def _pct(values, p):
        if not values:
            return None
        ordered = sorted(values)
        idx = min(len(ordered) - 1, int(round((p / 100.0) * (len(ordered) - 1))))
        return round(ordered[idx], 2)

    @staticmethod
    def _avg(values):
        return round(sum(values) / len(values), 2) if values else None

    def snapshot(self):
        with self._lock:
            waits = list(self.wait_times_ms)
            responses = list(self.response_times_ms)
            leader_responses = list(self.leader_response_times_ms)
            collapsed_responses = list(self.collapsed_response_times_ms)
            # "collapsible" = requests that actually reached the cache-miss path
            collapsible = self.collapsed_request_count + self.origin_fetch_count
            return {
                "client_request_count": self.client_request_count,
                "origin_fetch_count": self.origin_fetch_count,
                "origin_fetch_failed_count": self.origin_fetch_failed_count,
                "collapsed_request_count": self.collapsed_request_count,
                "collapsed_request_failed_count": self.collapsed_request_failed_count,
                "cache_hit_after_collapse_count": self.cache_hit_after_collapse_count,
                "collapse_ratio": (round(self.collapsed_request_count / collapsible, 3)
                                   if collapsible else None),
                "average_wait_time_ms": self._avg(waits),
                "p95_wait_time_ms": self._pct(waits, 95),
                "max_wait_time_ms": round(max(waits), 2) if waits else None,
                "average_response_time_ms": self._avg(responses),
                "p95_response_time_ms": self._pct(responses, 95),
                "average_leader_response_time_ms": self._avg(leader_responses),
                "average_collapsed_response_time_ms": self._avg(collapsed_responses),
                "max_waiters_per_file": dict(self.max_waiters_per_file),
                "distinct_files_fetched_from_origin": len(self.files_fetched_from_origin),
                "bytes_served": self.bytes_served,
            }

    def reset(self):
        with self._lock:
            self.client_request_count = 0
            self.origin_fetch_count = 0
            self.origin_fetch_failed_count = 0
            self.collapsed_request_count = 0
            self.collapsed_request_failed_count = 0
            self.cache_hit_after_collapse_count = 0
            self.bytes_served = 0
            self.max_waiters_per_file = {}
            self.wait_times_ms = []
            self.response_times_ms = []
            self.leader_response_times_ms = []
            self.collapsed_response_times_ms = []
            self.files_fetched_from_origin = set()


# ---------------------------------------------------------------------------
# Flask app
# ---------------------------------------------------------------------------
def build_app(edge_name, cache, metrics, in_flight, origin_url, log, cfg):
    app = Flask(__name__)

    def do_origin_fetch(filename):
        """The actual HTTP call to the origin. Returns (content, error)."""
        try:
            resp = requests.get(f"{origin_url}/files/{filename}",
                                timeout=cfg["origin_timeout"])
        except requests.exceptions.Timeout:
            return None, "timeout"
        except requests.RequestException as exc:
            return None, f"connection_error:{type(exc).__name__}"

        if resp.status_code != 200:
            return None, f"http_{resp.status_code}"
        return resp.content, None

    def fetch_no_coalescing(filename, request_id):
        """Baseline path (--coalescing off): every miss fetches on its own."""
        log.info(f"ORIGIN_FETCH_START file={filename} edge={edge_name} "
                 f"leader_request={request_id} mode=no_coalescing")
        t0 = time.time()
        content, error = do_origin_fetch(filename)
        metrics.bump("origin_fetch_count")
        metrics.note_origin_file(filename)
        if error:
            metrics.bump("origin_fetch_failed_count")
            log.error(f"ORIGIN_FETCH_FAILED file={filename} edge={edge_name} "
                      f"reason={error}")
            return None, error
        cache.put(filename, content)
        log.info(f"CACHE_STORE file={filename} edge={edge_name} size={len(content)} "
                 f"fetch_time={(time.time() - t0) * 1000:.1f}ms")
        log.info(f"ORIGIN_FETCH_DONE file={filename} edge={edge_name} served_waiters=0")
        return content, None

    def fetch_with_coalescing(filename, request_id):
        """CHALLENGE 3 core.

        Either lead the origin fetch for `filename`, or collapse onto the fetch
        that is already running for it.
        """
        state, is_leader = in_flight.join_or_lead(filename, request_id)

        # ------------------------- follower -------------------------
        if not is_leader:
            metrics.bump("collapsed_request_count")
            metrics.record_waiters(filename, state.waiters)
            log.info(f"REQUEST_COLLAPSED file={filename} edge={edge_name} "
                     f"waiting_request={request_id} "
                     f"leader_request={state.leader_request_id} "
                     f"waiters={state.waiters}")

            wait_start = time.time()
            completed = state.event.wait(timeout=cfg["collapse_wait_timeout"])
            waited_ms = (time.time() - wait_start) * 1000
            metrics.record_wait(waited_ms)

            if not completed:
                # The leader is pathologically slow. Give up rather than block
                # forever: waiters must never deadlock.
                metrics.bump("collapsed_request_failed_count")
                log.error(f"COLLAPSED_REQUEST_FAILED file={filename} edge={edge_name} "
                          f"request={request_id} reason=wait_timeout "
                          f"waited={waited_ms:.1f}ms")
                return None, "collapse_wait_timeout", False

            if state.error:
                metrics.bump("collapsed_request_failed_count")
                log.error(f"COLLAPSED_REQUEST_FAILED file={filename} edge={edge_name} "
                          f"request={request_id} reason={state.error} "
                          f"waited={waited_ms:.1f}ms")
                return None, state.error, False

            log.info(f"COLLAPSED_REQUEST_SERVED file={filename} edge={edge_name} "
                     f"request={request_id} waited={waited_ms:.1f}ms")
            return state.data, None, False

        # -------------------------- leader --------------------------
        log.info(f"ORIGIN_FETCH_START file={filename} edge={edge_name} "
                 f"leader_request={request_id}")
        t0 = time.time()
        content, error = do_origin_fetch(filename)
        fetch_ms = (time.time() - t0) * 1000
        metrics.bump("origin_fetch_count")
        metrics.note_origin_file(filename)

        if error:
            metrics.bump("origin_fetch_failed_count")
            log.error(f"ORIGIN_FETCH_FAILED file={filename} edge={edge_name} "
                      f"reason={error} elapsed={fetch_ms:.1f}ms "
                      f"waiters={state.waiters}")
        elif state.purged:
            # A purge arrived mid-fetch. Documented decision: answer the
            # waiters with the bytes we already have, but do not store them.
            log.warning(f"FETCH_RESULT_DISCARDED file={filename} edge={edge_name} "
                        f"reason=purged_during_fetch (not cached)")
        else:
            cache.put(filename, content)
            log.info(f"CACHE_STORE file={filename} edge={edge_name} "
                     f"size={len(content)} fetch_time={fetch_ms:.1f}ms")

        # Publish the result and wake every waiter. Removing the registry entry
        # BEFORE setting the event means a request arriving right now starts a
        # fresh fetch (or, more likely, gets a cache hit) instead of joining a
        # fetch that has already finished.
        state.data = content
        state.error = error
        in_flight.finish(filename, state)
        state.event.set()

        log.info(f"ORIGIN_FETCH_DONE file={filename} edge={edge_name} "
                 f"served_waiters={state.waiters} elapsed={fetch_ms:.1f}ms")
        metrics.record_waiters(filename, state.waiters)
        return content, error, True

    def get_content(filename, request_id):
        """Cache lookup, then the coalescing (or baseline) miss path.

        Returns (content, cache_state, error, was_leader).

        was_leader is True only for the request that actually performed the
        origin fetch. That distinction is what lets the report answer
        "do collapsed requests wait longer than the leader?".
        """
        content = cache.get(filename)
        if content is not None:
            return content, "HIT", None, False

        log.info(f"CACHE_MISS file={filename} edge={edge_name} request={request_id}")
        if cfg["coalescing"]:
            content, error, was_leader = fetch_with_coalescing(filename, request_id)
        else:
            content, error = fetch_no_coalescing(filename, request_id)
            was_leader = error is None
        return content, "MISS", error, was_leader

    # -----------------------------------------------------------------------
    @app.route("/file/<path:filename>", methods=["GET"])
    def get_file(filename):
        request_id = f"req-{uuid.uuid4().hex[:6]}"
        t_request = time.time()
        metrics.bump("client_request_count")

        was_hit = cache.peek(filename) is not None
        content, cache_state, error, was_leader = get_content(filename, request_id)

        if error is not None or content is None:
            metrics.record_response((time.time() - t_request) * 1000)
            log.warning(f"REQUEST_FAILED file={filename} request={request_id} "
                        f"reason={error}")
            return Response(f"File unavailable: {error}", status=502,
                            headers={"X-Edge-Name": edge_name,
                                     "X-Request-Id": request_id,
                                     "X-Error": str(error)})

        if cache_state == "HIT":
            if metrics.seen_from_origin(filename):
                metrics.bump("cache_hit_after_collapse_count")
            log.info(f"CACHE_HIT file={filename} edge={edge_name} request={request_id}")

        file_size = len(content)
        metrics.bump("bytes_served", file_size)
        elapsed = (time.time() - t_request) * 1000
        metrics.record_response(elapsed,
                                is_leader=was_leader and not was_hit,
                                is_collapsed=(cache_state == "MISS" and not was_leader))
        log.info(f"FILE_SERVED file={filename} size={file_size} cache={cache_state} "
                 f"request={request_id} rt={elapsed:.1f}ms")

        return Response(content, mimetype="application/octet-stream",
                        headers={"X-Edge-Name": edge_name,
                                 "X-Cache": cache_state,
                                 "X-Request-Id": request_id,
                                 "X-File-Size": str(file_size)})

    @app.route("/stats", methods=["GET"])
    def stats():
        payload = {
            "edge": edge_name,
            "coalescing": cfg["coalescing"],
            "cache_size": cache.size(),
            "cache_bytes": cache.bytes_used(),
            "cache_hits": cache.hits,
            "cache_misses": cache.misses,
            "cache_hit_ratio": (round(cache.hits / (cache.hits + cache.misses), 3)
                                if (cache.hits + cache.misses) else None),
            "in_flight": in_flight.snapshot(),
        }
        payload.update(metrics.snapshot())
        return jsonify(payload)

    @app.route("/metrics/reset", methods=["POST"])
    def metrics_reset():
        metrics.reset()
        cache.hits = 0
        cache.misses = 0
        log.info("METRICS_RESET")
        return jsonify({"reset": True})

    @app.route("/purge/<path:filename>", methods=["POST"])
    def purge(filename):
        existed = cache.purge(filename)
        in_flight_marked = in_flight.mark_purged(filename)
        log.info(f"PURGE_DONE file={filename} edge={edge_name} existed={existed} "
                 f"in_flight_marked={in_flight_marked} reason=controller_request")
        return jsonify({"purged": existed, "in_flight_marked": in_flight_marked})

    return app


# ---------------------------------------------------------------------------
def heartbeat_loop(edge_name, edge_host, edge_port, controller_host,
                   controller_udp_port, cache, interval, log):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    while True:
        payload = {
            "name": edge_name,
            "host": edge_host,
            "port": edge_port,
            "cache_size": cache.size(),
            "timestamp": time.time(),
        }
        try:
            sock.sendto(json.dumps(payload).encode(),
                        (controller_host, controller_udp_port))
        except OSError as exc:
            log.error(f"Failed to send heartbeat: {exc}")
        time.sleep(interval)


def main():
    parser = argparse.ArgumentParser(description="Edge server for the CDN project")
    parser.add_argument("--name", required=True)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--advertise-host", required=True)
    parser.add_argument("--origin-host", required=True)
    parser.add_argument("--origin-port", type=int, default=8000)
    parser.add_argument("--controller-host", required=True)
    parser.add_argument("--controller-udp-port", type=int, default=9000)
    parser.add_argument("--heartbeat-interval", type=float, default=1.0)
    parser.add_argument("--coalescing", choices=["on", "off"], default="on",
                        help="Request coalescing. 'off' reproduces the phase-1 "
                             "behaviour and is the measurement baseline")
    parser.add_argument("--origin-timeout", type=float, default=10.0,
                        help="Timeout of the edge->origin request")
    parser.add_argument("--collapse-wait-timeout", type=float, default=30.0,
                        help="How long a collapsed request waits for the leader "
                             "before giving up (never infinite)")
    args = parser.parse_args()

    log = make_logger(args.name)
    cache = Cache()
    metrics = Metrics()
    in_flight = InFlightRegistry()
    origin_url = f"http://{args.origin_host}:{args.origin_port}"

    cfg = {
        "coalescing": args.coalescing == "on",
        "origin_timeout": args.origin_timeout,
        "collapse_wait_timeout": args.collapse_wait_timeout,
    }

    threading.Thread(
        target=heartbeat_loop,
        args=(args.name, args.advertise_host, args.port, args.controller_host,
              args.controller_udp_port, cache, args.heartbeat_interval, log),
        daemon=True,
    ).start()

    app = build_app(args.name, cache, metrics, in_flight, origin_url, log, cfg)
    log.info(f"Edge server '{args.name}' starting on {args.host}:{args.port} "
             f"(coalescing={'ON' if cfg['coalescing'] else 'OFF'}, "
             f"origin_timeout={args.origin_timeout}s)")
    app.run(host=args.host, port=args.port, threaded=True)


if __name__ == "__main__":
    main()
