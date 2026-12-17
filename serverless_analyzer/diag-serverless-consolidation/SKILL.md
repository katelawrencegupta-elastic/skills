---
name: diag-serverless-consolidation
description: >-
  Diagnostic-to-Serverless consolidation report for one Elastic Cloud account.
  Prices Observability and Security from Elasticsearch diagnostic bundles
  (measured bulk GB/day, retention the store-weighted average across indexes rounded up to a whole month)
  through the matching estimator read-back, and Search from local store and the service proxy request logs on the Search estimator sheet (the es3 notebook library behind `--search-notebook`).
  Produces one consolidation PDF at that month, priced as one serverless project per ECH deployment (1:1) with
  the floor kept as a consolidation option: the quote warnings, a cover with the estimated reduction, annual cost
  and confidence, the sizing inputs, a cost-per-deployment table (every ECH deployment, its bill in the latest
  complete month and its serverless cost), the cost at one project per deployment and at the floor (each with a
  per-deployment or per-project table and a map), the raw bulk ingest pages, and a separate appendix.
  Triggers: diag consolidation, diagnostic bundles, serverless consolidation report,
  price serverless from diags, per-cluster serverless, ingest gap.
---

# Diagnostic Serverless consolidation

Quote Serverless from diagnostic measurements. Reuse the K360 org report. Do not rerun that summary.

## Run

`<skill>` is the directory that contains this file.

```bash
cd <project with .env>

python <skill>/scripts/run_consolidation.py --org "ORG NAME" --preflight

python <skill>/scripts/run_consolidation.py --org "ORG NAME" \
  --reuse ~/serverless_analyzer_artifacts/<customer>_<date>/<customer>_<date>_org_report.json

python <skill>/scripts/run_consolidation.py --org "ORG NAME" \
  --reuse ~/serverless_analyzer_artifacts/<customer>_<date>/<customer>_<date>_org_report.json \
  --diags-dir ~/serverless_analyzer_artifacts/<org_id>_diags_<date>

python <skill>/scripts/run_consolidation.py --org "ORG NAME" \
  --org-id ID1 --org-id ID2 --org-id ID3
```

`--exclude-deployment` removes a deployment from billing, bulk, store, counts, the plan, and every estimate. Monitoring-named deployments are excluded unless `--keep-monitoring` is set. Do not pass `--skip-diags`, `--skip-sizing`, or `--k360-ingest` unless the user asked for the K360 backup. `--lookback-days` defaults to 90 and cannot exceed 365. `--proxy-days` (default 7, from 1 to 90) sets how many complete UTC days of proxy request logs feed Search QPS, complexity and hour shares. Search needs `PROXY_LOGS_URL` and `PROXY_LOGS_API_KEY` in `.env` or the environment, and a region without proxy traffic is left unquoted. `--search-per-deployment` reads each one-project-per-deployment Search project on its own proxy traffic (`calculations.md` has the allocation and the `mixed` basis when a read fails). `--allow-nearest-region` is passed to every estimator step, the K360 backup included, and the quote stays a warning on Region fidelity. A failed diagnostic pull stops the run unless `--allow-missing-diags` is passed, as a failed download does. A run that ends with no quote says why in a `diagnostics_unavailable` or `sizing_not_triggered` limit, in the run manifest and on stderr. Flags that change the quote or its verdict are added to the run key (`price_flag_suffix` in `run_account_analysis.py`): `--support Standard`, a non-default `--lookback-days`, `--ech-scope`, `--proxy-days`, `--unmeasured` or `--min-priced-ecu-pct`, `--search-notebook`, `--allow-nearest-region`, `--skip-deployment-plan`, `--keep-serverless-spend`, `--allow-dirty`, `--allow-partial`, `--allow-missing-diags` and `--diags-dir` (a short hash of its path). A rerun with one never replaces the default run's folder, Drive sheets or PDFs. A flag at its default adds nothing, so `--support Enterprise` keeps the default key. `_run.json` carries `draft` and `draft_reasons` as the brief does. `--ingest-override NAME=GB_DAY` (repeatable; the name must match one deployment, once) prices that deployment at a hand-set bulk rate instead of its measured one. It is a sensitivity case, not a quote: the run is a draft, both PDFs carry the DRAFT stamp, its run key carries `_ingest_override` (and `_per_deployment` with `--search-per-deployment`, after any flag suffixes above) so it never replaces the measured run's Drive files, and `limits` carries `ingest_override`. `--ech-scope priced` compares only deployments that received a serverless price. `--unmeasured exclude` leaves an active deployment with no bundle off both sides.

## Before the first run

- **Preflight.** `--preflight` checks `.env`, the Sheets venv, the es3 library (only with `--search-notebook`), the age of the Serverless regions table, a diff of that table against the live regions page (`python3 scripts/serverless_regions.py` runs it alone and exits 1 when the page has added or dropped a region), and the admin host, and writes nothing. Run it first.
- **A clean tree.** A tracked change, or an untracked script an import could pick up, stops the run with exit 2. `--allow-dirty` goes on and stamps the PDF DRAFT. Commit the change, or accept the stamp.
- **A daily-grain org report.** `--reuse` needs a report with a daily billing series. A report fetched at week grain (`run_org_report.py` writes that) stops the run with "no daily billing series". Run without `--reuse` to fetch a daily one, or reuse a report written by `run_account_analysis.py` or `run_consolidation.py`.
- **The VPN, for the bundle pull.** Pulling diagnostic bundles uses the admin API, which needs the VPN. Bundles already on disk are used with `--diags-dir <dir>` and need no VPN.
- **Time.** With the bundles on disk a run took about four minutes (three runs on 2 December 2026 took 3:52, 4:47 and 3:25). An earlier run that pulled the bundles over the VPN took about 25 minutes, which was not re-timed.

## What a run writes

A run writes to Google Drive and does not ask first.

- **Estimator sheets.** Each estimate is a copy of a golden template, in the customer's Drive folder, with the one-project-per-deployment sheets in `plan_sheets` under it. A sheet is replaced in place by its title, and `--fresh` makes a new copy instead.
- **Duplicates are trashed.** After sizing, a run moves older same-titled copies of an estimate to the Drive trash (`dedupe: N duplicate estimate(s) trashed`).
- **PDFs.** The account PDF, the consolidation PDF and the appendix are uploaded to the customer folder. A PDF is replaced in place by its title, so a rerun on the same date keeps its link. A new date is a new title and a new file. `--skip-pdf-upload` keeps them on disk only. `--skip-pdf` skips the export altogether. A PDF that fails to render is recorded as the `pdf_export_failed` limit, and the run says which PDF was not written.
- **On disk.** The run folder holds the account JSON, the brief, the PDFs and the local estimate files.

## Read the brief

The command prints `brief <path>`. That file is `<run_key>_consolidation_brief.json`. Do not open the account JSON, the org report, or the sheet.

Quote only when `ingest_source` is `diagnostics`.

Read from the brief: `savings`, `pricing_model`, `quotes`, `fleet`, `contract_rate`, `ech_scope`, `ml_eis_carryover`, `region_support`, `ech_recent_months`, `ech_recent_months_priced`, `estimate_months`, `draft`, `draft_reasons`, `notes`, `limits`, `region_matches`, `per_cluster_plan`, `diagnostics_coverage`, `excluded_deployments`, `method`, `deployment_plan`, `metered_rates`, `estimators`, `links`, `integrity`, `search_power`, `support_tier`, `support_tier_source`, `ech_plan`, `support_uplift`, `search_allocation`, `excluded_from_estimate`.

State these beside the price when you summarise it: the support tier and where it came from, the support dollars when `support_uplift` is set, that a region's Search traffic is measured together and divided across its deployments by store share when `search_allocation` is set, and what `excluded_from_estimate` leaves out. The same list is the `charges_not_in_estimate` limit and a cover callout beside the headline: the ECH figure carries data transfer, so the comparison leans slightly toward serverless. ECH capacity is billed by plan (`Cloud-<plan>_…` SKUs, no separate support line), so ECH already carries its plan in the rate; whether that matches the estimator's support percentage is not established from billing.

When the scope is unavailable, the cover compares `ech_recent_months_priced` (`comparison`, `comparison_basis`, `stable`), not the whole-org `ech_recent_months`; otherwise it compares `savings.ech_list_mo`, which `comparison_basis` names. `draft` true means the run is not verified, and `draft_reasons` says why: `uncommitted changes`, `partial run`, `ingest override` or `integrity failed`. The consolidation PDF carries the DRAFT stamp for every one of them.

`method.uncommitted_changes` true means the checkout was dirty. Two runs are comparable only when `method` matches.

## Chat output contract

`chat_lines` prints at most six bullets. Say "not verified" when the serverless monthly is missing, any integrity check failed, or the run is a draft. Otherwise give the serverless monthly. Then name every failed check. Then the top three `limits` by severity. Then the Drive folder and the consolidation PDF (not the account PDF or the appendix). Do not add a seventh bullet.

## When a step fails

The stage decides what a failure does. A run either stops, goes on as a draft, or goes on with a limit.

| Step | Failure | Outcome |
|---|---|---|
| Gate | A tracked change, or an untracked script an import could pick up | Stops the run (exit 2). `--allow-dirty` goes on as a Draft. |
| Preflight | Missing `.env` or org report | Stops the run. A missing Sheets venv or es3 library warns and carries `sheets_venv_missing`. |
| Fetch | An org report with no daily billing series (week grain) | Stops the run. Run without `--reuse`. |
| Diagnostic pull | A download still failing after its retries | Stops the run. `--allow-missing-diags` continues, and the cover lists what was not measured. |
| Diagnostic pull | An active deployment with no bundle | Continues, and the deployment is left unpriced. `--unmeasured fail` stops the run. |
| Proxy logs | A region's request logs cannot be read | Continues with `search_proxy_workload_missing`: that region is left unquoted, and Priced share or Search regions quoted may then fail the quote. |
| Estimator sheets | The template layout no longer matches | Stops the run before a quote is written. |
| Estimator sheets | The sizing, per-region or deployment-plan pass fails | Stops the run (exit 2). `--allow-partial` goes on as a Draft with `sizing_step_failed`, `regional_sizing_failed` or `deployment_plan_failed`. |
| Build | The consolidation cannot be built | Continues with `consolidation_failed` or `diagnostics_unavailable` and no quote. |
| Verdict | Any scored integrity check fails | A Draft: `draft_reasons` has `integrity failed` and the PDF is stamped. The PDF is still written. |
| Output | Duplicate estimates, the PDF export or the upload fail | Continues with `estimate_dedupe_failed`, `pdf_export_failed` or `pdf_upload_failed`. |

## Gates

Confirm these from the brief. Do not open the sheet.

- `savings.serverless_mo` is one serverless project per ECH deployment (`pricing_model.model` `1to1`), plus the ML capacity carried over, and the Headline basis check reads it. The consolidated floor is `pricing_model.floor`, and the brief's `quotes` are the floor's lines. When a project at the ceiling that has bulk has no price, the headline is the floor, `pricing_model.model` is `floor`, `pricing_model.reason` says which projects, and `limits` carries `one_to_one_unpriced`. Say which one the number is.

- Observability is quoted only when `estimators.observability.echo_gate.accepted` is true. The monthly is D38.
- Security is quoted only when E73 is 0 and `readback.other_addons_monthly` is 0. The monthly is E74. `readback.cps_addon_monthly` is the figure every Security gate reads, and it is not always the cell E73: it is E73 plus any other add-on line found inside E74 (`other_addons_monthly`), and it is null when E61, E62 or E69 was blank so the add-on lines could not be checked. Whenever the gate figure differs from the cell, the sheet's own E73 is kept as `readback.cps_addon_e73`, and `readback.addon_note` says why.
- Search stays on the quote when EIS is incomplete. The cover says Search is quoted without EIS, and inference billed on ECH is context, not a price.
- Serverless adds Enterprise support only (15% on the whole price), so the estimate always carries it, whatever the account's ECH plan is. `--support` accepts Enterprise (or Premium, the same) and Standard (no support), and refuses Gold and Platinum. The account's own plan is kept as `sizing.ech_plan` (from K360) and `ech_plan` in the brief. When serverless costs more than ECH for a deployment and that Enterprise uplift is at least half of the gap, the cover says so and names the deployment and the uplift in dollars. For an account on a lower plan (Platinum 10%, Gold 5%), the callout also says the estimate steps up to Enterprise and gives that step in dollars (`support_uplift.step_up_mo`), because the ECH rate carries the plan and not Enterprise. Whether the premium inside the ECH rate equals the plan's percentage is not established from billing, so say so when you quote the support share.
- A US deployment in a region Elastic Cloud Serverless is not offered in is quoted in the offered region of the same provider that the `US_SWAPS` table names for it, and the cover says the region changed (`region_support.swapped`). A US region with no `US_SWAPS` entry is not swapped, and the quote says so (`stays_on_ech[].us_no_swap`). A deployment outside the US in such a region is not quoted. Its workload stays on ECH and is out of the comparison, and the cover and `region_support.stays_on_ech` say which deployments, which regions and what they bill. The supported regions are the Serverless regions page, read in `region_support.source_read`. When that table is more than 30 days old and it moved or kept a deployment, `limits` carries `region_table_stale`. A rejected region drops that whole solution, including Search. A region that is merely not on the estimator list is not rejected: it is priced at that provider's default and flagged, and `region_matches` in the brief says which region each sheet was written to.
- `integrity.passed` is false when any scored check fails. Do not call a failed quote verified: the brief is a draft (`draft_reasons` has `integrity failed`) and the PDF is stamped DRAFT, the same as for a dirty tree. A quote with no price at all fails "Quote priced", so an empty run is never a pass.
- `stale_diagnostic_bundles` in `limits` means at least one bundle zip was more than 30 days old by file date (the limit names how many and the oldest), or the pull fell back to zips on disk. The quote measures the fleet as it was then. Pull fresh bundles before quoting it.
- `integrity.confidence` is a different question: how much of the price was measured. Give the `band` (High, Moderate, Low) beside the monthly, and name `drivers` when it is not High. A quote can pass every check and still be Moderate. Rate window, Counter age, Rated ingest, Region fidelity, Search regions quoted, Retention basis, Retention month, Billing window, Priced share (when it passes with decommissioned deployments left out of it) and Estimator monotone (when the headline is one project per deployment) are warnings: they do not fail the quote, and `chat_lines` names them on their own line.
- `ml_eis_carryover.monthly` is the ML-node ECU billed on ECH, carried to the serverless total as an EIS estimate (1 ECU = $1, before support). It is a placeholder, not an estimator read-back. `status` `incomplete` means none was carried and the serverless total is understated.
- The ECH figure on the cover is the latest complete month of the priced deployments, stable window or not, and it is the peak only when `savings.ech_peak.at_peak` is true. `ech_recent_months_priced.comparison_basis` names it (`peak_complete_month`, `latest_complete_month`, or `window_average` under `--ech-scope all`). Never call it a 3-month average; the window average is `savings.ech_window_mo`.
- When no serverless price came back, show the ECH bill and say there is no comparison.
- The cover states the store-weighted average retention across indexes and the whole month written to the estimator. That month is the headline. When a bundle was parsed before store weights existed the mean is one vote per index, `limits` carries `retention_unweighted`, and the notes say it is not store-weighted.
- A retention month is used only by an Observability or Security sheet, so everything below applies only when one of them has bulk. A Search-only fleet has no use for a month: Retention basis and Retention month are n/a, no `retention_*` limit or note is raised, and Search disk is not scaled by a month. When no index age was counted, the sheets take the delete age the bundles measured. When no retention can be ascertained at all there is no month: none is assumed, Observability and Security are not quoted, the Retention month check scores 0 as a warning, Quote present fails (the solution has a workload and no price), and `limits` carries `retention_month_missing`. Say that no month could be written. `--retention-days` names a month when the customer's retention is known.

## Hard rules

1. Observability and Security ingest are diagnostic bulk, written as metered. The written month is the store-weighted average retention across indexes with local primary store, rounded up to a whole month. Each index is aged by its ILM delete policy, else its data-stream retention, each plus the time the index sat in hot before rollover, because both ages run from rollover (the lifetime that sets stored volume). An index with neither (including one under an ILM policy that never deletes) has no age: it is left out of the average and the index count, and no default is assumed. When no index was counted, the month is the ingest-weighted delete age the bundles measured, and when no retention can be ascertained at all there is no month and no Observability or Security quote. Search disk is not scaled by that month.
2. The estimator read-back is the dollar: Observability D38, Security E74, Search the performant total (G110) on the Search estimator sheet. Every Search figure in the report comes from Search sheet read-backs: the headline, each region, the deployment-count bars and the search-power profiles. `--search-notebook` switches all of them to the es3 notebook library together; the two are never mixed in one run.
3. Match the estimator to the solution.
4. The floor is one sheet per solution per region, at that month. The headline is one sheet per ECH deployment (the Ceiling bar of the deployment-count plan, one estimator sheet per priced project, `generated_estimates/plan_sheets`), and the floor sheets stay beside it as the consolidation option. There is no second fleet-wide sheet and no second measured-retention sheet.
5. Size the last 90 billed days unless `--lookback-days` says otherwise.
6. One estimate per title; `--fresh` replaces that title only after the new copy matches the expected layout.
7. Read the printed brief only.

## References

Open these only to change a formula or the PDF, not to write a quote.

- Arithmetic → [calculations.md](references/calculations.md)
- Cell map → [sizing-cells.md](references/sizing-cells.md)
- PDF page order → [canvas-layout.md](../k360-account-analysis/references/canvas-layout.md)
- Setup → [setup.md](../k360-account-analysis/references/setup.md)
