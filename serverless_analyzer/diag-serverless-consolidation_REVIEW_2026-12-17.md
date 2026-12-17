# diag-serverless-consolidation review, 2026-12-17

Four slice reviewers (input/ingest, sizing/pricing, consolidation, quote checks/runner) read the code. The suite
passed before and after every fix (636 tests across 10 files at the last run). Grade at review time: **B-**.

## Grades at review time

| Category | Grade |
|---|---|
| Unit and rate correctness | A |
| Test health | A- |
| Core logic (sizing and savings math) | B+ |
| Quote integrity (failure and gap handling) | C |
| Input accuracy (bundles, Search telemetry) | C+ |
| Operation and CLI | C+ |
| Disclosure and DRAFT labelling | C- |
| Docs/code consistency | B- |
| Privacy and hygiene | B |
| Maintainability | B- |

## Fix commits

| Commit | What it closed |
|---|---|
| 591e6da | Findings 1-4: EIS no longer prices a gap, a failed Search group is a gap not $0, `--allow-partial` draft reaches brief/chat/manifest, ingest override stamps the PDFs DRAFT |
| 7f5fb36 | Finding 5, 7, and part of 8 |
| 2fed86b | `retention_skew` warning (cheaper middle option for finding 6) |
| fbd3292 | The remaining runner, retention, exclusion and per-cluster findings |

## Ranked findings

| # | Finding | Status |
|---|---|---|
| 1 | Search EIS turned an unpriced group into a priced one | Fixed |
| 2 | Failed Search group priced at $0 in 1:1 while its ECH bill stays in the comparison | Fixed |
| 3 | `--allow-partial` draft lost from brief, chat, manifest | Fixed |
| 4 | Ingest-override PDF not stamped DRAFT | Fixed |
| 5 | Duplicate bundles: lowest-bulk won silently | Fixed (newest wins, `duplicate_bundle` limit) |
| 6 | Retention is store-weighted, so average age skews high | Mitigated: `retention_skew` warns across deployments. The method is unchanged. Skew inside one deployment's indexes needs per-index rate and age from the bundle parser |
| 7 | Zero-bulk Observability/Security group unpriced the whole bar | Fixed ($0 on the plan) |
| 8 | Search share fallbacks | Mostly fixed: a no-store project gets 0 share, unread ingest no longer takes the region's. Mixed `--search-per-deployment` still overlaps and stays flagged `mixed` |

## Other findings

Fixed in fbd3292:

- `--allow-nearest-region` ignored; support tier and region switch now reach every step, K360 backup included.
- Failed PDF export or failed consolidation build exited 0 silently; now a limit, and the build failure marks a draft.
- `--proxy-days 0` became 7 and `--retention-days 0` was unset; both validated.
- Preflight did not check `PROXY_LOGS_URL` or `PROXY_LOGS_API_KEY`.
- `--ingest-override` accepted a name twice or a name with two bundles.
- Retention month averaged over Search rows too; now Observability and Security only.
- Exclusion path lost monthly removals for months the daily series does not cover from day 1.
- `per_cluster_plan` showed $0 for deployments in unpriced groups.
- Scaled QPS rounded to 4 decimals; ES|QL dropped requests with no user agent.
- Sensitivity rows now say they scale the window average, and `basis.ech_comparison_mo` names the compared figure.
- Proxy cache files written 0600. SKILL.md covers `--search-per-deployment`, `--skip-pdf` and the run-key suffixes.

Open by decision or because they need outside input:

- ML carry-over is added before support (documented as intended; a pricing-policy call).
- Region table goes stale 2026-12-19; it needs a re-read of the live Serverless regions page.
- A region missing from the estimator dropdown prices at the provider default. It surfaces as a Region fidelity warning only.
- `--diags-dir` still needs VPN for the admin deployment list.
- Mixed `--search-per-deployment` overlap (flagged `mixed`).
- Retention skew inside one deployment's own indexes (needs a bundle parser change).

Open, lower priority:

- `strip_fixture` scrubs only token lists.
- Monitoring-name exclusion is loose.
- Support-tier names differ between the sheet and notebook paths.
- `cost_table` peak-month fallback uses the window average.
- `_plan_solution` has a dead branch.
- The stale-bundle check reads the newest zip's mtime, so one fresh zip hides stale ones.
