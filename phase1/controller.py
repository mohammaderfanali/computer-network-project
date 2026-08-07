#!/usr/bin/env python3
"""
Controller
----------
Central management component of the CDN:
  - Listens for UDP heartbeats from edge servers and keeps a "last seen"
    timestamp for each one.
  - A background thread marks an edge as unhealthy if no heartbeat has been
    received for more than HEALTH_TIMEOUT seconds (failure detection).
  - Exposes an HTTP API used by clients and administrators:
        GET  /edges   -> list of currently healthy edge servers
        GET  /cache   -> aggregated cache stats from all known edges
        POST /purge   -> body {"file": "<name>"} purges a file from every edge

Usage:
    python3 controller.py --udp-port 9000 --http-port 9001 \
        --edges edge1:10.0.0.2:8001 edge2:10.0.0.3:8001
"""

import argparse
import json
import logging
import socket
import threading
import time

import requests
from flask import Flask, request, jsonify

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [CONTROLLER] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("controller")

HEALTH_TIMEOUT = 6.0  # seconds without a heartbeat before an edge is considered down


class EdgeRegistry:
    """Thread-safe registry of known edges and their last-heartbeat time."""

    def __init__(self, known_edges):
        # known_edges: dict[name] = {"host": ..., "port": ...}
        self._lock = threading.Lock()
        self._edges = {
            name: {"host": info["host"], "port": info["port"],
                   "last_seen": 0.0, "healthy": False}
            for name, info in known_edges.items()
        }

    def record_heartbeat(self, name, host, port):
        with self._lock:
            if name not in self._edges:
                # Edge not pre-configured; register it dynamically.
                self._edges[name] = {"host": host, "port": port,
                                      "last_seen": time.time(), "healthy": True}
                log.info(f"Discovered new edge '{name}' at {host}:{port}")
                return
            was_healthy = self._edges[name]["healthy"]
            self._edges[name]["last_seen"] = time.time()
            self._edges[name]["healthy"] = True
            if not was_healthy:
                log.info(f"Edge '{name}' is back online")

    def check_timeouts(self):
        now = time.time()
        with self._lock:
            for name, info in self._edges.items():
                if info["healthy"] and (now - info["last_seen"] > HEALTH_TIMEOUT):
                    info["healthy"] = False
                    log.warning(f"Edge '{name}' marked as DOWN (no heartbeat for "
                                f"{HEALTH_TIMEOUT}s)")

    def healthy_edges(self):
        with self._lock:
            return {
                name: {"host": info["host"], "port": info["port"]}
                for name, info in self._edges.items() if info["healthy"]
            }

    def all_edges(self):
        with self._lock:
            return dict(self._edges)


def udp_heartbeat_listener(udp_port, registry):
    """Background thread: listen for UDP heartbeat packets from edges."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", udp_port))
    log.info(f"UDP heartbeat listener bound on port {udp_port}")

    while True:
        data, _addr = sock.recvfrom(4096)
        try:
            payload = json.loads(data.decode())
            registry.record_heartbeat(payload["name"], payload["host"], payload["port"])
            log.info(f"Heartbeat received from '{payload['name']}' "
                      f"({payload['host']}:{payload['port']}, "
                      f"cache_size={payload.get('cache_size')})")
        except (json.JSONDecodeError, KeyError) as exc:
            log.error(f"Malformed heartbeat packet: {exc}")


def health_monitor_loop(registry, interval=1.0):
    """Background thread: periodically check for timed-out edges."""
    while True:
        registry.check_timeouts()
        time.sleep(interval)


def build_app(registry):
    app = Flask(__name__)

    @app.route("/edges", methods=["GET"])
    def edges():
        """Return the list of healthy edges. Used by clients to pick a server."""
        healthy = registry.healthy_edges()
        log.info(f"Client requested edge list -> {list(healthy.keys())}")
        return jsonify(healthy)

    @app.route("/cache", methods=["GET"])
    def cache_stats():
        """Aggregate cache statistics from every known edge."""
        all_edges = registry.all_edges()
        results = {}
        for name, info in all_edges.items():
            url = f"http://{info['host']}:{info['port']}/stats"
            try:
                resp = requests.get(url, timeout=2)
                results[name] = resp.json()
            except requests.RequestException:
                results[name] = {"error": "unreachable"}
        log.info("Returned aggregated cache stats to admin")
        return jsonify(results)

    @app.route("/purge", methods=["POST"])
    def purge():
        """Purge a file from every known edge's cache."""
        body = request.get_json(force=True, silent=True) or {}
        filename = body.get("file")
        if not filename:
            return jsonify({"error": "missing 'file' field"}), 400

        results = {}
        for name, info in registry.all_edges().items():
            url = f"http://{info['host']}:{info['port']}/purge/{filename}"
            try:
                resp = requests.post(url, timeout=2)
                results[name] = resp.json()
            except requests.RequestException:
                results[name] = {"error": "unreachable"}

        log.info(f"Purge command for '{filename}' broadcast to all edges -> {results}")
        return jsonify(results)

    return app


def parse_known_edges(edge_args):
    """Parse --edges arguments of the form name:host:port."""
    known = {}
    for item in edge_args:
        name, host, port = item.split(":")
        known[name] = {"host": host, "port": int(port)}
    return known


def main():
    parser = argparse.ArgumentParser(description="Controller for the CDN project")
    parser.add_argument("--udp-port", type=int, default=9000, help="Port for heartbeat UDP packets")
    parser.add_argument("--http-port", type=int, default=9001, help="Port for the management HTTP API")
    parser.add_argument("--edges", nargs="*", default=[],
                         help="Pre-configured edges as name:host:port (optional; edges also "
                              "self-register on their first heartbeat)")
    args = parser.parse_args()

    known_edges =  parse_known_edges(args.edges)
    registry = EdgeRegistry(known_edges)

    threading.Thread(target=udp_heartbeat_listener, args=(args.udp_port, registry), daemon=True).start()
    threading.Thread(target=health_monitor_loop, args=(registry,), daemon=True).start()

    app = build_app(registry)
    log.info(f"Controller HTTP API starting on port {args.http_port}")
    app.run(host="0.0.0.0", port=args.http_port, threaded=True)


if __name__ == "__main__":
    main()
