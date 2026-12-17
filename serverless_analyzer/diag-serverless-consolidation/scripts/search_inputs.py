"""Exact Search workload per region: the proxy logs for search and diagnostics for ingest.

A region's Search project is the Search-classified deployments in that region. Their traffic comes
from `proxy_logs.search_workload`, queried for exactly those deployment ids, so the regional rate is
measured. A region with several Search deployments is read as one workload, so a project that holds
only some of them takes its share of that rate by store (`project_inputs`, `search_allocation`); a
project that holds the whole region takes it unscaled. Ingest comes from the diagnostic bundles: bytes/sec is the measured bulk rate, the
average document is local primary store bytes over primary documents, and the active hours are the
whole 730-hour month, because a bundle holds counters and no hour-by-hour pattern.
"""

from __future__ import annotations

import os
import time
from collections import defaultdict
from datetime import datetime

import proxy_logs

ACTIVE_HOURS = proxy_logs.HOURS_PER_MONTH
BYTES_PER_GB = 1e9
SECONDS_PER_DAY = 86400.0
SOURCE = "service-proxy-requests"
# A region whose Search indices are plain (no data stream, write alias or rollover) has no bulk rate in the
# bundles. Its traffic is still measured from the proxy logs, so the region is quoted with ingest at this
# floor (docs/s, effectively nil) and flagged, rather than dropped. The quote then understates ingest.
NO_BULK_DOCS_PER_SEC = 0.01
NO_BULK_SOURCE = "diagnostics_no_bulk_floor"


def search_region_rows(acc: dict) -> dict[str, dict]:
    """Per region: the measured Search deployments, with their ids, store and bulk rate."""
    region_by_name = {
        d.get("name"): d.get("region")
        for d in ((acc.get("cloud") or {}).get("by_deployment") or []) if d.get("region")
    }
    rows: dict[str, dict] = {}
    for dep in (acc.get("solutions") or {}).get("by_deployment") or []:
        if dep.get("platform") == "serverless" or dep.get("ingest_source") == "unsupported_region":
            continue
        if (dep.get("solution") or "search") != "search" or not dep.get("deployment_id"):
            continue
        region = region_by_name.get(dep.get("name")) or "unknown region"
        row = rows.setdefault(region, {
            "names": [], "ids": [], "daily_raw_gb": 0.0, "store_bytes": 0, "docs_count": 0,
            "bulk_counter_bytes": 0, "indexed_docs": 0, "counters_complete": True,
        })
        row["names"].append(dep["name"])
        row["ids"].append(str(dep["deployment_id"]).lower())
        # The same fields for this deployment alone: `--search-per-deployment` reads its own traffic and sizes its
        # own ingest from them.
        row.setdefault("deps", {})[dep["name"]] = {
            "names": [dep["name"]], "ids": [str(dep["deployment_id"]).lower()],
            "daily_raw_gb": float(dep.get("daily_raw_gb") or 0), "store_bytes": int(dep.get("store_bytes") or 0),
            "docs_count": int(dep.get("docs_count") or 0), "bulk_counter_bytes": int(dep.get("bulk_counter_bytes") or 0),
            "indexed_docs": int(dep.get("indexed_docs") or 0),
            "counters_complete": not (float(dep.get("daily_raw_gb") or 0) > 0 and int(dep.get("indexed_docs") or 0) <= 0),
        }
        row["daily_raw_gb"] += float(dep.get("daily_raw_gb") or 0)
        row["store_bytes"] += int(dep.get("store_bytes") or 0)
        row["docs_count"] += int(dep.get("docs_count") or 0)
        row["bulk_counter_bytes"] += int(dep.get("bulk_counter_bytes") or 0)
        row["indexed_docs"] += int(dep.get("indexed_docs") or 0)
        # A deployment that took bulk writes and carries no counters was parsed before they existed. The region's
        # ratio would then be a ratio over only some of its bulk, so the whole region falls back.
        if float(dep.get("daily_raw_gb") or 0) > 0 and int(dep.get("indexed_docs") or 0) <= 0:
            row["counters_complete"] = False
    return rows


def ingest_from_diagnostics(row: dict) -> dict:
    """docs/s, average document bytes and active hours from a region's bundles.

    docs/s is the measured bulk rate over the average document, so the two have to be the same quantity. The
    bulk rate is bulk payload bytes as they arrived. The average document is therefore the same payload over the
    documents it carried: `bulk_counter_bytes` over `indexed_docs`, two lifetime counters of the same indices
    (`avg_doc_basis` `bulk_counter`). Store over documents is a compressed size and is not that quantity: it
    stands in only when a region's bundles carry no counters (`avg_doc_basis` `stored_size`), and the run then
    records `search_docs_rate_from_stored_size`.

    With no measured bulk rate docs/s is the NO_BULK_DOCS_PER_SEC floor with `ingest_unmeasured` set. With neither
    counters nor store and documents there is nothing to size a document from, and that is refused.
    """
    counters = (
        row.get("counters_complete", True)
        and float(row.get("indexed_docs") or 0) > 0
        and float(row.get("bulk_counter_bytes") or 0) > 0
    )
    if counters:
        avg_doc = float(row["bulk_counter_bytes"]) / float(row["indexed_docs"])
    elif row.get("docs_count", 0) > 0 and row.get("store_bytes", 0) > 0:
        avg_doc = row["store_bytes"] / row["docs_count"]
    else:
        raise ValueError("the diagnostics show no documents to size an average document from")
    bytes_per_sec = row["daily_raw_gb"] * BYTES_PER_GB / SECONDS_PER_DAY
    unmeasured = bytes_per_sec <= 0
    docs_per_sec = NO_BULK_DOCS_PER_SEC if unmeasured else bytes_per_sec / avg_doc
    out = {
        "docs_per_sec": docs_per_sec,
        "avg_doc_bytes": round(avg_doc, 1),
        "avg_doc_basis": "bulk_counter" if counters else "stored_size",
        "active_hours_mo": ACTIVE_HOURS,
        "bytes_per_sec": round(docs_per_sec * avg_doc if unmeasured else bytes_per_sec, 1),
        "source": NO_BULK_SOURCE if unmeasured else "diagnostics",
    }
    if unmeasured:
        out["ingest_unmeasured"] = True
    return out


# Non-peak traffic more than this share above peak is reported. Peak is a fixed window, so it is a finding about
# how the workload was labelled, not a price change.
NONPEAK_EXCEEDS_PEAK_SHARE = 0.20


def peak_window_limits(workload: dict | None) -> list[tuple[str, str]]:
    """(region, detail) for each region whose non-peak QPS is more than 20% above its peak QPS.

    Peak is the weekdays 13:00 to 23:00 UTC window (30% of the month's hours) and everything else is non-peak.
    A workload that runs overnight, at weekends or in another time zone is busier outside that window, and then the
    two bands are labelled the wrong way round. The sheet sizes VCU from both figures. This reports it and changes
    no price.
    """
    out = []
    for region, block in sorted(((workload or {}).get("regions") or {}).items()):
        search = (block or {}).get("search") or {}
        peak = (search.get("peak") or {}).get("qps")
        nonpeak = (search.get("nonpeak") or {}).get("qps")
        if not peak or not nonpeak or float(peak) <= 0 or float(nonpeak) <= 0:
            continue
        ratio = float(nonpeak) / float(peak)
        if ratio > 1.0 + NONPEAK_EXCEEDS_PEAK_SHARE:
            out.append((region, (
                f"Search in {region}: non-peak QPS ({float(nonpeak):,.0f}) is {ratio:.1f} times peak QPS ({float(peak):,.0f}). "
                "Peak is the fixed window of weekdays 13:00 to 23:00 UTC, so this workload is busier outside it, "
                "such as overnight, at weekends or in another time zone, and the two bands are labelled the wrong way round. "
                "The Search sheet sizes VCU from both rates; the price is not changed."
            )))
    return out


def approximate_peak_limits(workload: dict | None) -> list[tuple[str, str]]:
    """(where, detail) for each region or deployment read with hours merged from separate deployment groups.

    A span that the gateway kept refusing is read for two groups of deployments and added up (`proxy_logs._merge_groups`).
    Requests are exact. The peak-minute QPS is the sum of the groups' own peaks, which is an upper bound, and the
    p90 and p99 are request-weighted. So the QPS can be overstated and the price with it. It cannot be understated.
    """
    out = []
    for region, block in sorted(((workload or {}).get("regions") or {}).items()):
        places = [(f"Search in {region}", block or {})]
        places += [(f"Search in {region} ({name})", own or {}) for name, own in sorted(((block or {}).get("by_deployment") or {}).items())]
        for where, own in places:
            hours = int(own.get("approximate_hours") or 0)
            if hours > 0:
                out.append((region, (
                    f"{where}: {hours} hour(s) could not be read in one call "
                    "and were read for two groups of deployments and added up. Their peak QPS is the sum of the groups' "
                    "own peaks, an upper bound, so the QPS and the price can be overstated, never understated. "
                    "Rerun, or use fewer proxy days, to read them whole."
                )))
    return out


def ingest_basis_limits(workload: dict | None) -> list[tuple[str, str]]:
    """(region, detail) for each region whose average document is the stored size, not the bulk payload."""
    out = []
    for region, block in sorted(((workload or {}).get("regions") or {}).items()):
        ingest = (block or {}).get("ingest") or {}
        if ingest.get("avg_doc_basis") == "stored_size" and not ingest.get("ingest_unmeasured"):
            out.append((region, (
                f"Search in {region}: its bundles carry no indexing counter, so the average document is the stored size "
                "(compressed, on disk) and not the bulk payload. docs/s divides the uncompressed bulk rate by it, so it is "
                "biased by the index's compression ratio. Bytes per second are unaffected; only what the estimator "
                "prices per document is. Pull fresh bundles to measure it."
            )))
    return out


def _telemetry(status: str, window: dict | None, reason: str | None = None) -> dict:
    window = window or {}
    return {
        "status": status, "source": SOURCE, "reason": reason,
        "telemetry_start": window.get("window_start"), "telemetry_end": window.get("window_end"),
        "telemetry_days": window.get("window_days"),
    }


# Days of one region are read one at a time. The gateway cuts a call off at 120 s, and a heavy region's day
# takes about 97 s alone but failed at 120 s when four ran at once (2 December 2026, eastus2).
PROXY_WORKERS = 1


def regional_workloads(acc: dict, base: str, key: str, *, days: int = proxy_logs.DEFAULT_DAYS,
                       now: datetime | None = None, run=proxy_logs.run_esql, workers: int = PROXY_WORKERS,
                       deadline: float | None = None, region_budget_s: float | None = None,
                       cache_dir=None, use_cache: bool = True, per_deployment: bool = False,
                       deployment_budget_s: float | None = None) -> dict:
    """The workload the estimators read: one exact block per region plus an org-wide sum.

    With `per_deployment`, a region with two or more Search deployments is also read once per deployment, and
    each result is kept under the region's `by_deployment`. The one-project-per-deployment price then takes a
    deployment's own measured traffic (`project_inputs`) instead of its store share of the regional rate. The
    region block is unchanged, so the floor and the regional sheets price as before. A deployment whose own read
    fails is listed under `by_deployment_errors` and keeps the store share. `deployment_budget_s` is the time
    each of those reads may take, as `region_budget_s` is for a region.

    The org-wide block exists for the what-if deployment-count bars, which still split it by store
    share. It adds the regions' recommended QPS, takes the slowest region's query time and the mean hour share.

    `deadline` is a `time.monotonic()` instant for the whole read. With `region_budget_s`, each region also
    gets its own deadline that long from when its read starts, so one slow region cannot spend the budget
    the next ones need. A region still unread when its deadline passes is recorded in `errors` with the
    time-budget reason, and the regions already read are kept. `cache_dir` keeps each finished day (see
    `proxy_logs.search_workload`).
    """
    regions: dict[str, dict] = {}
    errors: dict[str, str] = {}
    for region, row in search_region_rows(acc).items():
        proxy_logs._log(f"region {region}: {len(row['ids'])} deployment(s) {', '.join(row.get('names') or [])}")
        began = time.monotonic()
        own = deadline
        if region_budget_s is not None:
            own = began + region_budget_s if deadline is None else min(deadline, began + region_budget_s)
        try:
            proxy = proxy_logs.search_workload(base, key, row["ids"], days=days, now=now, run=run, workers=workers, deadline=own,
                                               cache_dir=cache_dir, use_cache=use_cache)
            ingest = ingest_from_diagnostics(row)
        except (ValueError, RuntimeError) as exc:
            proxy_logs._log(f"region {region}: UNREAD after {time.monotonic() - began:.1f}s: {str(exc)[:200]}")
            errors[region] = f"{exc} [{time.monotonic() - began:.0f}s spent on this region]" if isinstance(exc, RuntimeError) else str(exc)
            regions[region] = {"quote_window_telemetry": _telemetry("incomplete", None, f"{region}: {exc}")}
            continue
        proxy_logs._log(f"region {region}: read in {time.monotonic() - began:.1f}s")
        regions[region] = {
            "search": proxy["search"], "ingest": ingest, "source": SOURCE, "deployments": row["names"],
            "window_days": proxy["window_days"], "window_start": proxy["window_start"], "window_end": proxy["window_end"],
            "sampled_hours": proxy["sampled_hours"], "cached_days": proxy.get("cached_days", 0),
            "approximate_hours": proxy.get("approximate_hours", 0),
            "quote_window_telemetry": _telemetry("complete", proxy),
        }
        if per_deployment and len(row.get("deps") or {}) >= 2:
            own_blocks, own_errors = _read_each_deployment(
                row, base, key, days=days, now=now, run=run, workers=workers, deadline=deadline,
                budget_s=deployment_budget_s, cache_dir=cache_dir, use_cache=use_cache)
            regions[region]["by_deployment"] = own_blocks
            if own_errors:
                regions[region]["by_deployment_errors"] = own_errors
    good = [b for b in regions.values() if b.get("search")]
    out: dict = {"source": SOURCE, "regions": regions, "errors": errors}
    if not good:
        reason = "; ".join(f"{r}: {e}" for r, e in errors.items()) or "no measured Search deployment has a deployment id"
        out["quote_window_telemetry"] = _telemetry("incomplete", None, reason)
        out["quote_window_fetch_error"] = reason
        return out

    def merged(band: str) -> dict:
        # A region idle in this band adds no QPS or query time, and counts as a 0 hour share.
        every = [b["search"].get(band) or {} for b in good]
        rows = [r for r in every if r.get("qps") is not None]
        share = round(sum(float(r.get("pct_hours_mo") or 0) for r in every) / len(every), 2)
        if not rows:
            return {"qps": None, "complexity_ms": None, "complexity": None, "pct_hours_mo": share}
        slowest = max(float(r.get("complexity_ms") or 0) for r in rows)
        return {
            "qps": round(sum(r["qps"] for r in rows), 4),
            "complexity_ms": slowest,
            "complexity": proxy_logs.complexity_of(slowest),
            "pct_hours_mo": share,
        }

    dps = sum(b["ingest"]["docs_per_sec"] for b in good)
    bps = sum(b["ingest"]["bytes_per_sec"] for b in good)
    first = good[0]
    peak, nonpeak = merged("peak"), merged("nonpeak")
    # What the two bands leave of the month is idle, the same arithmetic as each regional block. Claiming 0 idle
    # while the shares add to 80 made this the one workload block whose figures could not all be true.
    idle = max(0.0, round(100.0 - float(peak["pct_hours_mo"]) - float(nonpeak["pct_hours_mo"]), 2))
    out.update({
        "search": {"peak": peak, "nonpeak": nonpeak, "idle_pct_hours_mo": idle},
        "ingest": {"docs_per_sec": dps, "avg_doc_bytes": round(bps / dps, 1), "active_hours_mo": ACTIVE_HOURS, "source": "diagnostics",
                   "avg_doc_basis": "bulk_counter" if all(b["ingest"].get("avg_doc_basis") == "bulk_counter" for b in good) else "stored_size",
                   **({"ingest_unmeasured": True} if any(b["ingest"].get("ingest_unmeasured") for b in good) else {})},
        "window_days": first["window_days"], "window_start": first["window_start"], "window_end": first["window_end"],
        "quote_window_telemetry": _telemetry("complete", first),
    })
    return out


def _read_each_deployment(row: dict, base: str, key: str, *, days: int, now, run, workers: int,
                          deadline: float | None, budget_s: float | None, cache_dir, use_cache: bool) -> tuple[dict, dict]:
    """(blocks, errors) for each Search deployment of one region, read on its own deployment id."""
    blocks: dict[str, dict] = {}
    errors: dict[str, str] = {}
    for name, dep in row["deps"].items():
        began = time.monotonic()
        own = deadline
        if budget_s is not None:
            own = began + budget_s if deadline is None else min(deadline, began + budget_s)
        try:
            proxy = proxy_logs.search_workload(base, key, dep["ids"], days=days, now=now, run=run, workers=workers, deadline=own,
                                               cache_dir=cache_dir, use_cache=use_cache)
        except (ValueError, RuntimeError) as exc:
            proxy_logs._log(f"deployment {name}: UNREAD after {time.monotonic() - began:.1f}s: {str(exc)[:200]}")
            errors[name] = str(exc)
            continue
        try:
            ingest = ingest_from_diagnostics(dep)
        except ValueError as exc:
            # Its traffic is read but its ingest is not. Taking the region's ingest would price this deployment
            # at the whole region's docs/s, so it is left to the store share like a deployment that failed.
            proxy_logs._log(f"deployment {name}: ingest UNREAD: {str(exc)[:200]}")
            errors[name] = f"ingest could not be read from its diagnostics: {exc}"
            continue
        proxy_logs._log(f"deployment {name}: read in {time.monotonic() - began:.1f}s")
        blocks[name] = {
            "search": proxy["search"], "ingest": ingest, "source": SOURCE,
            "window_days": proxy["window_days"], "window_start": proxy["window_start"], "window_end": proxy["window_end"],
            "sampled_hours": proxy["sampled_hours"], "cached_days": proxy.get("cached_days", 0),
            "approximate_hours": proxy.get("approximate_hours", 0),
            "quote_window_telemetry": _telemetry("complete", proxy),
        }
    return blocks, errors


def settings(env: dict) -> tuple[str, str]:
    """PROXY_LOGS_URL and PROXY_LOGS_API_KEY from .env, or the process environment."""
    merged = {k: env.get(k) or os.environ.get(k) for k in ("PROXY_LOGS_URL", "PROXY_LOGS_API_KEY")}
    return proxy_logs.proxy_settings(merged)


def search_allocation(acc: dict) -> dict | None:
    """How a region's measured Search load is divided across its deployments, or None when nothing is divided.

    The proxy logs are read for a region's Search deployments together, so the regional QPS is measured and the
    split between deployments is not. `project_inputs` gives each deployment's own sheet its share of the
    region's Search store. A region with one Search deployment is exact. The share is the only thing a
    deployment's Search price rests on that was not measured for that deployment. With `--search-per-deployment`
    a deployment's own traffic is read, and its `traffic` is `measured`; `basis` says whether all, some or none were.
    """
    workload_regions = (acc.get("workload") or {}).get("regions")
    if not isinstance(workload_regions, dict):
        return None
    region_by_name = {
        d.get("name"): d.get("region")
        for d in ((acc.get("cloud") or {}).get("by_deployment") or []) if d.get("region")
    }
    by_region: dict[str, list[dict]] = defaultdict(list)
    for dep in (acc.get("solutions") or {}).get("by_deployment") or []:
        if dep.get("platform") == "serverless" or dep.get("ingest_source") == "unsupported_region":
            continue
        if (dep.get("solution") or "search") != "search" or not dep.get("deployment_id"):
            continue
        region = region_by_name.get(dep.get("name")) or "unknown region"
        block = workload_regions.get(region) or {}
        if block.get("search"):
            measured = bool(((block.get("by_deployment") or {}).get(dep.get("name")) or {}).get("search"))
            by_region[region].append({"name": dep.get("name"), "store_bytes": float(dep.get("store_bytes") or 0), "measured": measured})
    regions = {}
    for region, deps in by_region.items():
        total = sum(d["store_bytes"] for d in deps)
        if len(deps) < 2 or total <= 0:
            continue
        regions[region] = {
            "store_gb": round(total / BYTES_PER_GB, 2),
            "deployments": [
                {"name": d["name"], "store_share_pct": round(100 * d["store_bytes"] / total, 1),
                 "traffic": "measured" if d["measured"] else "store_share"}
                for d in sorted(deps, key=lambda d: -d["store_bytes"])
            ],
        }
    if not regions:
        return None
    flags = [d["traffic"] == "measured" for r in regions.values() for d in r["deployments"]]
    # `per_deployment`: every deployment's own traffic was read (--search-per-deployment). `mixed`: some reads failed.
    basis = "per_deployment" if all(flags) else "mixed" if any(flags) else "store_share"
    return {"basis": basis, "regions": regions}


def regional_block(workload: dict | None, region: str) -> dict | None:
    """The exact block for one region, or None when the workload has none (the old org-wide scaling then applies)."""
    return ((workload or {}).get("regions") or {}).get(region)


def exact_inputs(workload: dict | None, region: str, stored_gb: float, org_gb: float) -> tuple[dict, float]:
    """(workload, org store) for one regional Search project.

    With an exact regional block the estimators take it as measured: the org store is set to the project's
    own store, so the share is 1 and nothing is scaled. Without one the org workload and org store go through unchanged.
    """
    block = regional_block(workload, region)
    if block is None:
        if isinstance((workload or {}).get("regions"), dict):
            # A proxy-log workload has a block for every Search region it tried. A region with none is a
            # mismatch (a region string that differs, or a deployment with no id), not a reason to price
            # this project on every region's traffic added together. Fail closed and say why.
            reason = f"Search in {region or 'the project'} has no measured proxy-log workload."
            return {"quote_window_telemetry": {"status": "incomplete", "source": SOURCE, "reason": reason}}, org_gb
        return workload or {}, org_gb
    return block, stored_gb


def project_inputs(workload: dict | None, region: str, stored_gb: float, region_search_gb: float, org_gb: float,
                   names: list[str] | None = None) -> tuple[dict | None, float, str | None]:
    """(workload, store the share is taken against, error) for one packed Search project in a region.

    A project takes its own region's measured workload, scaled by its share of that region's Search store.
    The project that holds the whole region gets exactly the inputs the headline sheet got, so the plan
    floor and the headline price the same thing. A proxy-log workload with no block for the region is an
    error, not the org-wide sum. A workload with no regional blocks at all (the K360 backup) keeps the
    old org-wide share.
    """
    regions = (workload or {}).get("regions")
    block = regional_block(workload, region)
    if block is not None and block.get("search"):
        # A project that is one deployment, with its own traffic read (`--search-per-deployment`), takes that
        # traffic as measured: the store it is shared against is its own, so the sheet scales nothing.
        own = (block.get("by_deployment") or {}).get(names[0]) if names and len(names) == 1 else None
        if own and own.get("search"):
            return {k: v for k, v in {**block, **own}.items() if k not in ("by_deployment", "by_deployment_errors")}, float(stored_gb), None
        return block, float(region_search_gb or stored_gb), None
    if isinstance(regions, dict):
        return None, 0.0, f"Search in {region or 'the project'} has no measured proxy-log workload."
    return workload or {}, org_gb, None
