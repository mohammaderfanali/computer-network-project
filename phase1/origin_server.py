#!/usr/bin/env python3
"""
Origin Server
-------------
The origin server holds the master copy of every file. Edge servers
contact this server (over plain HTTP) whenever they suffer a cache miss.

Usage:
    python3 origin_server.py [--port 8000] [--files-dir ./origin_files]
"""

import argparse
import logging
import os
from flask import Flask, send_from_directory, abort

# ---------------------------------------------------------------------------
# Logging setup: every important event is printed with a timestamp so that
# logs can be collected later for the test-scenario reports.
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [ORIGIN] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("origin")

app = Flask(__name__)


@app.route("/files/<path:filename>", methods=["GET"])
def get_file(filename):
    """Serve a file to whoever asks (normally an edge server)."""
    files_dir = app.config["FILES_DIR"]
    file_path = os.path.join(files_dir, filename)

    if not os.path.isfile(file_path):
        log.warning(f"Requested file not found: {filename}")
        abort(404)

    log.info(f"Serving file '{filename}' to requester")
    return send_from_directory(files_dir, filename)


@app.route("/health", methods=["GET"])
def health():
    """Simple health-check endpoint (useful for debugging)."""
    return {"status": "ok"}, 200


def ensure_sample_files(files_dir):
    """Create a couple of sample files if the directory is empty, so the
    project can be demoed immediately without manual setup."""
    os.makedirs(files_dir, exist_ok=True)
    samples = {
        "A.txt": "This is file A - served from the origin server.\n" * 5,
        "B.txt": "This is file B - served from the origin server.\n" * 5,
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
    parser.add_argument(
        "--files-dir",
        type=str,
        default="./origin_files",
        help="Directory that holds the master copies of the files",
    )
    args = parser.parse_args()

    ensure_sample_files(args.files_dir)
    app.config["FILES_DIR"] = os.path.abspath(args.files_dir)

    log.info(f"Origin server starting on port {args.port}, serving from {app.config['FILES_DIR']}")
    app.run(host="0.0.0.0", port=args.port, threaded=True)


if __name__ == "__main__":
    main()
