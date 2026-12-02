# Serverless analyzer

Three skills that share one K360 fetch. The same folders run in Claude and in Cursor. Install with [INSTALL.md](INSTALL.md), or run `python3 install.py` from this folder.

`<skill>` in the commands below is the directory that contains that skill's `SKILL.md`. After `install.py` links the folders, that is `~/.claude/skills/<name>` or `~/.cursor/skills/<name>`. From this repo it is `serverless_analyzer/<name>`.

A script finds the other two skills beside its own folder, then in `~/.claude/skills` and `~/.cursor/skills`, then in a project `.claude/skills` or `.cursor/skills`. `K360_ORG_SKILL_DIR`, `K360_ACCOUNT_SKILL_DIR`, and `DIAG_SKILL_DIR` override that search. Each skill keeps its own copy of `scripts/skill_paths.py`, and those three copies stay the same.

| Order | Skill | What it produces | Stops before |
|---|---|---|---|
| 1 | [k360-org-report](k360-org-report/SKILL.md) | Exec or full organization report, plus the org JSON the other two reuse | An account summary |
| 2 | [k360-account-analysis](k360-account-analysis/SKILL.md) | One customer's footprint, ECU, storage, burndown, and projections | Diagnostic bundles and a Serverless price |
| 3 | [diag-serverless-consolidation](diag-serverless-consolidation/SKILL.md) | A Serverless quote from diagnostic bulk and measured retention | Using stored GB ÷ assumed retention as the quoted ingest |

Run each command from the project that holds `.env`. Reports and diagnostic bundles land in `~/serverless_analyzer_artifacts/<customer>_<date>/`. `SERVERLESS_ANALYZER_ARTIFACTS` or `--artifacts-root` overrides that directory.

The K360 fetch, Sheets sign-in, and org report are `k360-org-report` in this folder. `.env` stays in the project you run from. The installer finds that file in the current directory, then in a parent directory.

`python3 install.py` links these three folders into `~/.claude/skills` and `~/.cursor/skills`. It asks before it replaces a folder that is already a real directory.

## k360-org-report

Fetches one Elastic Cloud organization from K360 and writes an exec report or a full report. The exec report condenses the footprint and keeps the projection and the Serverless split. The full report gives each section its own block. Both can copy Search and Observability estimator workbooks and upload a PDF.

`python <skill>/scripts/run_org_report.py --org "ORG NAME" --report exec`

| Script | What it does |
|---|---|
| `run_org_report.py` | One pipeline: fetch, slim JSON, estimator copies, HTML and PDF |
| `fetch_org.py` | Queries K360 and writes the compact org JSON. One fetch is reused with `--reuse` |
| `report_mode.py` | Shared `exec` and `full` names for the PDF, HTML, and canvas |
| `emit_canvas_data.py` | Writes the small canvas and summary JSON so the full org JSON stays closed |
| `push_estimator.py` | Copies the golden estimator workbooks, fills them, and can upload the PDF |
| `estimator_layout.py` | The Observability and Security estimator layouts: the label beside every cell the scripts use, and the oldest version those addresses fit. Every fill checks its copy against it first |
| `render_org_pdf.py` | Renders the exec or full HTML and PDF and uploads the PDF |
| `emit_estimator_import.py` | Writes Apps Script JSON for a manual estimator fill |
| `sheets_auth.py` | One-time Sheets and Drive sign-in. The token stays in `~/.config/serverless-analyzer` |
| `skill_paths.py` | Finds this skill's siblings for the current run. The same file is in the other two skills |

References: `exec-report.md` and `full-report.md` are the canvas outlines. `data-model.md` describes the fetch. `methodology.md` is the Serverless split. `taxonomy.json` classifies SKUs. `setup.md` is the Sheets sign-in. `EstimatorImport.gs` is the Apps Script fallback.

## k360-account-analysis

Writes the account summary for one customer: platform mix, cloud and instance footprint, versions, ECU, storage, solution mix, ML and inference, a burndown check, and 3- and 6-month projections. Pass `--skip-diags --skip-sizing`. Omitting either flag hands the command to the diagnostic consolidation.

`python <skill>/scripts/run_account_analysis.py --org "ORG NAME" --skip-diags --skip-sizing`

| Script | What it does |
|---|---|
| `run_account_analysis.py` | Fetches or reuses the org report, fills infra, analyzes, and writes the account PDF |
| `k360_infra.py` | One Elasticsearch call for cloud, instance, and region detail |
| `analyze.py` | Turns the org report and infra into the account JSON. No network |
| `report_md.py` | Renders the markdown account report |
| `render_pdf.py` | Renders account and consolidation HTML, then prints PDF with Chrome |
| `upload_pdfs.py` | Uploads those PDFs into the customer's Drive folder |
| `skill_paths.py` | Finds `k360-org-report` and `diag-serverless-consolidation` for this run. The same file is in the other two skills |

References: `setup.md` is the machine setup. `output-schema.md` is the account JSON. `canvas-layout.md` is the page order. `recommendation-rules.md` is how the recommendations are chosen.

## diag-serverless-consolidation

Prices Observability and Security from Elasticsearch diagnostic bundles. Daily GB is bulk on the write indices. Retention is the store-weighted average index age, written as a whole month. Search is priced on the Search estimator sheet: disk is the measured local store, QPS, query complexity and the peak and non-peak hour shares come from the service proxy request logs for that region's own Search deployments, and ingest docs/s and the average document size come from the bundles. Nothing about Search is scaled by a billing pace or an org-wide store share. The estimator read-back is the dollar. Bulk is measured after ingest pipelines and before compression, so it is written to the estimators as metered ingest: Observability through the Option 1 cells, Security as bulk ÷ the sheet's expansion factor. The earlier compression-applied set is retired.

`python <skill>/scripts/run_consolidation.py --org "ORG NAME" --reuse <org_report.json> --diags-dir <bundles>`

| Script | What it does |
|---|---|
| `run_consolidation.py` | Reuses the org report, reads bundles, fills the estimators, and writes the consolidation PDFs |
| `admin_diags.py` | Pulls or parses diagnostic zips and writes `sizing_from_diags.json`. Every zip is checked whole, a failed capture is retried three times, and a deployment that still fails stops the run |
| `exclusions.py` | Leaves deployments out of a run by id: billing ECU, bundles, counts, plan, and estimates |
| `vpn_check.py` | Opens a TLS connection to the admin host before a pull. The API key is not sent |
| `diag_account.py` | Builds the diagnostics copy of the account. Ingest and retention come from the bundles |
| `size_serverless.py` | Copies the golden Observability and Security sheets, writes the cells, and reads the dollars back. Keeps one sheet per title and trashes older copies (`--dedupe`, `--dedupe-dry-run`) |
| `sizing_shared.py` | The tab names, cell maps and read-back addresses every sizing step shares. One home for each |
| `sheets_io.py` | The Drive and Sheets calls: copy, verify, push cells, read back, export |
| `serverless_regions.py` | The regions Elastic Cloud Serverless is offered in, from the Serverless regions page, the US swaps, and each deployment's own cloud provider. One home for those |
| `estimate_paths.py` | Estimate titles and where a sheet is filed, on disk and on Drive |
| `sizing_fill.py` | The Observability, Security and Search fills, and the region match |
| `plan_sizing.py` | The regional jobs and the deployment-count plan |
| `constants.py` | Every shared number: the month, the tolerances, the thresholds, the exit status |
| `search_sheet.py` | Prices a Search slice on a copy of the Search estimator sheet (v2.3), the default. Reads the performant total back |
| `es3_estimate.py` | Prices a Search slice with the es3-estimator library. Used only with `--search-notebook`, which switches every Search figure to it at once |
| `proxy_logs.py` | Reads the service proxy request logs one UTC day at a time, retries and splits a failing span by hour, and returns peak and non-peak QPS, complexity and hour shares |
| `search_inputs.py` | Builds one Search workload block per region from those logs and the bundles, and gives a packed project its region's share |
| `consolidation.py` | Builds the savings, deployment-count plan, per-cluster cost table, metered rates, and quote integrity from the read-backs. Also the façade the runner and renderers import through |
| `consolidation_scope.py` | The quote window, the billed series, which ECH deployments are on each side of the comparison, and the stand-in ladders |
| `consolidation_regional.py` | One project per solution per region, the per-region read-backs, and the integrity facts |
| `consolidation_headline.py` | Decides which number is the quote: the Ceiling bar of the deployment-count plan plus the ML capacity (one serverless project per ECH deployment), or the consolidated floor when a project at the ceiling has no price. Runs before the integrity checks so they score the printed number |
| `consolidation_eis.py` | Search EIS and ML-node ECU, behind one completeness gate. ML comes off the ECH side whether or not Search was quoted |
| `quote_checks.py` | Checks the estimator layout before a write, the sheet echo, coverage, retention, unrated ingest, and published totals. No network |
| `diag_inputs.py` | Builds the deployment-count plan (the 1:1 ceiling and the floor), and prints 2–5 project packs and per-deployment inputs from the command line. It does not quote dollars |
| `privacy.py` | Sets private file modes and warns when `.env` or an in-repo `diag_artifacts/` folder would be committed |
| `test_bundles.py`, `test_estimates.py`, `test_quote.py`, `test_integrity.py`, `test_operations.py`, `test_proxy_logs.py`, `test_search_inputs.py`, `test_search_sheet.py`, `test_docs.py` | Offline unit tests, by area. No Google account, no sheets, and no proxy logs. Run them with `python3 -m unittest discover -s . -p 'test_*.py'` from `diag-serverless-consolidation/scripts` |
| `fixture_loader.py`, `strip_fixture.py` | `strip_fixture.py` copies a run down to the fields a consolidation reads and replaces customer names. `fixture_loader.py` loads the three stripped reference runs in `scripts/tests/fixtures` for the suites |
| `_test_support.py` | Fixtures the suites share. The leading underscore keeps it out of discovery |
| `skill_paths.py` | Finds `k360-org-report` and `k360-account-analysis` for this run. The same file is in the other two skills |

Run options worth knowing:

- Search needs `PROXY_LOGS_URL` and `PROXY_LOGS_API_KEY` in `.env` or the environment. Without them there is no Search quote, rather than a degraded one. `--proxy-days` (default 7) sets how many complete UTC days of request logs feed QPS, complexity and the hour shares. A region with no proxy traffic is left unquoted and named in `limits`; the other regions still price.
- `--search-notebook` prices Search with the es3-estimator notebook library instead of the Search estimator sheet, which is the default. `--search-id` (or `SEARCH_SHEET_ID`) points at another Search template. The flag moves every Search figure together — the headline, each region, the deployment-count bars and the search-power profiles — and the two paths are never mixed in one run.
- Diagnostic zips older than 30 days by file date raise `stale_diagnostic_bundles`, whether they came from `--diags-dir`, a pull that fell back to zips on disk, or an earlier run. A copied or re-downloaded zip looks newer than its capture.
- `--exclude-deployment <id>` (repeat or comma list) removes a deployment from the whole run. The run key gains `_excluding_<n>`, and the cover names what was left out.
- `--ech-scope priced|all` (default `priced`) sets the ECH side of the comparison: only deployments that got a serverless price, or the whole billing window. The cover names what was not compared.
- `--unmeasured exclude|fail` (default `exclude`) says what an active deployment with no bundle does: left off both sides of the comparison, or a stop that names every one of them. There is no K360 mode: a size that was never measured cannot enter a diagnostic estimate.
- `--min-priced-ecu-pct N` (default 90) fails integrity when priced deployments carry less than that share of the ECH deployments' billed cost.
- `--keep-serverless-spend` leaves existing serverless projects' cost in the ECH figure under `--ech-scope all`.
- `--allow-missing-diags` continues when a diagnostic download still fails after its retries. The cover then lists the deployments that were not measured.
- When serverless at list costs more than the ECH billed cost, the cover reads "increase" with an up arrow instead of "reduction".
- The consolidation PDF carries a per-cluster page after the deployment-count page: each cluster's serverless $/mo as its own project, then as its share of the floor project it would be packed into.
- `--lookback-days` (default 90) is the billing window: the ECH month and the roster of active deployments. ECH dollars are the K360 billing `cost` field as billed. No ARR ÷ commit rate is applied.
- `--retention-days N` replaces the measured month with a named age, still written as a whole month. Bulk GB/day stays the measured rate.
- `--preflight` checks `.env`, the Sheets and es3 virtualenvs, admin access, the org report's daily series and the git state in one table, then stops. The local half of it runs at the start of every run, so a missing virtualenv is caught before the downloads rather than once there is a quote to fill.
- Every run is stamped with the commit and rules that produced it (`meta.method`, `method` in the brief, and the last line of the PDF). Compare two runs of one customer only when the stamp matches. A run refuses to start on a tree with uncommitted changes, or with an untracked `.py` under a `scripts/` folder that an import could pick up; an untracked file that cannot change behaviour is listed on the stamp instead of blocking. `--allow-dirty` runs anyway and marks the PDF DRAFT.
- Every run also writes `<run_key>_run.json`: the options, the method stamp, the preflight table, every limit, the integrity verdict and the timings. Paths and the customer name are left out of it.
- A step that ran degraded records an `estimation_limits` entry, not just a line on the terminal, so the brief, the chat bullets and the PDF all carry it. A run marked DRAFT always says why.
- Quote integrity passes only when every check passes. One failed check fails the quote. Rate window, Counter age, Rated ingest, Region fidelity, Search regions quoted, Retention basis and Retention month are warnings instead: they report how well the fleet could be measured, and the quote is still produced.
- `integrity.confidence` is the separate question of how much of the price was measured rather than assumed: a weighted mean of the evidence checks, reported as a band (High, Moderate, Low) with the drivers holding it down. A quote can pass every check and still be Moderate. A quote with no price at all fails "Quote priced" rather than passing on Line agreement ($0 = $0).

A note on the module layout: each module imports the names it uses and nothing more. There are no star imports between them, and no constant has two homes — `test_docs.py` enforces both, because 27 constants once lived in two files and agreed only by hand. `consolidation.py` and `size_serverless.py` carry an explicit `__all__` because they are the façades the runner, the renderers and the suites import through.

References: `calculations.md` is the arithmetic. `sizing-cells.md` is the estimator cell map.

## How a quote is assembled

`k360-org-report` writes `<customer>_<date>_org_report.json`. `k360-account-analysis` can reuse that file for the summary. `diag-serverless-consolidation` reuses it again, then replaces ingest and retention with the diagnostic measurements. The headline is one serverless project per ECH deployment (the Ceiling bar of the deployment-count plan, plus the ML capacity carried over, `pricing_model.model` `1to1`); the consolidated floor, one project per solution and region, stays beside it as `pricing_model.floor`. When a project at the ceiling that has bulk has no price, the headline is the floor and `limits` carries `one_to_one_unpriced`. Observability monthly is D38. Security monthly is E74. Search is the performant total, G110, on the Search estimator sheet, or the es3 performant profile with `--search-notebook`. Every PDF is in the customer folder root: the account PDF, the appendix, and the consolidation PDF. Estimate sheets are directly in `generated_estimates/`, and plan sheets in `generated_estimates/plan_sheets/`. There are no `full_retention` or `30d` folders, and no 30-day read.
