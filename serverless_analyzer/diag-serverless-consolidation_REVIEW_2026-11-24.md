# diag-serverless-consolidation: Review v7

**Date:** 2026-11-24 · **Reviewer:** independent read of `SKILL.md`, `references/calculations.md`,
`references/sizing-cells.md`, and all 24 production modules under `scripts/`.
**Test suite:** `python3 -m unittest discover -s scripts -p "test_*.py"` → **332 tests, all pass, 1.9 s**
(v6 recorded 314).
**Scope:** logic, internal consistency, error and requirement handling, quote/estimate integrity,
process validation. Static reading plus the test suite; no live run against Sheets, the admin
console or the proxy logs.

---

## Bottom line

The quote-integrity architecture is the strongest part of this skill and has got stronger. The
two-axis split — `passed` for "did the quote assemble correctly", `confidence` for "how much of it
was measured" — is the right design, the weights are argued rather than asserted, and the blocking
checks really do block: a failed echo, a non-zero E73 or a rejected region zeroes the whole solution
at both the fleet and the regional level, and I could not find a path where a ladder stand-in price
reaches the headline dressed as a read-back.

Four of v6's findings are closed, including both of the ones that moved real money (the Search hour
shares and the plan-floor/headline Search mismatch). What has not moved is the measurement layer
underneath: bundle parsing still mis-ages ILM policies, still counts system data streams as customer
bulk, and still keys everything by deployment name. And the Search path, which is the newest and
least settled, has picked up a fresh set of its own.

The single thing I would fix first is not a pricing bug: `fetch_with_budget` and `telemetry_lock`
exist, are tested, and are not wired to anything. The proxy-log fetch they were written for runs
with no deadline and no cross-run lock, and its retry/split recursion has a worst case measured in
hours per day of logs.

**GPA 2.82 → B-**

---

## Grades

| # | Category | v6 | **v7** | Why |
|---|----------|:--:|:------:|-----|
| 1 | Core calculation correctness | B- | **B** | Cell math, units, 730 h, `G4 = bulk ÷ live G5/G4`, echo tolerance and `whole_months` are exact. Retention is now store-weighted (v6 H3 half-closed). Still biased: ILM `min_age` read as total retention (M8), no-delete-phase policies priced at 30 days (N4), system data streams in bulk (M6), `restored-*` in store (M7). |
| 2 | Quote / estimate integrity | B | **B+** | Gates hold at fleet *and* region level; a rejected echo or E73 zeroes the solution; store-split only runs off a quotable fleet read-back. Open: a rejected Observability echo still ships D38 in the brief (M10); blank E61/E62/E69 skips the add-on gate (M1). |
| 3 | Integrity-check design | B | **A-** | Weighted-evidence confidence, drivers ordered by cost, warnings separated from blockers. Two defects, both narrow: Region fidelity can score below 0 (N7), and its cross-cloud branch is dead (N7). |
| 4 | Internal consistency (code ↔ code) | n/a | **B-** | `zip(present, sized)` assumes an ordering `search_workloads` does not guarantee (N2). `cps_addon_monthly` is rewritten to mean something other than E73 (N13). Org-wide merged workload claims zero idle while its band shares sum under 100 (N6). |
| 5 | Doc consistency (docs ↔ code) | C+ | **C+** | ~10 passages still describe a previous era. The two reference files contradict each other on G12 and on where `TEMPLATE_ANCHORS` lives. Four user-visible strings still name Cloud Tracker as the Search workload source (N9). |
| 6 | Requirement handling (SKILL.md rules) | B- | **B** | Hard rules 1–7 are implemented. Chat contract still off: 4 limits where 3 are specified (M15), and a missing integrity block prints a price instead of "not verified" (M16). |
| 7 | Error handling / fail-closed | B- | **B-** | Good: `TemplateMismatch` exit 3, `--unmeasured fail`, `--allow-missing-diags`, trash-on-reject, degraded steps recorded as limits rather than stderr. Open: `KeyError` from `run_esql` escapes the per-region handler and takes out every region (M3); `exact_inputs` falls back to the org-wide workload instead of failing (M2). |
| 8 | Input validation | C+ | **C+** | ES\|QL deployment ids are regex-validated; `.env` keys are preflighted. Open: an empty `nodes_stats`/`indices_stats` yields 0 GB/day with no `BundleIncomplete` (M5); duplicate deployment names still double-count or drop (M9). |
| 9 | Process validation / orchestration | n/a | **C+** | Preflight, method stamp, run manifest and the dirty-tree gate are genuinely good. But the one timeout/retry/lock mechanism in the file is dead code (N1), and nothing watches the age of the Serverless region table (N12). |
| 10 | Search path | C+ | **B-** | Plan floor and headline now agree (v6 H1 closed); hour shares are now over the whole window (v6 H2 closed); every input is written including zeros; the performant-or-nothing rule is enforced on both paths. New: N2, N3, N5. Still open: M2, M3, M4. |
| 11 | Reproducibility / auditability | B- | **B** | `method_stamp`, `run_manifest`, `preflight` rows and `quote_options` are recorded; untracked-but-importable `.py` marks the tree dirty, which is a nice touch. Template version and the proxy-log window still do not reach the stamp. |
| 12 | Test coverage | B | **B** | 332 passing, fast, no network. None covers N1–N7. `fetch_with_budget` and `telemetry_lock` are tested but unused — the suite is green on code the product does not run. |
| 13 | Maintainability | B- | **B-** | Explicit `__all__` re-export façade is good discipline. `build_consolidation` is still ~400 lines; `_replicate_by_region` branches six ways on `kind`; `ECHO_TOLERANCE_GB_DAY` is reused as an ECU tolerance (N8). |

GPA = (3.0+3.3+3.7+2.7+2.3+3.0+2.7+2.3+2.3+2.7+3.0+3.0+2.7) ÷ 13 = **2.82 → B-**

---

## Closed since v6 (verified in the current tree)

- **H2 — Search hour shares counted only hours with traffic.** `proxy_logs.summarize` now takes
  `total_hours`, `search_workload` passes `days * 24`, and `idle_pct_hours_mo` is
  `100 − peak − nonpeak`. **Fixed.**
- **H4 — chat linked the account PDF.** `chat_lines` now selects `links.pdfs["consolidation"]`
  explicitly and says so in a comment. **Fixed.**
- **H1 — plan floor and headline priced Search differently.** Plan Search groups now go through
  `_search_payload` → `project_inputs`, which takes the region's own proxy block scaled by its share
  of *that region's* Search store, and refuses rather than borrowing the org-wide sum.
  `_search_group_price`/`run_es3` is reached only under `--search-notebook`, so the two paths are no
  longer mixed. **Fixed by inspection** — I did not run a real floor end to end.
- **H3 — unweighted pooled retention mean.** Now store-weighted via
  `retention_index_age_bytes / retention_index_bytes`, with `retention_unweighted` recorded (high
  enough coverage that the all-searchable-snapshot case is caught too). **Half-fixed:** the month is
  still pooled across solutions and regions, so one fleet month goes on Observability G11, G12 and
  Security G6 regardless of which solution's indexes set it.

---

## New findings

### N1 — High. The timeout, retry and lock written for the proxy-log fetch are not wired in.

`run_consolidation.fetch_with_budget` (lines 68–97) and `telemetry_lock` (101–130) are referenced
**only** by `test_operations.py`. The real call site, `search_inputs.regional_workloads(...)` at
`run_consolidation.py:~866`, is a bare call inside a `try`.

`fetch_with_budget`'s own docstring describes the failure it was written for: "One slow call used to
spend the whole budget and lose Search's price with no second try." That call is now unguarded.
Underneath, `proxy_logs._read_span` retries 3× against a 300 s socket timeout, sleeping 5 s then
10 s, and on exhaustion **halves the span and recurses**. A 24-hour span that keeps failing can
reach ~32 leaf spans × 3 attempts × 300 s ≈ 8 hours — for one day — multiplied by `--proxy-days`
(default 7). Nothing imposes a ceiling, and `QUOTE_TELEMETRY_BUDGET_S` is imported but unused.

Two parallel runs also no longer serialise, which is the condition `telemetry_lock` was added for.

**Fix:** wrap the `regional_workloads` call in `fetch_with_budget` inside `telemetry_lock`, or
delete both and give `_read_span` a wall-clock deadline. Either way the tests should exercise the
wiring, not just the helper.

### N2 — Medium. Peak and non-peak can be written to the wrong Search cells.

`search_sheet.search_input_cells`:

```python
present = [n for n in ("peak", "nonpeak") if (search.get(n) or {}).get("qps") is not None]
sized   = search_workloads(workload, assumptions) if present else []
for name, row in zip(present, sized):   # assumes sized is in `present` order
```

`es3_estimate.search_workloads` builds `specified` from bands that have an hour share, then
**appends** the bands that are missing one. If peak has `qps` but no `pct_hours_mo` and non-peak has
both, the returned order is `[nonpeak, peak]`, and the zip writes non-peak QPS, hour share and
complexity into C19–C21 and peak's into C24–C26.

Not reachable from the proxy path today — `proxy_logs.band()` always returns a float share — but it
is reachable from any stored or K360-era workload block, and nothing asserts the contract.

**Fix:** have `search_workloads` return `(name, row)` pairs, or build the bands in
`search_input_cells` directly instead of zipping against a positional list.

### N3 — Medium. A Search sheet can be filled with zero QPS and no assumption saying so.

In the same function, when neither band has `qps`, `present` is empty, `search_workloads` is never
called, and peak/nonpeak fall back to `{"qps": 0.0, "share": 0.0, "complexity": "simple"}`. The
assumption `search_workloads` would have appended — *"No search QPS in the workload window. Search $
is the idle storage floor only."* — is skipped with it. The sheet then prices storage plus ingest,
and neither `assumptions` nor the cells record that no search traffic was measured.

The only thing stopping that today is `ingest_workloads` raising on missing ingest telemetry, which
is an incidental guard, not the intended one. A workload with good ingest and no search bands
produces a silent storage-floor quote.

**Fix:** make the empty-`present` case explicit — either append the assumption, or return an error
the way a missing region does.

### N4 — Medium. An ILM policy with no delete phase is priced as 30-day retention.

`admin_diags.analyze_bundle`:

```python
delete_age[name] = _parse_age((phases.get("delete") or {}).get("min_age"))   # only if a delete phase exists
...
age = delete_age.get(info.get("policy")) if info.get("managed") else None
if age is None: age = ds_age.get(ix)
if age is None: age = 30.0   # "no delete policy covers this index"
```

A hot/warm policy with no delete phase means *retain indefinitely*. The code cannot tell it apart
from *no policy at all*, so it prices it at 30 days, counts it in `retention_assumed_share`, and
pulls the store-weighted index mean down.

The error is one-directional. A shorter written month means a lower rung on the estimator's
retained-data ladder, a smaller serverless monthly, and a larger stated saving — on exactly the
clusters (long-lived, never-deleted) where retention cost matters most. The row is at least visible
as "assumed", but the quote silently treats "forever" as "a month".

**Fix:** distinguish *managed with no delete phase* from *unmanaged*. At minimum record it as its
own limit; the right answer is probably to refuse a month for that store rather than assume one.
Related to, but separate from, v6 M8 (which is about `min_age` being measured from rollover).

### N5 — Medium. Year agreement can fail on rounding alone, on the es3-notebook Search path.

`es3_estimate.readback_from` derives both figures from the same unrounded total:

```python
"monthly_steady_state": round(monthly, 2),
"annual_steady_state": round(monthly * 12, 2),
```

`_quote_lines` passes `monthly_steady_state` as `monthly_unrounded`, and
`quote_checks._year_row` compares `round(monthly_unrounded * 12, 2)` against `annual_steady_state`.
For a raw total of 1234.567 that is 14814.84 against 14814.80 — a $0.04 gap, against a $0.005 bar.
Year agreement is **blocking**, so a correct quote reads "not verified".

The sheet path escapes it only by accident: `search_sheet.profile_rows` rounds `Total $/month` to
2 dp before `readback_from` sees it. And the EIS branch of `_quote_lines` overwrites both figures
from `monthly`, so the bug only shows when EIS is incomplete — which is a documented, expected
state ("Search stays on the quote when EIS is incomplete").

**Fix:** carry the genuinely unrounded total on the read-back and compare against that, or round
once and derive the annual from the rounded monthly on both paths.

### N6 — Medium. The org-wide merged workload reports shares that cannot sum to 100.

`search_inputs.regional_workloads.merged` averages each band's regional `pct_hours_mo`, then the
caller hard-codes `"idle_pct_hours_mo": 0.0`. If the regions average 30% peak and 50% non-peak, the
block asserts 0% idle while accounting for 80% of the month. Only the legacy/K360 fallback reads this
block, but it is the one workload structure in the skill that is not internally consistent, and the
regional blocks right beside it compute idle correctly.

**Fix:** `idle = max(0, 100 − peak − nonpeak)`, the same as `proxy_logs.search_workload`.

### N7 — Medium. Region fidelity can score below zero, and its cross-cloud branch is dead.

Two defects in `quote_checks._region_fidelity_row`:

1. A sheet that is both an alias of a different region *and* on another cloud appends **two** entries
   to `bad`, so `round(1.0 - len(bad)/len(written), 3)` can go negative. There is no clamp, and that
   score feeds `confidence()` as a weight-2 term.
2. The `how not in {"exact","alias"}` branch `continue`s **before** the `alias_provider_matches`
   check, so a `provider_default` or `nearest` sheet written to the wrong cloud is reported only as
   "(provider_default)". More fundamentally, I checked every construction site —
   `size_serverless.py` (Observability, Security, Search entries) and
   `plan_sizing._fill_regional_job` (both branches) — and **no estimator entry ever sets
   `provider`**. `_written_regions` reads `entry.get("provider")`, always gets `None`, and
   `alias_provider_matches` returns `True` on an unknown provider. The "written to another cloud"
   case the docstring and the detail text promise to report first cannot fire at all.

**Fix:** clamp the score at 0, move the provider check above the `continue`, and set `provider` on
each estimator entry (it is already in scope at every call site).

### N8 — Low/Medium. The EIS reconciliation gate borrows the sheet-echo GB/day tolerance.

`consolidation_eis._ai_ml_window` reconciles daily EIS ECU, million-tokens and ML-node ECU against
the composite totals with `max(ECHO_TOLERANCE_GB_DAY, |total| * ECHO_TOLERANCE_SHARE)`.
`ECHO_TOLERANCE_GB_DAY` is documented in `constants.py` as "GB/day the echo may differ from the
written bulk… never less than 0.02". Retuning the estimator echo would silently retune a blocking
EIS completeness check on three unrelated units.

**Fix:** give the reconciliation its own named constants.

### N9 — Low/Medium. Four user-visible strings still describe the retired Search telemetry source.

| Where | Text | Reality |
|---|---|---|
| `diag_account.py:662` (report note) | "Search query rates use exact-window Cloud Tracker index telemetry." | Service proxy request logs |
| `consolidation.py:368` and the `search_quote_window_telemetry` detail | "…because Cloud Tracker index telemetry does not cover the exact billed quote window." | Proxy logs, or a failed fetch |
| `search_sheet.py:167`, `es3_estimate.py:260` (on **every** Search estimate) | "QPS and query time are day averages from index telemetry, not peak-second load." | The p95 of per-minute peak QPS and the median hourly p90 latency — near-peak, not a day average |
| `es3_estimate.py:245` | "…docs/s and average document size from Cloud Tracker telemetry" | The diagnostic bundles |

The third is the one that matters: it ships in `assumptions`, reaches the appendix, and now
*understates* the method while being factually wrong.

### N10 — Low. Two degraded-step codes are missing from the documented table.

`diagnostics_unavailable` (`run_consolidation.py:1032`) and `search_quote_window_telemetry`
(`consolidation.py:373`), plus `eis_data_incomplete`, are written into `estimation_limits` and reach
the brief, the chat bullets and the PDF, but calculations.md's "What ran degraded" table does not
list them. `search_quote_window_telemetry` also overlaps `search_proxy_workload_missing` in meaning,
so a total proxy-log failure reaches the reader under one name and a per-region failure under
another.

### N11 — Low. The US region swap is a fixed lookup, not the documented rule.

SKILL.md and calculations.md both state the rule generally: "a US region the page does not list is
quoted in the nearest offered region of the same provider". `serverless_regions.us_alternative`
consults an 11-entry `US_SWAPS` table and nothing else. A US region in neither
`SERVERLESS_REGIONS` nor `US_SWAPS` takes the non-US path silently — stays on ECH, out of the
comparison, reported as "region not offered on Serverless" — with no hint that the swap table, not
the policy, is why.

### N12 — Low. Nothing watches the age of the Serverless region table.

`SERVERLESS_REGIONS_READ = "2026-11-19"` is maintained by hand, and the module docstring asks for a
refresh when the page changes. No preflight row, limit or check surfaces its age. A stale table
moves deployments on and off the quote without comment — and the page itself says more regions are
coming.

### N13 — Low. `cps_addon_monthly` no longer means E73.

`quote_checks.security_readback` folds any residual add-on into `cps_addon_monthly`
(`cps + other`) and moves the sheet's own E73 to `cps_addon_e73`. Blocking behaviour is correct, and
the fold is deliberate. But SKILL.md's gate reads "Security is quoted only when E73 is 0 and
`readback.other_addons_monthly` is 0", so anyone checking "E73" against `cps_addon_monthly` is
reading a different number than the cell. Rename, or state the fold in SKILL.md.

---

## Still open from v6 (re-verified against the current tree)

| ID | Status | Note |
|----|:------:|------|
| M1 | open | `security_readback` computes `other_addons_monthly` only when E74, E73 **and** all three parts parse. A blank E69 skips the gate and Security is quoted. |
| M2 | open | `exact_inputs` returns the org-wide workload when the region key is absent, with no limit. `project_inputs` fails closed; `exact_inputs` does not. A failed-region block *is* caught, but only incidentally, by `ingest_workloads`. |
| M3 | open | `run_esql` ignores `is_partial`/`_clusters`, and `json.load(resp)["rawResponse"]` raises `KeyError`, which `regional_workloads`' `except (ValueError, RuntimeError)` does not catch. It escapes to the broad handler in `_diagnostics_document` and loses **every** region at once. |
| M4 | open | `band()` rounds p90 before `sheet_complexity` re-buckets it: 250.4 ms is "moderate" in `proxy_logs` and "simple" on the sheet; 500.4 ms is "complex" then "moderate" (a QTT of 500 vs 5000). |
| M5 | open | `_bundle_has_members` checks member *presence*. An empty `nodes_stats` gives `collection = 0`, every write phase 0, and 0 GB/day with only the unrated warning. |
| M6 | open | `series_rates` applies `_user_index` in the dated-family branch only. System data streams (`.ds-ilm-history-*`, `.fleet-*`) still add to bulk GB/day and the logs mix, while correctly staying out of store and retention. |
| M7 | open | `quoted_index_bytes` excludes `partial-*` only; fully mounted `restored-*` snapshots count as local store, retention weight and index count. |
| M8 | open | ILM `min_age` on the delete phase is measured from rollover, read here as total retention. Biases the month low. See also N4. |
| M9 | open | Bundles, `--exclude-deployment`, and `ech_scope.by_deployment_mo` are all keyed by deployment **name**. |
| M10 | open | A rejected Observability echo keeps D38/E38/F38 in `estimators.observability.readback`. The **headline is safe** — both the fleet gate in `build_consolidation` and the regional `echo_rejected` branch zero the solution — but the brief shows a monthly next to the rejection. Security nulls it. |
| M15 | open | `room = max(0, 6 - len(head) - len(tail_lines))` still allows four limits where the chat contract specifies three. |
| M16 | open | `if monthly is None or integrity.get("passed") is False or failed or draft` — a **missing** integrity block gives `passed is None`, which is not `False`, so a price prints. |
| Low | open | Null `user_agent` is dropped by `NOT (ua LIKE …)`; `search_region_rows` keys region by deployment name; missing `PROXY_LOGS_*` surfaces as `search_quote_window_telemetry`, not `search_proxy_workload_missing`. |

### Docs still drifting

- `sizing-cells.md:12` says `TEMPLATE_ANCHORS` is in `quote_checks.py`; `:66` says
  `estimator_layout.py`. It is in `k360-org-report/scripts/estimator_layout.py` and re-exported by
  `quote_checks`.
- `calculations.md` ("G12 is the metrics month, rounded up like G11") vs `sizing-cells.md`
  ("The same rounded-up month… the measured metrics age is a record, not this cell") vs the code
  (`observability_fill` writes the metrics' own age unless `--force-months`, which
  `run_consolidation` always passes). All three say something different; the docs should say what
  the orchestrated run does.
- `calculations.md:61` still names Cloud Tracker authoritative for "Search workload telemetry".

---

## Suggested order of work

1. **N1** — wire `fetch_with_budget` + `telemetry_lock` to the proxy-log fetch, or give `_read_span`
   a deadline. Unbounded wall-clock on the critical path, and the fix is already written.
2. **M3 + M2** — catch `KeyError`/`Exception` per region in `regional_workloads`, check `is_partial`,
   and make `exact_inputs` fail closed like `project_inputs`. Three ways for Search to go quietly wrong.
3. **N4 + M8** — the retention reads. Both bias the quote the same direction, and retention is a
   weight-3 confidence driver.
4. **N5, N2, N3** — Search correctness on the paths that are reachable today.
5. **M15, M16, N13, N9** — the contract and wording gaps. Cheap, and they are what a reader sees.
6. **M6, M7, M5, M9** — the measurement layer. Larger, and worth tests of their own.
7. **N7, N6, N8, N10–N12** — hygiene.

Nothing here contradicts the headline methodology: the estimator read-back is the dollar, the gates
hold, and the limits reach the reader. The gap is between how carefully the *quote* is defended and
how loosely the *measurements feeding it* are validated.
