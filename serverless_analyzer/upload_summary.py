import sys, json, csv, io
from pathlib import Path
sys.path.insert(0, str(Path.home()/".claude/skills/diag-serverless-consolidation/scripts"))
import sheets_io as s
from sizing_shared import seal_text
out = Path("diag_artifacts/bcbsfl_2026-12-17"); folder = "1Lz34IPkop3fpukSdU915RoTbr4-P50KK"
est = {r["cluster"]: r for r in json.load(open(out/"estimates.json")) if r.get("spq") == 1.0}
res = {r["cluster"]: r for r in json.load(open(out/"estimator_sheet_results.json"))}
order = sorted(res, key=lambda c: -(res[c].get("monthly") or 0))
cols = ["Cluster","Env","Stored GB","Bulk GB/day","Docs/s","Shard QPS (avg, used)","Query+fetch ms","Uptime days","Monthly $ (performant)","Annual $","Search $/mo","Ingest $/mo","Storage $/mo","Support $/mo","Region","Estimator sheet","Notes"]
rows = []; tot = prod = 0.0
for c in order:
    r, e = res[c], est.get(c, {})
    env = "prod" if c.endswith("-prod") and "non" not in c else "non-prod/sandbox"
    m = r.get("monthly") or 0; tot += m; prod += m if env == "prod" else 0
    weak = (e.get("uptime_days") or 99) < 7
    rows.append([c, env, e.get("stored_gb"), e.get("bulk_gb_day"), e.get("docs_per_sec"), e.get("qps_used"), e.get("query_ms_used"),
                 e.get("uptime_days"), m, r.get("annual"), r.get("search_mo"), r.get("ingest_mo"), r.get("storage_mo"), r.get("support_mo"),
                 r.get("region"), r.get("url"), "WEAK: node uptime under 7 days" if weak else ""])
rows.append(["TOTAL (all 9)","","","","","","","",round(tot,2),round(tot*12,2)]+[""]*7)
rows.append(["PROD ONLY (4)","","","","","","","",round(prod,2),round(prod*12,2)]+[""]*7)
rows.append([])
NOTES = ["Priced on copies of the Search Serverless Ballpark Pricing Estimator v2.3 (performant profile, G110). Azure eastus, Enterprise support (15%) assumed.",
          "Self-managed clusters from diagnostic bundles captured 2026-12-03. Each cluster is one serverless Search project. No ECH billing, so no savings comparison.",
          "QPS is a lifetime average from nodes_stats query_total / uptime, counted per shard (1 shard per search assumed), one 730 h band. It overstates request QPS: treat claims-prod and ewoc-prod as upper bounds.",
          "Observability and Security are not quoted: no bundle carries ILM or data-stream retention. ewoc-prod and ppx-prod are mostly audit indices and may fit those solutions.",
          "Docs/s floored at 0.001 where bundles showed no measurable bulk ingest."]
for n in NOTES:
    rows.append([n])
buf = io.StringIO(); w = csv.writer(buf); w.writerow(cols); w.writerows(rows)
p = out/"BCBSFL - Search estimator summary 2026-12-17.csv"; seal_text(p, buf.getvalue())
sheets, drive = s.services()
u = s.upload_csv_as_sheet(drive, p, folder, "BCBSFL - Search estimator summary 2026-12-17")
print(u["url"]); print("total", round(tot,2), "prod", round(prod,2))
