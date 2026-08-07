#!/usr/bin/env python3
"""
Origin Server  (Phase 2 - Challenge 1)
--------------------------------------
The origin server holds the master copy of every file. Edge servers
contact this server (over plain HTTP) whenever they suffer a cache miss.

CHANGES FOR PHASE 2 / CHALLENGE 1:
  * New endpoint  GET /meta/<filename>  -> {"size": ..., "sha256": ...}
    The controller uses it to hand the client the authoritative file size
    and checksum before the download starts.
  * ensure_sample_files() now also creates a large binary file so that a
    download is long enough to kill an edge server in the middle of it.

Usage:
    python3 origin_server.py [--port 8000] [--files-dir ./origin_files]
"""

import argparse
import hashlib
import logging
import os

from flask import Flask, send_from_directory, abort, jsonify

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [ORIGIN] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("origin")

app = Flask(__name__)

# Cache of computed checksums so we do not re-hash a big file on every call.
_meta_cache = {}


def _safe_path(filename):
    """Resolve <files_dir>/<filename> and refuse to escape the directory."""
    files_dir = app.config["FILES_DIR"]
    file_path = os.path.abspath(os.path.join(files_dir, filename))
    if not file_path.startswith(files_dir):
        return None
    return file_path


@app.route("/files/<path:filename>", methods=["GET"])
def get_file(filename):
    """Serve a file to whoever asks (normally an edge server)."""
    file_path = _safe_path(filename)
    if file_path is None or not os.path.isfile(file_path):
        log.warning(f"Requested file not found: {filename}")
        abort(404)

    log.info(f"ORIGIN_SERVE file={filename} size={os.path.getsize(file_path)}")
    return send_from_directory(app.config["FILES_DIR"], filename)


@app.route("/meta/<path:filename>", methods=["GET"])
def get_meta(filename):
    """NEW IN PHASE 2: return size + SHA256 of the master copy of a file.

    The client needs the size to know how many chunks to ask for and how big
    the last chunk is, and the checksum to verify the assembled file at the
    end of the download.
    """
    file_path = _safe_path(filename)
    if file_path is None or not os.path.isfile(file_path):
        log.warning(f"Metadata requested for missing file: {filename}")
        abort(404)

    mtime = os.path.getmtime(file_path)
    cached = _meta_cache.get(filename)
    if cached and cached["mtime"] == mtime:
        return jsonify({"filename": filename,
                        "size": cached["size"],
                        "sha256": cached["sha256"]})

    digest = hashlib.sha256()
    size = 0
    with open(file_path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(block)
            size += len(block)

    meta = {"size": size, "sha256": digest.hexdigest(), "mtime": mtime}
    _meta_cache[filename] = meta
    log.info(f"ORIGIN_META file={filename} size={size} sha256={meta['sha256'][:16]}...")
    return jsonify({"filename": filename, "size": size, "sha256": meta["sha256"]})


@app.route("/health", methods=["GET"])
def health():
    """Simple health-check endpoint (useful for debugging)."""
    return {"status": "ok"}, 200


def ensure_sample_files(files_dir, large_mb=8):
    """Create sample files if they are missing, so the project can be demoed
    immediately without manual setup."""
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

    # NEW IN PHASE 2: a file big enough that the download takes several
    # seconds, which is what makes "kill the edge mid-download" testable.
    big = os.path.join(files_dir, "large_file.bin")
    if not os.path.isfile(big):
        # Deterministic pseudo-random content (same bytes on every machine).
        block = bytes((i * 37 + 11) % 256 for i in range(65536))
        with open(big, "wb") as f:
            for _ in range(large_mb * 16):  # 16 * 64KiB = 1 MiB per iteration
                f.write(block)
        log.info(f"Created large sample file: large_file.bin ({large_mb} MiB)")


def main():
    parser = argparse.ArgumentParser(description="Origin server for the CDN project")
    parser.add_argument("--port", type=int, default=8000, help="Port to listen on")
    parser.add_argument("--files-dir", type=str, default="./origin_files",
                        help="Directory that holds the master copies of the files")
    parser.add_argument("--large-file-mb", type=int, default=8,
                        help="Size of the auto-generated large_file.bin, in MiB")
    args = parser.parse_args()

    ensure_sample_files(args.files_dir, args.large_file_mb)
    app.config["FILES_DIR"] = os.path.abspath(args.files_dir)

    log.info(f"Origin server starting on port {args.port}, serving from {app.config['FILES_DIR']}")
    app.run(host="0.0.0.0", port=args.port, threaded=True)


if __name__ == "__main__":
    main()
