#!/usr/bin/env python3 -I
"""Price self-managed clusters as one serverless Search project each, from diagnostic zips.

Local only: nothing is written to Google Drive. Search is priced by the es3-estimator
library through the diag-serverless-consolidation skill's own runner (es3_estimate.py).

Usage:
  selfmanaged_search_estimate.py ZIP_DIR --out OUT_DIR [--provider azure] [--region eastus]
      [--support Enterprise] [--spq 1 --spq 5] [--es3-python PATH]

Inputs per cluster (all from the bundle, except the QPS substitute):
  stored GB     local primary store (skill parser)
  docs/s        bulk GB/day over 86,400 s, divided by the average bulk document
  QPS           lifetime average from nodes_stats (bundle_qps_estimate.py), divided by --spq
  query time    average query + fetch ms per search, from nodes_stats

QPS is a lifetime average with no peak/non-peak split, and query_total counts shard-level
queries. Each cluster is therefore priced as one 730 h band at the average rate, and --spq
(average shards per search) scales it down. Pass several --spq values for a sensitivity.
Observability and Security are not quoted: no bundle carries a measurable retention.
"""
import argparse
import csv
import glob
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL = Path.home() / ".claude/skills/diag-serverless-consolidation/scripts"
sys.path.insert(0, str(SKILL))
import admin_diags  # noqa: E402  (trusted skill code)

_spec = importlib.util.spec_from_file_location("bundle_qps_estimate", HERE / "bundle_qps_estimate.py")
qps_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(qps_mod)


def sanitize(src: str, dst_dir: str) -> tuple[Path, list[str]]:
    """Copy a zip, turning error-shaped API responses ({"error":..,"status":403}) into {}.

    The skill's parser assumes every JSON member is a real body; a collector without the
    privilege writes an error object instead, which crashes it.
    """
    dst = Path(dst_dir) / os.path.basename(src)
    fixed = []
    with zipfile.ZipFile(src) as zi, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zo:
        for info in zi.infolist():
            data = zi.read(info.filename)
            if info.filename.endswith(".json") and len(data) < 2000:
                try:
                    j = json.loads(data)
                    if isinstance(j, dict) and "status" in j and set(j) <= {"error", "status"}:
                        data = b"{}"
                        fixed.append(info.filename.rsplit("/", 1)[-1])
                except ValueError:
                    pass
            zo.writestr(info.filename, data)
    return dst, fixed


def es3(payload: dict, py: str) -> dict:
    p = subprocess.run([py, str(SKILL / "es3_estimate.py")], input=json.dumps(payload),
                       capture_output=True, text=True, cwd=str(SKILL), timeout=300)
    if p.returncode != 0:
        return {"status": "error", "error": (p.stderr or p.stdout).strip()[-400:]}
    try:
        return json.loads(p.stdout)
    except ValueError:
        return {"status": "error", "error": p.stdout.strip()[-400:]}


def build(zpath: str, tmp: str, args, spq: float) -> tuple[dict, dict]:
    name = os.path.basename(zpath)[:-4]
    san, fixed = sanitize(zpath, tmp)
    r = admin_diags.analyze_bundle(san, captured=datetime.now(timezone.utc))
    q = qps_mod.analyze(zpath, 1.0)
    notes = []
    if fixed:
        notes.append("API errors in bundle, treated as empty: " + ", ".join(sorted(set(fixed))))
    stored = float(r["store_gb"] or 0)
    bulk = float(r["bulk_gb_day"] or 0)
    docs, bc = r.get("indexed_docs") or 0, r.get("bulk_counter_bytes") or 0
    if docs and bc:
        avg_doc = bc / docs
    elif r.get("docs_count"):
        avg_doc = r["store_bytes"] / r["docs_count"]
        notes.append("avg doc size from stored size (no bulk counter)")
    else:
        avg_doc = 1000.0
        notes.append("avg doc size assumed 1000 B")
    dps = bulk * 1e9 / 86400 / avg_doc
    if dps <= 0:
        dps = 0.001
        notes.append("no measurable bulk ingest (short uptime or idle): docs/s floored at 0.001")
    qtt = (q.get("avg_query_ms") or 0) + (q.get("avg_fetch_ms") or 0)
    qps = (q["shard_qps_avg"] or 0) / spq
    if q.get("short_uptime"):
        notes.append(f"short uptime ({q['uptime_days_min']} d): rates are weak")
    payload = {
        "stored_gb": stored, "org_stored_gb": stored,
        "provider": args.provider, "region": args.region, "support_tier": args.support,
        "allow_nearest_region": True,
        "workload": {
            "search": {"peak": {"qps": round(qps, 4), "complexity_ms": round(qtt, 3), "pct_hours_mo": 100.0}},
            "ingest": {"docs_per_sec": dps, "avg_doc_bytes": avg_doc, "active_hours_mo": 730},
            "quote_window_telemetry": {"status": "complete"},
        },
    }
    meta = {"cluster": name, "stored_gb": round(stored, 1), "bulk_gb_day": bulk, "avg_doc_bytes": round(avg_doc),
            "docs_per_sec": round(dps, 3), "shard_qps_avg": q["shard_qps_avg"], "spq": spq,
            "qps_used": round(qps, 3), "query_ms_used": round(qtt, 3), "uptime_days": q["uptime_days_min"],
            "notes": notes}
    return payload, meta


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("zip_dir")
    ap.add_argument("--out", required=True)
    ap.add_argument("--provider", default="azure")
    ap.add_argument("--region", default="eastus")
    ap.add_argument("--support", default="Enterprise")
    ap.add_argument("--spq", type=float, action="append")
    ap.add_argument("--es3-python", default=str(Path.home() / ".config/es3-estimator/venv/bin/python"))
    a = ap.parse_args()
    spqs = a.spq or [1.0]
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        for z in sorted(glob.glob(os.path.join(a.zip_dir, "*.zip"))):
            for spq in spqs:
                try:
                    payload, meta = build(z, tmp, a, spq)
                    res = es3(payload, a.es3_python)
                except Exception as e:  # keep going: one bad bundle must not hide the rest
                    rows.append({"cluster": os.path.basename(z)[:-4], "spq": spq, "error": repr(e)})
                    continue
                rb = res.get("readback") or {}
                row = dict(meta, monthly=rb.get("monthly_steady_state"), annual=rb.get("annual_steady_state"),
                           search_mo=rb.get("search_monthly"), ingest_mo=rb.get("ingest_monthly"),
                           storage_mo=rb.get("storage_monthly"), support_mo=rb.get("support_monthly"),
                           region_match=res.get("region_match"), status=res.get("status"), error=res.get("error"))
                rows.append(row)
                (out / f"{meta['cluster']}_spq{spq:g}_es3.json").write_text(json.dumps(
                    {"payload": payload, "result": res}, indent=1, default=str))
    (out / "estimates.json").write_text(json.dumps(rows, indent=1, default=str))
    cols = ["cluster", "spq", "stored_gb", "bulk_gb_day", "docs_per_sec", "shard_qps_avg", "qps_used",
            "query_ms_used", "uptime_days", "monthly", "annual", "search_mo", "ingest_mo", "storage_mo",
            "support_mo", "region_match", "status", "error", "notes"]
    with open(out / "estimates.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            r = dict(r)
            r["notes"] = "; ".join(r.get("notes") or [])
            w.writerow(r)
    print(open(out / "estimates.csv").read())


if __name__ == "__main__":
    main()
