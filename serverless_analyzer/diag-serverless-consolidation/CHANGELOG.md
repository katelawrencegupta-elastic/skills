# Changelog

Changes to the diag-serverless-consolidation skill, newest first, built from `git log -- serverless_analyzer/diag-serverless-consolidation`. Entries are grouped by day and theme, not one per commit. Short hashes point at the commits. Before 2026-11-09 the skill was named `diag-quote`.

## 2026-12-17

**Review rounds.** Three deep reviews of logic, operation and quote integrity. Each fix below came from one.
- Run key (`ef78d8b`): every flag that changes the quote or its verdict is part of the run key, so a rerun with one never replaces the default run's folder, Drive sheets or PDFs. EIS is allocated after the plan is synced to the quote. A Search project with no bulk and a sentinel reason is a failure, not "nothing to price".
- Medium findings (`56b382e`):
  - A failed diagnostic pull stops the run unless `--allow-missing-diags` is passed.
  - Staleness is checked per zip, and an unreadable bundle gets its own limit.
  - New `diagnostics_unavailable`, `sizing_not_triggered` and `retention_capped` limits.
  - The manifest carries `draft_reasons`.
  - Drive 403 rate limits and SSL errors are retried.
- Drafts and failures (`a87b03f`): a regional sizing failure is sealed to disk before the plan reload. The appendix is named for its run. Every PDF of a draft run carries the DRAFT stamp.
- Remaining first-review findings (`fbd3292`):
  - Estimator flags are forwarded to every step, the K360 backup included.
  - New `pdf_export_failed` and `consolidation_failed` limits.
  - `--proxy-days` is limited to 1-90 and `--retention-days 0` is rejected.
  - Ambiguous ingest overrides are errors.
  - Retention is read from Observability and Security rows only.
  - Proxy cache files are mode 0600.
- Quote integrity (`591e6da`, `7f5fb36`):
  - An unpriced Search project is a gap, not $0.
  - Partial-run and ingest-override drafts reach the brief and the PDF.
  - The newest of duplicate bundles is read (`duplicate_bundle` limit).
  - A zero-bulk project is priced at $0.
  - A project with no store or unread ingest no longer takes the whole region's traffic.

**New features**
- `--search-per-deployment` prices each one-project-per-deployment Search project on its own measured traffic (`8d4b9ef`).
- `--ingest-override NAME=GB_DAY` is a sensitivity case; the run is a draft (`b410595`, `fce53e8`).
- `retention_skew` warns when a small long-retention deployment lifts the retention month above the ingest-weighted age (`2fed86b`).
- The Serverless region table is diffed against the live regions page (`d36100b`). The CLI is `python3 scripts/serverless_regions.py`, and the table was last read 2026-12-17. The preflight has a "region page" row.
- The cover warns when Search peak QPS was read as merged deployment groups (`d5e1e65`).

**Proxy logs.** Later days start at the span size that worked, and deployments are read in two groups when time halving runs out. Merged hours are flagged approximate, and their peak QPS is an upper bound (`dd32814`). ES|QL is read through the async route, with a synchronous fallback (`cb79ecb`).

**Fixes**
- A Search region whose sheet step failed is left unquoted, not marked missing for every region (`065ba05`, `5f5f5ac`).
- A deployment's region comes from the bundle's node availability zone when billing has none (`149e41a`).
- A deployment's own provider is used when billing names none (`b19e641`).
- GCP capacity SKUs with no `Cloud-<plan>_` prefix are parsed (`e0a2280`).

**Cleanup.** Removed `_estimator_flags`, the dead template branch in `_plan_solution`, the unused `region_ingest` parameter and the unused `billed_series` import. Corrected stale wording in the callout, the fragmentation note, `SKILL.md` and `calculations.md` (`5a9550f`).

## 2026-12-14
- Preflight reads the daily billing series from a raw org report's chart (`c8445c4`).

## 2026-12-02

**Review round H, G and F**
- H1-H6:
  - Retention is scored only where Observability or Security has a workload.
  - A failed integrity check makes the run a draft.
  - The charges the estimate leaves out are disclosed on the cover and as a limit.
  - A Search region whose non-peak traffic exceeds its peak is flagged.
  - `SKILL.md` says what a run needs and what it writes to Drive.
- G1-G6:
  - The brief names one comparison basis: the latest complete month.
  - The Billing window warning fires in both directions.
  - The deployment-count plan is the ceiling and the floor, and a floor above the 1:1 ceiling is a warning.
  - Hard rule 4 is scoped to the floor.
  - Tests check the page list and the brief keys against the code.
- F1-F10:
  - Search's average document comes from the bulk counters.
  - The fleet sensitivity is baselined on the printed headline.
  - Search regions quoted are weighted into confidence.
  - One `written_month` helper, with no default month where none was recorded.
  - A rolled generation with unreadable dates counts as unknown, not zero hot days.
  - Bundles and exclusions match on the deployment id.
  - The last "else 30 days" wording is removed and banned in source strings.

**Proxy logs.** Each region has its own budget, finished days are cached, and a timed-out span is halved at once. A 502 "backend closed connection" counts as a gateway timeout. A region's days are read one at a time. Each call is logged with timings.

**Report**
- The cover shows each ECH month against the estimate.
- The serverless estimate carries Enterprise support only. The support tier comes from the account's K360 plan.
- The headline compares against the month the account pays now.
- The cover is stacked by cost component, and the pages are reordered.
- The cost-per-deployment page notes that Search is allocated by store share.

## 2026-12-01
- The headline is the peak of the last three months, and decommissioned spend is retired from the priced share (`9937526`).
- One project per deployment (1:1) is priced by default, and the report pages were rebuilt (`aab7d3d`). Regional plans are 1:1 plus the floor only (`248bf69`).
- New pages and cover content:
  - A cost-per-deployment page lists every ECH deployment.
  - Each 1:1 project's sheet is linked, and its inputs and price are on the sizing page.
  - The floor is shown as a calculation.
  - The cover explains a support-driven increase, and `--support` was added.
- Integrity and safety:
  - An empty quote fails, stale bundles are flagged, every limit cause is kept, and money is read strictly.
  - Customer files are written atomically.
  - Search is quoted with ingest at a floor when there is no bulk rate.

## 2026-11-24
- Search workload handling:
  - It fails closed on workload gaps.
  - An idle band is kept.
  - An unread Search region is left out of the quote.
  - Each workload row is tagged with its band.
  - A Search annual is derived from the rounded monthly.
- The proxy-log fetch is bounded by a deadline, a lock and a depth cap.
- The 30-day retention default is removed. `--retention-days` is always recorded.
- Retention counts the time an index sat in hot before rollover, and the fleet month is weighted by the aged store only.
- The Security add-on gate is closed, and rejected dollars are withheld.
- EIS reconciliation has its own tolerance.
- Every limit code is documented.

## 2026-11-23
- Search QPS is read from the proxy request logs and ingest from the diagnostics. The plan floor is priced on the Search sheet, and retention is weighted by store (`6628722`, `6ac0261`).

## 2026-11-20
- Search is priced on the Search estimator sheet. The es3 notebook stays behind `--search-notebook` (`1081e17`).

## 2026-11-19
- Serverless is quoted only in regions it is offered in. A US region Serverless lacks is quoted in the nearest offered region of the same provider, and the rest stays on ECH.
- Each project is priced on its own provider. Tiny Search projects are kept.
- ML-node cost is carried to the serverless total as an EIS estimate. The cover shows the ECH carry-over, the compared share and what cannot move.
- Deployments with no bundle show their ECH cost greyed out as unvalidated.

## 2026-11-18
- The index-average retention month is priced.
- A degraded run is visible, and each name has one home.
- Unrated ingest and a region mismatch are warnings, not withheld quotes.
- The share of a price that was measured is reported.

## 2026-11-17
- Unverified serverless numbers are stopped, and both sides of the comparison stay on one fleet.
- The quote-remediation phases 3-6 were finished.
- The chat, docs and artifacts were matched to the quote.

## 2026-11-16
- One year is quoted from measured inputs and matching read-backs.
- Omitted regions are excluded from EIS.
- Search EIS scope and pace were aligned.
- Estimation integrity was improved.

## 2026-11-13
- The ECH comparison is scoped, with one 90-day PDF and stricter integrity checks.
- One shared month rounding.
- Consolidation PDFs are filed under `full_retention` and `30d`.

## 2026-11-12
- Deployments can be excluded.
- Diagnostic downloads are verified.
- Estimates are deduplicated, and a per-cluster page was added.
- Measured bulk is written unscaled, the estimator layout is guarded, and unrated ingest is flagged.

## 2026-11-11
- Raw bulk ingest pages were added.
- Serverless stays at list price through the report.

## 2026-11-10
- Estimates are named by region, and deployment cuts are explained.
- Regional plans stop at eight projects.
- Compression-applied sheets get their own folder.

## 2026-11-09
- The quote covers the last 30 billed days, and the report matches that window.
- The skills were grouped under `serverless_analyzer` and run in Claude and Cursor.
- Runs are written to `diag_artifacts`, and HTML is kept without Chrome.
- Sheets auth lives in `~/.config/serverless-analyzer`.
