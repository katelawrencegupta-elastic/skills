import sys, json, re
from pathlib import Path
sys.path.insert(0, str(Path.home()/".claude/skills/diag-serverless-consolidation/scripts"))
import sheets_io as s
links = json.load(open("diag_artifacts/bcbsfl_2026-12-17/drive_links.json"))
ids = [re.search(r"/d/([\w-]+)", u).group(1) for u in list(links["sheets"].values()) + [links["summary"]]]
sheets, drive = s.services()
for i in ids:
    m = drive.files().get(fileId=i, fields="id,name,trashed,parents").execute()
    ok = ("Serverless Search estimate" in m["name"] or "estimates summary" in m["name"]) and not m.get("trashed")
    if ok:
        s.trash_file(drive, i)
    print("TRASHED" if ok else "SKIPPED", m["name"])
left = drive.files().list(q=f"'1Lz34IPkop3fpukSdU915RoTbr4-P50KK' in parents and trashed=false", fields="files(name)").execute()["files"]
print("remaining in folder:"); [print(" ", f["name"]) for f in sorted(left, key=lambda f: f["name"])]
