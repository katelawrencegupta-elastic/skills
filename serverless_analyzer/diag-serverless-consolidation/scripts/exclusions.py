"""Leave chosen deployments out of a consolidation run, by deployment id.

An excluded deployment is out of everything: billing ECU (and so the ECH bill on the cover),
diagnostic bulk, stored GB, the deployment count, the plan ceiling, and the estimate sheets.

Ids map to names through the diagnostic manifest (`manifest.json`, written by the admin pull)
or the admin deployment listing. Excluded billing is removed from direct daily Cloud Tracker
deployment costs. If those costs are unavailable, the deployment scope is marked incomplete.
"""
from __future__ import annotations

import re

ID_RE = re.compile(r"^[0-9a-fA-F]{32}$")


def parse_ids(values) -> list[str]:
    """Deployment ids from repeated flags or comma lists. Anything not 32 hex characters stops the run."""
    out: list[str] = []
    for raw in values or []:
        for part in str(raw).replace(";", ",").split(","):
            part = part.strip()
            if not part:
                continue
            if not ID_RE.match(part):
                raise SystemExit(f"--exclude-deployment {part!r} is not a deployment id (32 hex characters)")
            low = part.lower()
            if low not in out:
                out.append(low)
    return out


# A stack-monitoring deployment holds other clusters' monitoring data. It is not a workload
# that moves to serverless, so a consolidation run leaves it out unless told to keep it.
# Match "monitoring" as a name part: "monitoring", "prod-monitoring", "es_monitoring_01".
# "monitor" alone, or "monitoringx", does not match.
MONITORING_RE = re.compile(r"(?<![a-z0-9])monitoring(?![a-z0-9])", re.IGNORECASE)


def is_monitoring_name(name) -> bool:
    return bool(name) and bool(MONITORING_RE.search(str(name)))


def monitoring_names(names) -> list[str]:
    """Deployment names that read as monitoring clusters, in first-seen order."""
    out: list[str] = []
    for name in names or []:
        if is_monitoring_name(name) and name not in out:
            out.append(name)
    return out


def ids_for_names(names: list[str], id_to_name: dict[str, str], label_ids: dict[str, str] | None = None) -> tuple[list[str], list[str]]:
    """(ids, names with no id). A name shared by several deployments gives every id.

    `label_ids` is the org report's label to id map (`deployment_ids`). A label is unique, so it names exactly one
    id, including a label such as `prod [aaaaaaaa]` that the admin listing, which knows only the name, cannot match.
    """
    label_ids = label_ids or {}
    by_label = {n: str(label_ids[n]).lower() for n in names if n in label_ids}
    rest = [n for n in names if n not in by_label]
    wanted = set(rest)
    ids = [str(i).lower() for i, n in id_to_name.items() if n in wanted]
    found = {n for n in id_to_name.values() if n in wanted}
    return sorted(set(ids) | set(by_label.values())), [n for n in rest if n not in found]


def resolve_names(ids: list[str], id_to_name: dict[str, str]) -> list[dict]:
    """[{id, name}] for every id. An id with no name is an error, never skipped."""
    known = {str(k).lower(): v for k, v in id_to_name.items() if k and v}
    missing = [i for i in ids if i not in known]
    if missing:
        raise SystemExit(
            "--exclude-deployment: no deployment has id " + ", ".join(missing)
            + ". Ids come from the diagnostic manifest or the admin deployment list."
        )
    return [{"id": i, "name": known[i]} for i in ids]


def manifest_names(manifest_rows: list[dict]) -> dict[str, str]:
    return {str(r.get("id")).lower(): r.get("name") for r in manifest_rows or [] if r.get("id") and r.get("name")}


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def apply_exclusions(acc: dict, org: dict, excluded: list[dict]) -> dict:
    """Remove the excluded deployments from the account in place. Returns the record kept in the brief."""
    # The account keys a deployment by the org report's label, which is unique. The manifest and the admin list know it
    # by its name, which two deployments can share, so an excluded id is turned into its label first.
    label_by_id = {str(i).lower(): label for label, i in ((org or {}).get("deployment_ids") or {}).items()}
    names = {label_by_id.get(str(e.get("id") or "").lower(), e["name"]) for e in excluded}
    ecu = acc.setdefault("ecu", {})
    dep_daily = ecu.get("daily_deployment_costs") or {}
    daily_labels = list(dep_daily.get("days") or [])
    daily_by_deployment = dep_daily.get("by_deployment") or {}
    daily_exact = bool(dep_daily.get("complete")) and len(dep_daily.get("org_daily_totals") or []) == len(daily_labels) and all(
        name not in daily_by_deployment or len(daily_by_deployment[name] or []) == len(daily_labels) for name in names
    )
    months = list((ecu.get("monthly") or {}).get("months") or [])
    partial = set((ecu.get("monthly") or {}).get("partial_months") or [])
    old_totals = [float(v or 0) for v in (ecu.get("monthly") or {}).get("totals") or []]
    org_monthly = ((org or {}).get("monthly") or {}).get("by_deployment") or {}
    month_removed = {m: 0.0 for m in months}
    for name in names:
        series = org_monthly.get(name) or {}
        for month, value in zip(series.get("months") or [], series.get("ecu") or []):
            if month in month_removed:
                month_removed[month] += float(value or 0)
    if daily_exact:
        # The daily series is exact for a month it covers from the first day. A month it starts part way through, or
        # one before its window, keeps the removal read from the monthly series.
        whole = {day[:7] for day in daily_labels if day[8:10] == "01"}
        from_daily = {month: 0.0 for month in months}
        for name in names:
            values = daily_by_deployment.get(name) or [0.0] * len(daily_labels)
            for day, value in zip(daily_labels, values):
                if day[:7] in from_daily:
                    from_daily[day[:7]] += float(value or 0)
        month_removed = {month: (from_daily[month] if month in whole else month_removed[month]) for month in months}
    new_totals = [round(max(0.0, t - month_removed.get(m, 0.0)), 2) for m, t in zip(months, old_totals)]
    removed_ecu = round(sum(old_totals) - sum(new_totals), 2)
    if new_totals:
        ecu["monthly"]["totals"] = new_totals
    complete_old = [t for m, t in zip(months, old_totals) if m not in partial]
    complete_new = [t for m, t in zip(months, new_totals) if m not in partial]
    if complete_old and ecu.get("monthly_avg_complete_months"):
        ecu["monthly_avg_complete_months"] = round(_mean(complete_new), 2)
    if new_totals and ecu.get("monthly_avg_all") is not None:
        ecu["monthly_avg_all"] = round(_mean(new_totals), 2)
    # An excluded deployment is an ECH deployment, so the same ECU leaves the whole-org total and the
    # ECH-named total. The two were different figures before, and they stay different.
    for key in ("total_lookback", "total_lookback_ech_named"):
        if ecu.get(key) is not None:
            ecu[key] = round(max(0.0, float(ecu[key]) - removed_ecu), 2)
    if new_totals:
        # Peak and quietest month are complete months with a bill, as the analysis picks them.
        # The open month and a part first month are never the quietest.
        complete = [i for i, m in enumerate(months) if m not in partial and new_totals[i] > 0]
        if ecu.get("monthly_peak"):
            top = max(complete or range(len(new_totals)), key=lambda i: new_totals[i])
            ecu["monthly_peak"] = {"month": months[top], "ecu": new_totals[top]}
        if ecu.get("monthly_low"):
            if complete:
                low = min(complete, key=lambda i: new_totals[i])
                ecu["monthly_low"] = {"month": months[low], "ecu": new_totals[low]}
            else:
                ecu["monthly_low"] = None

    days = list(ecu.get("daily_days") or [])
    daily = [float(v or 0) for v in ecu.get("daily_totals") or []]
    if days and len(days) == len(daily):
        by_deployment = daily_by_deployment
        labels_idx = {day: i for i, day in enumerate(daily_labels)}
        if daily_exact and all(day in labels_idx for day in days):
            removed_by_day = {
                day: sum(float((by_deployment.get(name) or [0] * len(daily_labels))[labels_idx[day]] or 0) for name in names)
                for day in days
            }
            daily = [round(max(0.0, value - removed_by_day[day]), 2) for day, value in zip(days, daily)]
            dep_daily["by_deployment"] = {name: values for name, values in by_deployment.items() if name not in names}
            org_daily = dep_daily.get("org_daily_totals") or []
            if len(org_daily) == len(daily_labels):
                dep_daily["org_daily_totals"] = [
                    round(max(0.0, float(org_daily[i] or 0) - sum(float((by_deployment.get(name) or [0] * len(daily_labels))[i] or 0) for name in names)), 6)
                    for i in range(len(daily_labels))
                ]
        else:
            status = dep_daily.setdefault("status", {})
            status["complete"] = False
            status["reason"] = "excluded deployments could not be removed from a complete daily deployment billing series"
            dep_daily["complete"] = False
        ecu["daily_totals"] = daily
        active = [v for v in daily if v > 0]
        ecu["daily_avg"] = round(_mean(daily), 2)
        ecu["daily_avg_active_days"] = round(_mean(active), 2) if active else 0
        last30 = daily[-30:]
        if last30:
            ecu["last_30d_total"] = round(sum(last30), 2)
            ecu["last_30d_daily_avg"] = round(_mean(last30), 2)
        peak = max(range(len(daily)), key=lambda i: daily[i])
        if ecu.get("daily_peak"):
            ecu["daily_peak"] = {"day": days[peak], "ecu": daily[peak]}
    for key in ("quote_ingest_scaled", "quote_lookback_days", "quote_daily_avg", "quote_monthly_ecu", "quote_usage_factor", "quote_ingest_factor"):
        ecu.pop(key, None)
    if isinstance(ecu.get("monthly_by_deployment"), dict):
        ecu["monthly_by_deployment"] = {n: v for n, v in ecu["monthly_by_deployment"].items() if n not in names}

    dep = acc.setdefault("deployments", {})
    present = [d for d in (acc.get("solutions") or {}).get("by_deployment") or [] if d.get("name") in names]
    ech_removed = sum(1 for d in present if d.get("platform") != "serverless")
    dep["count"] = max(0, int(dep.get("count") or 0) - len(present))
    dep["ech_count"] = max(0, int(dep.get("ech_count") or 0) - ech_removed)
    dep["top"] = [d for d in dep.get("top") or [] if d.get("name") not in names]
    active = dep.get("active") or {}
    if active.get("names"):
        in_active = [n for n in active["names"] if n in names]
        active["names"] = [n for n in active["names"] if n not in names]
        active["count"] = max(0, int(active.get("count") or 0) - len(in_active))
    sol = acc.setdefault("solutions", {})
    sol["by_deployment"] = [d for d in sol.get("by_deployment") or [] if d.get("name") not in names]
    st = acc.setdefault("storage", {})
    st["by_deployment"] = [d for d in st.get("by_deployment") or [] if d.get("name") not in names]
    st["size_gaps"] = [g for g in st.get("size_gaps") or [] if g.get("name") not in names]
    ai = acc.get("ai_ml")
    if isinstance(ai, dict) and ai.get("by_deployment"):
        ai["by_deployment"] = [d for d in ai["by_deployment"] if d.get("name") not in names]

    record = {
        "deployments": [dict(e) for e in excluded],
        "ecu_removed_over_lookback": removed_ecu,
        "method": "Excluded deployment costs are subtracted from direct daily and monthly Cloud Tracker deployment billing when available.",
    }
    acc.setdefault("meta", {})["excluded_deployments"] = record
    return record


def run_key_suffix(excluded: list[dict]) -> str:
    return f"_excluding_{len(excluded)}"
