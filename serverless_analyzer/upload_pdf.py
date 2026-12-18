import sys
from pathlib import Path
sys.path.insert(0, str(Path.home()/".claude/skills/diag-serverless-consolidation/scripts"))
import sheets_io as s
from googleapiclient.http import MediaFileUpload
p = Path("diag_artifacts/bcbsfl_2026-12-17/BCBSFL_serverless_search_estimate_2026-12-17.pdf")
sheets, drive = s.services()
m = s._execute(lambda: drive.files().create(body={"name": p.name, "parents": ["1Lz34IPkop3fpukSdU915RoTbr4-P50KK"]},
      media_body=MediaFileUpload(str(p), mimetype="application/pdf", resumable=False), fields="id,name,webViewLink,size"))
print(m)
