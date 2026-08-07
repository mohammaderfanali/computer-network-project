#!/usr/bin/env python3
"""
Edge Server  (Phase 2 - Challenge 1)
------------------------------------
Handles client file requests. Serves from an in-memory cache when possible;
otherwise fetches the file from the origin server, caches it, and returns it.

CHANGES FOR PHASE 2 / CHALLENGE 1:
  1. The cache now stores BYTES, not str. Offsets in the challenge are byte
     offsets, so anything else breaks on non-ASCII content.
  2. GET /file/<name> accepts ?offset=<int>&length=<int> and returns only
     that slice of the file. Without those parameters the phase-1 behaviour
     (whole file in one response) is preserved.
  3. On a cache miss the edge fetches the WHOLE file from the origin, stores
     it, and only then answers the requested slice - exactly as the challenge
     description asks.
  4. Extra response headers let the client (and the logs) see what happened:
        X-Edge-Name, X-Cache (HIT/MISS), X-File-Size,
        X-Chunk-Offset, X-Chunk-Length
  5. --simulate-truncate-after N: after N chunk requests this edge starts
     returning half-sized chunks. Purely a test hook, used to exercise the
     "incomplete chunk" failure mode of the client.

Usage:
    python3 edge_server.py --name edge1 --port 8001 --advertise-host 10.0.0.2 \
        --origin-host 10.0.0.1 --origin-port 8000 \
        --controller-host 10.0.0.10 --controller-udp-port 9000
"""

import argparse
import json
import logging
import socket
import threading
import time

import requests
from flask import Flask, Response, jsonify, request


def make_logger(name):
    logging.basicConfig(
        level=logging.INFO,
        format=f"[%(asctime)s] [EDGE:{name}] %(message)s",
        datefmt="%H:%M:%S",
    )
    return logging.getLogger(name)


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


class Counters:
    """Counters reported through /stats, used when writing the report."""

    def __init__(self):
        self._lock = threading.Lock()
        self.chunk_requests = 0
        self.origin_fetches = 0
        self.bytes_served = 0

    def bump(self, field, amount=1):
        with self._lock:
            setattr(self, field, getattr(self, field) + amount)

    def snapshot(self):
        with self._lock:
            return {"chunk_requests": self.chunk_requests,
                    "origin_fetches": self.origin_fetches,
                    "bytes_served": self.bytes_served}


def build_app(edge_name, cache, counters, origin_url, log, truncate_after=0):
    app = Flask(__name__)

    def fetch_from_origin(filename):
        """Fetch the whole file from the origin and cache it. Returns bytes
        or None when the origin could not provide the file."""
        log.info(f"CACHE_MISS file={filename} -> fetching whole file from origin")
        t0 = time.time()
        try:
            resp = requests.get(f"{origin_url}/files/{filename}", timeout=10)
        except requests.RequestException as exc:
            log.error(f"ORIGIN_FETCH_FAILED file={filename} reason={exc}")
            return None

        if resp.status_code != 200:
            log.warning(f"ORIGIN_FETCH_FAILED file={filename} status={resp.status_code}")
            return None

        content = resp.content            # bytes, not text
        cache.put(filename, content)
        counters.bump("origin_fetches")
        log.info(f"CACHE_STORE file={filename} size={len(content)} "
                 f"fetch_time={(time.time() - t0) * 1000:.1f}ms")
        return content

    @app.route("/file/<path:filename>", methods=["GET"])
    def get_file(filename):
        """Client-facing endpoint.

        Phase 1 behaviour:  GET /file/A.txt              -> whole file
        Phase 2 behaviour:  GET /file/A.txt?offset=0&length=65536 -> one chunk
        """
        offset = request.args.get("offset", type=int)
        length = request.args.get("length", type=int)
        ranged = offset is not None

        content = cache.get(filename)
        cache_state = "HIT" if content is not None else "MISS"
        if content is None:
            content = fetch_from_origin(filename)
            if content is None:
                return Response("File unavailable at origin", status=502)

        file_size = len(content)

        if not ranged:
            # Backwards-compatible whole-file response (phase 1 clients).
            log.info(f"FULL_FILE_SERVED file={filename} size={file_size} cache={cache_state}")
            counters.bump("bytes_served", file_size)
            return Response(content, mimetype="application/octet-stream",
                            headers={"X-Edge-Name": edge_name,
                                     "X-Cache": cache_state,
                                     "X-File-Size": str(file_size)})

        if offset < 0 or offset > file_size:
            log.warning(f"BAD_RANGE file={filename} offset={offset} file_size={file_size}")
            return Response("Requested offset is outside the file", status=416)

        if length is None or length <= 0:
            length = file_size - offset
        chunk = content[offset: offset + length]

        counters.bump("chunk_requests")

        # ---- test hook: deliberately return a short chunk ------------------
        if truncate_after and counters.chunk_requests > truncate_after and len(chunk) > 1:
            chunk = chunk[: len(chunk) // 2]
            log.warning(f"SIMULATED_TRUNCATION file={filename} offset={offset} "
                        f"sent={len(chunk)} (test hook)")

        counters.bump("bytes_served", len(chunk))
        log.info(f"CHUNK_SERVED file={filename} offset={offset} "
                 f"requested={length} sent={len(chunk)} cache={cache_state}")

        return Response(chunk, mimetype="application/octet-stream",
                        headers={"X-Edge-Name": edge_name,
                                 "X-Cache": cache_state,
                                 "X-File-Size": str(file_size),
                                 "X-Chunk-Offset": str(offset),
                                 "X-Chunk-Length": str(len(chunk))})

    @app.route("/stats", methods=["GET"])
    def stats():
        payload = {
            "edge": edge_name,
            "cache_size": cache.size(),
            "cache_bytes": cache.bytes_used(),
            "cache_hits": cache.hits,
            "cache_misses": cache.misses,
        }
        payload.update(counters.snapshot())
        return jsonify(payload)

    @app.route("/purge/<path:filename>", methods=["POST"])
    def purge(filename):
        existed = cache.purge(filename)
        log.info(f"PURGE_DONE file={filename} existed={existed} reason=controller_request")
        return jsonify({"purged": existed})

    return app


def heartbeat_loop(edge_name, edge_host, edge_port, controller_host,
                   controller_udp_port, cache, interval, log):
    """Periodically send a UDP heartbeat to the controller with our status."""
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
            sock.sendto(json.dumps(payload).encode(), (controller_host, controller_udp_port))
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
    parser.add_argument("--heartbeat-interval", type=float, default=1.0,
                        help="Seconds between heartbeat messages")
    parser.add_argument("--simulate-truncate-after", type=int, default=0,
                        help="TEST HOOK: after N chunk requests, return half-sized chunks")
    args = parser.parse_args()

    log = make_logger(args.name)
    cache = Cache()
    counters = Counters()
    origin_url = f"http://{args.origin_host}:{args.origin_port}"

    threading.Thread(
        target=heartbeat_loop,
        args=(args.name, args.advertise_host, args.port, args.controller_host,
              args.controller_udp_port, cache, args.heartbeat_interval, log),
        daemon=True,
    ).start()

    app = build_app(args.name, cache, counters, origin_url, log,
                    truncate_after=args.simulate_truncate_after)
    log.info(f"Edge server '{args.name}' starting on {args.host}:{args.port} "
             f"(advertised as {args.advertise_host}:{args.port})")
    app.run(host=args.host, port=args.port, threaded=True)


if __name__ == "__main__":
    main()
