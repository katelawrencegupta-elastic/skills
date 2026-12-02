# Canvas and PDF layout

Open this only when changing a canvas or `render_pdf.py`. The two stay in the same order. PDFs are not screenshots of the canvas.

PDFs are rendered by `render_pdf.py` from `account.json` (inline SVG, Letter landscape, Chrome `--print-to-pdf`; `CHROME_PATH` overrides).

Account section order starts with the snapshot and the Current ECH architecture table on the same page when the tallest region has at most 12 deployments. The table lists each deployment with its Elastic version, region, classified solution, availability zones, lookback ECU, utilization (share of lookback ECU), stored size, document count, and average document size. A single-zone row stays highlighted. The topology is the next page: a diagram of provider, region, and availability-zone groups, then each component as RAM × node count. That count is the zone count on the Cloud SKU: ECH places one node in each zone, and extra autoscaled nodes are not a separate field. A taller fleet keeps the architecture table on its own page and shows the first 12 deployments in each region on the topology page. Then 1 platform (zone, billing, and instance tables in shaded boxes, with space between the boxes), 2 versions & ECU, **3 burndown and 4 deployments over time on one page** (each chart and the balance table in its own panel; the balance panel adds the 3- and 6-month projection at the trailing-year complete-month pace), **5 storage on its own page** (stored GB over time) and **6 ECU by solution on its own page** (monthly ECU as a percent of the commit), **7 ML on its own page**, and 8 Current State Analysis & Recommendations on its own page with the action, the impact, and the Elastic docs that apply. **§9 cost recs and §10 sizing move onto the consolidation-savings PDF** when that report runs (ECH > 50 %); they stay on the account PDF otherwise. A deployment billed in 1 availability zone raises a warning on §1 and a performance recommendation. Long display tables are capped (top 4–6). `account.json` keeps the full cloud, storage, and AI deployment lists.

## §11 Serverless consolidation savings

This section belongs to `diag-serverless-consolidation`. The account-summary skill does not build it. The page list below is checked against the renderer (`test_docs.PageOrderTests`): a page the renderer emits and this list lacks, or the reverse, fails the suite.

`<slug>-serverless-consolidation-savings.canvas.tsx` is the quoted consolidation. By default that is bulk ingest and measured retention from the diagnostic bundles (`brief.ingest_source` = `diagnostics`). The diagnostic run writes one PDF from that bulk: `<key>_full retention_bulk_serverless_consolidation_plan`, at the measured month rounded up. It links to its sheets. There is no 30-day PDF. Estimate sheets are directly in `generated_estimates`. Deployment-plan sheets (one per 1:1 project) are in `generated_estimates/plan_sheets`. The consolidation PDF is in the run folder root, beside the account PDF and the appendix, locally and in the customer Drive folder. There are no `full_retention` or `30d` folders. `<slug>-serverless-consolidation-from-k360.canvas.tsx` exists only when `brief.k360_ingest` is set: stored GB ÷ assumed retention. K360 does not provide a raw ingest total, so that backup can sit far below measured bulk. Build each from its own brief block (`savings` / `quotes` / `notes`, or `k360_ingest.savings` / `k360_ingest.quotes` / `k360_ingest.notes`). Do not mix the quotes. The backup PDF is `<key>_full retention_k360_serverless_consolidation_plan.pdf`.

Own canvas (`<slug>-serverless-consolidation-savings.canvas.tsx`), ECH > 50 % only, built from `*_brief.json`.

### What the figures are

The headline is one serverless project per ECH deployment, plus the ML capacity carried over. The floor, one project per solution and region, is the consolidation option beside it. Both come from estimator read-backs, and neither is scaled by the billing pace. The ECH side is the latest complete month of the priced deployments, and the peak only when it is also the highest of the last complete months (`savings.ech_peak.at_peak`); `--ech-scope all` compares the whole quote window instead. `calculations.md` ("Which number is the quote", "ECH figure the cover compares") is the arithmetic. ECH is the K360 billing `cost` field, summed as billed: 1 ECU is $1 and no ARR ÷ (commit ECU/day × 365) rate is applied. No contract rate is applied to ECH or to serverless on the cover, the cost-per-deployment table, the build-up, the usage chart or the search-power appendix. Quote D38 only when the unformatted sheet echo is within the tolerance, 0.1% of the bulk written to that sheet and at least 0.02 GB/day. Quote E74 only when E73 is 0. Search-power profiles stay at list, and they are not added to D38 or E74.

### Consolidation PDF

The report opens with the quote warnings. The cover starts the next page and is not a titled section: the masthead, four figures (the monthly and percent change against ECH, and the first-year and steady-state annual cost, each for one project per deployment), the confidence band with what holds it down, the callouts that apply (a region change, deployments that stay on ECH, the support uplift, the share of the bill compared), and the monthly cost figure: the last complete months of compared ECH spend as columns against the serverless estimate as one dashed line, and beside it the change in the latest month by category around zero (teal costs less on serverless, red costs more), ending in the net, which is the headline tile. Beneath it, one line says what the serverless estimate does not price. When the deployment-scoped comparison is unavailable, or the component split does not add up to the headline, the cover keeps the earlier stacked bars by cost component. The titled pages follow. Each starts a new page; a page is omitted when its inputs do not exist.

1. **Quote warnings and notes** — every warning, then the notes that go with the cover figures.
   The cover follows this page.
2. **Sizing inputs used in the estimates** — the cost by component, then the inputs written to the estimators: solution, deployments, ECU/mo, stored GB, kept months and GB/day.
3. **Cost per deployment** — every ECH deployment on the roster, priced or not, with its bill in the comparison month, its 1:1 project and ML capacity, its share of the floor and why it has no figure when it has none. The totals reconcile to the cover. Present when deployment-scoped billing is complete.
4. **Monthly cost breakdown** — what the cover's bars are made of, in the place of page 3 when there is no deployment-scoped billing.
5. **Estimated cost: one serverless project per ECH deployment (1:1)** — the headline: every project's inputs, price and estimator sheet link, and the map of ECH deployments to projects. Present when the deployment-count plan ran.
6. **Consolidation option: the floor number of projects** — the floor as a calculation, one row per packed project, and the map at the floor. The plan is these two bars and nothing between them.
7. **Where ECH spend sits** — the deployment table with its callouts and column notes.
8. **Raw bulk ingest by deployment** — every sized deployment's bundle GB/day, quoted GB/day, share, stored GB, retention, uptime and days in store, and a by-solution table. Diagnostic runs only.
9. **Raw bulk ingest, calculation and cross-check** — each step of the bulk calculation with this account's numbers.
10. **What you pay for today, and what replaces it** — the ECH-versus-serverless comparison and the monthly build-up chart in two side-by-side panels, then the projects table at full width. Its serverless side is the consolidation option when the cover is 1:1, and the page says so.
11. **Search inference, priced as EIS** — the EIS workloads inside the Search estimate. Present when Search was quoted with EIS.
12. **Data egress, and what carries over to serverless** — data in, data out and inter-node: lookback ECU, ECU/mo and contract $ when a rate exists. Data out carries over outside the estimator at 50 GB free then $0.05/GB for Observability and Security; inter-node does not carry over, and on Azure it is already waived. Do not convert ECU to GB.
13. **Cost-savings analysis** — the cost recommendations (§9), moved here from the account PDF.
14. **Reconciliation and what to confirm before quoting** — the estimator read-backs and the before-you-quote notes together, the notes in two columns. The last page of the consolidation PDF.

### Appendix document

`serverless_consolidation_analysis_appendix` is a separate document in the run folder. The consolidation PDF does not repeat it.

1. **Appendix A** — the data used and how the headline is calculated, the deployment consolidation analysis across metered ingest rates, the monthly search-power estimate when Search was estimated, and the quote integrity score.
2. **Appendix B** — starts on its own page. Each calculated value with its formula, the inputs used and the result already on the consolidation PDF: quote window, bulk and retention, Search workload, raw bulk ingest, metered ingest rate, deployment count, fleet scales and quote integrity. A row is omitted when that value was not calculated.

Tables use the same cell padding above and below, whether they sit in a column or on their own. Bar charts are drawn with a top face and a side face.

When a solution spans regions, each project gets its own sizing named by region, and the report links each one. The headline is the sum of those read-backs. Search $ is the es3-estimator performant read-back for that region. EIS adds billed inference ECU and tokens for eligible Search deployments. ML-node ECU is tracked separately and is not attributed to EIS based on Jina SKU co-occurrence. Observability and Security $ are the sheet read-backs. ECH is the K360 billed cost. Observability and Security tokens stay on the §7 meter and are not added to Search.
