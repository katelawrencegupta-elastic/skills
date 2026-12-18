"""Which number is the quote: one serverless project per ECH deployment, or the consolidated floor.

The headline is the Ceiling bar of the deployment-count plan, plus the ML capacity carried over, when every
project at the ceiling that has something to price was priced. The floor (one project per solution and
region) stays beside it as the consolidation option. When the ceiling cannot be assembled the headline is
the floor and `pricing_model` says why, so a partial sum is never printed as the one-project-per-deployment
price.

Everything here is computed before the integrity checks run, so the checks see the number that is printed:
the lines the headline is made of (`pricing_model.lines`) go to Line agreement and Year agreement, and the
facts for the Headline basis check are rebuilt from the raw plan groups, not from the bar's own total.
"""
from __future__ import annotations

# A plan group with no price and no bulk is a deployment that has nothing to price (its bundle measured no
# bulk). It is not a failed sheet, and the headline leaves it out the same way.
_NOTHING_TO_PRICE = "unpriced"


def _num(value) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def raw_ceiling(sz: dict) -> tuple[dict | None, str | None, str | None]:
    """(Ceiling bar, reason it is missing, kind). `kind` is `absent`, `plan_error` or None."""
    plan = sz.get("deployment_plan") or {}
    if not plan:
        return None, "the deployment-count plan was not run", "absent"
    if plan.get("error"):
        return None, str(plan["error"]), "plan_error"
    bars = [bar for bar in (plan.get("bars") or []) if isinstance(bar, dict)]
    if not bars:
        return None, "the deployment-count plan has no bars", "absent"
    return bars[0], None, None


def classify_groups(bar: dict) -> dict:
    """Split a bar's groups into priced, left out by the headline, nothing to price, and failed."""
    priced, left_out, nothing, failed = [], [], [], []
    for group in bar.get("groups") or []:
        if not isinstance(group, dict):
            continue
        if _num(group.get("monthly")) is not None:
            # A price on a project that cannot be tied to a solution cannot be checked against what the
            # headline quoted, so it is not counted as priced. Nothing defaults it to Observability.
            (priced if group.get("solution") else failed).append(group)
        elif group.get("left_out_of_quote"):
            left_out.append(group)
        elif (
            (_num(group.get("bulk_gb_day")) or 0) <= 0 and str(group.get("unpriced_reason") or _NOTHING_TO_PRICE) == _NOTHING_TO_PRICE
            # A Search project is priced on its store, not its bulk, so no bulk never means nothing to price.
            and group.get("solution") != "search"
        ):
            nothing.append(group)
        else:
            failed.append(group)
    return {"priced": priced, "left_out": left_out, "nothing": nothing, "failed": failed}


def _names(groups: list[dict], limit: int = 6) -> list[str]:
    out: list[str] = []
    for group in groups:
        out.extend(str(name) for name in (group.get("names") or []) if name)
    return out[:limit]


def ceiling_lines(groups: list[dict], floor_lines: list[dict]) -> list[dict]:
    """One line per solution and region, from the priced groups at the ceiling.

    Same shape as a floor quote line, so Line agreement and Year agreement read it unchanged. A group's
    monthly already carries its share of Search EIS. A Search line's annual is derived from that monthly,
    as the floor's Search line is. Another solution's annual is the sum of its sheets' own annual cells,
    and is derived from the unrounded monthly (`annual_derived`) when any sheet did not return one.
    """
    floor_by_solution: dict[str, dict] = {}
    for line in floor_lines:
        floor_by_solution.setdefault(str(line.get("solution")), line)
    buckets: dict[tuple[str, str], dict] = {}
    for group in groups:
        monthly = _num(group.get("monthly"))
        if not monthly:
            continue
        solution = str(group["solution"])
        region = str(group.get("region") or "")
        bucket = buckets.setdefault((solution, region), {
            "monthly": 0.0, "unrounded": 0.0, "year1": 0.0, "steady": 0.0, "sheet_annual": True, "projects": 0,
        })
        bucket["monthly"] += monthly
        unrounded = _num(group.get("monthly_unrounded"))
        bucket["unrounded"] += monthly if solution == "search" or unrounded is None else unrounded
        year1, steady = _num(group.get("annual_year1")), _num(group.get("annual_steady_state"))
        if year1 is None or steady is None:
            bucket["sheet_annual"] = False
        else:
            bucket["year1"] += year1
            bucket["steady"] += steady
        bucket["projects"] += 1
    order = {"search": 0, "observability": 1, "security": 2}
    lines = []
    for (solution, region), b in sorted(buckets.items(), key=lambda kv: (order.get(kv[0][0], 9), kv[0][1])):
        floor = floor_by_solution.get(solution) or {}
        label = "Search Serverless, performant" if solution == "search" else f"{solution.title()} Serverless"
        monthly = round(b["monthly"], 2)
        derived = solution == "search" or not b["sheet_annual"]
        if derived:
            year1 = steady = round(b["unrounded"] * 12, 2) if solution != "search" else round(monthly * 12, 2)
        else:
            year1, steady = round(b["year1"], 2), round(b["steady"], 2)
        lines.append({
            "solution": solution,
            "region": region or None,
            "source": f"{label}, {region}" if region else label,
            "monthly": monthly,
            "monthly_unrounded": round(b["unrounded"], 4),
            "annual_year1": year1,
            "annual_steady_state": steady,
            "annual_derived": bool(derived and solution != "search"),
            "retention_months": floor.get("retention_months"),
            "projects": b["projects"],
            "url": None,
        })
    return lines


def ceiling_basis(sz: dict, by_solution: dict, floor_lines: list[dict], floor_total: float) -> dict:
    """The headline's basis, before anything is printed.

    `monthly` is the estimator part of the headline (no ML capacity). `model` is `1to1` when the Ceiling bar
    is whole, and `floor` with a `reason` and a `kind` when it is not.
    """
    out = {
        "model": "floor", "reason": None, "kind": None, "projects": None, "monthly": None,
        "lines": [], "annual_year1": None, "annual_steady_state": None, "unpriced": [], "left_out": [], "reused": False,
    }
    bar, reason, kind = raw_ceiling(sz)
    if bar is None:
        out.update(reason=reason, kind=kind)
        return out
    if bar.get("reused_headline"):
        # One project in all: the ceiling is the headline sheet.
        if floor_total <= 0:
            out.update(reason="the one-project-per-deployment plan was not priced", kind="unpriced")
            return out
        lines = [dict(line) for line in floor_lines]
        out.update(model="1to1", projects=bar.get("projects") or 1, monthly=round(float(floor_total), 2), lines=lines, reused=True)
    else:
        if bar.get("monthly") is None:
            out.update(reason=bar.get("unpriced_reason") or "the one-project-per-deployment plan was not priced", kind="unpriced")
            return out
        parts = classify_groups(bar)
        out["left_out"] = _names(parts["left_out"])
        if parts["failed"]:
            every = _names(parts["failed"], 10**6)
            shown = ", ".join(every[:6]) + (f" and {len(every) - 6} more" if len(every) > 6 else "")
            out.update(
                reason=(
                    f"{len(parts['failed'])} of {len(bar.get('groups') or [])} projects at the ceiling had no price, or could not be tied to a solution "
                    f"({shown}), so their sum is not the one-project-per-deployment price"
                ),
                kind="gap", unpriced=every[:12],
            )
            return out
        lines = ceiling_lines(parts["priced"], floor_lines)
        if not lines:
            out.update(reason="no project at the ceiling has a price", kind="unpriced")
            return out
        out.update(
            model="1to1", projects=bar.get("projects"), lines=lines,
            monthly=round(sum(float(group["monthly"]) for group in parts["priced"]), 2),
        )
    annual = [line for line in out["lines"] if isinstance(line.get("annual_year1"), (int, float)) and isinstance(line.get("annual_steady_state"), (int, float))]
    if annual and len(annual) == len(out["lines"]):
        out["annual_year1"] = round(sum(float(line["annual_year1"]) for line in annual), 2)
        out["annual_steady_state"] = round(sum(float(line["annual_steady_state"]) for line in annual), 2)
    return out


def _quoted_pairs(by_solution: dict) -> tuple[set[str], set[tuple[str, str]]]:
    """The solutions the headline quoted, and the (solution, region) pairs it priced from their own read-back."""
    solutions: set[str] = set()
    pairs: set[tuple[str, str]] = set()
    for solution, blk in by_solution.items():
        if "quotable" not in str(blk.get("pricing") or "") or float(blk.get("total_mo") or 0) <= 0:
            continue
        solutions.add(solution)
        for row in blk.get("by_region") or []:
            if row.get("monthly") not in (None, 0) and "rejected" not in str(row.get("pricing") or "") and row.get("region"):
                pairs.add((solution, str(row["region"])))
    return solutions, pairs


def headline_facts(basis: dict, sz: dict, by_solution: dict, printed_mo, ml_mo) -> dict:
    """The facts the Headline basis check reads, rebuilt from the raw plan groups.

    `expected_mo` is the sum of the ceiling groups plus the ML line, added up here and not read from the bar's
    own total or from `basis`. `printed_mo` is what `savings.serverless_mo` carries.
    """
    if basis.get("model") != "1to1":
        return {"applies": False, "model": basis.get("model"), "reason": basis.get("reason"), "kind": basis.get("kind")}
    bar, _reason, _kind = raw_ceiling(sz)
    ml = float(ml_mo or 0)
    if basis.get("reused"):
        # One project: nothing to re-sum. The headline is the floor sheet, which the other checks cover.
        return {"applies": True, "model": "1to1", "reused": True, "printed_mo": _num(printed_mo), "expected_mo": round(float(basis["monthly"]) + ml, 2),
                "unpriced": [], "missing": [], "extra": [], "projects": basis.get("projects")}
    parts = classify_groups(bar or {})
    expected = round(sum(float(g["monthly"]) for g in parts["priced"]) + ml, 2)
    quoted_solutions, quoted_pairs = _quoted_pairs(by_solution)
    ceiling_solutions = {str(g["solution"]) for g in parts["priced"] if _num(g.get("monthly"))}
    ceiling_pairs = {(str(g["solution"]), str(g.get("region") or "")) for g in parts["priced"] if _num(g.get("monthly")) and g.get("region")}
    missing = sorted(f"{s}" for s in quoted_solutions - ceiling_solutions)
    extra = sorted(f"{s}" for s in ceiling_solutions - quoted_solutions)
    region_solutions = {s for s, _r in quoted_pairs}
    missing += sorted(f"{s} in {r}" for s, r in quoted_pairs - ceiling_pairs if s in ceiling_solutions)
    extra += sorted(f"{s} in {r}" for s, r in ceiling_pairs - quoted_pairs if s in region_solutions and s in quoted_solutions)
    return {
        "applies": True, "model": "1to1", "reused": False,
        "printed_mo": _num(printed_mo), "expected_mo": expected,
        "unpriced": _names(parts["failed"]), "missing": missing, "extra": extra, "projects": basis.get("projects"),
    }


def apply_one_to_one(savings: dict, region_support: dict, basis: dict, ml_eis_mo, floor_quotes: list[dict], floor_projects=None) -> dict:
    """Make the ceiling the headline in `savings`, and return `pricing_model`.

    The floor is the sum of the per-region estimator sheets the sheet checks were run on. It is captured before
    `savings` is rewritten and stays beside the headline as the consolidation option. When the ceiling is not
    whole, `savings` is left as the floor and the model says why.
    """
    floor_mo = savings.get("serverless_mo")
    annuals_ok = floor_quotes and all(isinstance(q.get("annual_year1"), (int, float)) and isinstance(q.get("annual_steady_state"), (int, float)) for q in floor_quotes)
    floor_option = {
        "projects": floor_projects,
        "serverless_mo": floor_mo,
        "list_mo": savings.get("list_mo"),
        "list_yr": savings.get("list_yr"),
        "list_pct": savings.get("list_pct"),
        "annual_year1": round(sum(float(q["annual_year1"]) for q in floor_quotes), 2) if annuals_ok else None,
        "annual_steady_state": round(sum(float(q["annual_steady_state"]) for q in floor_quotes), 2) if annuals_ok else None,
        "quotes": [dict(q) for q in floor_quotes],
    }
    if basis.get("model") != "1to1" or floor_mo is None:
        return {
            "model": "floor", "reason": basis.get("reason") or "the one-project-per-deployment plan was not priced",
            "kind": basis.get("kind"), "unpriced": basis.get("unpriced") or [], "floor": floor_option,
        }
    one = round(float(basis["monthly"]) + float(ml_eis_mo or 0), 2)
    savings["serverless_mo"] = one
    if savings.get("ech_list_mo"):
        ech = float(savings["ech_list_mo"])
        savings["list_mo"] = round(ech - one, 2)
        savings["list_yr"] = round((ech - one) * 12, 2)
        savings["list_pct"] = round(100 * (ech - one) / ech, 1)
    stays = region_support.get("stays_on_ech_mo")
    if stays and region_support.get("with_stays") and savings.get("ech_list_mo") is not None:
        floor_option["with_stays"] = dict(region_support["with_stays"])
        after = round(one + float(stays), 2)
        today = round(float(savings["ech_list_mo"]) + float(stays), 2)
        region_support["with_stays"] = {
            "serverless_plus_stays_mo": after,
            "ech_today_mo": today,
            "delta_mo": round(today - after, 2),
            "delta_pct": round(100 * (today - after) / today, 1) if today else None,
        }
    return {
        "model": "1to1",
        "projects": basis.get("projects"),
        "estimator_mo": basis["monthly"],
        "annual_year1": basis.get("annual_year1"),
        "annual_steady_state": basis.get("annual_steady_state"),
        "lines": basis["lines"],
        "left_out": basis.get("left_out") or [],
        "floor": floor_option,
    }


def apply_peak_month(savings: dict, region_support: dict, pricing_model: dict, priced_months: dict | None) -> dict | None:
    """Compare serverless with the latest complete month, not the average of the window.

    The comparison has to be what the account pays now, because the serverless estimate is sized on the
    current measured workload. A bill that grew over the window makes the average sit far below that, so
    the average is not the comparison; the latest complete month is.

    When that month is also the highest of the window the comparison is a peak, and `basis` says so. When
    an earlier month billed more -- the bill fell back, or one month carried a backfill or a migration --
    that earlier figure is spend the account has already stopped paying. Comparing serverless against it
    would overstate the reduction by however far the bill has since dropped, so it is never the headline.
    `highest_month` keeps it on the record either way.

    `priced_months` is written back too (`comparison`, `comparison_basis`), so the brief names one basis.
    `savings`, the floor option and `with_stays` are all restated against the chosen month, so the cover,
    the 1:1 page and the floor page show the same gap. The window average stays beside it as `ech_window_mo`.

    Returns the block, or None when there is nothing to restate (no priced months, no serverless price,
    or no ECH comparison): `savings` is then left exactly as it was.
    """
    months = [row for row in ((priced_months or {}).get("months") or []) if isinstance(row, dict) and isinstance(row.get("cost"), (int, float))]
    one = savings.get("serverless_mo")
    if not months or one is None or savings.get("ech_list_mo") is None:
        return None

    def billed(row: dict) -> float:
        """The month's whole ECH bill: what the quote compares plus what stays on ECH."""
        return float(row["cost"]) + float(row.get("stays_on_ech") or 0)

    latest = months[-1]
    highest = max(months, key=billed)
    at_peak = billed(latest) >= billed(highest)
    ech = round(float(latest["cost"]), 2)
    stays = round(float(latest.get("stays_on_ech") or 0), 2)
    if ech <= 0:
        return None
    block = {
        "month": latest.get("month"),
        "cost": ech,
        "stays_on_ech": stays,
        "basis": "peak_complete_month" if at_peak else "latest_complete_month",
        "at_peak": at_peak,
        "highest_month": highest.get("month"),
        "highest_mo": round(float(highest["cost"]), 2),
        "months": [{"month": r.get("month"), "cost": r.get("cost"), "stays_on_ech": r.get("stays_on_ech") or 0} for r in months],
        "window_avg_mo": savings.get("ech_list_mo"),
    }

    def restate(target: dict, serverless_mo) -> None:
        if serverless_mo is None:
            return
        target["list_mo"] = round(ech - float(serverless_mo), 2)
        target["list_yr"] = round((ech - float(serverless_mo)) * 12, 2)
        target["list_pct"] = round(100 * (ech - float(serverless_mo)) / ech, 1)

    savings["ech_window_mo"] = savings["ech_list_mo"]
    savings["ech_list_mo"] = ech
    savings["ech_peak"] = block
    # The priced-months block names the figure the cover compares, so it agrees with `savings.ech_peak`. Its
    # `average` stays as the record of the window.
    if isinstance(priced_months, dict):
        priced_months["comparison"] = ech
        priced_months["comparison_basis"] = block["basis"]
    restate(savings, one)
    floor = (pricing_model or {}).get("floor")
    if isinstance(floor, dict):
        restate(floor, floor.get("serverless_mo"))
        if stays and floor.get("serverless_mo") is not None and floor.get("with_stays"):
            floor["with_stays"] = _with_stays(ech, stays, float(floor["serverless_mo"]))
    if stays and region_support.get("with_stays") is not None:
        region_support["with_stays"] = _with_stays(ech, stays, float(one))
    return block


def apply_window_average(savings: dict, priced_months: dict | None) -> None:
    """`--ech-scope all`: the cover compares the whole quote window, not a month. Say so in the brief.

    `apply_peak_month` does not run for this scope, so `ech_recent_months_priced` would otherwise keep naming
    a three-month average or a latest month that the cover does not use.
    """
    if isinstance(priced_months, dict) and savings.get("ech_list_mo") is not None:
        priced_months["comparison"] = savings["ech_list_mo"]
        priced_months["comparison_basis"] = "window_average"


def _with_stays(ech: float, stays: float, serverless_mo: float) -> dict:
    today = round(ech + stays, 2)
    after = round(serverless_mo + stays, 2)
    return {
        "serverless_plus_stays_mo": after,
        "ech_today_mo": today,
        "stays_mo": stays,
        "delta_mo": round(today - after, 2),
        "delta_pct": round(100 * (today - after) / today, 1) if today else None,
    }
