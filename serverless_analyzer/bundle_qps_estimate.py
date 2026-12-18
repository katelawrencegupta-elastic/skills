#!/usr/bin/env python3 -I
"""Rough average search QPS per self-managed cluster, from diagnostic bundle zips.

Usage: bundle_qps_estimate.py DIR_OR_ZIP [...] [--shards-per-query N] [--csv OUT]

Reads nodes_stats.json (and cat/cat_thread_pool.txt) straight from each zip.
Per node: query_total / JVM uptime. Cluster QPS is the sum across nodes, so
nodes with different uptimes are weighted correctly.

Limits: query_total counts shard-level query phases, not client requests, so the
figure is an upper bound on request QPS. Divide by --shards-per-query (average
shards a search touches) if you know it. It is a lifetime average since node
start: no peak, no percentiles, no latency distribution.
"""
import argparse
import csv
import glob
import json
import os
import sys
import zipfile


def find(z, suffix):
    for n in z.namelist():
        if n.endswith(suffix):
            return n
    return None


def analyze(path, spq):
    with zipfile.ZipFile(path) as z:
        n = find(z, "/nodes_stats.json") or find(z, "nodes_stats.json")
        if not n:
            return {"bundle": os.path.basename(path), "error": "no nodes_stats.json"}
        nodes = json.loads(z.read(n)).get("nodes", {})
        tp = find(z, "cat/cat_thread_pool.txt")
        rejected = 0
        if tp:
            for line in z.read(tp).decode("utf-8", "replace").splitlines()[1:]:
                p = line.split()
                if len(p) >= 5 and p[1] in ("search", "search_throttled", "search_coordination"):
                    try:
                        rejected += int(p[4])
                    except ValueError:
                        pass
    qps = qtot = qms = ftot = fms = 0.0
    ups = []
    for nd in nodes.values():
        s = nd.get("indices", {}).get("search", {})
        up = nd.get("jvm", {}).get("uptime_in_millis", 0) / 1000.0
        if up <= 0:
            continue
        q = s.get("query_total", 0)
        qps += q / up
        qtot += q
        qms += s.get("query_time_in_millis", 0)
        ftot += s.get("fetch_total", 0)
        fms += s.get("fetch_time_in_millis", 0)
        ups.append(up / 86400)
    return {
        "bundle": os.path.basename(path).removesuffix(".zip"),
        "nodes": len(ups),
        "uptime_days_min": round(min(ups), 1) if ups else None,
        "uptime_days_max": round(max(ups), 1) if ups else None,
        "shard_qps_avg": round(qps, 1),
        "est_request_qps_avg": round(qps / spq, 1),
        "avg_query_ms": round(qms / qtot, 2) if qtot else None,
        "avg_fetch_ms": round(fms / ftot, 2) if ftot else None,
        "search_rejections": rejected,
        "short_uptime": bool(ups) and min(ups) < 7,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--shards-per-query", type=float, default=1.0)
    ap.add_argument("--csv")
    a = ap.parse_args()
    files = []
    for p in a.paths:
        files += sorted(glob.glob(os.path.join(p, "*.zip"))) if os.path.isdir(p) else [p]
    rows = [analyze(f, a.shards_per_query) for f in files]
    cols = ["bundle", "nodes", "uptime_days_min", "uptime_days_max", "shard_qps_avg",
            "est_request_qps_avg", "avg_query_ms", "avg_fetch_ms", "search_rejections", "short_uptime"]
    w = csv.DictWriter(open(a.csv, "w", newline="") if a.csv else sys.stdout, fieldnames=cols + ["error"])
    w.writeheader()
    w.writerows(rows)
    if any(r.get("short_uptime") for r in rows):
        print("\nNote: short_uptime=True means a node restarted <7 days before capture; "
              "treat that average as weak.", file=sys.stderr)


if __name__ == "__main__":
    main()
