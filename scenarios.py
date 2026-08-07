#!/usr/bin/env python3
"""
Test scenario runner  (Phase 2 - Challenge 3: request coalescing)
-----------------------------------------------------------------
Brings up the Mininet topology, starts the services, runs one challenge-3
scenario, and leaves readable logs in ./logs/.

Usage (as root):
    sudo python3 scenarios.py --scenario 1     # N concurrent requests, one uncached file
    sudo python3 scenarios.py --scenario 2     # concurrent requests for different files
    sudo python3 scenarios.py --scenario 3     # requests after the cache is warm
    sudo python3 scenarios.py --scenario 4     # origin failure / timeout
    sudo python3 scenarios.py --scenario 5     # purge while a fetch is in flight
    sudo python3 scenarios.py --scenario 6     # baseline (coalescing off) vs coalescing on
    sudo python3 scenarios.py --scenario all

Add --cli to drop into the Mininet CLI after the scenario finishes.
Use --concurrency to change 
the burst size (scenario 1 and 6).
"""

import argparse
import os
import time
import shutil  # اضافه شود
import glob

from mininet.log import setLogLevel

from topology import PROJECT_DIR, LOG_DIR, PYTHON, build_net, start_services

CONTROLLER = "10.0.0.10"
EDGE1 = "10.0.0.2"

# The origin is deliberately slow in these scenarios. Without a slow origin the
# leader's fetch finishes before the other requests even arrive, and there is
# nothing left to coalesce.
SLOW_ORIGIN = "--artificial-delay-ms 2000"


def banner(text):
    print("\n" + "#" * 72)
    print("#  " + text)
    print("#" * 72 + "\n")


def client_cmd(net, args, log_name):
    """Run load_client.py on the client host and echo its output."""
    client = net.get("client")
    log_path = os.path.join(LOG_DIR, log_name)
    cmd = (f"{PYTHON} {PROJECT_DIR}/load_client.py "
           f"--controller-host {CONTROLLER} {args} "
           f"> {log_path} 2>&1")
    print(f"[scenario] $ {cmd}")
    client.cmd(cmd)
    with open(log_path, errors="ignore") as f:
        print(f.read())
    return log_path


def client_cmd_bg(net, args, log_name):
    client = net.get("client")
    log_path = os.path.join(LOG_DIR, log_name)
    cmd = (f"{PYTHON} {PROJECT_DIR}/load_client.py "
           f"--controller-host {CONTROLLER} {args} "
           f"> {log_path} 2>&1 &")
    client.cmd(cmd)
    return log_path


def show(log_path):
    if os.path.exists(log_path):
        with open(log_path, errors="ignore") as f:
            print(f.read())


def purge(net, filename):
    """Send POST /purge to the controller, exactly as in phase 1."""
    client = net.get("client")
    print(f"[scenario] >>> PURGE {filename}")
    out = client.cmd(
        f"{PYTHON} -c \"import requests;"
        f"print(requests.post('http://{CONTROLLER}:9001/purge',"
        f"json={{'file':'{filename}'}},timeout=10).text)\"")
    print(out)


def warm_up(seconds=7):
    print(f"[scenario] waiting {seconds}s for the services to come up ...")
    time.sleep(seconds)


def grep_edge_log(patterns, edge="edge1", limit=40):
    path = os.path.join(LOG_DIR, f"{edge}.log")
    if not os.path.exists(path):
        return
    print(f"\n----- {edge}.log (coalescing lines) -----")
    shown = 0
    with open(path, errors="ignore") as f:
        for line in f:
            if any(p in line for p in patterns):
                print(line.rstrip())
                shown += 1
                if shown >= limit:
                    print("... (truncated)")
                    break
    print("-" * 42 + "\n")


COALESCE_TAGS = ["CACHE_MISS", "ORIGIN_FETCH_START", "REQUEST_COLLAPSED",
                 "ORIGIN_FETCH_DONE", "ORIGIN_FETCH_FAILED", "CACHE_STORE",
                 "COLLAPSED_REQUEST_FAILED", "FETCH_RESULT_DISCARDED",
                 "CACHE_HIT", "PURGE_DONE"]


# ---------------------------------------------------------------------------
# scenarios
# ---------------------------------------------------------------------------
def scenario_1(net, args):
    banner(f"SCENARIO 1: {args.concurrency} concurrent requests for one uncached file")
    print("Expected: exactly ONE origin fetch, all the others collapsed.\n")
    client_cmd(net, f"--edge edge1 --file A.txt --concurrency {args.concurrency} "
                    f"--reset-metrics --json-out {LOG_DIR}/c3_s1.json",
               "c3_scenario1.log")
    grep_edge_log(COALESCE_TAGS)


def scenario_2(net, args):
    banner("SCENARIO 2: concurrent requests for THREE different files")
    print("Expected: one origin fetch per file key; A never waits on B.\n")
    client_cmd(net, "--edge edge1 --files A.txt:20 B.txt:15 C.txt:10 "
                    f"--reset-metrics --json-out {LOG_DIR}/c3_s2.json",
               "c3_scenario2.log")
    grep_edge_log(COALESCE_TAGS, limit=60)


def scenario_3(net, args):
    banner("SCENARIO 3: requests after the cache is warm")
    print("Phase A: a burst that warms the cache through the coalescing path.")
    client_cmd(net, "--edge edge1 --file A.txt --concurrency 10 --reset-metrics",
               "c3_scenario3a.log")
    time.sleep(1)
    print("Phase B: a second burst for the SAME file - these must be cache hits,")
    print("         collapsed_request_count must NOT increase.\n")
    client_cmd(net, f"--edge edge1 --file A.txt --concurrency 10 "
                    f"--json-out {LOG_DIR}/c3_s3.json",
               "c3_scenario3b.log")
    grep_edge_log(COALESCE_TAGS, limit=60)


def scenario_4(net, args):
    banner("SCENARIO 4: origin fetch fails - every waiter must get an error")
    print("Requesting a file that does not exist at the origin.")
    print("Expected: 1 ORIGIN_FETCH_FAILED, all waiters answered with 502,")
    print("          nothing blocks forever.\n")
    client_cmd(net, f"--edge edge1 --file missing.dat --concurrency {args.concurrency} "
                    f"--reset-metrics --json-out {LOG_DIR}/c3_s4a.json",
               "c3_scenario4a.log")
    grep_edge_log(COALESCE_TAGS + ["REQUEST_FAILED"], limit=60)

    banner("SCENARIO 4b: edge->origin TIMEOUT")
    print("edge2 was started with --origin-timeout 1 while the origin delays")
    print("every response by 2s, so its fetch always times out.\n")
    client_cmd(net, "--edge edge2 --file B.txt --concurrency 10 --reset-metrics "
                    f"--json-out {LOG_DIR}/c3_s4b.json",
               "c3_scenario4b.log")
    grep_edge_log(COALESCE_TAGS + ["REQUEST_FAILED"], edge="edge2", limit=40)


def scenario_5(net, args):
    banner("SCENARIO 5: purge arrives while the fetch is still in flight")
    print("A burst starts a 2s origin fetch; 0.5s later the controller purges")
    print("the same file. Our documented decision: the waiters are still served,")
    print("but the object is NOT stored, so the next request misses again.\n")
    log_path = client_cmd_bg(net, "--edge edge1 --file C.txt --concurrency 15 "
                                  f"--reset-metrics --json-out {LOG_DIR}/c3_s5.json",
                             "c3_scenario5.log")
    time.sleep(0.6)
    purge(net, "C.txt")
    time.sleep(6)
    show(log_path)

    print("[scenario] follow-up request for the same file (expect CACHE_MISS again):")
    client_cmd(net, "--edge edge1 --file C.txt --concurrency 1", "c3_scenario5b.log")
    grep_edge_log(COALESCE_TAGS, limit=60)


def scenario_6(net, args):
    banner("SCENARIO 6: baseline vs coalescing")
    print("edge3 runs with --coalescing off (phase-1 behaviour), edge1 with it on.")
    print(f"Same burst of {args.concurrency} concurrent requests against each.\n")

    print(">>> BASELINE (edge3, coalescing OFF)")
    client_cmd(net, f"--edge edge3 --file A.txt --concurrency {args.concurrency} "
                    f"--reset-metrics --json-out {LOG_DIR}/c3_s6_baseline.json",
               "c3_scenario6_baseline.log")

    print(">>> COALESCING (edge1, coalescing ON)")
    client_cmd(net, f"--edge edge1 --file A.txt --concurrency {args.concurrency} "
                    f"--reset-metrics --json-out {LOG_DIR}/c3_s6_coalesced.json",
               "c3_scenario6_coalesced.log")

    grep_edge_log(["ORIGIN_FETCH_START"], edge="edge3", limit=60)
    grep_edge_log(COALESCE_TAGS, edge="edge1", limit=60)
    print("For the report: compare origin_fetch_count in the two /stats blocks.")
    print("origin_fetch_reduction = (baseline - coalesced) / baseline")


SCENARIOS = {"1": scenario_1, "2": scenario_2, "3": scenario_3,
             "4": scenario_4, "5": scenario_5, "6": scenario_6}


def main():
    parser = argparse.ArgumentParser(description="Challenge 3 test scenarios")
    parser.add_argument("--scenario", required=True,
                        choices=list(SCENARIOS.keys()) + ["all"])
    parser.add_argument("--concurrency", type=int, default=20,
                        help="Burst size for scenarios 1, 4 and 6")
    parser.add_argument("--cli", action="store_true")
    args = parser.parse_args()

    setLogLevel("info")
    os.makedirs(LOG_DIR, exist_ok=True)

    to_run = list(SCENARIOS.keys()) if args.scenario == "all" else [args.scenario]

    for name in to_run:
        # edge1: coalescing on (the thing under test)
        # edge2: short origin timeout, used by scenario 4b
        # edge3: coalescing off, the measurement baseline
        edge_args = {
            "edge2": "--origin-timeout 1",
            "edge3": "--coalescing off",
        }
        net = build_net()
        start_services(net, edge_extra_args=edge_args, origin_extra_args=SLOW_ORIGIN)
        warm_up()
        try:
            SCENARIOS[name](net, args)
            if args.cli:
                from mininet.cli import CLI
                CLI(net)
        finally:
            # ۱. متوقف کردن شبکه و سرورها
            net.stop()
            os.system("pkill -f edge_server.py; pkill -f controller.py; "
                      "pkill -f origin_server.py")
            time.sleep(1)

            scenario_dir = os.path.join(LOG_DIR, f"scenario_{name}")
            os.makedirs(scenario_dir, exist_ok=True)

            for file_path in glob.glob(os.path.join(LOG_DIR, "c3_*")):
                file_name = os.path.basename(file_path)
                shutil.move(file_path, os.path.join(scenario_dir, file_name))

            for edge in ("edge1", "edge2", "edge3"):
                src = os.path.join(LOG_DIR, f"{edge}.log")
                if os.path.exists(src):
                    dst = os.path.join(scenario_dir, f"{edge}.log")
                    shutil.move(src, dst)
            
            print(f"[scenario] All logs for scenario {name} moved to {scenario_dir}/")


if __name__ == "__main__":
    main()
