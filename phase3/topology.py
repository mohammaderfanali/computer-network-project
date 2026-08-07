#!/usr/bin/env python3
"""
Mininet Topology  (Phase 2 - Challenge 3)
-----------------------------------------
Builds the network topology for the CDN project and launches every service
(origin, edges, controller). A Mininet CLI is opened at the end.

CHANGES FOR CHALLENGE 3:
  * A third edge (edge3, 10.0.0.4) was added so that one edge can run with
    coalescing OFF as the measurement baseline while another runs with it ON.
  * start_services() takes edge_extra_args and origin_extra_args, so each
    scenario can start the edges in different modes and make the origin slow.

Usage (run as root):
    sudo python3 topology.py

Inside the Mininet CLI:
    client python3 /path/to/load_client.py --controller-host 10.0.0.10 \
        --edge edge1 --file A.txt --concurrency 20 --reset-metrics
"""

import os
import sys

from mininet.topo import Topo
from mininet.net import Mininet
from mininet.link import TCLink
from mininet.cli import CLI
from mininet.log import setLogLevel
from mininet.node import OVSController

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(PROJECT_DIR, "logs")

# Use the SAME interpreter that is running this script to start every service.
# This matters when the project runs inside a virtualenv: `sudo python3 ...`
# inside a Mininet host would otherwise fall back to the system interpreter,
# which does not have flask/requests installed.
PYTHON = sys.executable

EDGES = {
    "edge1": "10.0.0.2",
    "edge2": "10.0.0.3",
    "edge3": "10.0.0.4",
}


class CDNTopo(Topo):
    """origin, three edge servers, controller and a client, all connected
    through a single switch with distinct link characteristics."""

    def build(self):
        origin = self.addHost('origin', ip='10.0.0.1')
        edge1 = self.addHost('edge1', ip=EDGES["edge1"])
        edge2 = self.addHost('edge2', ip=EDGES["edge2"])
        edge3 = self.addHost('edge3', ip=EDGES["edge3"])
        controller = self.addHost('controller', ip='10.0.0.10')
        client = self.addHost('client', ip='10.0.0.20')

        switch = self.addSwitch('s1')

        # Origin is "far away": high latency, but decent bandwidth
        self.addLink(origin, switch, bw=100, delay='200ms')
        # Edges are close to the client: low latency
        self.addLink(edge1, switch, bw=50, delay='5ms')
        self.addLink(edge2, switch, bw=50, delay='5ms')
        self.addLink(edge3, switch, bw=50, delay='5ms')
        # Controller link
        self.addLink(controller, switch, bw=10, delay='5ms')
        # Client link
        self.addLink(client, switch, bw=20, delay='10ms')


def start_services(net, edge_extra_args=None, origin_extra_args=""):
    """Launch every component as a background process on its host.

    edge_extra_args   dict of edge name -> extra CLI arguments
    origin_extra_args extra CLI arguments for the origin (challenge 3 uses
                      --artificial-delay-ms to make origin fetches slow)
    """
    edge_extra_args = edge_extra_args or {}
    os.makedirs(LOG_DIR, exist_ok=True)

    controller = net.get('controller')
    origin = net.get('origin')

    edge_list = " ".join(f"{name}:{ip}:8001" for name, ip in EDGES.items())
    controller.cmd(
        f"{PYTHON} {PROJECT_DIR}/controller.py "
        f"--udp-port 9000 --http-port 9001 "
        f"--health-timeout 3 "
        f"--edges {edge_list} "
        f"> {LOG_DIR}/controller.log 2>&1 &"
    )

    origin.cmd(
        f"{PYTHON} {PROJECT_DIR}/origin_server.py "
        f"--port 8000 --files-dir {PROJECT_DIR}/origin_files "
        f"{origin_extra_args} "
        f"> {LOG_DIR}/origin.log 2>&1 &"
    )

    for name, ip in EDGES.items():
        host = net.get(name)
        host.cmd(
            f"{PYTHON} {PROJECT_DIR}/edge_server.py "
            f"--name {name} --port 8001 --advertise-host {ip} "
            f"--origin-host 10.0.0.1 --origin-port 8000 "
            f"--controller-host 10.0.0.10 --controller-udp-port 9000 "
            f"--heartbeat-interval 1 "
            f"{edge_extra_args.get(name, '')} "
            f"> {LOG_DIR}/{name}.log 2>&1 &"
        )

    print("[topology] Interpreter used for all services:", PYTHON)
    print("[topology] All services started. Logs are in:", LOG_DIR)
    print("[topology] Wait ~5 seconds before sending client requests.")


def build_net():
    net = Mininet(topo=CDNTopo(), link=TCLink, controller=OVSController)
    net.start()
    return net


def main():
    setLogLevel('info')
    net = build_net()
    start_services(net)
    CLI(net)
    net.stop()


if __name__ == "__main__":
    main()
