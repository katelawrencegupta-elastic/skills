#!/usr/bin/env python3
"""Serverless consolidation-savings analysis (runs under the same ECH > 50 % trigger).

Explains *why* moving the ECH footprint onto a few serverless projects saves money.
Every serverless dollar is an estimator read-back (es3-estimator performant for
Search, the sheet for Observability and Security). Every ECH dollar is the K360
billing `cost` field, summed as billed: that field is the ECU total, and 1 ECU is
$1. No ARR ÷ commit rate is applied to it. Deployments, the tail, and
retention / fleet scenarios are ECU, GB, and overhead share — not a second price.
Pure function of `account.json` + `infra.json`; no network.

  python consolidation.py --account-json <key>_account.json --infra-json <key>_infra.json
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from quote_checks import (
    e73_blocks_quote,
    echo_gate,
    ingest_echo,
    money as _money,
    observability_echo_gate,
)

from constants import DAYS_PER_MONTH, EXCLUDED_FROM_ESTIMATE
from diag_inputs import written_month
from consolidation_scope import (
    FIXED_TIERS, O11Y_METER_FACTOR, PRICING_SOURCE, RETENTION_SCENARIOS, TAIL_SHARE_PCT, TOP_N,
    _apply_eis_to_plan, _apply_search_estimator, _apply_sheet_readback, _deployment_bars,
    _deployment_groups, _ladder_walk, _omit_unquoted, _price_slice, _search_power,
    _solution_has_regional_readback, comparison_deployment_names, ech_scope,
    observability_metered_rates, per_cluster_plan,
)
from consolidation_regional import (
    _align_primary_cost_rec, _eis_billed_context, _integrity, _priced_search_names,
    _replicate_by_region, _sync_plan_to_quote, recent_ech_months, recent_ech_months_priced,
)
from consolidation_eis import _apply_search_eis, _search_eis, ml_node_ecu
import search_inputs
from cost_table import cost_by_deployment, one_to_one_estimates
from consolidation_headline import apply_one_to_one, apply_peak_month, apply_window_average, ceiling_basis, headline_facts
from serverless_regions import SERVERLESS_REGIONS_READ, SERVERLESS_REGIONS_URL, region_table_age_days, region_table_is_stale

# consolidation.py is also the façade the runner, the renderers and the tests import from.
# These names are re-exported on purpose, so `__all__` records that decision rather than
# leaving it to whatever a star import happened to drag in.
from consolidation_scope import apply_quote_lookback, billed_series, quote_options, quote_lookback_days, unpriced_reason
from consolidation_regional import _has_workload, regional_quote

__all__ = [
    "build_consolidation", "attach", "apply_quote_lookback", "billed_series",
    "quote_options", "quote_lookback_days", "ech_scope", "comparison_deployment_names",
    "unpriced_reason", "observability_metered_rates", "per_cluster_plan", "regional_quote",
    "recent_ech_months", "recent_ech_months_priced", "ml_node_ecu",
    "_deployment_groups", "_replicate_by_region", "_priced_search_names", "_search_eis",
    "_has_workload", "_integrity", "PRICING_SOURCE",
]

def no_swap_clause(stays: list[dict]) -> str:
    """Name the US regions that stay on ECH only because the swap table has no entry for them.

    The US swap is a lookup (`US_SWAPS`), not a rule that finds the nearest offered region. A US region in neither
    the Serverless regions page nor that table is left on ECH like a non-US one, and without this the reader
    cannot tell a policy decision from a missing table row.
    """
    named = sorted({f"{row.get('provider')} {row.get('region')}" for row in stays if row.get("us_no_swap")})
    if not named:
        return ""
    return (
        f" {', '.join(named)} {'is a US region' if len(named) == 1 else 'are US regions'} with no entry in US_SWAPS "
        "(serverless_regions.py), so no swap was attempted. Add an entry to quote "
        f"{'it' if len(named) == 1 else 'them'} in a nearby offered region of the same provider."
    )


def _ech_composition(acc: dict, infra: dict | None, months: float, ecu_total: float, notes: list[str]) -> tuple[dict, dict]:
    """Where the ECH bill sits by node role, as a month, plus each deployment's tiers.

    Fixed overhead is the roles a serverless project does not bill: master, Kibana,
    coordinating, integrations, enterprise search and APM.
    """
    deps_infra = (infra or {}).get("by_deployment") or []
    fixed = ml = data_tiers = 0.0
    tiers_by_name: dict[str, dict] = {}
    for d in deps_infra:
        t = d.get("tiers") or {}
        tiers_by_name[d["name"]] = d
        fixed += sum(v for k, v in t.items() if k in FIXED_TIERS)
        ml += float(t.get("ml") or 0)
        data_tiers += sum(v for k, v in t.items() if str(k).startswith("data"))
    non_cap = float((acc.get("cloud") or {}).get("non_capacity_ecu") or 0)
    if not deps_infra:
        notes.append("infra.json missing — ECH composition (fixed overhead / ML / data tiers) unavailable")
    return {
        "data_tiers_mo": round(data_tiers / months, 2),
        "fixed_overhead_mo": round(fixed / months, 2),
        "ml_nodes_mo": round(ml / months, 2),
        "non_capacity_mo": round(non_cap / months, 2),
        "fixed_overhead_pct": round(100 * fixed / ecu_total, 1) if ecu_total else None,
        "ml_pct": round(100 * ml / ecu_total, 1) if ecu_total else None,
        "non_capacity_pct": round(100 * non_cap / ecu_total, 1) if ecu_total else None,
    }, tiers_by_name


def _tail_and_buckets(per: list[dict], ecu_total: float, stored_gb: float, months: float) -> tuple[dict, list[dict], list[dict]]:
    """The long tail, the fixed-overhead share by size bucket, and the worst offenders.

    A pure function of the per-deployment rows: the tail is every deployment under
    `TAIL_SHARE_PCT` of lookback ECU, and the buckets split the same rows by size.
    """
    thr = ecu_total * TAIL_SHARE_PCT / 100
    tail = [r for r in per if r["ech_ecu_lookback"] < thr]
    tail_gb = sum(r["stored_gb"] for r in tail)
    tail_ecu_mo = sum(r["ech_ecu_mo"] for r in tail)
    tail_block = {
        "n": len(tail),
        "stored_gb": round(tail_gb, 1),
        "ech_ecu_mo": round(tail_ecu_mo, 2),
        "ech_share_pct": round(100 * sum(r["ech_ecu_lookback"] for r in tail) / ecu_total, 1) if ecu_total else None,
        "fixed_overhead_ecu_mo": round(sum(r["fixed_overhead_ecu_mo"] or 0 for r in tail), 2),
        "ech_consolidation_saving_mo": round(0.25 * tail_ecu_mo, 2),
        "data_share_pct": round(100 * tail_gb / stored_gb, 1) if stored_gb else None,
        "note": "ECH consolidation assumes 25 % overhead removal (cost-rec rule). The tail is not given its own serverless price.",
    }

    # Edges in order, with the tail threshold inserted wherever it falls. A fixed list put the
    # threshold between 5k and 50k, so on an org whose 1% line sits under 5k the last two
    # buckets overlapped the first two and counted the same deployments twice.
    edges = sorted({0.0, 1_000.0, 5_000.0, 50_000.0, float(thr)})
    buckets_def = []
    for lo, hi in zip(edges, edges[1:] + [float("inf")]):
        if hi <= lo:
            continue
        if hi == float("inf"):
            label = f"> {lo / 1000:,.0f}k"
        elif hi < 1_000:
            label = f"< {hi:,.0f} ECU"
        else:
            label = f"{lo / 1000:,.1f}k – {hi / 1000:,.1f}k".replace(".0k", "k")
        if abs(hi - thr) < 1e-9:
            label += f" (< {TAIL_SHARE_PCT:g} %)"
        buckets_def.append((lo, hi, label))
    buckets = []
    for lo, hi, label in buckets_def:
        if hi <= lo:
            continue
        b = [r for r in per if lo <= r["ech_ecu_lookback"] < hi]
        if not b:
            continue
        ecu_b = sum(r["ech_ecu_lookback"] for r in b)
        fx_b = sum((r["fixed_overhead_ecu_mo"] or 0) for r in b) * months
        buckets.append({"bucket": label, "deployments": len(b), "ecu_lookback": round(ecu_b, 2), "fixed_overhead_pct": round(100 * fx_b / ecu_b, 1) if ecu_b else None})
    highest_overhead = sorted([r for r in per if r["fixed_overhead_ecu_mo"] and r["ech_ecu_mo"] > 0], key=lambda r: -(r["fixed_overhead_ecu_mo"] / r["ech_ecu_mo"]))[:5]
    return tail_block, buckets, highest_overhead


def _callouts(per: list[dict], fragmentation: dict, tail_block: dict, composition: dict,
              ecu: dict, sz: dict) -> list[dict]:
    """The three page-1 callouts: the largest deployment, fixed overhead, and the tail."""
    e = ecu
    callouts: list[dict] = []
    if per:
        top = per[0]
        oh = f"{top['overhead_pct']}% fixed overhead" if top.get("overhead_pct") is not None else "fixed overhead not available"
        gb_bit = f"{top['stored_gb']:,.0f} GB" if top["gb_known"] else (f"its size now reports under {top['size_now_on']}" if top.get("size_now_on") else "no current size")
        callouts.append({"tone": "info", "title": f"Largest deployment: {top['name']}", "detail": f"{top['ech_ecu_mo']:,.0f} ECU/mo, {gb_bit}, {oh}. The headline prices each deployment as its own project. The floor consolidates them to one project per solution in each region."})
    active_fixed = fragmentation.get("fixed_overhead_ecu_mo") or 0
    if active_fixed:
        quote_days = int(e["quote_lookback_days"]) if e.get("quote_lookback_days") else None
        pace = f" on the last {quote_days} billed days" if quote_days else ""
        inactive_n = (sz.get("diagnostics") or {}).get("inactive_excluded") or 0
        year_fixed = composition.get("fixed_overhead_mo")
        year_bit = ""
        if year_fixed and abs(float(year_fixed) - float(active_fixed)) > 1:
            year_bit = f" The full lookback is {float(year_fixed):,.0f} ECU/mo, {composition.get('fixed_overhead_pct')}% of that year."
            if inactive_n:
                word = "deployment" if int(inactive_n) == 1 else "deployments"
                year_bit = year_bit[:-1] + f", including {int(inactive_n)} {word} with no bill in the quote window."
        callouts.append({
            "tone": "success",
            "title": f"Fixed overhead is {active_fixed:,.0f} ECU/mo",
            "detail": (
                f"{fragmentation.get('fixed_overhead_pct')}% of the active deployments' ECU{pace}. "
                f"That is Fixed ECU/mo added across all {fragmentation.get('n_deployments')} active deployments. "
                "These are master, Kibana, coordinating, integrations, enterprise search, and APM. "
                "A serverless project does not bill those roles."
                + year_bit
            ),
        })
    if tail_block["n"] >= 8:
        callouts.append({
            "tone": "info",
            "title": f"{tail_block['n']} small deployments bill {tail_block['ech_ecu_mo']:,.0f} ECU/mo",
            "detail": (
                f"That is {tail_block['ech_share_pct']}% of ECU and {tail_block.get('data_share_pct')}% of stored data. "
                "It is their whole bill, not the fixed-overhead figure. "
                f"Fixed overhead on these {tail_block['n']} is {tail_block['fixed_overhead_ecu_mo']:,.0f} ECU/mo. "
                f"Merging them, if a quarter of their bill goes away, recovers about {tail_block['ech_consolidation_saving_mo']:,.0f} ECU/mo."
            ),
        })

    return callouts


def _quote_lines(by_solution: dict, sz: dict) -> list[dict]:
    """One line per priced solution, or per region when a solution is sized per region.

    A Search line's monthly carries EIS, so its annual figures carry it too.
    """
    quotes = []
    for sol in ("search", "observability", "security"):
        blk = by_solution.get(sol) or {}
        if "quotable" not in str(blk.get("pricing") or ""):
            continue
        est = (sz.get("estimators") or {}).get(sol) or {}
        rb = est.get("readback") or {}
        label = "Search Serverless, performant" if sol == "search" else f"{sol.title()} Serverless"
        regions = blk.get("by_region") or []
        if regions:
            for r in regions:
                monthly = r.get("monthly")
                if r.get("annual_year1") is not None:
                    annual = r.get("annual_year1")
                    steady = r.get("annual_steady_state")
                elif monthly is not None:
                    annual = round(float(monthly) * 12, 2)
                    steady = annual
                else:
                    annual = None
                    steady = None
                quotes.append({
                    "solution": sol,
                    "region": r.get("region"),
                    "source": f"{label}, {r.get('region')}",
                    "monthly": monthly,
                    "monthly_unrounded": r.get("monthly_unrounded") if r.get("monthly_unrounded") is not None else r.get("own_monthly"),
                    "annual_year1": annual,
                    "annual_steady_state": steady,
                    "retention_months": r.get("retention_months") if r.get("retention_months") is not None else blk.get("retention_months"),
                    "url": r.get("url") or est.get("url"),
                })
        else:
            quotes.append({
                "solution": sol,
                "source": label,
                "monthly": blk.get("total_mo"),
                "monthly_unrounded": _money(rb.get("monthly_steady_state")),
                "annual_year1": _money(rb.get("annual_year1")),
                "annual_steady_state": _money(rb.get("annual_steady_state")),
                "retention_months": blk.get("retention_months"),
                "url": est.get("url"),
            })
    # A Search line's monthly carries EIS. Its annual figures have to carry it too.
    if (by_solution.get("search") or {}).get("eis_with_support_mo"):
        for line in quotes:
            if line["solution"] == "search" and line.get("monthly") is not None:
                line["monthly_unrounded"] = float(line["monthly"])
                line["annual_year1"] = line["annual_steady_state"] = round(float(line["monthly"]) * 12, 2)
    return quotes


def note_excluded_charges(sz: dict, *, priced: bool) -> bool:
    """Record `charges_not_in_estimate` on a priced quote, once. True when it was added.

    The ECH figure is the K360 cost field, which carries data transfer. The serverless estimate prices none of
    what `EXCLUDED_FROM_ESTIMATE` names, so those ECH charges are compared against no serverless price.
    """
    if not priced:
        return False
    limits = sz.setdefault("diagnostics", {}).setdefault("estimation_limits", [])
    if any(row.get("code") == "charges_not_in_estimate" for row in limits):
        return False
    limits.append({
        "code": "charges_not_in_estimate",
        "detail": (
            f"The serverless estimate does not price {', '.join(EXCLUDED_FROM_ESTIMATE)}. The ECH figure is the K360 cost "
            "field, which carries data transfer, so those ECH charges are compared against no serverless price. That leans "
            "toward serverless looking cheaper. It is small for most fleets and can be large for a data-heavy one."
        ),
        "severity": "medium",
    })
    return True


def _sensitivity(acc: dict, sz: dict, by_solution: dict, dom: dict, dominant: str, con: dict,
                 ecu: dict, stored_gb: float, ech_mo: float, ech_window_mo: float,
                 svls_total_mo: float, ech_comparison_available: bool, fixed_mo: float = 0.0,
                 basis: str | None = None) -> tuple[list[dict], list[dict]]:
    """Volume sensitivities. The estimator is not re-run: these rows scale one measurement.

    `svls_total_mo` is the serverless dollar the cover prints (with the ML capacity), so the scale-1.0 row is
    the headline. `basis` says which headline that is, `1to1` or `floor`, and is written on every fleet row.
    """
    e = ecu
    # ---- sensitivity: volume only. The quote is not re-run.
    dom_gb = float(dom.get("stored_gb") or 0)
    used_ret = float((con.get(dominant) or {}).get("retention_months") or 3.0)
    retention_rows = []
    for r in RETENTION_SCENARIOS:
        raw = (dom_gb / (float(r) * DAYS_PER_MONTH)) if dom_gb > 0 else None
        retention_rows.append({
            "retention_months": r,
            "used": abs(r - used_ret) < 1e-9,
            "raw_gb_day": round(raw, 2) if raw is not None else None,
            "stored_gb": round(dom_gb, 1),
        })

    fleet_rows = []
    quote_days = e.get("quote_lookback_days")
    if quote_days:
        scen = [(f"{int(quote_days)}-day lookback (estimator basis)", 1.0)]
    else:
        scen = [("Lookback-average fleet (estimator basis)", 1.0)]
    # Historical billing-pace sensitivities belong to the measured diagnostic quote only.
    # They do not describe or scale the assumption-based K360 stored-GB scenario.
    if sz.get("ingest_source") == "diagnostics":
        low = e.get("monthly_low") or {}
        if low.get("ecu") and ech_window_mo:
            scen.append(("ECH billing pace applied to the estimate (illustrative)", float(low["ecu"]) / ech_window_mo))
        complete = e.get("monthly_avg_complete_months")
        if quote_days and complete and ech_window_mo and abs(float(complete) - ech_window_mo) > 1:
            scen.append(("ECH billing pace applied to the estimate (illustrative)", float(complete) / ech_window_mo))
        elif not quote_days and e.get("last_30d_daily_avg") and ech_window_mo:
            scen.append(("Last 30 days run-rate", float(e["last_30d_daily_avg"]) * DAYS_PER_MONTH / ech_window_mo))
    eis_full = float((by_solution.get("search") or {}).get("eis_with_support_mo") or 0) + float(fixed_mo or 0)
    eis_usage = float((by_solution.get("search") or {}).get("eis_mo") or 0)
    for label, k in scen:
        base = (svls_total_mo - eis_full) if svls_total_mo else 0.0
        svl_k = round(base * k + eis_full, 2) if svls_total_mo else None
        fleet_rows.append({
            "scenario": label,
            "scale": round(k, 3),
            "stored_gb": round(stored_gb * k, 1),
            "ech_ecu_mo": round(ech_mo * k, 2) if ech_comparison_available else None,
            "serverless_mo": svl_k,
            "eis_mo": round(eis_usage, 2) if eis_usage else None,
            "save_vs_list_mo": round(ech_mo * k - svl_k, 2) if svl_k is not None and ech_comparison_available else None,
            "note": "Bulk was measured once. This row only scales that measurement." if "illustrative" in label else None,
            "basis": basis,
        })

    return retention_rows, fleet_rows


def build_consolidation(acc: dict, infra: dict | None) -> dict:
    sz = acc.get("sizing") or {}
    e = acc.get("ecu") or {}
    lookback_days = float(e.get("lookback_days") or 365)
    months = max(lookback_days / DAYS_PER_MONTH, 1.0)
    ecu_total = float(e.get("total_lookback") or 0)
    usage = float(e.get("quote_usage_factor") or 1.0)
    if e.get("quote_monthly_ecu"):
        ech_mo = float(e["quote_monthly_ecu"])
    else:
        ech_mo = float(e.get("monthly_avg_complete_months") or e.get("monthly_avg_all") or (ecu_total / months))
    stored_gb = float((acc.get("storage") or {}).get("data_stored_gb") or 0)
    con = sz.get("consolidated") or {}
    workload = acc.get("workload") or {}
    notes: list[str] = []
    asked = e.get("quote_lookback_requested")
    if asked and not e.get("quote_lookback_days"):
        notes.append(
            f"A {int(asked)}-day quote window was asked for, and this account has no daily billing series. "
            f"ECH is the complete-month average, {ech_mo:,.2f} ECU/mo, and the comparison is the whole org."
        )
    elif asked and int(asked) > int(e["quote_lookback_days"]):
        notes.append(
            f"A {int(asked)}-day quote window was asked for. The org has {int(e['quote_lookback_days'])} billed days in the fetch, so those were used."
        )
    if e.get("quote_lookback_days"):
        notes.append(
            f"Quote lookback is {int(e['quote_lookback_days'])} days. "
            f"ECH is that daily average × 30.416, {ech_mo:,.2f} ECU/mo. "
            + (
                "Ingest written to the estimators is the diagnostic bulk as measured. The billing window does not scale it."
                if float(e.get("quote_ingest_factor") if e.get("quote_ingest_factor") is not None else usage) == 1.0
                else f"Ingest written to the estimators is stored-GB ingest × {usage:.3f}, that pace divided by the complete-month pace."
            )
        )

    composition, tiers_by_name = _ech_composition(acc, infra, months, ecu_total, notes)

    # ---- serverless: one project per solution (what the estimators price)
    by_solution: dict[str, dict] = {}
    svls_total_mo = 0.0
    for sol in ("observability", "security", "search"):
        blk = con.get(sol) or {}
        gb = float(blk.get("stored_gb") or 0)
        written_bulk = float(blk.get("daily_raw_gb") or 0)
        ret = float(blk.get("retention_months") or 3.0)
        p = _price_slice(sol, gb, ret, workload)
        p.update({"stored_gb": round(gb, 1), "deployments": blk.get("deployments"), "sized_deployments": blk.get("sized_deployments"), "ech_ecu_mo": blk.get("ecu_monthly_avg")})
        if sz.get("ingest_source") == "diagnostics":
            p["daily_raw_gb"] = round(written_bulk, 3)
        by_solution[sol] = p
    quoted = _apply_search_estimator(by_solution, sz)
    search_telemetry = (workload.get("quote_window_telemetry") or {})
    # A fleet sheet can be absent when each region has its own notebook. Those read-backs are the quote.
    if search_telemetry.get("status") == "complete" and not quoted and not _solution_has_regional_readback(sz, "search"):
        search = by_solution.get("search") or {}
        if float(search.get("stored_gb") or 0) or float(search.get("total_mo") or 0):
            search["pricing"] = "rejected — the performant read-back is missing"
            search["total_mo"] = 0.0
            search["total_yr"] = 0.0
            notes.append(
                "Search was not quoted because the performant read-back is missing. The on-demand ladder is not the quote."
            )
    if search_telemetry.get("status") != "complete":
        search = by_solution.get("search") or {}
        search["pricing"] = "rejected — exact quote-window Search telemetry is unavailable"
        search["total_mo"] = 0.0
        search["total_yr"] = 0.0
        search["by_region"] = []
        notes.append(
            "Search was not quoted because its workload could not be read from the service proxy request logs"
            + (f" ({search_telemetry['reason']})" if search_telemetry.get("reason") else "")
            + ". Rerun once the proxy logs are reachable."
        )
        limits = sz.setdefault("diagnostics", {}).setdefault("estimation_limits", [])
        if not any(row.get("code") == "search_quote_window_telemetry" for row in limits):
            limits.append({
                "code": "search_quote_window_telemetry",
                "detail": (search_telemetry.get("reason") or "the Search workload could not be read from the service proxy request logs")
                + " Search has no price, so the serverless total leaves it out. Rerun the quote.",
                "severity": "high",
            })
    for sol in ("observability", "security"):
        est = ((sz.get("estimators") or {}).get(sol) or {})
        blk = by_solution[sol]
        readback = est.get("readback") or {}
        if sol == "observability" and readback and not est.get("readback_rejected"):
            gate = est.get("echo_gate") or est.get("g28_gate") or est.get("g26_gate")
            metered = readback.get("ingest_basis") == "metered" or (
                sz.get("ingest_source") == "diagnostics" and (
                    readback.get("metered_ex_metrics_gb_day") is not None or readback.get("metered_metrics_gb_day") is not None
                )
            )
            if metered and "written_logs_traces" not in (gate or {}):
                gate = observability_echo_gate((sz.get("consolidated") or {}).get("observability") or blk, readback)
            elif not gate:
                gate = echo_gate(float(blk.get("daily_raw_gb") or 0), ingest_echo(readback))
            if not gate.get("accepted"):
                blk["pricing"] = "rejected — the sheet echo differs from the written bulk"
                if gate.get("written_logs_traces") is not None:
                    notes.append(
                        f"Observability logs and traces echo {gate.get('sheet_logs_traces')} GB/day against {gate.get('written_logs_traces')} written, "
                        f"and metrics echo {gate.get('sheet_metrics')} against {gate.get('written_metrics')}. D38 was not quoted."
                    )
                else:
                    notes.append(
                        f"Observability sheet echo is {gate.get('sheet_gb_day')} GB/day against {gate.get('written_bulk')} GB/day written. D38 was not quoted."
                    )
                continue
        if sol == "security" and readback and e73_blocks_quote(readback.get("cps_addon_monthly")):
            addon = _money(readback.get("cps_addon_monthly"))
            if addon is None and readback.get("addon_note"):
                blk["pricing"] = "rejected — the add-on lines could not be checked"
                notes.append(str(readback["addon_note"]) + " E74 was not quoted.")
            elif addon is None:
                blk["pricing"] = "rejected — E73 was blank"
                notes.append("Security E73 was blank or could not be read. E74 was not quoted.")
            else:
                blk["pricing"] = "rejected — E73 add-on is not zero"
                notes.append(
                    str(readback.get("addon_note")) + " E74 was not quoted."
                    if readback.get("addon_note") else
                    f"Security month-12 total includes {addon} from template cross-project search (sheet E73). E74 was not quoted."
                )
            continue
        if est.get("readback_rejected"):
            blk["pricing"] = "rejected — " + str(est.get("readback_rejected"))
            notes.append(f"{sol.title()} read-back was not quoted: {est.get('readback_rejected')}")
            continue
        quoted = _apply_sheet_readback(by_solution, sz, sol) or quoted
    for sol, blk in by_solution.items():
        if _solution_has_regional_readback(sz, sol):
            continue
        _omit_unquoted(blk, notes, sol)
    svls_total_mo = sum(float(p.get("total_mo") or 0) for p in by_solution.values())
    region_groups = _deployment_groups(acc, infra, months)
    for group in region_groups:
        if not group.get("mix_error"):
            continue
        names = ", ".join(str(name) for name in (group.get("deployments") or []))
        notes.append(
            f"Observability {group.get('region')} ({names}) was not quoted: {group['mix_error']}."
        )
    regional_quoted = _replicate_by_region(acc, by_solution, region_groups, notes)
    quoted = regional_quoted or quoted
    # Scope is independent of EIS dollars and provides the exact set of Search
    # deployments represented in the quote. Existing Serverless projects are
    # never part of the proposed migration line.
    scope = ech_scope(acc, by_solution)
    _apply_search_eis(
        acc,
        by_solution,
        months,
        notes,
        usage_factor=usage,
        eligible_names=_priced_search_names(acc, by_solution, scope),
    )
    search_eis = by_solution.get("search") or {}
    coverage = sz.get("diagnostics") or {}
    if (search_eis.get("eis_data_status") or {}).get("status") == "incomplete":
        limits = sz.setdefault("diagnostics", {}).setdefault("estimation_limits", [])
        if not any(row.get("code") == "eis_data_incomplete" for row in limits):
            limits.append({
                "code": "eis_data_incomplete",
                "detail": (search_eis.get("eis_data_status") or {}).get("reason") or "filtered EIS billing totals could not be verified; no EIS amount was added",
                "severity": "high",
            })
        if "quotable" in str(search_eis.get("pricing") or ""):
            notes.append("Search is quoted without EIS.")
            context = _eis_billed_context(acc, months)
            if context is not None:
                notes.append(f"Inference billed on ECH, not priced on serverless: ${context:,.2f}/mo.")
    svls_total_mo = sum(float(p.get("total_mo") or 0) for p in by_solution.values())
    quoted = any("quotable" in str(p.get("pricing") or "") for p in by_solution.values()) and svls_total_mo > 0
    # `scope` is still the one built above: the EIS pass adds dollars to the Search block and
    # never changes a solution's `pricing`, which is all `unpriced_reason` reads.
    # Region groups were summed from the fetched year. Everything else on the page is the
    # quote window, so put them on the same basis once the per-deployment window is known,
    # and record which basis each group used.
    window_mo = (scope or {}).get("by_deployment_mo") or {}
    for group in region_groups:
        names = group.get("deployments") or []
        if (scope or {}).get("status") == "complete" and names and all(n in window_mo for n in names):
            group["ech_ecu_mo"] = round(sum(float(window_mo[n] or 0) for n in names), 2)
            group["ech_basis"] = "quote_window"
        else:
            group["ech_basis"] = "lookback_average"
    # The sync first: it takes the groups of a region or solution the headline did not quote off the plan. EIS is
    # then spread over the Search groups that remain, so no EIS dollar lands on a group the sync is about to drop.
    _sync_plan_to_quote(acc, by_solution)
    _apply_eis_to_plan(acc, float((by_solution.get("search") or {}).get("eis_with_support_mo") or 0))
    priced_months = recent_ech_months_priced(acc, by_solution)
    if isinstance(coverage, dict) and sz.get("ingest_source") == "diagnostics":
        deps = [
            dep for dep in (acc.get("solutions") or {}).get("by_deployment") or []
            if isinstance(dep, dict) and dep.get("platform") != "serverless"
        ]
        if coverage.get("retention_policy_bulk_gb_day") is None and any(dep.get("retention_basis") for dep in deps):
            coverage["retention_policy_bulk_gb_day"] = round(sum(
                float(dep.get("daily_raw_gb") or 0) for dep in deps if dep.get("retention_basis") == "policy"
            ), 3)
        for key in ("bulk_short_window_gb_day", "bulk_restart_gb_day"):
            if coverage.get(key) is None and any(dep.get(key) is not None for dep in deps):
                coverage[key] = round(sum(float(dep.get(key) or 0) for dep in deps), 3)
    # The window month for the whole org, before the comparison scope narrows it.
    ech_window_mo = ech_mo
    ech_comparison_available = True
    if scope and scope.get("status") == "unavailable":
        ech_comparison_available = False
        kept = (
            f" The serverless estimate stays the estimator read-back, ${svls_total_mo:,.2f}/mo."
            if quoted else
            " No estimator read-back was returned."
        )
        notes.append(
            "ECH deployment scope could not be measured from complete, reconciled daily Cloud Tracker billing. "
            f"The deployment-scoped ECH comparison is unavailable: {scope.get('reason') or 'daily deployment billing is unavailable'}."
            + kept
        )
    elif scope:
        ech_mo = float(scope["in_comparison_mo"])
        not_priced = [row for row in scope["unpriced"] if not row.get("stays_on_ech")]
        names = ", ".join(f"{row['name']} ({row['reason']})" for row in not_priced[:6])
        more = "" if len(not_priced) <= 6 else f", and {len(not_priced) - 6} more"
        if scope["scope"] == "priced":
            lead = (
                f"ECH in the comparison is ${ech_mo:,.0f}/mo: the {scope['priced_deployments']} deployments that got a serverless price. "
                f"The window as billed is ${scope['window_mo']:,.0f}/mo."
            )
            left = []
            if scope["unpriced_deployments"]:
                left.append(f"{scope['unpriced_deployments']} deployments with no serverless price, ${scope['unpriced_mo']:,.0f}/mo ({names}{more})")
            if scope["serverless_mo"] > 0:
                left.append(f"existing serverless projects, ${scope['serverless_mo']:,.0f}/mo")
            if scope["other_mo"] > 0:
                left.append(f"lines with no deployment on the roster, ${scope['other_mo']:,.0f}/mo")
            notes.append(lead + (" Not compared: " + "; ".join(left) + "." if left else ""))
        else:
            lead = f"ECH in the comparison is ${ech_mo:,.0f}/mo, the whole billing window"
            lead += "." if scope["keep_serverless_spend"] or scope["serverless_mo"] <= 0 else f" less ${scope['serverless_mo']:,.0f}/mo of existing serverless projects."
            if scope["unpriced_deployments"]:
                lead += (
                    f" That still includes {scope['unpriced_deployments']} deployments with no serverless price, "
                    f"${scope['unpriced_mo']:,.0f}/mo ({names}{more}), so the saving is overstated by their bill."
                )
            notes.append(lead)
    # Workloads in a region Elastic Cloud Serverless is not offered in stay on ECH. They are not quoted,
    # not compared, and the quote says why. The region list is the Serverless regions page.
    stay_rows = [
        d for d in (acc.get("solutions") or {}).get("by_deployment") or []
        if isinstance(d, dict) and d.get("ingest_source") == "unsupported_region"
    ]
    region_support = {
        "source": SERVERLESS_REGIONS_URL,
        "source_read": SERVERLESS_REGIONS_READ,
        "stays_on_ech": [],
        "stays_on_ech_mo": None,
        "swapped": [],
        "swapped_ech_mo": None,
    }
    swap_rows = [
        d for d in (acc.get("solutions") or {}).get("by_deployment") or []
        if isinstance(d, dict) and d.get("region_swap") and d.get("platform") != "serverless"
    ]
    if swap_rows:
        month_by_name = (scope or {}).get("by_deployment_mo") or {}
        swapped = []
        for d in swap_rows:
            mo = month_by_name.get(d["name"])
            if mo is None:
                mo = d.get("ecu_monthly_avg")
            swapped.append({
                "name": d["name"], "solution": d.get("solution"), "provider": d["region_swap"]["provider"],
                "from": d["region_swap"]["from"], "to": d["region_swap"]["to"],
                "ech_mo": round(float(mo), 2) if mo is not None else None,
            })
        swapped.sort(key=lambda row: -(row["ech_mo"] or 0))
        known = [row["ech_mo"] for row in swapped if row["ech_mo"] is not None]
        region_support["swapped"] = swapped
        region_support["swapped_ech_mo"] = round(sum(known), 2) if known else None
        pairs = sorted({f"{row['provider']} {row['from']} to {row['to']}" for row in swapped})
        cost = f" Their ECH bill is ${region_support['swapped_ech_mo']:,.0f}/mo." if region_support["swapped_ech_mo"] is not None else ""
        listed = ", ".join(f"{row['name']} ({row['from']} to {row['to']}" + (f", ${row['ech_mo']:,.0f}/mo" if row["ech_mo"] is not None else "") + ")" for row in swapped[:6])
        notes.append(
            f"REGION CHANGE ASSUMED: {len(swapped)} US ECH {'deployment is' if len(swapped) == 1 else 'deployments are'} in "
            f"{'a region' if len(pairs) == 1 else 'regions'} Elastic Cloud Serverless is not offered in, so "
            f"{'it is' if len(swapped) == 1 else 'they are'} quoted in the nearest offered region of the same provider ({'; '.join(pairs)}). "
            f"The US has no data-residency constraint, and the same provider keeps a marketplace purchase valid.{cost} "
            f"{listed}{'' if len(swapped) <= 6 else f', and {len(swapped) - 6} more'}. "
            "This needs a region migration: a serverless project cannot change region after it is created, and the move brings latency, "
            "data-transfer and cutover work that the estimate does not price."
        )
        limits = sz.setdefault("diagnostics", {}).setdefault("estimation_limits", [])
        if not any(row.get("code") == "region_swapped" for row in limits):
            limits.append({
                "code": "region_swapped",
                "detail": (
                    f"{len(swapped)} US ECH deployment(s) are quoted in a different region of the same provider "
                    f"({'; '.join(pairs)}) because Serverless is not offered in their own."
                    + (f" Their ECH bill is ${region_support['swapped_ech_mo']:,.0f}/mo." if region_support["swapped_ech_mo"] is not None else "")
                ),
                "severity": "medium",
            })
    if stay_rows:
        month_by_name = (scope or {}).get("by_deployment_mo") or {}
        stays = []
        for d in stay_rows:
            where = d.get("unsupported_region") or {}
            mo = month_by_name.get(d["name"])
            if mo is None:
                mo = d.get("ecu_monthly_avg")
            stays.append({
                "name": d["name"], "solution": d.get("solution"), "provider": where.get("provider"),
                "region": where.get("region"), "ech_mo": round(float(mo), 2) if mo is not None else None,
                "us_no_swap": bool(where.get("us_no_swap")),
            })
        stays.sort(key=lambda row: -(row["ech_mo"] or 0))
        known = [row["ech_mo"] for row in stays if row["ech_mo"] is not None]
        region_support["stays_on_ech"] = stays
        region_support["stays_on_ech_mo"] = round(sum(known), 2) if known else None
        regions = sorted({f"{row['provider']} {row['region']}" for row in stays})
        cost = f" Their ECH bill is ${region_support['stays_on_ech_mo']:,.0f}/mo." if region_support["stays_on_ech_mo"] is not None else ""
        listed = ", ".join(f"{row['name']} ({row['region']}" + (f", ${row['ech_mo']:,.0f}/mo" if row["ech_mo"] is not None else "") + ")" for row in stays[:6])
        notes.append(
            f"{len(stays)} ECH {'deployment runs' if len(stays) == 1 else 'deployments run'} in "
            f"{'a region' if len(regions) == 1 else 'regions'} Elastic Cloud Serverless is not offered in "
            f"({', '.join(regions)}), so no serverless price is quoted for {'it' if len(stays) == 1 else 'them'}. "
            f"{'That workload continues' if len(stays) == 1 else 'Those workloads continue'} on ECH and "
            f"{'is' if len(stays) == 1 else 'are'} not in the comparison.{cost} "
            f"{listed}{'' if len(stays) <= 6 else f', and {len(stays) - 6} more'}. "
            f"Supported regions are those on the Serverless regions page ({SERVERLESS_REGIONS_URL}), read {SERVERLESS_REGIONS_READ}."
            + no_swap_clause(stays)
        )
        limits = sz.setdefault("diagnostics", {}).setdefault("estimation_limits", [])
        if not any(row.get("code") == "region_not_on_serverless" for row in limits):
            limits.append({
                "code": "region_not_on_serverless",
                "detail": (
                    f"{len(stays)} ECH deployment(s) in {', '.join(regions)} stay on ECH: Elastic Cloud Serverless is not offered in "
                    f"{'that region' if len(regions) == 1 else 'those regions'}."
                    + (f" Their ECH bill is ${region_support['stays_on_ech_mo']:,.0f}/mo and is not in the comparison." if region_support["stays_on_ech_mo"] is not None else "")
                    + no_swap_clause(stays)
                ),
                "severity": "medium",
            })
    # The table behind those two decisions is read by hand. It matters only when it moved or kept a deployment:
    # a region added to the page since would change that answer, and nothing else in the quote notices.
    run_date = (acc.get("meta") or {}).get("date")
    region_support["source_age_days"] = region_table_age_days(run_date)
    if (stay_rows or swap_rows) and region_table_is_stale(run_date):
        age = region_support["source_age_days"]
        moved = len(stay_rows) + len(swap_rows)
        notes.append(
            f"The Serverless regions table was read {SERVERLESS_REGIONS_READ}, {age} days before this run. "
            f"{moved} deployment(s) were moved or left on ECH by it, and the page may offer more regions now "
            f"({SERVERLESS_REGIONS_URL}). Refresh serverless_regions.py and rerun if a region was added."
        )
        limits = sz.setdefault("diagnostics", {}).setdefault("estimation_limits", [])
        if not any(row.get("code") == "region_table_stale" for row in limits):
            limits.append({
                "code": "region_table_stale",
                "detail": (
                    f"The Serverless regions table was read {SERVERLESS_REGIONS_READ}, {age} days before this run, and it "
                    f"moved or kept {moved} deployment(s). A region added to the page since would change that."
                ),
                "severity": "medium",
            })
    # No serverless project bills an ML node, so the ML capacity ECH was paying for is carried
    # to the serverless side as an EIS estimate instead of being dropped. It is read over the
    # deployments in the comparison, whatever solution they are, and whether or not Search
    # returned a read-back. It is priced at the ECU billed on ECH (1 ECU = $1), before support.
    # Telemetry that does not reconcile carries nothing over: an unverified line would invent a price.
    estimator_total_mo = svls_total_mo
    ml_read = ml_node_ecu(acc, comparison_deployment_names(scope)) if ech_comparison_available else {
        "status": "not_applicable", "reason": "the deployment-scoped ECH comparison is unavailable", "monthly": 0.0,
    }
    ml_eis_mo = None
    if ech_comparison_available and ml_read.get("status") == "complete":
        ml_eis_mo = round(float(ml_read.get("monthly") or 0), 2)
        if ml_eis_mo and quoted:
            svls_total_mo = round(svls_total_mo + ml_eis_mo, 2)
            word = "deployment" if int(ml_read.get("deployments") or 0) == 1 else "deployments"
            notes.append(
                f"The serverless total includes ${ml_eis_mo:,.2f}/mo of ML capacity carried over as an EIS estimate: "
                f"the quote-window ML-node ECU billed on {int(ml_read.get('deployments') or 0)} {word}, at 1 ECU = $1 and "
                "before support. No serverless project bills an ML node, so this is a placeholder for the same ML work "
                "moving to EIS inference or project VCUs, not an estimator read-back. It is read across every deployment "
                "in the comparison, not only the ones Search priced."
            )
        elif ml_eis_mo:
            ml_eis_mo = 0.0
    elif ech_comparison_available and ml_read.get("status") == "incomplete":
        notes.append(
            "ML-node ECU could not be verified from complete, reconciled quote-window telemetry, so no ML capacity was "
            f"carried to the serverless total: {ml_read.get('reason')}. If the fleet runs ML nodes, the serverless total is understated."
        )
        limits = sz.setdefault("diagnostics", {}).setdefault("estimation_limits", [])
        if not any(row.get("code") == "ml_node_ecu_unverified" for row in limits):
            limits.append({
                "code": "ml_node_ecu_unverified",
                "detail": (
                    "ML-node ECU was not carried to the serverless total because quote-window telemetry is "
                    f"incomplete or does not reconcile: {ml_read.get('reason')}."
                ),
                "severity": "medium",
            })
    if quoted:
        notes.append(
            "Every serverless dollar comes from a named estimator: Search Serverless performant, or the Observability or Security Serverless estimator. "
            "Search EIS is billed inference ECU and tokens at list; any ML capacity carried over is a separate placeholder line. "
            "ECH dollars are the K360 billing cost field, summed as billed. No ARR ÷ commit rate is applied. Serverless is at estimator list."
        )
    if sz.get("ingest_source") == "diagnostics":
        notes.extend(sz.get("notes") or [])
        notes.insert(0, (
            "Ingest is bulk GB/day from the Elasticsearch diagnostic bundles. K360 does not provide a raw ingest total. "
            "Its backup GB/day is stored GB divided by an assumed retention (default 3 months), which prices stored-byte turnover "
            "and can sit far below the bulk payload the cluster accepted. An active deployment with no bundle adds no ingest. "
            "A deployment with no bill in the quote window is left out, and its last snapshot is not carried in. "
            "Pass --k360-ingest to also price the whole fleet that way."
        ))
    else:
        notes.insert(0, (
            "K360 backup. K360 does not provide a raw ingest total, so GB/day is stored GB divided by an assumed retention "
            "(default 3 months). That prices stored-byte turnover and can sit far below the bulk payload the cluster accepted. "
            "The default quote uses diagnostic bundles when they are available."
        ))
    dominant = max(by_solution, key=lambda k: float(by_solution[k].get("stored_gb") or 0)) if by_solution else "observability"
    dom = by_solution.get(dominant) or {}
    metered = float(dom.get("daily_metered_gb") or dom.get("sheet_metered_gb_day") or 0)
    retained = float(dom.get("retained_gb") or 0)
    ingest_mo = dom.get("ingest_mo")
    retain_mo = dom.get("retention_mo")
    serverless = {
        "by_solution": by_solution,
        "dominant_solution": dominant,
        "total_mo": round(svls_total_mo, 2),
        "total_yr": round(svls_total_mo * 12, 2),
        "eff_ingest_usd_per_gb": round(float(ingest_mo) / (metered * DAYS_PER_MONTH), 4) if ingest_mo is not None and metered else None,
        "eff_retain_usd_per_gb_mo": round(float(retain_mo) / retained, 4) if retain_mo is not None and retained else None,
        "eff_usd_per_stored_gb_mo": round(svls_total_mo / stored_gb, 4) if stored_gb else None,
        "ech_ecu_per_stored_gb_mo": round(ech_mo / stored_gb, 4) if stored_gb else None,
        "pricing_source": PRICING_SOURCE,
    }

    # ---- ECH dollars are the K360 billing `cost` field as billed. ARR and commit are
    # kept for reference. ARR ÷ (commit × 365) is not applied to anything: on real
    # accounts it came out above $1 per ECU and put the ECH bill above the ARR itself.
    org_meta = (acc.get("meta") or {}).get("org") or {}
    arr = float(org_meta.get("ARR") or 0)
    commit = float((e.get("contract") or {}).get("commit_pace_ecu_per_day") or 0)
    contract_rate = {
        "arr": round(arr, 2) if arr else None,
        "commit_ecu_per_day": commit or None,
        "implied_usd_per_ecu": None,
        "basis": "k360_cost",
        "note": "ECH dollars are the K360 billing cost field, summed as billed. No ARR ÷ commit rate is applied. Serverless stays at estimator list.",
    }

    # ---- savings: the estimator read-back is the serverless dollar.
    # The deployment-scoped difference needs a reconciled daily bill. The read-back does not.
    if quoted:
        savings = {
            "ech_list_mo": None,
            "serverless_mo": round(svls_total_mo, 2),
            "list_mo": None,
            "list_yr": None,
            "list_pct": None,
        }
        if ech_comparison_available and ech_mo:
            save_list_mo = ech_mo - svls_total_mo
            savings.update({
                "ech_list_mo": round(ech_mo, 2),
                "list_mo": round(save_list_mo, 2),
                "list_yr": round(save_list_mo * 12, 2),
                "list_pct": round(100 * save_list_mo / ech_mo, 1) if ech_mo else None,
            })
    else:
        savings = {"ech_list_mo": round(ech_mo, 2) if ech_comparison_available else None, "serverless_mo": None, "list_mo": None, "list_yr": None, "list_pct": None}
    savings["ech_basis"] = "k360_cost"
    if ml_eis_mo is not None:
        savings["ml_eis_mo"] = ml_eis_mo
    # The part that cannot move keeps billing on ECH at the same cost. Beside the serverless estimate it
    # gives the monthly the account would pay for the quoted workload plus what stays, against ECH today.
    stays_mo = region_support.get("stays_on_ech_mo")
    if stays_mo and savings.get("serverless_mo") is not None and savings.get("ech_list_mo") is not None:
        after = round(float(savings["serverless_mo"]) + float(stays_mo), 2)
        today = round(float(savings["ech_list_mo"]) + float(stays_mo), 2)
        region_support["with_stays"] = {
            "serverless_plus_stays_mo": after,
            "ech_today_mo": today,
            "delta_mo": round(today - after, 2),
            "delta_pct": round(100 * (today - after) / today, 1) if today else None,
        }
    # One project per ECH deployment is the quoted figure and the floor stays as the consolidation option.
    # Decided here, before the integrity checks, so they see the number that is printed. A ceiling that is
    # missing a project's price is not the one-project-per-deployment price: the floor stays the headline.
    floor_lines = _quote_lines(by_solution, sz)
    plan_bars = [bar for bar in ((sz.get("deployment_plan") or {}).get("bars") or []) if isinstance(bar, dict)]
    basis = ceiling_basis(sz, by_solution, floor_lines, estimator_total_mo)
    pricing_model = apply_one_to_one(
        savings, region_support, basis, ml_eis_mo, floor_lines,
        floor_projects=plan_bars[-1].get("projects") if plan_bars else None,
    )
    # The headline ECH is the latest complete month, not the average of the window.
    if scope and scope.get("status") == "complete" and scope.get("scope") == "priced":
        peak = apply_peak_month(savings, region_support, pricing_model, priced_months)
        if peak:
            if peak["at_peak"]:
                notes.append(
                    f"ECH in the comparison is the highest of the last {len(peak['months'])} complete months, {peak['month']} "
                    f"${peak['cost']:,.0f}/mo, not their average (${float(peak['window_avg_mo']):,.0f}/mo over the quote window). "
                    "The serverless estimate is sized on the current measured workload, and the bill grew over the window."
                )
            else:
                # An earlier month billed more. That spend has already left the account, so comparing against
                # it would overstate the reduction. The month is still named, so the drop is on the page.
                notes.append(
                    f"ECH in the comparison is the latest complete month, {peak['month']} ${peak['cost']:,.0f}/mo, not the "
                    f"average of the last {len(peak['months'])} (${float(peak['window_avg_mo']):,.0f}/mo over the quote window). "
                    f"{peak['highest_month']} billed more (${peak['highest_mo']:,.0f}/mo), but the bill has come down since: "
                    "the serverless estimate is sized on the current measured workload, so the comparison is what the "
                    "account pays now, not what it has stopped paying."
                )
    elif scope and scope.get("status") == "complete":
        # `--ech-scope all` compares the whole quote window. The brief says so.
        apply_window_average(savings, priced_months)
    if pricing_model["model"] == "1to1":
        floor_opt = pricing_model["floor"]
        notes.append(
            f"Priced as one serverless project per ECH deployment, {pricing_model.get('projects')} projects, ${float(savings['serverless_mo']):,.0f}/mo. "
            + (f"Consolidating to {floor_opt['projects']} projects is the option priced at ${float(floor_opt['serverless_mo']):,.0f}/mo, on its own page." if floor_opt.get("projects") is not None and floor_opt.get("serverless_mo") is not None else "")
        )
    elif basis.get("kind") in {"gap", "unpriced"}:
        notes.append(f"Priced as the consolidated floor, not one project per deployment: {basis['reason']}.")
        limits = sz.setdefault("diagnostics", {}).setdefault("estimation_limits", [])
        if not any(row.get("code") == "one_to_one_unpriced" for row in limits):
            limits.append({
                "code": "one_to_one_unpriced",
                "detail": f"The one-project-per-deployment price could not be assembled, so the quote is the consolidated floor: {basis['reason']}.",
                "severity": "medium",
            })

    note_excluded_charges(sz, priced=savings.get("serverless_mo") is not None)

    # A region's Search traffic is measured for its deployments together. In the one-project-per-deployment
    # price each deployment's sheet takes its store share of that rate, so say so beside the quote.
    search_allocation = search_inputs.search_allocation(acc)
    if search_allocation and pricing_model["model"] == "1to1" and search_allocation["basis"] == "per_deployment":
        limits = sz.setdefault("diagnostics", {}).setdefault("estimation_limits", [])
        if not any(row.get("code") == "search_measured_per_deployment" for row in limits):
            names = ", ".join(sorted(search_allocation["regions"]))
            limits.append({
                "code": "search_measured_per_deployment",
                "detail": (
                    f"Search traffic in {names} was read from the proxy logs for each deployment on its own "
                    "(--search-per-deployment), so a deployment's own price rests on its own measured traffic and no store-share "
                    "split. The floor and the regional sheets still use the region's combined rate, and the per-deployment peaks "
                    "do not add up to it."
                ),
                "severity": "medium",
            })
    elif search_allocation and pricing_model["model"] == "1to1":
        limits = sz.setdefault("diagnostics", {}).setdefault("estimation_limits", [])
        if not any(row.get("code") == "search_allocated_by_store_share" for row in limits):
            names = ", ".join(sorted(search_allocation["regions"]))
            limits.append({
                "code": "search_allocated_by_store_share",
                "detail": (
                    f"Search traffic is measured for each region's deployments together ({names}), then divided across them by "
                    "share of Search store. The regional total is measured. A deployment's own Search price is an allocation: a "
                    "busy small deployment is under-priced and a quiet large one over-priced."
                ),
                "severity": "medium",
            })

    # ---- per-deployment standalone pricing + fragmentation
    sol_deps = (acc.get("solutions") or {}).get("by_deployment") or []
    per: list[dict] = []
    for d in sol_deps:
        if d.get("platform") == "serverless":
            continue
        gb = float(d.get("gb") or 0)
        sol = d.get("solution") or "search"
        year_ecu = float(d.get("ecu") or 0)
        window_mo = ((scope or {}).get("by_deployment_mo") or {}).get(d["name"])
        # With per-deployment months, this is the deployment's own part of the quote window. Without
        # them it is its lookback average at the fleet's window pace, which is only an approximation.
        ecu_mo = float(window_mo) if window_mo is not None else year_ecu / months * usage
        pace = (ecu_mo / year_ecu) if (window_mo is not None and year_ecu > 0) else (usage / months)
        ti = tiers_by_name.get(d["name"], {})
        t = ti.get("tiers") or {}
        fixed_mo = round(sum(v for k, v in t.items() if k in FIXED_TIERS) * pace, 2) if t else None
        per.append({
            "name": d["name"], "solution": sol, "stored_gb": round(gb, 1),
            "ech_ecu_mo": round(ecu_mo, 2), "ech_ecu_lookback": round(float(d.get("ecu") or 0), 2),
            "fixed_overhead_ecu_mo": fixed_mo,
            "overhead_pct": round(100 * fixed_mo / ecu_mo, 1) if fixed_mo is not None and ecu_mo > 0 else None,
            "ml_ecu_mo": round(float(t.get("ml") or 0) * pace, 2) if t else None,
            "zones": ti.get("zones"), "gb_known": gb > 0,
        })
    per.sort(key=lambda r: -r["ech_ecu_mo"])
    n_with_gb = sum(1 for r in per if r["gb_known"])
    ecu_by_name = {r["name"]: r["ech_ecu_mo"] for r in per}
    gaps = []
    for g in (acc.get("storage") or {}).get("size_gaps") or []:
        if g.get("name") in ecu_by_name:
            gaps.append({**g, "ech_ecu_mo": ecu_by_name[g["name"]]})
    gaps.sort(key=lambda g: -(g.get("ech_ecu_mo") or 0))
    gap_by_name = {g["name"]: g for g in gaps}
    for r in per:
        g = gap_by_name.get(r["name"])
        r["size_now_on"] = (g or {}).get("size_now_on")
    n_moved = sum(1 for g in gaps if g.get("size_now_on"))
    fragmentation = {
        "n_deployments": len(per),
        "n_with_gb": n_with_gb,
        "n_size_moved": n_moved,
        "n_size_never": sum(1 for g in gaps if not g.get("last_size_day")),
        "size_gaps": gaps,
        "stored_gb": round(sum(r["stored_gb"] for r in per), 1),
        "ech_ecu_mo": round(sum(r["ech_ecu_mo"] for r in per), 2),
        "fixed_overhead_ecu_mo": round(sum((r["fixed_overhead_ecu_mo"] or 0) for r in per), 2),
        "note": "Deployments are ECU, GB, and overhead share of the estimator read-backs, not a second price.",
    }
    if fragmentation["ech_ecu_mo"]:
        fragmentation["fixed_overhead_pct"] = round(100 * fragmentation["fixed_overhead_ecu_mo"] / fragmentation["ech_ecu_mo"], 1)
    if n_with_gb < len(per):
        if gaps:
            notes.append(f"{len(per) - n_with_gb} deployments have no size on the snapshot day. {n_moved} of them now report size under a sibling name that is already in the stored-GB total. The rest have no current size. All stay in the ECU totals.")
        else:
            notes.append(f"{len(per) - n_with_gb} deployment(s) have no stored GB: not sized, or no storage row. They stay in the roster ECU totals and out of the stored-GB total, and they are not given a serverless price.")

    tail_block, buckets, highest_overhead = _tail_and_buckets(per, ecu_total, stored_gb, months)

    retention_rows, fleet_rows = _sensitivity(
        acc, sz, by_solution, dom, dominant, con, e, stored_gb, ech_mo, ech_window_mo,
        # The printed headline, not the floor: under 1:1 the two differ, and the baseline row has to be the cover.
        savings["serverless_mo"] if savings.get("serverless_mo") is not None else svls_total_mo,
        ech_comparison_available, fixed_mo=ml_eis_mo or 0.0, basis=pricing_model.get("model"),
    )
    # These rows scale the quote-window average. When the cover compares a month instead, say so on every row, so
    # the two "ECH today" figures are not read as one.
    ech_peak = savings.get("ech_peak") if isinstance(savings.get("ech_peak"), dict) else None
    for fleet_row in fleet_rows:
        fleet_row["ech_basis"] = (
            f"quote-window average; the cover compares {ech_peak['month']} at ${float(ech_peak['cost']):,.0f}/mo" if ech_peak
            else "quote-window average"
        )

    # ---- architecture: one serverless project per solution per region
    priced = {}
    for sol, blk in by_solution.items():
        for r in blk.get("by_region") or []:
            priced[(sol, r["region"])] = r
    arch_projects = []
    for g in region_groups:
        hit = priced.get((g["solution"], g["region"]))
        blk = by_solution.get(g["solution"]) or {}
        if hit:
            monthly = hit.get("monthly")
        elif "quotable" in str(blk.get("pricing") or "") and len({x["region"] for x in region_groups if x["solution"] == g["solution"]}) == 1:
            monthly = blk.get("total_mo")
        else:
            monthly = None
        arch_projects.append({
            "solution": g["solution"], "region": g["region"], "stored_gb": g["stored_gb"],
            "serverless_mo": monthly,
            "pricing": (hit or {}).get("pricing"),
            "region_match": (hit or {}).get("region_match"),
            "url": (hit or {}).get("url"),
        })
    architecture = {
        "groups": region_groups,
        "projects": arch_projects,
        "regions": sorted({g["region"] for g in region_groups}),
        "per_region": any(len({g["region"] for g in region_groups if g["solution"] == sol}) > 1 for sol in ("search", "observability", "security")),
    }
    age = (acc.get("storage") or {}).get("telemetry_age_days")
    if age and age > 60:
        notes.append(f"storage telemetry is {age} days old — stored GB reflects the fleet at that time. Fleet rows scale ECU and GB. The estimator was not re-run.")
    measured_ages = [float(g["retention_months_measured"]) for g in region_groups if g.get("retention_months_measured") is not None]
    if measured_ages:
        shown = round(sum(measured_ages) / len(measured_ages), 1)
        written_months = (acc.get("meta") or {}).get("estimate_months")
        if written_months is not None and not (acc.get("meta") or {}).get("retention_index_count") and abs(shown - int(written_months)) > 0.05:
            notes.append(f"Retention measured at {shown:g} months; the estimate prices {written_months}.")
    # No "At measured retention" row: the measured-retention copy is retired (SKILL.md hard
    # rule 4, one sheet per solution per region), so nothing prices that month any more.
    # The size-weighted age stays on `retention_months_measured` as a record.

    quotes = floor_lines
    recon = {"kind": "readbacks", "quotes": quotes, "total_mo": round(estimator_total_mo, 2), "quotable": "estimator read-backs"} if quotes else None
    one_to_one = pricing_model["model"] == "1to1"
    integrity = _integrity(
        acc, sz, by_solution,
        pricing_model["lines"] if one_to_one else quotes,
        basis["monthly"] if one_to_one else estimator_total_mo,
        scope, priced_months,
        floor_monthly=estimator_total_mo,
        headline_basis=headline_facts(basis, sz, by_solution, savings.get("serverless_mo"), ml_eis_mo),
    )
    for row in integrity.get("checks") or []:
        if row.get("warning") and row.get("detail"):
            notes.append(f"Warning: {row['detail']}")

    callouts = _callouts(per, fragmentation, tail_block, composition, e, sz)

    caveats = [
        "Serverless $ are usage-based: a burst month costs more than the steady-state figure",
        "Security-adjacent sources tagged observability in K360 belong in a Security project (own ladder) if they need SIEM detections",
        "Excludes migration effort, dual-running during cutover, and any ECH kept for latency-sensitive search",
        "Remaining commit balance must be consumed or renegotiated regardless of platform",
    ]
    sec = by_solution.get("security") or {}
    if sec.get("stored_gb") and "quotable" not in str(sec.get("pricing") or ""):
        caveats.append("Security has stored GB and no sheet read-back, so it is omitted from the serverless total.")
    result = {
        "pricing_model": pricing_model,
        "triggered": bool(sz.get("triggered")),
        "source": sz.get("ingest_source") or "k360",
        "basis": {
            "ech_monthly_ecu": round(ech_mo, 2),
            "ech_window_ecu": round(ech_window_mo, 2),
            # What the cover compares: the latest complete month under --ech-scope priced, else the window average.
            "ech_comparison_mo": savings.get("ech_list_mo"),
            "lookback_days": lookback_days,
            "quote_lookback_days": int(e["quote_lookback_days"]) if e.get("quote_lookback_days") else None,
            "stored_gb": round(stored_gb, 1),
            "deployments": len(per),
            "retention_months": {k: (v or {}).get("retention_months") for k, v in con.items()},
        },
        "source_precedence": sz.get("source_precedence") or coverage.get("source_precedence"),
        "ech_composition": composition,
        "serverless": serverless,
        "contract_rate": contract_rate,
        "savings": savings,
        "ech_recent_months": recent_ech_months(acc),
        "ech_recent_months_priced": priced_months,
        "estimate_months": written_month(acc.get("meta")),
        "excluded_from_estimate": list(EXCLUDED_FROM_ESTIMATE),
        "retention_days": (acc.get("meta") or {}).get("retention_days"),
        "retention_index_days": (acc.get("meta") or {}).get("retention_index_days"),
        "retention_index_count": (acc.get("meta") or {}).get("retention_index_count"),
        "ech_scope": scope,
        "region_support": region_support,
        # ML-node ECU carried to the serverless side as an EIS estimate, read over the comparison's
        # deployments and independent of whether Search was quoted. `status` says whether any was carried.
        "ml_eis_carryover": {
            "status": ml_read.get("status"),
            "reason": ml_read.get("reason"),
            "monthly": ml_eis_mo,
            "basis": "ML-node ECU billed on ECH in the quote window, 1 ECU = $1, before support",
            "deployments": ml_read.get("deployments"),
            "by_deployment_mo": ml_read.get("by_deployment_mo") or {},
        },
        "ladder": [] if quoted else (_ladder_walk(metered) if metered else []),
        "metered_expansion": 1.0 if sz.get("ingest_source") == "diagnostics" else O11Y_METER_FACTOR,
        "metered_rates": observability_metered_rates(((acc.get("solutions") or {}).get("by_deployment") or []), 1.0 if sz.get("ingest_source") == "diagnostics" else O11Y_METER_FACTOR) if (sz.get("ingest_source") == "diagnostics") else [],
        "deployment_plan": _deployment_bars(sz, by_solution, notes),
        "deployment_plan_floor": int((sz.get("deployment_plan") or {}).get("floor") or 1),
        "per_cluster_plan": per_cluster_plan(sz, acc, infra) if sz.get("deployment_plan") and not (sz.get("deployment_plan") or {}).get("error") else None,
        "search_power": _search_power(sz, by_solution, acc),
        "search_allocation": search_allocation,
        "fragmentation": fragmentation,
        "by_deployment_basis": "daily_deployment_billing" if (scope or {}).get("status") == "complete" else "lookback_at_window_pace",
        "architecture": architecture,
        "by_deployment": per[:TOP_N],
        "tail": tail_block,
        "overhead_buckets": buckets,
        "highest_overhead_deployments": [{"name": r["name"], "fixed_overhead_pct": round(100 * r["fixed_overhead_ecu_mo"] / r["ech_ecu_mo"], 1), "ech_ecu_mo": r["ech_ecu_mo"]} for r in highest_overhead],
        "sensitivity": {
            "retention": retention_rows,
            "retention_basis": {
                "policy_bulk_gb_day": (coverage or {}).get("retention_policy_bulk_gb_day"),
                "bulk_gb_day": (coverage or {}).get("bulk_gb_day"),
                "detail": "Share of bulk with a configured retention policy. Store with no retention policy has no age and is left out of the written month. The month is the index average, and it is not changed by this share.",
            },
            "fleet": fleet_rows,
        },
        "reconciliation": recon,
        "integrity": integrity,
        "callouts": callouts,
        "caveats": caveats,
        "notes": notes,
    }
    _align_primary_cost_rec(acc, result["savings"], by_solution, option=pricing_model)
    result["one_to_one_estimates"] = one_to_one_estimates(sz.get("deployment_plan"))
    result["cost_by_deployment"] = cost_by_deployment(
        acc, savings=savings, scope=scope, per_cluster_plan=result.get("per_cluster_plan"),
        ml_read=ml_read if ech_comparison_available else None,
        floor_serverless_mo=((pricing_model or {}).get("floor") or {}).get("serverless_mo"),
    )
    return result


def attach(acc_path: Path, infra_path: Path | None) -> dict:
    acc = json.loads(acc_path.read_text())
    infra = json.loads(infra_path.read_text()) if infra_path and infra_path.is_file() else None
    acc["consolidation"] = build_consolidation(acc, infra)
    from privacy import seal_text
    seal_text(acc_path, json.dumps(acc, indent=2))
    return acc["consolidation"]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--account-json", required=True)
    ap.add_argument("--infra-json", default=None, help="default: <key>_infra.json beside the account JSON")
    args = ap.parse_args()
    acc_path = Path(args.account_json)
    infra_path = Path(args.infra_json) if args.infra_json else acc_path.with_name(acc_path.name.replace("_account.json", "_infra.json"))
    c = attach(acc_path, infra_path)
    s = c["savings"]
    if s.get("serverless_mo") is None:
        ech = s.get("ech_list_mo")
        ech_bit = f"${ech:,.0f}/mo" if isinstance(ech, (int, float)) else "unavailable"
        print(f"consolidation: ECH billed cost {ech_bit} · no estimator read-back")
    elif s.get("list_mo") is None:
        print(f"consolidation: serverless ${s['serverless_mo']:,.0f}/mo · deployment-scoped comparison unavailable")
    else:
        side = "above" if float(s["list_mo"]) < 0 else "below"
        print(f"consolidation: ECH billed cost ${s['ech_list_mo']:,.0f}/mo → serverless ${s['serverless_mo']:,.0f}/mo · ${abs(float(s['list_mo'])):,.0f}/mo {side} ({abs(float(s['list_pct']))}%)")


if __name__ == "__main__":
    main()
