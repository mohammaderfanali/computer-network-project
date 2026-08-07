#!/usr/bin/env python3
"""
Test scenario runner  (Phase 2 - Challenge 1)
---------------------------------------------
Brings up the Mininet topology, starts every service, runs one test scenario
end to end (including injecting the failure at the right moment) and leaves
readable logs behind in ./logs/.

Usage (as root):
    sudo python3 scenarios.py --scenario 1     # normal download, no failure
    sudo python3 scenarios.py --scenario 2     # edge fails mid-download
    sudo python3 scenarios.py --scenario 3     # migrate to a cold edge
    sudo python3 scenarios.py --scenario 4     # two consecutive failures
    sudo python3 scenarios.py --scenario 5     # no healthy edge left
    sudo python3 scenarios.py --scenario 6     # incomplete-chunk detection
    sudo python3 scenarios.py --scenario all   # run 1..6 one after another

Add --cli to drop into the Mininet CLI after the scenario finishes.
"""

import argparse
import os
import time

from mininet.log import setLogLevel

from topology import PROJECT_DIR, LOG_DIR, build_net, start_services

CLIENT_LOG = os.path.join(LOG_DIR, "client.log")
FILE = "large_file.bin"
CONTROLLER = "10.0.0.10"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def banner(text):
    print("\n" + "#" * 70)
    print("#  " + text)
    print("#" * 70 + "\n")


def run_client_bg(net, extra_args="", log_path=CLIENT_LOG):
    """Start the client in the background on host `client`."""
    client = net.get("client")
    if os.path.exists(log_path):
        os.remove(log_path)
    cmd = (f"python3 {PROJECT_DIR}/client.py "
           f"--file {FILE} --controller-host {CONTROLLER} "
           f"--out /tmp/received.bin "
           f"--metrics-file {LOG_DIR}/metrics.json "
           f"{extra_args}")
    client.cmd(f"( {cmd} ; echo CLIENT_EXIT=$? ) > {log_path} 2>&1 &")
    print(f"[scenario] client started: {cmd}")


def log_contains(pattern, log_path=CLIENT_LOG):
    if not os.path.exists(log_path):
        return False
    with open(log_path, errors="ignore") as f:
        return pattern in f.read()


def wait_for(pattern, timeout=60, log_path=CLIENT_LOG, label=None):
    """Block until `pattern` shows up in the client log."""
    label = label or pattern
    deadline = time.time() + timeout
    while time.time() < deadline:
        if log_contains(pattern, log_path):
            print(f"[scenario] saw '{label}' after "
                  f"{timeout - (deadline - time.time()):.1f}s")
            return True
        time.sleep(0.2)
    print(f"[scenario] TIMEOUT waiting for '{label}'")
    return False


def count_in_log(pattern, log_path=CLIENT_LOG):
    if not os.path.exists(log_path):
        return 0
    with open(log_path, errors="ignore") as f:
        return f.read().count(pattern)


def wait_for_chunks(n, timeout=60):
    """Wait until the client has received at least n chunks."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if count_in_log("CHUNK_OK") >= n:
            return True
        time.sleep(0.1)
    return False


def kill_edge_process(net, name):
    print(f"[scenario] >>> KILLING PROCESS of {name} (expect connection_error)")
    net.get(name).cmd(f"pkill -f 'edge_server.py --name {name}'")


def cut_edge_link(net, name):
    print(f"[scenario] >>> CUTTING LINK {name}<->s1 (expect timeout)")
    net.configLinkStatus(name, "s1", "down")


def warm_up(seconds=6):
    print(f"[scenario] waiting {seconds}s for services to come up ...")
    time.sleep(seconds)


def show_client_log(tail=40):
    print("\n----- last lines of logs/client.log -----")
    if os.path.exists(CLIENT_LOG):
        with open(CLIENT_LOG, errors="ignore") as f:
            lines = f.readlines()
        for line in lines[-tail:]:
            print(line.rstrip())
    print("----------------------------------------\n")


# ---------------------------------------------------------------------------
# scenarios
# ---------------------------------------------------------------------------
def scenario_1(net):
    banner("SCENARIO 1: normal download, no failure")
    run_client_bg(net, "--start-edge edge1 --chunk-timeout 5 --max-retries 1")
    wait_for("CLIENT_EXIT=", timeout=180, label="client finished")
    show_client_log()


def scenario_2(net):
    banner("SCENARIO 2: edge1 fails in the middle of the download (Warm Migration)")
    client = net.get("client")
    
    print("[scenario] warming up caches for both edge1 and edge2 ...")
    client.cmd(f"python3 -c \"import requests; requests.get('http://10.0.0.2:8001/file/{FILE}', timeout=60)\"")
    client.cmd(f"python3 -c \"import requests; requests.get('http://10.0.0.3:8001/file/{FILE}', timeout=60)\"")

    run_client_bg(net, "--start-edge edge1 --chunk-timeout 5 --max-retries 1")
    wait_for_chunks(10)
    cut_edge_link(net, "edge1")
    wait_for("CLIENT_EXIT=", timeout=180, label="client finished")
    show_client_log()

def scenario_3(net):
    banner("SCENARIO 3: migration to an edge that does NOT have the file cached")
    client = net.get("client")
    print("[scenario] warming up edge1's cache only ...")
    client.cmd(f"python3 -c \"import requests;"
               f"requests.get('http://10.0.0.2:8001/file/{FILE}',timeout=60)\"")
    print("[scenario] cache state before the download:")
    print(client.cmd(f"python3 -c \"import requests,json;"
                     f"print(json.dumps(requests.get("
                     f"'http://{CONTROLLER}:9001/cache',timeout=5).json(),indent=1))\""))

    run_client_bg(net, "--start-edge edge1 --chunk-timeout 10 --max-retries 1")
    wait_for_chunks(10)
    cut_edge_link(net, "edge1")
    wait_for("CLIENT_EXIT=", timeout=240, label="client finished")
    show_client_log()
    print("[scenario] look for CACHE_MISS + CACHE_STORE in logs/edge2.log or edge3.log")


def scenario_4(net):
    banner("SCENARIO 4: two consecutive edge failures")
    run_client_bg(net, "--start-edge edge1 --chunk-timeout 5 --max-retries 1")
    wait_for_chunks(8)
    kill_edge_process(net, "edge1")            # connection_error path
    wait_for("MIGRATE", timeout=60, label="first migration")
    time.sleep(2)
    # whichever edge the client moved to, take it down as well
    with open(CLIENT_LOG, errors="ignore") as f:
        text = f.read()
    second = "edge2" if "to_edge=edge2" in text else "edge3"
    cut_edge_link(net, second)                 # timeout path
    wait_for("CLIENT_EXIT=", timeout=240, label="client finished")
    show_client_log(60)


def scenario_5(net):
    banner("SCENARIO 5: every edge dies - the client must fail cleanly")
    run_client_bg(net, "--start-edge edge1 --chunk-timeout 5 --max-retries 1 "
                       "--edge-search-timeout 12")
    wait_for_chunks(8)
    for name in ("edge1", "edge2", "edge3"):
        cut_edge_link(net, name)
    wait_for("CLIENT_EXIT=", timeout=180, label="client finished")
    show_client_log()


def scenario_6(net):
    banner("SCENARIO 6: incomplete chunks (edge1 started with the truncation hook)")
    run_client_bg(net, "--start-edge edge1 --chunk-timeout 5 --max-retries 1")
    wait_for("CLIENT_EXIT=", timeout=180, label="client finished")
    show_client_log()


SCENARIOS = {
    "1": scenario_1, "2": scenario_2, "3": scenario_3,
    "4": scenario_4, "5": scenario_5, "6": scenario_6,
}


def main():
    parser = argparse.ArgumentParser(description="Challenge 1 test scenarios")
    parser.add_argument("--scenario", required=True,
                        choices=list(SCENARIOS.keys()) + ["all"])
    parser.add_argument("--cli", action="store_true",
                        help="Open the Mininet CLI when the scenario is done")
    args = parser.parse_args()

    setLogLevel("info")
    os.makedirs(LOG_DIR, exist_ok=True)

    to_run = list(SCENARIOS.keys()) if args.scenario == "all" else [args.scenario]

    for name in to_run:
        # A fresh network per scenario: caches, link states and dead
        # processes must not leak from one scenario into the next.
        extra = {"edge1": "--simulate-truncate-after 5"} if name == "6" else {}
        net = build_net()
        start_services(net, edge_extra_args=extra)
        warm_up(8 if name == "1" else 6)
        try:
            SCENARIOS[name](net)
            if args.cli:
                from mininet.cli import CLI
                CLI(net)
        finally:
            net.stop()
            os.system("pkill -f edge_server.py; pkill -f controller.py; "
                      "pkill -f origin_server.py")
            time.sleep(1)
        scenario_dir = os.path.join(LOG_DIR, f"scenario_{name}")
        os.makedirs(scenario_dir, exist_ok=True)
        
        files_to_save = [
            "client.log", "edge1.log", "edge2.log", "edge3.log", 
            "controller.log", "origin.log", "metrics.json"
        ]
        
        for f in files_to_save:
            src = os.path.join(LOG_DIR, f)
            if os.path.exists(src):
                dst = os.path.join(scenario_dir, f)
                os.system(f"cp {src} {dst}")


if __name__ == "__main__":
    main()
