#!/usr/bin/env python3
"""
Mininet Topology
----------------
Builds the network topology for the CDN project and launches every
service (origin, edges, controller) automatically. A Mininet CLI is opened
at the end so you can run client requests, kill edges, etc.

Usage (run as root, e.g. with sudo):
    sudo python3 topology.py

Once inside the Mininet CLI, useful commands:
    client python3 /home/.../client.py --file A.txt --controller-host 10.0.0.10
    edge1 python3 /home/.../client.py ...   (not typical, edge1 is a server)
    link edge1 s1 down     -> simulate edge1 going down (failover test)
    link edge1 s1 up       -> bring it back
"""

import os
from mininet.topo import Topo
from mininet.net import Mininet
from mininet.link import TCLink
from mininet.cli import CLI
from mininet.log import setLogLevel
from mininet.node import OVSController

# Absolute path to this project's directory, so scripts can be found
# regardless of the current working directory when Mininet starts nodes.
PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))


class CDNTopo(Topo):
    """Topology: origin, two edge servers, controller, and a client, all
    connected through a single switch with distinct link characteristics."""

    def build(self):
        origin = self.addHost('origin', ip='10.0.0.1')
        edge1 = self.addHost('edge1', ip='10.0.0.2')
        edge2 = self.addHost('edge2', ip='10.0.0.3')
        controller = self.addHost('controller', ip='10.0.0.10')
        client = self.addHost('client', ip='10.0.0.20')

        switch = self.addSwitch('s1')

        # Origin is "far away": high latency, but decent bandwidth
        self.addLink(origin, switch, bw=100, delay='200ms')
        # Edges are close to the client: low latency
        self.addLink(edge1, switch, bw=50, delay='5ms')
        self.addLink(edge2, switch, bw=50, delay='5ms')
        # Controller link
        self.addLink(controller, switch, bw=10, delay='5ms')
        # Client link
        self.addLink(client, switch, bw=20, delay='10ms')


def start_services(net):
    """Launch every component as a background process on its host."""
    origin = net.get('origin')
    edge1 = net.get('edge1')
    edge2 = net.get('edge2')
    controller = net.get('controller')

    log_dir = os.path.join(PROJECT_DIR, 'logs')
    os.makedirs(log_dir, exist_ok=True)

    # --- Controller ---------------------------------------------------
    controller.cmd(
        f"python3 {PROJECT_DIR}/controller.py "
        f"--udp-port 9000 --http-port 9001 "
        f"--edges edge1:10.0.0.2:8001 edge2:10.0.0.3:8001 "
        f"> {log_dir}/controller.log 2>&1 &"
    )

    # --- Origin server --------------------------------------------------
    origin.cmd(
        f"python3 {PROJECT_DIR}/origin_server.py "
        f"--port 8000 --files-dir {PROJECT_DIR}/origin_files "
        f"> {log_dir}/origin.log 2>&1 &"
    )

    # --- Edge servers ----------------------------------------------------
    edge1.cmd(
        f"python3 {PROJECT_DIR}/edge_server.py "
        f"--name edge1 --port 8001 --advertise-host 10.0.0.2 "
        f"--origin-host 10.0.0.1 --origin-port 8000 "
        f"--controller-host 10.0.0.10 --controller-udp-port 9000 "
        f"> {log_dir}/edge1.log 2>&1 &"
    )
    edge2.cmd(
        f"python3 {PROJECT_DIR}/edge_server.py "
        f"--name edge2 --port 8001 --advertise-host 10.0.0.3 "
        f"--origin-host 10.0.0.1 --origin-port 8000 "
        f"--controller-host 10.0.0.10 --controller-udp-port 9000 "
        f"> {log_dir}/edge2.log 2>&1 &"
    )

    print("[topology] All services started. Logs are in:", log_dir)
    print("[topology] Give services a couple of seconds to warm up before "
          "sending client requests.")


def main():
    setLogLevel('info')
    topo = CDNTopo()
    # Use the built-in OVSController so the switch behaves as a normal
    # learning L2 switch. We are not building an SDN app here, so we don't
    # need an external OpenFlow controller (this is unrelated to our own
    # "controller.py" component, which is just a regular host in the topology).
    net = Mininet(topo=topo, link=TCLink, controller=OVSController)
    net.start()

    start_services(net)

    CLI(net)

    net.stop()


if __name__ == "__main__":
    main()