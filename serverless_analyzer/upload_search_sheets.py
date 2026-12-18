import sys, json, glob, os, csv
from pathlib import Path
sys.path.insert(0, str(Path.home()/".claude/skills/diag-serverless-consolidation/scripts"))
import sheets_io as s, search_sheet as ss
from sizing_shared import DEFAULT_SEARCH
out = Path(sys.argv[1]); date = sys.argv[2]; folder_id = sys.argv[3]
sheets, drive = s.services()
d = out/"estimator_sheets"; d.mkdir(exist_ok=True)
rows = []
for f in sorted(glob.glob(str(out/"*_spq1_es3.json"))):
    cl = os.path.basename(f).split("_spq1")[0]
    payload = json.load(open(f))["payload"]
    title = f"BCBSFL {cl} - Search estimator {date}"
    try:
        res, pub = ss.price_search(drive, sheets, folder_id, d, title, payload, notebook=False,
                                   template_id=DEFAULT_SEARCH, reuse=False, skip_xlsx=False)
    except Exception as e:
        print(cl, "FAILED", repr(e)); rows.append({"cluster": cl, "error": repr(e)}); continue
    rb = res.get("readback") or {}
    print(cl, rb.get("monthly_steady_state"), res.get("status"), pub.get("url"), res.get("error") or "")
    rows.append({"cluster": cl, "monthly": rb.get("monthly_steady_state"), "annual": rb.get("annual_steady_state"),
                 "search_mo": rb.get("search_monthly"), "ingest_mo": rb.get("ingest_monthly"),
                 "storage_mo": rb.get("storage_monthly"), "support_mo": rb.get("support_monthly"),
                 "stored_gb": rb.get("storage_gb"), "region": res.get("region_match"), "url": pub.get("url"),
                 "status": res.get("status"), "error": res.get("error")})
json.dump(rows, open(out/"estimator_sheet_results.json","w"), indent=1)
with open(out/"estimator_sheet_summary.csv","w",newline="") as fh:
    w = csv.DictWriter(fh, fieldnames=list(rows[0]) if rows else [], extrasaction="ignore"); w.writeheader(); w.writerows(rows)
print("total", round(sum(r.get("monthly") or 0 for r in rows),2))
