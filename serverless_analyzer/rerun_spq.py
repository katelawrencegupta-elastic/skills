import sys, json, glob, os, csv, io, re, copy
from pathlib import Path
sys.path.insert(0, str(Path.home()/".claude/skills/diag-serverless-consolidation/scripts"))
import sheets_io as s, search_sheet as ss
from sizing_shared import DEFAULT_SEARCH, seal_text
out = Path("diag_artifacts/bcbsfl_2026-12-17"); date = "2026-12-17"; folder = "1Lz34IPkop3fpukSdU915RoTbr4-P50KK"
spq = {k: (v["spq"] or 1.0) for k, v in json.load(open(out/"shards_per_search.json")).items()}
old = json.load(open(out/"estimator_sheet_results.json"))
old_ids = [re.search(r"/d/([\w-]+)", r["url"]).group(1) for r in old if r.get("url")]
old_summary = "1ZxrQysftuiaw8WZwRzn5x5Su-Y23KUJu-eOqA6JPx8A"
sheets, drive = s.services()
d = out/"estimator_sheets_spq"; d.mkdir(exist_ok=True)
rows, meta = [], {r["cluster"]: r for r in json.load(open(out/"estimates.json")) if r.get("spq") == 1.0}
for f in sorted(glob.glob(str(out/"*_spq1_es3.json"))):
    cl = os.path.basename(f).split("_spq1")[0]
    payload = copy.deepcopy(json.load(open(f))["payload"])
    band = payload["workload"]["search"]["peak"]; k = spq[cl]
    band["qps"] = round(band["qps"] / k, 4)
    res, pub = ss.price_search(drive, sheets, folder, d, f"BCBSFL {cl} - Search estimator (shards-adjusted) {date}", payload,
                               notebook=False, template_id=DEFAULT_SEARCH, reuse=False, skip_xlsx=False)
    rb = res.get("readback") or {}
    print(cl, "spq", k, "qps", band["qps"], "->", rb.get("monthly_steady_state"), res.get("error") or "")
    rows.append(dict(cluster=cl, spq=k, qps=band["qps"], monthly=rb.get("monthly_steady_state"), annual=rb.get("annual_steady_state"),
        search_mo=rb.get("search_monthly"), ingest_mo=rb.get("ingest_monthly"), storage_mo=rb.get("storage_monthly"),
        support_mo=rb.get("support_monthly"), region=res.get("region_match"), url=pub.get("url"), error=res.get("error")))
if any(r["error"] or r["monthly"] is None for r in rows):
    sys.exit("a sheet failed; old sheets left in place")
json.dump(rows, open(out/"estimator_sheet_results_spq.json", "w"), indent=1)
# summary
order = sorted(rows, key=lambda r: -r["monthly"])
cols = ["Cluster","Env","Stored GB","Bulk GB/day","Docs/s","Shards per search","Shard QPS (avg)","Request QPS used","Query+fetch ms","Uptime days","Monthly $ (performant)","Annual $","Search $/mo","Ingest $/mo","Storage $/mo","Support $/mo","Region","Estimator sheet","Notes"]
body, tot, prod = [], 0.0, 0.0
for r in order:
    e = meta[r["cluster"]]; prodc = r["cluster"].endswith("-prod") and "non" not in r["cluster"]
    tot += r["monthly"]; prod += r["monthly"] if prodc else 0
    body.append([r["cluster"], "prod" if prodc else "non-prod/sandbox", e["stored_gb"], e["bulk_gb_day"], e["docs_per_sec"], r["spq"], e["shard_qps_avg"], r["qps"],
                 e["query_ms_used"], e["uptime_days"], r["monthly"], r["annual"], r["search_mo"], r["ingest_mo"], r["storage_mo"], r["support_mo"], r["region"], r["url"],
                 "WEAK: node uptime under 7 days" if (e["uptime_days"] or 99) < 7 else ""])
body += [["TOTAL (all 9)"]+[""]*9+[round(tot,2), round(tot*12,2)]+[""]*6, ["PROD ONLY (4)"]+[""]*9+[round(prod,2), round(prod*12,2)]+[""]*6, []]
for n in ["Priced on copies of the Search Serverless Ballpark Pricing Estimator v2.3 (performant profile, G110). Azure eastus, Enterprise support (15%) assumed.",
 "Self-managed clusters, diagnostic bundles captured 2026-12-03. Each cluster is one serverless Search project. No ECH billing, so no savings comparison.",
 "Request QPS = lifetime shard-level QPS (nodes_stats query_total / uptime) divided by shards per search. Shards per search = query-weighted primary shard count of the indices that take searches (shards.json + indices_stats, system indices excluded). One 730 h band, no peak split.",
 "Shards per search is a floor where searches span several indices (claims clusters), so QPS is still an upper bound. ppx-nonprod had no user-index queries, 1 assumed.",
 "Observability and Security are not quoted: no bundle carries ILM or data-stream retention. ewoc-prod and ppx-prod are mostly audit indices and may fit those solutions.",
 "Docs/s floored at 0.001 where bundles showed no measurable bulk ingest."]:
    body.append([n])
buf = io.StringIO(); w = csv.writer(buf); w.writerow(cols); w.writerows(body)
p = out/f"BCBSFL - Search estimator summary {date}.csv"; seal_text(p, buf.getvalue())
u = s.upload_csv_as_sheet(drive, p, folder, f"BCBSFL - Search estimator summary (shards-adjusted) {date}")
print("summary", u["url"], "total", round(tot,2), "prod", round(prod,2))
for i in old_ids + [old_summary]:
    m = drive.files().get(fileId=i, fields="name,trashed").execute()
    if not m["trashed"] and "shards-adjusted" not in m["name"]:
        s.trash_file(drive, i); print("trashed old:", m["name"])
