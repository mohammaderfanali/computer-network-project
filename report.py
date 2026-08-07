#!/usr/bin/env python3
"""
Report generator  (Phase 2 - Challenge 3: request coalescing)
-------------------------------------------------------------
Walks the logs directory, reads every JSON file that load_client.py produced,
and writes one Markdown report containing every metric the project brief asks
for - plus the baseline comparison, which needs numbers from two different
bursts and therefore cannot be computed by a single run.

It does not care how the logs are laid out: it recurses, so
logs/scenario_1/c3_s1.json and logs/c3_s1.json both work.

Usage:
    python3 report.py                          # reads ./logs, writes ./logs/report.md
    python3 report.py --logs-dir logs --out report.md
    python3 report.py --print                  # also dump the report to stdout
"""

import argparse
import json
import os
import re
import sys


# ---------------------------------------------------------------------------
# loading
# ---------------------------------------------------------------------------
def scenario_key(path, logs_dir):
    """Derive a readable scenario label from a file's location.

    logs/scenario_4/c3_s4b.json -> ("scenario_4", "c3_s4b")
    logs/c3_s1.json             -> ("(root)",     "c3_s1")
    """
    rel = os.path.relpath(path, logs_dir)
    parts = rel.split(os.sep)
    stem = os.path.splitext(parts[-1])[0]
    folder = parts[0] if len(parts) > 1 else "(root)"
    return folder, stem


def natural_sort_key(text):
    return [int(c) if c.isdigit() else c.lower() for c in re.split(r"(\d+)", text)]


def load_bursts(logs_dir):
    """Find every load_client JSON under logs_dir and return them as records."""
    bursts = []
    for root, _dirs, files in os.walk(logs_dir):
        for name in sorted(files):
            if not name.endswith(".json"):
                continue
            path = os.path.join(root, name)
            try:
                with open(path) as f:
                    data = json.load(f)
            except (json.JSONDecodeError, OSError) as exc:
                print(f"[report] skipping {path}: {exc}", file=sys.stderr)
                continue

            # load_client.py writes {"requests": [...], "edge_stats": {...}}.
            # Anything else (e.g. a challenge-1 metrics.json) is not ours.
            if not isinstance(data, dict) or "requests" not in data:
                continue

            folder, stem = scenario_key(path, logs_dir)
            bursts.append({
                "path": path,
                "scenario": folder,
                "name": stem,
                "requests": data.get("requests") or [],
                "edge_stats": data.get("edge_stats") or {},
                "burst_wall_ms": data.get("burst_wall_ms"),
            })

    bursts.sort(key=lambda b: (natural_sort_key(b["scenario"]),
                               natural_sort_key(b["name"])))
    return bursts


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def pct(values, p):
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(round((p / 100.0) * (len(ordered) - 1))))
    return round(ordered[idx], 2)


def avg(values):
    return round(sum(values) / len(values), 2) if values else None


def fmt(value, suffix=""):
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:g}{suffix}"
    if isinstance(value, dict):
        return ", ".join(f"{k}={v}" for k, v in sorted(value.items())) or "—"
    return f"{value}{suffix}"


def table(headers, rows):
    """Render a Markdown table."""
    out = ["| " + " | ".join(headers) + " |",
           "|" + "|".join("---" for _ in headers) + "|"]
    for row in rows:
        out.append("| " + " | ".join(str(c) for c in row) + " |")
    return "\n".join(out)


def client_side(burst):
    reqs = burst["requests"]
    ok = [r for r in reqs if r.get("status") == 200]
    bad = [r for r in reqs if r.get("status") != 200]
    times = [r["elapsed_ms"] for r in ok if "elapsed_ms" in r]
    reasons = {}
    for r in bad:
        key = r.get("error") or f"http_{r.get('status')}"
        reasons[key] = reasons.get(key, 0) + 1
    cache_mix = {}
    for r in ok:
        key = r.get("cache") or "?"
        cache_mix[key] = cache_mix.get(key, 0) + 1
    return {
        "sent": len(reqs), "ok": len(ok), "failed": len(bad),
        "avg_ms": avg(times), "p95_ms": pct(times, 95),
        "min_ms": round(min(times), 2) if times else None,
        "max_ms": round(max(times), 2) if times else None,
        "reasons": reasons, "cache_mix": cache_mix,
    }


def is_cumulative(burst):
    """True when the edge counters cover more than this burst.

    load_client.py only resets the edge counters when it is given
    --reset-metrics. Without it, /stats still holds everything since the last
    reset, so the edge-side numbers must be read as cumulative rather than
    per-burst. Scenario 3 relies on this on purpose: its second burst must be
    able to see the counters from its first one.
    """
    sent = len(burst["requests"])
    counted = burst["edge_stats"].get("client_request_count")
    return bool(counted and sent and counted > sent)


def is_baseline(burst):
    """A burst is a baseline run when the edge had coalescing disabled."""
    stats = burst["edge_stats"]
    if stats.get("coalescing") is False:
        return True
    return "baseline" in burst["name"].lower()


# ---------------------------------------------------------------------------
# report sections
# ---------------------------------------------------------------------------
def section_overview(bursts):
    rows = []
    for b in bursts:
        s, c = b["edge_stats"], client_side(b)
        mark = " *" if is_cumulative(b) else ""
        rows.append([
            b["scenario"], b["name"] + mark, s.get("edge", "—"),
            "off" if s.get("coalescing") is False else "on",
            c["sent"], f"{c['ok']}/{c['failed']}",
            fmt(s.get("origin_fetch_count")),
            fmt(s.get("collapsed_request_count")),
            fmt(s.get("collapse_ratio")),
            fmt(c["avg_ms"]), fmt(c["p95_ms"]),
        ])
    footnote = ""
    if any(is_cumulative(b) for b in bursts):
        footnote = ("\n\n`*` = this burst ran without `--reset-metrics`, so the "
                    "edge-side columns are cumulative since the previous reset, "
                    "not per-burst. `sent` and the response times are always "
                    "per-burst (they come from the client side).")
    return ("## 1. Every burst at a glance\n\n" + table(
        ["scenario", "burst", "edge", "coalescing", "sent", "ok/fail",
         "origin_fetches", "collapsed", "collapse_ratio",
         "avg rt (ms)", "p95 rt (ms)"], rows) + footnote)


def section_required_metrics(bursts):
    """One row per metric named in the brief, one column per burst."""
    keys = [
        ("client_request_count", "client_request_count"),
        ("origin_fetch_count", "origin_fetch_count"),
        ("collapsed_request_count", "collapsed_request_count"),
        ("collapse_ratio", "collapse_ratio"),
        ("average_wait_time_ms", "average_wait_time_ms"),
        ("p95_wait_time_ms", "p95_wait_time_ms"),
        ("max_wait_time_ms", "max_wait_time_ms"),
        ("average_response_time_ms", "average_response_time_ms"),
        ("p95_response_time_ms", "p95_response_time_ms"),
        ("cache_hits", "cache_hits"),
        ("cache_misses", "cache_misses"),
        ("cache_hit_ratio", "cache_hit_ratio"),
        ("cache_hit_after_collapse_count", "cache_hit_after_collapse_count"),
        ("collapsed_request_failed_count", "collapsed_request_failed_count"),
        ("origin_fetch_failed_count", "origin_fetch_failed_count"),
        ("max_waiters_per_file", "max_waiters_per_file"),
    ]
    headers = ["metric"] + [f"{b['scenario']}/{b['name']}"
                            + (" *" if is_cumulative(b) else "") for b in bursts]
    rows = []
    for label, key in keys:
        rows.append([label] + [fmt(b["edge_stats"].get(key)) for b in bursts])
    return ("## 2. Required metrics, per burst\n\n"
            "The metric names follow the project brief; the values are read "
            "straight from each edge's `GET /stats` snapshot.\n\n"
            + table(headers, rows))


def section_baseline(bursts):
    baselines = [b for b in bursts if is_baseline(b)]
    coalesced = [b for b in bursts if not is_baseline(b)
                 and b["edge_stats"].get("origin_fetch_count") is not None]

    if not baselines:
        return ("## 3. origin_fetch_reduction\n\n"
                "No baseline burst found. Run scenario 6 (an edge with "
                "`--coalescing off`) so this can be computed.")

    lines = ["## 3. origin_fetch_reduction (baseline vs coalescing)\n"]
    rows = []
    for base in baselines:
        bs, bc = base["edge_stats"], client_side(base)
        # Pair a baseline with the coalesced burst from the same scenario
        # folder when there is one; otherwise fall back to the busiest.
        same = [b for b in coalesced if b["scenario"] == base["scenario"]]
        partners = same or coalesced
        for partner in partners:
            ps, pc = partner["edge_stats"], client_side(partner)
            b_fetch = bs.get("origin_fetch_count")
            p_fetch = ps.get("origin_fetch_count")
            if not b_fetch:
                continue
            reduction = round((b_fetch - p_fetch) / b_fetch, 3)
            speedup = None
            if bc["avg_ms"] and pc["avg_ms"]:
                speedup = round((bc["avg_ms"] - pc["avg_ms"]) / bc["avg_ms"], 3)
            rows.append([
                f"{base['scenario']}/{base['name']}",
                f"{partner['scenario']}/{partner['name']}",
                b_fetch, p_fetch, reduction,
                fmt(bc["avg_ms"]), fmt(pc["avg_ms"]), fmt(speedup),
            ])
            break   # one partner per baseline is enough

    if not rows:
        return ("## 3. origin_fetch_reduction\n\n"
                "A baseline burst was found but no coalesced burst to compare "
                "it against.")

    lines.append(table(
        ["baseline burst", "coalesced burst", "origin fetches (base)",
         "origin fetches (coalesced)", "origin_fetch_reduction",
         "avg rt base (ms)", "avg rt coalesced (ms)", "response time improvement"],
        rows))
    lines.append("\n`origin_fetch_reduction = (baseline − coalesced) / baseline`")
    return "\n".join(lines)


def section_leader_vs_collapsed(bursts):
    rows = []
    for b in bursts:
        s = b["edge_stats"]
        leader = s.get("average_leader_response_time_ms")
        follower = s.get("average_collapsed_response_time_ms")
        if leader is None and follower is None:
            continue
        delta = round(follower - leader, 2) if (leader and follower) else None
        rows.append([f"{b['scenario']}/{b['name']}", fmt(leader), fmt(follower),
                     fmt(delta), fmt(s.get("average_wait_time_ms")),
                     fmt(s.get("p95_wait_time_ms"))])
    if not rows:
        return ""
    return ("## 4. Does a collapsed request pay more than the leader?\n\n"
            + table(["burst", "avg leader rt (ms)", "avg collapsed rt (ms)",
                     "difference", "avg wait (ms)", "p95 wait (ms)"], rows)
            + "\n\nA follower waits for the *remainder* of a fetch that the "
              "leader waits for in full, so the difference should be small and "
              "can even be negative for followers that arrived late.")


def section_failures(bursts):
    rows = []
    for b in bursts:
        c = client_side(b)
        if not c["failed"]:
            continue
        s = b["edge_stats"]
        rows.append([f"{b['scenario']}/{b['name']}", c["sent"], c["failed"],
                     fmt(c["reasons"]),
                     fmt(s.get("origin_fetch_failed_count")),
                     fmt(s.get("collapsed_request_failed_count"))])
    if not rows:
        return ("## 5. Failure paths\n\n"
                "No failing burst found. Run scenario 4 so the report can show "
                "that a failed origin fetch is propagated to every waiter.")
    return ("## 5. Failure paths\n\n"
            + table(["burst", "sent", "failed", "client-side reasons",
                     "origin_fetch_failed", "collapsed_request_failed"], rows)
            + "\n\nThe point to make in the write-up: `failed` equals `sent` "
              "while `origin_fetch_failed` stays at 1. One real attempt, one "
              "real failure, and every waiter told about it — nobody hangs.")


def section_scaling(bursts):
    """Answers brief question 1: 10 / 20 / 50 concurrent requests."""
    rows = []
    for b in bursts:
        s = b["edge_stats"]
        if s.get("coalescing") is False:
            continue
        sent = client_side(b)["sent"]
        fetches = s.get("origin_fetch_count")
        if not sent or fetches is None:
            continue
        rows.append([f"{b['scenario']}/{b['name']}", sent, fetches,
                     round(fetches / sent, 3) if sent else "—"])
    if not rows:
        return ""
    return ("## 6. Origin load as concurrency grows\n\n"
            + table(["burst", "concurrent requests", "origin fetches",
                     "origin_fetch / client_request"], rows)
            + "\n\nRe-run scenario 1 with `--concurrency 10`, `20` and `50` to "
              "fill this table with the three data points the brief asks for.")


def section_files(bursts):
    rows = []
    for b in bursts:
        s = b["edge_stats"]
        waiters = s.get("max_waiters_per_file")
        if not waiters:
            continue
        rows.append([f"{b['scenario']}/{b['name']}", fmt(waiters),
                     fmt(s.get("distinct_files_fetched_from_origin"))])
    if not rows:
        return ""
    return ("## 7. Per-key isolation\n\n"
            + table(["burst", "max waiters per file",
                     "distinct files fetched from origin"], rows)
            + "\n\nEach file's waiters attach only to that file's leader, which "
              "is what makes coalescing per file key rather than global.")


# ---------------------------------------------------------------------------
def build_report(bursts, logs_dir):
    parts = [
        "# Challenge 3 — Request Coalescing: measured results",
        "",
        f"Generated from `{os.path.abspath(logs_dir)}` — {len(bursts)} burst(s).",
        "",
        section_overview(bursts), "",
        section_required_metrics(bursts), "",
        section_baseline(bursts), "",
    ]
    for section in (section_leader_vs_collapsed(bursts),
                    section_failures(bursts),
                    section_scaling(bursts),
                    section_files(bursts)):
        if section:
            parts.extend([section, ""])
    return "\n".join(parts)


def main():
    parser = argparse.ArgumentParser(description="Aggregate challenge-3 metrics")
    parser.add_argument("--logs-dir", default="logs")
    parser.add_argument("--out", default=None,
                        help="Output path (default: <logs-dir>/report.md)")
    parser.add_argument("--print", dest="do_print", action="store_true",
                        help="Also write the report to stdout")
    args = parser.parse_args()

    if not os.path.isdir(args.logs_dir):
        raise SystemExit(f"No such directory: {args.logs_dir}")

    bursts = load_bursts(args.logs_dir)
    if not bursts:
        raise SystemExit(
            f"No load_client JSON files found under {args.logs_dir}. "
            "Run the scenarios with --json-out first.")

    report = build_report(bursts, args.logs_dir)
    out_path = args.out or os.path.join(args.logs_dir, "report.md")
    with open(out_path, "w") as f:
        f.write(report)

    print(f"[report] {len(bursts)} burst(s) processed")
    for b in bursts:
        print(f"  - {b['scenario']}/{b['name']}  ({b['path']})")
    print(f"[report] written to {out_path}")

    if args.do_print:
        print("\n" + report)


if __name__ == "__main__":
    main()