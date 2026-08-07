#!/usr/bin/env python3
"""
Edge Server
-----------
Handles client file requests. Serves from an in-memory cache when possible;
otherwise fetches the file from the origin server, caches it, and returns it.

Responsibilities:
  1. Serve GET /file/<name>            -> client-facing endpoint
  2. Serve GET /stats                  -> cache statistics (used by controller)
  3. Serve POST /purge/<name>          -> cache purge command (used by controller)
  4. Send periodic UDP heartbeats to the controller

Usage:
    python3 edge_server.py --name edge1 --port 8001 \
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
from flask import Flask, Response, jsonify

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
def make_logger(name):
    logging.basicConfig(
        level=logging.INFO,
        format=f"[%(asctime)s] [EDGE:{name}] %(message)s",
        datefmt="%H:%M:%S",
    )
    return logging.getLogger(name)


class Cache:
    """A very simple thread-safe in-memory cache."""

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


def build_app(edge_name, cache, origin_url, log):
    app = Flask(__name__)

    @app.route("/file/<path:filename>", methods=["GET"])
    def get_file(filename):
        """Client-facing endpoint: return the requested file."""
        log.info(f"Received client request for '{filename}'")

        cached = cache.get(filename)
        if cached is not None:
            log.info(f"CACHE HIT for '{filename}' -> responding immediately")
            return Response(cached, mimetype="text/plain")

        # Cache miss: fetch the file from the origin server
        log.info(f"CACHE MISS for '{filename}' -> fetching from origin")
        try:
            resp = requests.get(f"{origin_url}/files/{filename}", timeout=5)
        except requests.RequestException as exc:
            log.error(f"Failed to reach origin server: {exc}")
            return Response("Origin server unreachable", status=502)

        if resp.status_code != 200:
            log.warning(f"Origin server returned {resp.status_code} for '{filename}'")
            return Response("File not found", status=404)

        content = resp.text
        cache.put(filename, content)
        log.info(f"Fetched '{filename}' from origin and stored it in cache")
        return Response(content, mimetype="text/plain")

    @app.route("/stats", methods=["GET"])
    def stats():
        """Return cache statistics. Called by the controller's /cache endpoint."""
        return jsonify({
            "edge": edge_name,
            "cache_size": cache.size(),
            "cache_hits": cache.hits,
            "cache_misses": cache.misses,
        })

    @app.route("/purge/<path:filename>", methods=["POST"])
    def purge(filename):
        """Purge a single file from the local cache. Called by the controller."""
        existed = cache.purge(filename)
        if existed:
            log.info(f"Purged '{filename}' from cache (requested by controller)")
        else:
            log.info(f"Purge requested for '{filename}' but it was not cached")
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
            log.info(f"Sent heartbeat to controller ({controller_host}:{controller_udp_port})")
        except OSError as exc:
            log.error(f"Failed to send heartbeat: {exc}")
        time.sleep(interval)


def main():
    parser = argparse.ArgumentParser(description="Edge server for the CDN project")
    parser.add_argument("--name", required=True, help="Unique edge server name, e.g. edge1")
    parser.add_argument("--host", default="0.0.0.0", help="Host/IP this edge listens on")
    parser.add_argument("--port", type=int, required=True, help="HTTP port for client requests")
    parser.add_argument("--advertise-host", required=True,
                         help="IP address the controller/clients should use to reach this edge")
    parser.add_argument("--origin-host", required=True)
    parser.add_argument("--origin-port", type=int, default=8000)
    parser.add_argument("--controller-host", required=True)
    parser.add_argument("--controller-udp-port", type=int, default=9000)
    parser.add_argument("--heartbeat-interval", type=float, default=2.0,
                         help="Seconds between heartbeat messages")
    args = parser.parse_args()

    log = make_logger(args.name)
    cache = Cache()
    origin_url = f"http://{args.origin_host}:{args.origin_port}"

    # Start the heartbeat thread
    hb_thread = threading.Thread(
        target=heartbeat_loop,
        args=(args.name, args.advertise_host, args.port, args.controller_host,
              args.controller_udp_port, cache, args.heartbeat_interval, log),
        daemon=True,
    )
    hb_thread.start()

    app = build_app(args.name, cache, origin_url, log)
    log.info(f"Edge server '{args.name}' starting on {args.host}:{args.port} "
              f"(advertised as {args.advertise_host}:{args.port})")
    app.run(host=args.host, port=args.port, threaded=True)


if __name__ == "__main__":
    main()
