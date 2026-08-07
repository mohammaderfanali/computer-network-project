#!/usr/bin/env python3
"""
Origin Server  (Phase 2 - Challenge 3)
--------------------------------------
The origin server holds the master copy of every file. Edge servers
contact this server (over plain HTTP) whenever they suffer a cache miss.

CHANGES FOR CHALLENGE 3:
  * --artificial-delay-ms delays every /files response on purpose. Without a
    slow origin, the leader's fetch finishes before the other concurrent
    requests arrive and there is nothing left to coalesce.

Usage:
    python3 origin_server.py [--port 8000] [--files-dir ./origin_files]
"""

import argparse
import logging
import os
import time

from flask import Flask, send_from_directory, abort

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [ORIGIN] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("origin")

app = Flask(__name__)

def _safe_path(filename):
    """Resolve <files_dir>/<filename> and refuse to escape the directory."""
    files_dir = app.config["FILES_DIR"]
    file_path = os.path.abspath(os.path.join(files_dir, filename))
    if not file_path.startswith(files_dir):
        return None
    return file_path


@app.route("/files/<path:filename>", methods=["GET"])
def get_file(filename):
    """Serve a file to whoever asks (normally an edge server).

    CHALLENGE 3 TEST HOOK: --artificial-delay-ms makes the origin slow on
    purpose, so that concurrent cache misses really do overlap in time and the
    coalescing behaviour becomes observable (and so that the edge->origin
    timeout path can be exercised).
    """
    delay_ms = app.config.get("ARTIFICIAL_DELAY_MS", 0)
    if delay_ms:
        log.info(f"ORIGIN_ARTIFICIAL_DELAY file={filename} delay={delay_ms}ms")
        time.sleep(delay_ms / 1000.0)

    file_path = _safe_path(filename)
    if file_path is None or not os.path.isfile(file_path):
        log.warning(f"Requested file not found: {filename}")
        abort(404)

    log.info(f"ORIGIN_SERVE file={filename} size={os.path.getsize(file_path)}")
    return send_from_directory(app.config["FILES_DIR"], filename)


@app.route("/health", methods=["GET"])
def health():
    """Simple health-check endpoint (useful for debugging)."""
    return {"status": "ok"}, 200


def ensure_sample_files(files_dir):
    """Create sample files if they are missing, so the project can be demoed
    immediately without manual setup."""
    os.makedirs(files_dir, exist_ok=True)

    samples = {
        "A.txt": "This is file A - served from the origin server.\n" * 5,
        "B.txt": "This is file B - served from the origin server.\n" * 5,
        "C.txt": "This is file C - served from the origin server.\n" * 5,
    }
    for name, content in samples.items():
        path = os.path.join(files_dir, name)
        if not os.path.isfile(path):
            with open(path, "w") as f:
                f.write(content)
            log.info(f"Created sample file: {name}")


def main():
    parser = argparse.ArgumentParser(description="Origin server for the CDN project")
    parser.add_argument("--port", type=int, default=8000, help="Port to listen on")
    parser.add_argument("--files-dir", type=str, default="./origin_files",
                        help="Directory that holds the master copies of the files")
    parser.add_argument("--artificial-delay-ms", type=int, default=0,
                        help="TEST HOOK (challenge 3): delay every /files "
                             "response by this many milliseconds")
    args = parser.parse_args()

    ensure_sample_files(args.files_dir)
    app.config["FILES_DIR"] = os.path.abspath(args.files_dir)
    app.config["ARTIFICIAL_DELAY_MS"] = args.artificial_delay_ms

    log.info(f"Origin server starting on port {args.port}, serving from "
             f"{app.config['FILES_DIR']} "
             f"(artificial_delay={args.artificial_delay_ms}ms)")
    app.run(host="0.0.0.0", port=args.port, threaded=True)


if __name__ == "__main__":
    main()
