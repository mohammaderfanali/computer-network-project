#!/usr/bin/env python3
"""
Controller  (Phase 2 - Challenge 1)
-----------------------------------
Central management component of the CDN:
  - Listens for UDP heartbeats from edge servers.
  - Marks an edge unhealthy when no heartbeat arrives for --health-timeout
    seconds (failure detection).
  - HTTP API:
        GET  /edges       -> healthy edge servers (used by the client both at
                             the start of a download and after a migration)
        GET  /file-info    -> NEW: {"size": ..., "sha256": ...} for a file
        GET  /cache       -> aggregated cache stats from all known edges
        POST /purge       -> body {"file": "<name>"} purges a file everywhere

CHANGES FOR PHASE 2 / CHALLENGE 1:
  * GET /file-info?filename=<name>
      The client must know the exact file size (to compute the expected size
      of every chunk, especially the last one) and the SHA256 of the master
      copy (to prove the reassembled file is correct). The controller asks
      the origin server once and then caches the answer.
  * HEALTH_TIMEOUT became the --health-timeout argument. The default is
    lowered to 3s so that a failed edge disappears from /edges quickly; this
    is what dominates the measured recovery_time.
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


class EdgeRegistry:
    """Thread-safe registry of known edges and their last-heartbeat time."""

    def __init__(self, known_edges, health_timeout):
        self._lock = threading.Lock()
        self.health_timeout = health_timeout
        self._edges = {
            name: {"host": info["host"], "port": info["port"],
                   "last_seen": 0.0, "healthy": False}
            for name, info in known_edges.items()
        }

    def record_heartbeat(self, name, host, port):
        with self._lock:
            if name not in self._edges:
                self._edges[name] = {"host": host, "port": port,
                                     "last_seen": time.time(), "healthy": True}
                log.info(f"Discovered new edge '{name}' at {host}:{port}")
                return
            was_healthy = self._edges[name]["healthy"]
            self._edges[name]["last_seen"] = time.time()
            self._edges[name]["healthy"] = True
            if not was_healthy:
                log.info(f"EDGE_UP edge={name}")

    def check_timeouts(self):
        now = time.time()
        with self._lock:
            for name, info in self._edges.items():
                if info["healthy"] and (now - info["last_seen"] > self.health_timeout):
                    info["healthy"] = False
                    log.warning(f"EDGE_DOWN edge={name} "
                                f"(no heartbeat for {self.health_timeout}s)")

    def healthy_edges(self):
        with self._lock:
            return {name: {"host": info["host"], "port": info["port"]}
                    for name, info in self._edges.items() if info["healthy"]}

    def all_edges(self):
        with self._lock:
            return dict(self._edges)


def udp_heartbeat_listener(udp_port, registry):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", udp_port))
    log.info(f"UDP heartbeat listener bound on port {udp_port}")

    while True:
        data, _addr = sock.recvfrom(4096)
        try:
            payload = json.loads(data.decode())
            registry.record_heartbeat(payload["name"], payload["host"], payload["port"])
        except (json.JSONDecodeError, KeyError) as exc:
            log.error(f"Malformed heartbeat packet: {exc}")


def health_monitor_loop(registry, interval=0.5):
    while True:
        registry.check_timeouts()
        time.sleep(interval)


def build_app(registry, origin_url):
    app = Flask(__name__)
    file_info_cache = {}
    file_info_lock = threading.Lock()

    @app.route("/edges", methods=["GET"])
    def edges():
        healthy = registry.healthy_edges()
        log.info(f"EDGE_LIST_REQUEST -> healthy={list(healthy.keys())}")
        return jsonify(healthy)

    @app.route("/file-info", methods=["GET"])
    def file_info():
        """NEW IN PHASE 2: authoritative size + checksum of a file.

        The client calls this once, before the first chunk request, and uses
        the answer for (a) computing expected_size of every chunk and
        (b) verifying the finished file.
        """
        filename = request.args.get("filename")
        if not filename:
            return jsonify({"error": "missing 'filename' query parameter"}), 400

        with file_info_lock:
            cached = file_info_cache.get(filename)
        if cached:
            return jsonify(cached)

        try:
            resp = requests.get(f"{origin_url}/meta/{filename}", timeout=5)
        except requests.RequestException as exc:
            log.error(f"Could not reach origin for metadata of '{filename}': {exc}")
            return jsonify({"error": "origin unreachable"}), 502

        if resp.status_code != 200:
            log.warning(f"Origin has no metadata for '{filename}' (HTTP {resp.status_code})")
            return jsonify({"error": "file not found at origin"}), 404

        info = resp.json()
        with file_info_lock:
            file_info_cache[filename] = info
        log.info(f"FILE_INFO file={filename} size={info['size']} "
                 f"sha256={info['sha256'][:16]}...")
        return jsonify(info)

    @app.route("/cache", methods=["GET"])
    def cache_stats():
        results = {}
        for name, info in registry.all_edges().items():
            url = f"http://{info['host']}:{info['port']}/stats"
            try:
                results[name] = requests.get(url, timeout=2).json()
            except requests.RequestException:
                results[name] = {"error": "unreachable"}
        return jsonify(results)

    @app.route("/purge", methods=["POST"])
    def purge():
        body = request.get_json(force=True, silent=True) or {}
        filename = body.get("file")
        if not filename:
            return jsonify({"error": "missing 'file' field"}), 400

        results = {}
        for name, info in registry.all_edges().items():
            url = f"http://{info['host']}:{info['port']}/purge/{filename}"
            try:
                results[name] = requests.post(url, timeout=2).json()
            except requests.RequestException:
                results[name] = {"error": "unreachable"}

        log.info(f"Purge command for '{filename}' broadcast to all edges -> {results}")
        return jsonify(results)

    return app


def parse_known_edges(edge_args):
    known = {}
    for item in edge_args:
        name, host, port = item.split(":")
        known[name] = {"host": host, "port": int(port)}
    return known


def main():
    parser = argparse.ArgumentParser(description="Controller for the CDN project")
    parser.add_argument("--udp-port", type=int, default=9000)
    parser.add_argument("--http-port", type=int, default=9001)
    parser.add_argument("--edges", nargs="*", default=[],
                        help="Pre-configured edges as name:host:port")
    parser.add_argument("--origin-host", required=True,
                        help="Origin host, used to answer /file-info")
    parser.add_argument("--origin-port", type=int, default=8000)
    parser.add_argument("--health-timeout", type=float, default=3.0,
                        help="Seconds without a heartbeat before an edge is DOWN")
    args = parser.parse_args()

    registry = EdgeRegistry(parse_known_edges(args.edges), args.health_timeout)
    origin_url = f"http://{args.origin_host}:{args.origin_port}"

    threading.Thread(target=udp_heartbeat_listener,
                     args=(args.udp_port, registry), daemon=True).start()
    threading.Thread(target=health_monitor_loop, args=(registry,), daemon=True).start()

    app = build_app(registry, origin_url)
    log.info(f"Controller HTTP API starting on port {args.http_port} "
             f"(health_timeout={args.health_timeout}s)")
    app.run(host="0.0.0.0", port=args.http_port, threaded=True)


if __name__ == "__main__":
    main()
