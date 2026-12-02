"""Every ECH deployment with what it costs, and what replaces it, on one basis.

One row per ECH deployment on the roster, priced or not, so the table accounts for the whole bill:

* `ech_peak_mo` is the deployment's own bill in the month the cover compares (the latest complete month;
  the peak only when `savings.ech_peak.at_peak`), and `ech_avg_mo` its quote-window average. When there is
  no comparison month (`--ech-scope all`) the two are the window average.
* `project_mo` is the serverless project priced for that deployment at one project per deployment,
  `ml_mo` its ML-node ECU carried over as an EIS estimate, and `serverless_mo` the two added.
* `floor_mo` is the deployment's share of the floor project it would be packed into, and `floor_total_mo`
  that share plus the same ML capacity carried over, which is what the floor page prints (the floor total
  includes the ML capacity, as the 1:1 total does).
* `status` says why a deployment has no serverless figure: it stays on ECH (region not offered),
  it is decommissioned, it has no bundle, or it could not be priced.

The totals are the same figures the cover prints, and `reconciles` says whether the rows add up to them.
"""

from __future__ import annotations

PRICED = "priced"
STAYS = "stays_on_ech"
DECOMMISSIONED = "decommissioned"
NO_BUNDLE = "no_bundle"
UNPRICED = "unpriced"

# Rows sort priced first, then what stays, then what is not compared, each largest ECH bill first.
_ORDER = {PRICED: 0, STAYS: 1, UNPRICED: 2, NO_BUNDLE: 3, DECOMMISSIONED: 4}
_TOLERANCE = 0.05


def _round(value) -> float | None:
    return None if value is None else round(float(value), 2)


def _peak_index(ecu: dict, month: str | None) -> int | None:
    labels = [str((m)) for m in ((ecu.get("monthly") or {}).get("months") or [])]
    return labels.index(month) if month and month in labels else None


def cost_by_deployment(
    acc: dict,
    *,
    savings: dict,
    scope: dict | None,
    per_cluster_plan: dict | None,
    ml_read: dict | None,
    floor_serverless_mo: float | None = None,
) -> dict | None:
    """The per-deployment cost table, or None when there is no deployment-scoped billing to split."""
    if not scope or scope.get("status") != "complete":
        return None
    ecu = acc.get("ecu") or {}
    by_month = ecu.get("monthly_by_deployment") or {}
    peak = savings.get("ech_peak") if isinstance(savings.get("ech_peak"), dict) else None
    peak_month = (peak or {}).get("month")
    index = _peak_index(ecu, peak_month)
    avg_by_name = scope.get("by_deployment_mo") or {}
    unpriced = {row["name"]: row for row in (scope.get("unpriced") or []) if isinstance(row, dict) and row.get("name")}
    plan_by_name = {row.get("name"): row for row in ((per_cluster_plan or {}).get("rows") or []) if isinstance(row, dict)}
    ml_by_name = (ml_read or {}).get("by_deployment_mo") or {}
    region_by_name = {
        d.get("name"): d.get("region")
        for d in ((acc.get("cloud") or {}).get("by_deployment") or []) if isinstance(d, dict) and d.get("region")
    }

    rows: list[dict] = []
    for dep in (acc.get("solutions") or {}).get("by_deployment") or []:
        if not isinstance(dep, dict) or not dep.get("name") or dep.get("platform") == "serverless":
            continue
        name = str(dep["name"])
        avg = _round(avg_by_name.get(name))
        series = by_month.get(name)
        month_cost = None
        if index is not None and isinstance(series, list) and index < len(series):
            month_cost = _round(series[index] or 0)
        row = {
            "name": name,
            "solution": dep.get("solution") or "search",
            "region": region_by_name.get(name) or (dep.get("unsupported_region") or {}).get("region"),
            "ech_peak_mo": month_cost if month_cost is not None else avg,
            "ech_avg_mo": avg,
            "project_mo": None, "ml_mo": None, "serverless_mo": None, "floor_mo": None, "floor_total_mo": None,
            "delta_mo": None, "status": UNPRICED, "note": None,
        }
        gone = unpriced.get(name)
        if gone is None:
            row["status"] = PRICED
            step = (plan_by_name.get(name) or {}).get("steps") or []
            first = step[0] if step else None
            last = step[-1] if step else None
            if first and first.get("monthly") is not None:
                row["project_mo"] = _round(first["monthly"])
                row["ml_mo"] = _round(ml_by_name.get(name) or 0.0)
                row["serverless_mo"] = _round(row["project_mo"] + row["ml_mo"])
                row["floor_mo"] = _round(last.get("monthly")) if last else None
                if row["floor_mo"] is not None:
                    row["floor_total_mo"] = _round(row["floor_mo"] + row["ml_mo"])
                if row["ech_peak_mo"] is not None:
                    row["delta_mo"] = _round(row["ech_peak_mo"] - row["serverless_mo"])
            else:
                row["status"] = UNPRICED
                row["note"] = "no serverless price came back"
        else:
            reason = str(gone.get("reason") or "")
            row["note"] = reason
            if gone.get("stays_on_ech"):
                row["status"] = STAYS
            elif reason.startswith("decommissioned"):
                row["status"] = DECOMMISSIONED
                if gone.get("retired_before"):
                    row["note"] = f"decommissioned, billed nothing in {gone['retired_before']}"
            elif reason == "no diagnostic bundle":
                row["status"] = NO_BUNDLE
        rows.append(row)
    rows.sort(key=lambda r: (_ORDER.get(r["status"], 9), -(r["ech_peak_mo"] or 0), r["name"]))

    def total(key: str, status: str | None = None) -> float:
        return round(sum(float(r[key] or 0) for r in rows if status is None or r["status"] == status), 2)

    ml_total = round(sum(float(v or 0) for v in ml_by_name.values()), 2)
    allocated_ml = total("ml_mo")
    totals = {
        "priced_ech_peak_mo": total("ech_peak_mo", PRICED),
        "priced_ech_avg_mo": total("ech_avg_mo", PRICED),
        "priced_project_mo": total("project_mo"),
        "priced_ml_mo": allocated_ml,
        "priced_serverless_mo": total("serverless_mo"),
        "priced_floor_mo": total("floor_mo"),
        "priced_floor_total_mo": total("floor_total_mo"),
        "stays_ech_peak_mo": total("ech_peak_mo", STAYS),
        "not_compared_ech_peak_mo": round(sum(float(r["ech_peak_mo"] or 0) for r in rows if r["status"] in (UNPRICED, NO_BUNDLE, DECOMMISSIONED)), 2),
        "all_ech_peak_mo": total("ech_peak_mo"),
        "all_ech_avg_mo": total("ech_avg_mo"),
    }
    expected = savings.get("serverless_mo")
    comparison = savings.get("ech_list_mo")
    return {
        "peak_month": peak_month,
        "rows": rows,
        "totals": totals,
        "ml_unallocated_mo": round(ml_total - allocated_ml, 2),
        # The rows add up to the cover: the serverless total (with the ML capacity) and the compared ECH bill.
        "reconciles": bool(
            expected is not None and comparison is not None
            and abs(totals["priced_serverless_mo"] + round(ml_total - allocated_ml, 2) - float(expected)) <= max(_TOLERANCE, 0.0005 * float(expected))
            and abs(totals["priced_ech_peak_mo"] - float(comparison)) <= max(_TOLERANCE, 0.0005 * float(comparison))
            # The floor column adds to the floor price on the floor page, ML capacity included.
            and (
                floor_serverless_mo is None
                or abs(totals["priced_floor_total_mo"] + round(ml_total - allocated_ml, 2) - float(floor_serverless_mo))
                <= max(_TOLERANCE, 0.0005 * float(floor_serverless_mo))
            )
        ),
    }


def one_to_one_estimates(plan: dict | None) -> list[dict]:
    """The estimator sheets behind the one-project-per-deployment price, one per priced project.

    Read from the ceiling bar of the deployment plan: each group with a sheet is one deployment's own project.
    A project with no sheet (decommissioned, or no price came back) has no estimate and is left out.
    """
    bars = [bar for bar in ((plan or {}).get("bars") or []) if isinstance(bar, dict)]
    ceiling = next((bar for bar in bars if str(bar.get("label")) == "Ceiling"), bars[0] if bars else None)
    out: list[dict] = []
    for group in (ceiling or {}).get("groups") or []:
        if not isinstance(group, dict) or not group.get("url") or not group.get("monthly"):
            continue
        out.append({
            "names": [str(n) for n in (group.get("names") or []) if n],
            "solution": group.get("solution"),
            "region": group.get("region"),
            "monthly": _round(group.get("monthly")),
            "annual_year1": _round(group.get("annual_year1")),
            "annual_steady_state": _round(group.get("annual_steady_state")),
            "url": group.get("url"),
            **({"components": dict(group["components"])} if isinstance(group.get("components"), dict) and group["components"] else {}),
        })
    return out
