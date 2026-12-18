import sys, json, glob, os
from pathlib import Path
sys.path.insert(0, str(Path.home()/".claude/skills/diag-serverless-consolidation/scripts"))
import sheets_io as s
out = Path(sys.argv[1]); date = sys.argv[2]
sheets, drive = s.services()
folder = s.ensure_drive_folder(drive, "BCBSFL")
print("folder", folder["url"])
loc = out/"sheets"; loc.mkdir(exist_ok=True)
links = {}
for f in sorted(glob.glob(str(out/"*_spq1_es3.json"))):
    cl = os.path.basename(f).split("_spq1")[0]
    res = json.load(open(f))["result"]
    r = s.write_search_sheet(drive, loc, folder["id"], f"BCBSFL {cl} - Serverless Search estimate {date}", res)
    links[cl] = r.get("url") or r.get("error"); print(cl, links[cl])
summ = s.upload_csv_as_sheet(drive, out/"estimates.csv", folder["id"], f"BCBSFL - Serverless Search estimates summary {date}")
print("summary", summ["url"])
json.dump({"folder": folder["url"], "sheets": links, "summary": summ["url"]}, open(out/"drive_links.json","w"), indent=1)
