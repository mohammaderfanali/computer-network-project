#!/usr/bin/env python3
"""
Client
------
Requests a file from the CDN:
  1. Asks the controller for the list of healthy edge servers.
  2. Picks one edge server (random choice among healthy ones).
  3. Sends an HTTP GET request for the file directly to that edge.

Usage:
    python3 client.py --file A.txt --controller-host 10.0.0.10 --controller-port 9001
"""

import argparse
import logging
import random
import sys
import time

import requests

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [CLIENT] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("client")


def get_healthy_edges(controller_host, controller_port):
    url = f"http://{controller_host}:{controller_port}/edges"
    log.info(f"Requesting healthy edge list from controller ({url})")
    resp = requests.get(url, timeout=5)
    resp.raise_for_status()
    return resp.json()


def request_file(edge_name, edge_info, filename):
    url = f"http://{edge_info['host']}:{edge_info['port']}/file/{filename}"
    log.info(f"Selected edge '{edge_name}' -> requesting '{filename}' from {url}")

    start = time.time()
    resp = requests.get(url, timeout=10)
    elapsed = time.time() - start

    if resp.status_code == 200:
        log.info(f"Received '{filename}' successfully in {elapsed:.3f}s "
                  f"({len(resp.text)} bytes)")
        return resp.text
    else:
        log.error(f"Failed to fetch '{filename}': HTTP {resp.status_code}")
        return None


def main():
    parser = argparse.ArgumentParser(description="Client for the CDN project")
    parser.add_argument("--file", required=True, help="Name of the file to request, e.g. A.txt")
    parser.add_argument("--controller-host", required=True)
    parser.add_argument("--controller-port", type=int, default=9001)
    args = parser.parse_args()

    try:
        edges = get_healthy_edges(args.controller_host, args.controller_port)
    except requests.RequestException as exc:
        log.error(f"Could not reach controller: {exc}")
        sys.exit(1)

    if not edges:
        log.error("No healthy edge servers available. Aborting.")
        sys.exit(1)

    edge_name = random.choice(list(edges.keys()))
    edge_info = edges[edge_name]

    content = request_file(edge_name, edge_info, args.file)
    if content is not None:
        print("---- FILE CONTENT ----")
        print(content)


if __name__ == "__main__":
    main()
