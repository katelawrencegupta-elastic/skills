#!/usr/bin/env python3
"""PDF export of both canvases (account analysis §0–10 + consolidation savings §11).

Canvases are live React apps and can't be printed headlessly, so this renders the same
sections, in the same order, from `<key>_account.json` into print-ready HTML (inline SVG
charts, stdlib only) and prints them with headless Chrome:

  <key>_Account_analysis.{html,pdf}
  <key>_full retention_bulk_serverless_consolidation_plan.{html,pdf}
  <key>_full retention_k360_serverless_consolidation_plan.{html,pdf}   (--k360-ingest)

Every file is written to the run folder root. There is no per-retention PDF folder.

  python render_pdf.py --account-json serverless_analyzer/diag_artifacts/<key>/<key>_account.json [--skip-pdf] [--only account|consolidation]

Chrome: $CHROME_PATH, else /Applications/Google Chrome.app or Chromium.app.
"""
from __future__ import annotations

import argparse
import calendar
import html
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path

from analyze import component_summary, display_solution

# Elastic brand: blue, pink, teal, yellow, then ink and danger for extra series.
PALETTE = ["#0B64DD", "#00BFB3", "#F04E98", "#153385", "#F5A700", "#BD271E", "#69707D", "#48A0FF", "#007A73", "#C78A00"]
TONE = {"high": "#BD271E", "medium": "#8A6100", "low": "#0B64DD", "danger": "#BD271E", "warning": "#8A6100", "info": "#0B64DD", "success": "#007A73", "neutral": "#69707D"}

ACCOUNT_SUFFIX = "Account_analysis"
APPENDIX_SUFFIX = "serverless_consolidation_analysis_appendix"
CONSOLIDATION_SUFFIX = "Serverless_consolidation_bulk_savings"
DIAGNOSTICS_SUFFIX = "Serverless_consolidation_from_diagnostics"
K360_BACKUP_SUFFIX = "Serverless_consolidation_from_k360"
# Every PDF is written to the run folder root. Earlier runs filed consolidation PDFs
# in these two folders under the run folder; a new export empties and removes them.
LEGACY_PDF_FOLDERS = ("full_retention", "30d")
CONSOLIDATION_PLAN_MARK = "_serverless_consolidation_plan."


def retire_legacy_pdf_folders(folder: Path) -> list[str]:
    """Move consolidation reports out of `full_retention/` and `30d/` into the run folder.

    Only the two folders directly under the run folder are touched. A report that
    is already in the run folder and is at least as new wins, and the older copy is
    removed. Otherwise the report is moved up. A folder is removed once it is empty;
    one that still holds anything else is left alone. Returns the names moved.
    """
    moved: list[str] = []
    for name in LEGACY_PDF_FOLDERS:
        legacy = folder / name
        if not legacy.is_dir() or legacy.is_symlink():
            continue
        for item in sorted(legacy.iterdir()):
            if not item.is_file() or CONSOLIDATION_PLAN_MARK not in item.name:
                continue
            target = folder / item.name
            if target.is_file() and target.stat().st_mtime >= item.stat().st_mtime:
                item.unlink()
                continue
            item.replace(target)
            _seal_file(target)
            moved.append(item.name)
        leftovers = [child for child in legacy.iterdir() if child.name != ".DS_Store"]
        if not leftovers:
            (legacy / ".DS_Store").unlink(missing_ok=True)
            try:
                legacy.rmdir()
            except OSError:
                pass
    return moved


def consolidation_pdf_stem(run_key: str, kind: str) -> str:
    """<customer>_<date>_<full retention|30d>_<bulk|compression-applied>_serverless_consolidation_plan.

    A K360 backup uses k360 in the basis slot so it does not replace the bulk PDF.
    """
    if kind.endswith("_30d"):
        retention = "30d"
        basis_src = kind[: -len("_30d")]
    else:
        retention = "full retention"
        basis_src = kind
    if "compression" in basis_src:
        basis = "compression-applied"
    elif "k360" in basis_src:
        basis = "k360"
    else:
        basis = "bulk"
    return f"{run_key}_{retention}_{basis}_serverless_consolidation_plan"


def _from_diagnostics(acc: dict) -> bool:
    c = acc.get("consolidation") or {}
    return c.get("source") == "diagnostics" or (acc.get("sizing") or {}).get("ingest_source") == "diagnostics"


# --------------------------------------------------------------------------- formatting
def esc(x) -> str:
    return html.escape("—" if x is None else str(x))


def n0(x) -> str:
    try:
        return f"{float(x):,.0f}"
    except (TypeError, ValueError):
        return "—"


def n1(x) -> str:
    try:
        return f"{float(x):,.1f}"
    except (TypeError, ValueError):
        return "—"


def usd(x) -> str:
    try:
        return f"${float(x):,.0f}"
    except (TypeError, ValueError):
        return "—"


def _horizon_cell(h: dict) -> str:
    """3- or 6-month projection cell: ECU by date, remaining balance, contract $."""
    bits = [f"{n0(h.get('ecu'))} ECU by {h.get('as_of')}"]
    if h.get("balance") is not None:
        bits.append(f"balance {n0(h.get('balance'))}")
    if h.get("usd") is not None:
        bits.append(usd(h.get("usd")))
    return " · ".join(bits)


def pct(x) -> str:
    return "—" if x is None else f"{x}%"


def _missing_diag_notes(cov: dict) -> list[str]:
    """Page 1 note naming every active deployment that has no diagnostic bundle in this estimate."""
    cov = cov or {}
    failed = [r for r in (cov.get("download_failed") or []) if isinstance(r, dict)]
    names = [str(r.get("name")) for r in failed if r.get("name")]
    for n in cov.get("fallback_names") or []:
        if n and str(n) not in names:
            names.append(str(n))
    count = max(len(names), int(float(cov.get("missing_diagnostics") or cov.get("k360_fallback") or 0)), len(failed))
    if not count:
        return []
    shown = ", ".join(names[:8]) + (f" and {len(names) - 8} more" if len(names) > 8 else "")
    noun = "deployment is" if count == 1 else "deployments are"
    why = "its diagnostic bundle could not be downloaded after retries" if failed and len(failed) >= count else "no diagnostic bundle was available"
    tail = f" ({shown})" if shown else ""
    return [f"Missing diagnostics: {count} active {noun} not measured{tail} because {why}. They are on neither side of the comparison: no ingest or stored GB in the estimate, and with the default scope no bill in the ECH figure."]


def _estimation_limit_notes(cov: dict) -> list[str]:
    """Short cover notes for measurement limits recorded by the diagnostic pass."""
    labels = {
        "retention_unmeasured": "Diagnostic retention is missing for some measured bulk; those rows are excluded from the weighted retention month.",
        "retention_unaged": "Some retained data has no ILM delete phase and no data-stream retention; it is left out of the retention month, with no default age assumed.",
        "retention_month_missing": "No retention age could be ascertained, so no retention month was written and Observability and Security were not quoted.",
        "retention_capped": "Retention is above the estimator's 36 months, so 36 was written and retained data is understated.",
        "retention_skew": "The store-weighted retention month is well above the age weighted by each deployment's bulk, so Observability and Security may be overpriced.",
        "duplicate_bundle": "A deployment had more than one diagnostic bundle. The newest was read.",
        "diagnostic_bundle_unreadable": "Some diagnostic bundles could not be read, so those deployments have no measurement.",
        "short_diagnostic_window": "Some diagnostic bulk rates came from nodes up for under two days.",
        "bulk_rate_fallback": "Some bulk rates were estimated without a measured ILM write phase.",
        "unrated_ingest": "Some stored indices took writes but have no measured ingest rate; the quote may understate ingest.",
        "assumed_observability_mix": "The Observability logs/metrics split uses the 90/10 assumption because product classification was unavailable.",
        "eis_quote_pace_proxy": "EIS uses complete fetched-period deployment totals scaled by account pace because exact daily data was unavailable or failed reconciliation.",
        "eis_data_incomplete": "EIS was omitted because complete filtered deployment billing totals could not be verified.",
    }
    return [labels[row.get("code")] for row in (cov or {}).get("estimation_limits") or [] if row.get("code") in labels]


def _excluded_notes(record) -> list[str]:
    """Page 1 note naming deployments the run left out by id."""
    deps = (record or {}).get("deployments") or []
    if not deps:
        return []
    named = ", ".join(f"{d.get('name')} ({d.get('id')})" for d in deps[:8]) + (f" and {len(deps) - 8} more" if len(deps) > 8 else "")
    noun = "deployment was" if len(deps) == 1 else "deployments were"
    return [f"Excluded by id: {len(deps)} {noun} left out of billing, ingest, the project counts and every estimate: {named}. Their ECU is removed using each month's share of org ECU."]


def _increase(x) -> bool:
    """Serverless costs more than ECH: the cover says increase and the arrow points up."""
    return isinstance(x, (int, float)) and not isinstance(x, bool) and x < 0


def _delta_word(cost, *, neutral: bool = False) -> str:
    if neutral and not _increase(cost):
        return "difference"
    return "increase" if _increase(cost) else "reduction"


def _delta_usd(value) -> str:
    """Dollar amount of a change. The word (increase or reduction) carries the sign."""
    return usd(abs(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else value)


def _delta_pct(value) -> str:
    return pct(abs(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else value)


def _delta_tone(cost) -> str:
    return "danger" if _increase(cost) else "success"


def run_is_draft(acc: dict) -> bool:
    """Whether a run is not verified: a dirty tree, a partial run, an ingest override, or a failed integrity check.

    Every PDF of the run takes the same answer, so the watermark cannot be on one document and missing from the next.
    """
    m = acc.get("meta") or {}
    integrity = (acc.get("consolidation") or {}).get("integrity") or {}
    return bool(
        (m.get("method") or {}).get("uncommitted_changes") or m.get("draft") or m.get("ingest_overrides")
        or integrity.get("passed") is False
    )


def _method_bit(meta: dict) -> str:
    """The commit that produced this report, so a PDF can be tied to its method.

    A dirty checkout or a partial sizing adds DRAFT. The uncommitted phrase stays
    so a reader can see both the commit and that the tree was not clean.
    """
    method = (meta or {}).get("method") or {}
    commit = method.get("commit")
    dirty = bool(method.get("uncommitted_changes") or (meta or {}).get("draft") or (meta or {}).get("ingest_overrides"))
    parts = []
    if commit:
        parts.append(f" · method {esc(commit)}")
        if method.get("uncommitted_changes"):
            parts.append(" + uncommitted changes")
    if dirty:
        parts.append(" · DRAFT")
    return "".join(parts)


def _window_bill(c: dict):
    """The whole org's billed month for the quote window. The compared ECH figure can be a part of it."""
    basis = (c or {}).get("basis") or {}
    return basis.get("ech_window_ecu") if basis.get("ech_window_ecu") is not None else basis.get("ech_monthly_ecu")


def _scope_is_partial(c: dict) -> bool:
    """True when the compared ECH figure is less than the whole window's bill."""
    scope = (c or {}).get("ech_scope") or {}
    if scope.get("status") == "unavailable":
        return False
    try:
        return bool(scope) and abs(float(scope.get("in_comparison_mo") or 0) - float(scope.get("window_mo") or 0)) > 0.5
    except (TypeError, ValueError):
        return False


def _scope_reminder(c: dict) -> str | None:
    """One line for a page that shows every roster deployment beside the compared figure."""
    scope = (c or {}).get("ech_scope") or {}
    if scope.get("status") == "unavailable":
        return "The ECH deployment-scoped comparison is unavailable because daily deployment billing could not be verified."
    if not _scope_is_partial(c):
        return None
    return (
        f"The figures on this page cover every deployment on the roster, {usd(scope.get('window_mo'))}/mo billed in the window. "
        + (
            f"The cover compares {usd(((c or {}).get('savings') or {}).get('ech_list_mo'))}/mo of it, the peak month ({_month_label(((c or {}).get('savings') or {}).get('ech_peak', {}).get('month'))})."
            if isinstance(((c or {}).get("savings") or {}).get("ech_peak"), dict) else
            f"The cover compares {usd(scope.get('in_comparison_mo'))}/mo of it."
        )
    )


def _scope_note(c: dict) -> str | None:
    """Page 1: which billed cost is the ECH side, and what was left out of the comparison."""
    scope = (c or {}).get("ech_scope") or {}
    if not scope:
        return None
    if scope.get("status") == "unavailable":
        return "ECH billed cost could not be compared by deployment because daily Cloud Tracker deployment billing was incomplete or unreconciled. The comparison is omitted. " + esc(scope.get("reason") or "")
    # A workload that stays on ECH has its own callout, so it is not listed again as unpriced.
    unpriced = [row for row in (scope.get("unpriced") or []) if not row.get("stays_on_ech")]
    shown = ", ".join(f"{esc(row.get('name'))} ({usd(row.get('ecu_mo'))}/mo)" for row in unpriced[:3])
    more = "" if len(unpriced) <= 3 else f", and {len(unpriced) - 3} more"
    if scope.get("scope") == "priced":
        left = []
        if unpriced:
            by_reason: dict[str, int] = {}
            for row in unpriced:
                by_reason[str(row.get("reason"))] = by_reason.get(str(row.get("reason")), 0) + 1
            why = "; ".join(f"{esc(reason)}: {n}" for reason, n in sorted(by_reason.items(), key=lambda kv: -kv[1])[:3])
            left.append(f"{_count_label(len(unpriced), 'deployment')} with no serverless price, {usd(scope.get('unpriced_mo'))}/mo ({why}). Largest: {shown}{more}")
        if float(scope.get("serverless_mo") or 0) > 0:
            left.append(f"existing serverless projects, {usd(scope.get('serverless_mo'))}/mo")
        if float(scope.get("other_mo") or 0) >= 0.5:
            left.append(f"lines with no deployment on the roster, {usd(scope.get('other_mo'))}/mo")
        note = (
            f"ECH billed cost here is the {_count_label(scope.get('priced_deployments'), 'deployment')} that got a serverless price: "
            f"{usd(scope.get('in_comparison_mo'))}/mo of the {usd(scope.get('window_mo'))}/mo billed in the window."
        )
        peak = ((c or {}).get("savings") or {}).get("ech_peak")
        if isinstance(peak, dict):
            note += (
                f" The cover compares the peak month, {_month_label(peak.get('month'))}, at {usd(peak.get('cost'))}/mo for those deployments, "
                f"not the {usd(scope.get('in_comparison_mo'))}/mo window average."
            )
        return note + (" Not compared: " + "; ".join(left) + "." if left else " Nothing was left out.")
    note = f"ECH billed cost here is the whole billing window, {usd(scope.get('in_comparison_mo'))}/mo"
    if not scope.get("keep_serverless_spend") and float(scope.get("serverless_mo") or 0) > 0:
        note += f", less {usd(scope.get('serverless_mo'))}/mo of existing serverless projects"
    note += "."
    if unpriced:
        note += (
            f" It still includes {_count_label(len(unpriced), 'deployment')} with no serverless price, {usd(scope.get('unpriced_mo'))}/mo "
            f"({shown}{more}). Nothing on the serverless side replaces that bill, so "
            + ("the increase is understated by it." if _increase(((c or {}).get("savings") or {}).get("list_mo")) else "the reduction is overstated by it.")
        )
    return note


def _roster_bit(c: dict) -> str:
    """How long the billing window behind the deployment count is, as a sentence."""
    days = ((c or {}).get("basis") or {}).get("quote_lookback_days")
    if days:
        return f"Each is {int(days)} days of complete billing."
    return "Each billed in the quote window."


def _roster_days(c: dict) -> str:
    days = ((c or {}).get("basis") or {}).get("quote_lookback_days")
    return f"the last {int(days)} days of complete billing" if days else "the quote window"


def _reduction(x) -> bool:
    """A positive reduction is a discount. Zero and a higher serverless price get no arrow."""
    return isinstance(x, (int, float)) and not isinstance(x, bool) and x > 0


def table(headers: list[str], rows: list[list], align: list[str] | None = None, tones: list[str | None] | None = None, *, boxed: bool = False) -> str:
    align = align or ["left"] + ["right"] * (len(headers) - 1)
    th = "".join(f"<th style='text-align:{a}'>{esc(h)}</th>" for h, a in zip(headers, align))
    body = []
    for i, r in enumerate(rows):
        tone = (tones or [None] * len(rows))[i] if tones else None
        if tone == "warning":
            style = " style='background:#FFF8E6'"
        elif tone == "danger":
            style = " style='background:#FDECEC;color:#BD271E'"
        elif tone == "muted":
            style = " style='background:#EEF0F3;color:#8B93A1'"
        elif tone:
            style = f" style='background:{TONE[tone]}18'"
        else:
            style = ""
        body.append(f"<tr{style}>" + "".join(f"<td style='text-align:{a}'>{c if isinstance(c, Raw) else esc(c)}</td>" for c, a in zip(r, align)) + "</tr>")
    cls = " class='boxed'" if boxed else ""
    return f"<div class='tbl'><table{cls}><thead><tr>{th}</tr></thead><tbody>{''.join(body)}</tbody></table></div>"


class Raw(str):
    """Pre-escaped HTML cell."""


def link(url: str | None, label: str) -> Raw:
    return Raw(f"<a href='{html.escape(url)}'>{esc(label)}</a>") if url else Raw(esc(label))


def stat(value, label, tone: str | None = None, tag: str | None = None, *, estimate: bool = False, down: bool = False, up: bool = False) -> str:
    color = f" style='color:{TONE[tone]}'" if tone else ""
    tag_html = f"<span class='tag{'' if estimate else ' fact'}'>{esc(tag)}</span>" if tag else ""
    mark = "<span class='down' aria-hidden='true'></span>" if down else ("<span class='up' aria-hidden='true'></span>" if up else "")
    return f"<div class='stat'><div class='v'{color}>{mark}{esc(value)}{tag_html}</div><div class='l'>{esc(label)}</div></div>"


def callout(title: str, body: str, tone: str = "info") -> str:
    return f"<div class='callout' style='border-left-color:{TONE.get(tone, TONE['info'])}'><b>{esc(title)}</b><div>{body}</div></div>"


def caption(text: str) -> str:
    return f"<div class='cap'>{esc(text)}</div>"


def search_on_notebook(acc: dict) -> bool:
    """True only when the run priced Search with --search-notebook. The Search estimator sheet is the default."""
    est = (((acc.get("sizing") or {}).get("estimators") or {}).get("search")) or {}
    return est.get("search_path") == "notebook"


def search_source_text(acc: dict) -> str:
    """How the report names the Search price, from the engine the run used."""
    if search_on_notebook(acc):
        return "the es3 notebook's performant total"
    return "the performant total (G110) on the Search estimator sheet"


def estimator_label(text) -> str:
    """Plain name for a pricing source. Internal keys such as es3-estimator stay in the data."""
    low = str(text or "").strip().lower()
    if "es3" in low:
        return "Search Serverless, performant"
    if "security" in low and ("sheet" in low or "quotable" in low):
        return "Security Serverless"
    if low == "sheet" or ("observability" in low and ("sheet" in low or "quotable" in low)):
        return "Observability Serverless"
    if low.startswith("omitted"):
        return "Not priced"
    return str(text or "")


def bullets(items: list[str], *, columns: int = 1) -> str:
    lis = "".join(f"<li>{esc(x)}</li>" for x in items if x)
    if not lis:
        return ""
    cls = "notes"
    if columns == 2:
        cls += " cols2"
    elif columns == 3:
        cls += " cols3"
    elif columns == 4:
        cls += " cols4"
    elif columns >= 5:
        cls += " cols5"
    return f"<ul class='{cls}'>{lis}</ul>"


def section(title: str, body: str, *, new_page: bool = False) -> str:
    cls = "sec newpage" if new_page else "sec"
    return f"<section class='{cls}'><h2>{esc(title)}</h2>{body}</section>"


def grid(*cols: str, ratio: str | None = None, gap: str | None = None) -> str:
    tpl = ratio or " ".join(["1fr"] * len(cols))
    style = f"grid-template-columns:{tpl}"
    if gap:
        style += f";gap:{gap}"
    return f"<div class='grid' style='{style}'>" + "".join(f"<div>{c}</div>" for c in cols) + "</div>"


def panel(body: str) -> str:
    return f"<div class='panel'>{body}</div>"


# --------------------------------------------------------------------------- SVG charts
def _nice_max(v: float) -> float:
    if v <= 0:
        return 1.0
    e = 10 ** math.floor(math.log10(v))
    for m in (1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10):
        if m * e >= v:
            return m * e
    return 10 * e


def _short(v: float) -> str:
    a = abs(v)
    if a >= 1e6:
        return f"{v / 1e6:.1f}M"
    if a >= 1e3:
        return f"{v / 1e3:.0f}k"
    return f"{v:.0f}"


def _legend(names: list[str], colors: list[str] | None = None) -> str:
    colors = colors or PALETTE
    return "<div class='legend'>" + "".join(f"<span><i style='background:{colors[i % len(colors)]}'></i>{esc(n)}</span>" for i, n in enumerate(names)) + "</div>"


def _rgb(color: str) -> tuple[int, int, int]:
    h = color.lstrip("#")
    if len(h) == 3:
        h = "".join(ch * 2 for ch in h)
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _tint(color: str, toward: str, amount: float) -> str:
    a, b = _rgb(color), _rgb(toward)
    mixed = tuple(max(0, min(255, round(a[i] + (b[i] - a[i]) * amount))) for i in range(3))
    return "#{:02X}{:02X}{:02X}".format(*mixed)


def _vbar3d(x: float, y: float, w: float, h: float, fill: str, *, dx: float, dy: float, cap: bool) -> str:
    """One column: darker right face, lighter top face, front face at the value."""
    if w <= 0 or h <= 0.4:
        return ""
    light, dark = _tint(fill, "#FFFFFF", 0.45), _tint(fill, "#12141A", 0.34)
    front = f"<polygon points='{x:.1f},{y:.1f} {x + w:.1f},{y:.1f} {x + w:.1f},{y + h:.1f} {x:.1f},{y + h:.1f}' fill='{fill}'/>"
    side = (
        f"<polygon points='{x + w:.1f},{y:.1f} {x + w + dx:.1f},{y - dy:.1f} "
        f"{x + w + dx:.1f},{y + h - dy:.1f} {x + w:.1f},{y + h:.1f}' fill='{dark}'/>"
    )
    top = ""
    if cap:
        top = (
            f"<polygon points='{x:.1f},{y:.1f} {x + dx:.1f},{y - dy:.1f} "
            f"{x + w + dx:.1f},{y - dy:.1f} {x + w:.1f},{y:.1f}' fill='{light}'/>"
        )
    return side + top + front


def _hbar3d(x: float, y: float, w: float, h: float, fill: str, *, dx: float, dy: float) -> str:
    """One horizontal bar with a top face and an end face."""
    if w <= 0 or h <= 0.4:
        return ""
    light, dark = _tint(fill, "#FFFFFF", 0.45), _tint(fill, "#12141A", 0.34)
    front = f"<polygon points='{x:.1f},{y:.1f} {x + w:.1f},{y:.1f} {x + w:.1f},{y + h:.1f} {x:.1f},{y + h:.1f}' fill='{fill}'/>"
    top = (
        f"<polygon points='{x:.1f},{y:.1f} {x + dx:.1f},{y - dy:.1f} "
        f"{x + w + dx:.1f},{y - dy:.1f} {x + w:.1f},{y:.1f}' fill='{light}'/>"
    )
    end = (
        f"<polygon points='{x + w:.1f},{y:.1f} {x + w + dx:.1f},{y - dy:.1f} "
        f"{x + w + dx:.1f},{y + h - dy:.1f} {x + w:.1f},{y + h:.1f}' fill='{dark}'/>"
    )
    return top + end + front


def _axis_lines(cat: str) -> list[str]:
    """Split 'Serverless at contract rate' so the axis can stay horizontal."""
    if " at " not in cat or len(cat) <= 16:
        return [cat]
    head, tail = cat.split(" at ", 1)
    return [head, "at " + tail]


def bar_chart(categories: list[str], series: list[tuple[str, list[float]]], *, stacked: bool = False, width: int = 640, height: int = 230,
              ref: tuple[float, str] | None = None, show_values: bool = False, prefix: str = "", colors: list[str] | None = None, exact_values: bool = False,
              sublabels: list[str] | None = None, flat: bool = False) -> str:
    colors = colors or PALETTE
    dx, dy = 9.0, 6.0
    wrapped = [_axis_lines(c) for c in categories]
    longest = max((len(line) for lines in wrapped for line in lines), default=0)
    rotate_labels = len(categories) > 8 and longest > 6
    line_n = max((len(lines) for lines in wrapped), default=1)
    pb = 86 if rotate_labels else (64 if sublabels else 48) + (14 * (line_n - 1) if line_n > 1 else 0)
    pl, pr, pt = 58, 16 + dx, 18 + dy
    n = max(len(categories), 1)
    totals = [sum(s[1][i] or 0 for s in series) for i in range(n)] if stacked else [max((s[1][i] or 0) for s in series) for i in range(n)]
    vmax = _nice_max(max(totals + [ref[0] if ref else 0]))

    def lab(v: float) -> str:
        return f"{prefix}{n0(v) if exact_values else _short(v)}"

    # The left margin grows with the widest axis label, so "$300,000" is not clipped.
    pl = max(pl, int(14 + 7.4 * len(lab(vmax))))
    w, h = width - pl - pr, height - pt - pb

    out = [f"<svg viewBox='0 0 {width} {height}' width='100%' xmlns='http://www.w3.org/2000/svg' font-size='13' font-family='inherit'>"]
    for k in range(5):
        y = pt + h - h * k / 4
        out.append(f"<line x1='{pl}' x2='{pl + w}' y1='{y:.1f}' y2='{y:.1f}' stroke='#D3DAE6'/><text x='{pl - 8}' y='{y + 4:.1f}' text-anchor='end' fill='#69707D'>{lab(vmax * k / 4)}</text>")
    slot = w / n
    groups = 1 if stacked else max(len(series), 1)
    bw = slot * 0.72 / groups
    depth = 0.0 if flat else min(dx, max(4.0, bw * 0.28))
    rise = depth * dy / dx
    for i, cat in enumerate(categories):
        x0 = pl + slot * i + slot * 0.12
        if stacked:
            face = max(slot * (0.62 if flat else 0.58) - depth, 8)
            base = 0.0
            drawn: list[tuple[float, float, float, str, bool]] = []
            for j, (_, vals) in enumerate(series):
                v = float(vals[i] or 0)
                if v <= 0:
                    continue
                y = pt + h - h * (base + v) / vmax
                bh = h * v / vmax
                drawn.append((y, bh, v, colors[j % len(colors)], False))
                base += v
            if drawn:
                y, bh, v, fill, _ = drawn[-1]
                drawn[-1] = (y, bh, v, fill, True)
            for y, bh, _v, fill, cap in drawn:
                if flat:
                    out.append(f"<rect x='{x0:.1f}' y='{y:.1f}' width='{face:.1f}' height='{max(bh, 0.5):.1f}' fill='{fill}' stroke='#FFFFFF' stroke-width='1.5'/>")
                    if bh >= 17 and face >= 56:
                        ink = "#343741" if fill.upper() in ("#C9CED6", "#48A0FF", "#F5A700", "#00BFB3") else "#FFFFFF"
                        out.append(f"<text x='{x0 + face / 2:.1f}' y='{y + bh / 2 + 4:.1f}' text-anchor='middle' fill='{ink}' font-size='11' font-weight='600'>{lab(_v)}</text>")
                else:
                    out.append(_vbar3d(x0, y, face, bh, fill, dx=depth, dy=rise, cap=cap))
            if show_values and base:
                out.append(f"<text x='{x0 + face / 2:.1f}' y='{pt + h - h * base / vmax - rise - 4:.1f}' text-anchor='middle' fill='#343741' font-weight='700'>{lab(base)}</text>")
            lx = x0 + face / 2
        else:
            face = max(bw - depth - 3, bw * 0.62)
            lx = x0 + (bw * max(groups - 1, 0) + face) / 2
            for j, (_, vals) in enumerate(series):
                v = float(vals[i] or 0)
                bh = h * v / vmax
                x = x0 + bw * j
                y = pt + h - bh
                out.append(_vbar3d(x, y, face, bh, colors[j % len(colors)], dx=depth, dy=rise, cap=True))
                if show_values and v:
                    out.append(f"<text x='{x + face / 2:.1f}' y='{y - rise - 4:.1f}' text-anchor='middle' fill='#343741' font-weight='700'>{lab(v)}</text>")
        anchor = "end" if n > 8 or rotate_labels else "middle"
        lines = wrapped[i]
        rot = " transform='rotate(-32 {:.1f} {:.1f})'".format(lx, pt + h + 16) if rotate_labels or (n > 8 and max((len(c) for c in categories), default=0) > 6) else ""
        for li, line in enumerate(lines):
            y = pt + h + 16 + li * 13
            line_rot = " transform='rotate(-32 {:.1f} {:.1f})'".format(lx, y) if rot else ""
            cat_size = 11 if n >= 4 else 12
            out.append(f"<text x='{lx:.1f}' y='{y:.1f}' text-anchor='{anchor}' fill='#343741' font-size='{cat_size}'{line_rot}>{esc(line)}</text>")
        if sublabels and i < len(sublabels) and sublabels[i]:
            sy = pt + h + 16 + len(lines) * 13 + 2
            srot = " transform='rotate(-32 {:.1f} {:.1f})'".format(lx, sy) if rot else ""
            out.append(f"<text x='{lx:.1f}' y='{sy:.1f}' text-anchor='{anchor}' fill='#69707D' font-size='12'{srot}>{esc(sublabels[i])}</text>")
    if ref:
        y = pt + h - h * ref[0] / vmax
        out.append(f"<line x1='{pl}' x2='{pl + w}' y1='{y:.1f}' y2='{y:.1f}' stroke='#69707D' stroke-dasharray='4 3'/><text x='{pl + w}' y='{y - 4:.1f}' text-anchor='end' fill='#343741'>{esc(ref[1])}</text>")
    out.append("</svg>")
    legend = _legend([s[0] for s in series], colors) if len(series) > 1 else ""
    return "".join(out) + legend


def plan_hbar(rows: list[tuple[str, str, float]], *, ref: tuple[float, str] | None = None, width: int = 440, contract: list[float] | None = None, ech: tuple[float, str] | None = None, compact: bool = False, ech_grey: float = 0.0) -> str:
    """Horizontal bars for a tall column. Each row is (cut, project count, monthly dollars).

    The dollar amount sits on the bar. The project count is a column on the
    right, with one arrow pointing down beside that column. When `ech` is set,
    each cut draws serverless at list and that ECH bill, and the savings under
    the project count is the ECH bill minus serverless at list.
    """
    n = max(len(rows), 1)
    dx, dy = 8.0, 5.0
    label_w, count_w, arrow_w = 64, 96, 16
    plot_x = label_w
    plot_w = max(width - plot_x - count_w - arrow_w, 40)
    dual = ech is not None or contract is not None
    if compact and dual:
        row_h, bar_h, top, tail = (32, 9, 12, 12) if n >= 6 else (40, 10, 14, 14)
    elif dual:
        row_h, bar_h, top, tail = 72, 14, 22, 22
    else:
        row_h, bar_h, top, tail = 52, 22, 22, 22
    height = top + n * row_h + tail
    vals = [float(v or 0) for _, _, v in rows]
    if ech is not None:
        vals.append(float(ech[0]) + float(ech_grey or 0))
    if contract:
        vals.extend(float(v or 0) for v in contract)
    vmax = _nice_max(max(vals + ([ref[0]] if ref and ech is None else []) + [1]))
    out = [f"<svg viewBox='0 0 {width} {height}' width='100%' xmlns='http://www.w3.org/2000/svg' font-family='inherit'>"]
    if ref and ech is None:
        rx = plot_x + plot_w * min(float(ref[0]), vmax) / vmax
        anchor = "end" if rx > plot_x + plot_w * 0.55 else "start"
        lx = min(rx - 4, plot_x + plot_w - 4) if anchor == "end" else rx + 4
        out.append(
            f"<line x1='{rx:.1f}' x2='{rx:.1f}' y1='16' y2='{top + n * row_h - 8:.1f}' stroke='#69707D' stroke-dasharray='4 3'/>"
            f"<text x='{lx:.1f}' y='13' text-anchor='{anchor}' fill='#343741' font-size='12'>{esc(ref[1])}</text>"
        )
    count_x = plot_x + plot_w + 10

    def _money_bar(by: float, amount: float, fill: str) -> None:
        bw = plot_w * float(amount or 0) / vmax
        out.append(f"<rect x='{plot_x}' y='{by:.1f}' width='{plot_w:.1f}' height='{bar_h}' rx='3' fill='#EEF2F7'/>")
        face = max(bw - dx, 0)
        if bw > 0:
            out.append(_hbar3d(plot_x, by, max(face, 2), bar_h, fill, dx=dx, dy=dy))
        label = usd(amount)
        text_y = by + bar_h * 0.72
        size = 11 if dual else 12
        if face >= 78:
            out.append(
                f"<text x='{plot_x + face - 6:.1f}' y='{text_y:.1f}' text-anchor='end' fill='#ffffff' font-size='{size}' font-weight='700'>{label}</text>"
            )
        else:
            out.append(
                f"<text x='{plot_x + max(face, 0) + dx + 6:.1f}' y='{text_y:.1f}' text-anchor='start' fill='#343741' font-size='{size}' font-weight='700'>{label}</text>"
            )

    for i, (title, sub, v) in enumerate(rows):
        mid = top + i * row_h + row_h / 2
        if ech is not None:
            gap = 4
            _money_bar(mid - bar_h - gap / 2, float(v or 0), PALETTE[2])
            _money_bar(mid + gap / 2, float(ech[0]), PALETTE[0])
            if ech_grey and float(ech_grey) > 0:
                # ECH billed on deployments with no diagnostic bundle: shown, greyed, and not compared.
                gx = plot_x + plot_w * float(ech[0]) / vmax
                gw = plot_w * float(ech_grey) / vmax
                gy = mid + gap / 2
                out.append(f"<rect x='{gx:.1f}' y='{gy:.1f}' width='{max(gw, 1):.1f}' height='{bar_h}' rx='3' fill='#C9CED6'/>")
                if gw >= 120:
                    out.append(f"<text x='{gx + 6:.1f}' y='{gy + bar_h * 0.72:.1f}' fill='#343741' font-size='10'>+{usd(ech_grey)} unvalidated</text>")
        elif contract is not None:
            gap = 4
            _money_bar(mid - bar_h - gap / 2, float(v or 0), PALETTE[2])
            _money_bar(mid + gap / 2, float(contract[i] or 0), PALETTE[8])
        else:
            _money_bar(mid - bar_h / 2, float(v or 0), PALETTE[2])
        out.append(f"<text x='4' y='{mid + 4:.1f}' fill='#343741' font-size='13' font-weight='700'>{esc(title)}</text>")
        if sub:
            sub_y = mid - 2 if ech is not None else mid + 4
            out.append(f"<text x='{count_x:.1f}' y='{sub_y:.1f}' fill='#343741' font-size='12' font-weight='600'>{esc(sub)}</text>")
            if ech is not None:
                gap_usd = float(ech[0]) - float(v or 0)
                gap_label = f"−${abs(gap_usd):,.0f}" if gap_usd < 0 else f"${gap_usd:,.0f}"
                out.append(f"<text x='{count_x:.1f}' y='{mid + 14:.1f}' fill='#343741' font-size='11' font-weight='600'>{gap_label}</text>")
    if n >= 2 and any(sub for _, sub, _ in rows):
        ax = width - 8
        y_top = top + row_h / 2
        y_bot = top + (n - 1) * row_h + row_h / 2
        out.append(
            f"<line x1='{ax:.1f}' y1='{y_top:.1f}' x2='{ax:.1f}' y2='{y_bot - 8:.1f}' stroke='#69707D' stroke-width='1.6'/>"
            f"<polygon points='{ax - 4.5:.1f},{y_bot - 8:.1f} {ax + 4.5:.1f},{y_bot - 8:.1f} {ax:.1f},{y_bot + 1:.1f}' fill='#69707D'/>"
        )
    axis_y = top + n * row_h - 2
    out.append(f"<line x1='{plot_x}' x2='{plot_x + plot_w:.1f}' y1='{axis_y:.1f}' y2='{axis_y:.1f}' stroke='#D3DAE6'/>")
    out.append(f"<text x='{plot_x}' y='{axis_y + 14:.1f}' fill='#69707D' font-size='11'>$0</text>")
    out.append(f"<text x='{plot_x + plot_w:.1f}' y='{axis_y + 14:.1f}' text-anchor='end' fill='#69707D' font-size='11'>{usd(vmax)}</text>")
    out.append("</svg>")
    if ech is not None:
        if ech_grey and float(ech_grey) > 0:
            out.append(_legend(["Serverless at list", ech[1], "ECH with no diagnostic bundle, unvalidated"], [PALETTE[2], PALETTE[0], "#C9CED6"]))
        else:
            out.append(_legend(["Serverless at list", ech[1]], [PALETTE[2], PALETTE[0]]))
    elif contract is not None:
        out.append(_legend(["Serverless at list", "Serverless at contract rate"], [PALETTE[2], PALETTE[8]]))
    else:
        out.append(_legend(["Serverless at list"], [PALETTE[2]]))
    return "".join(out)


def hbar_chart(items: list[tuple[str, float]], *, width: int = 520, label_w: int = 150, show_pct_of: float | None = None) -> str:
    bh, gap, dx, dy = 18, 12, 6.0, 4.0
    height = len(items) * (bh + gap) + 10
    vmax = _nice_max(max([v for _, v in items] + [1]))
    w = width - label_w - 78 - dx
    out = [f"<svg viewBox='0 0 {width} {height}' width='100%' xmlns='http://www.w3.org/2000/svg' font-size='13' font-family='inherit'>"]
    for i, (lab, v) in enumerate(items):
        y = 8 + i * (bh + gap)
        bw = w * (v or 0) / vmax
        out.append(f"<text x='{label_w - 8}' y='{y + 14}' text-anchor='end' fill='#343741'>{esc(lab)}</text>")
        out.append(_hbar3d(label_w, y, max(bw, 0), bh, PALETTE[0], dx=dx, dy=dy))
        tail = f" ({100 * v / show_pct_of:.1f}%)" if show_pct_of else ""
        out.append(f"<text x='{label_w + bw + dx + 6:.1f}' y='{y + 14}' fill='#343741'>{n0(v)}{tail}</text>")
    out.append("</svg>")
    return "".join(out)


def line_chart(categories: list[str], values: list[float] | None = None, *, series: list[tuple[str, list]] | None = None, width: int = 640, height: int = 220, show_values: bool = True, colors: list[str] | None = None) -> str:
    series = series or [("", values or [])]
    colors = colors or PALETTE
    nums = [float(v) for _, vals in series for v in vals if v is not None]
    pl, pr, pt, pb = 52, 14, 16, 34
    w, h = width - pl - pr, height - pt - pb
    vmax = _nice_max(max(nums + [1]))
    n = len(categories)
    xs = [pl + (w * i / max(n - 1, 1)) for i in range(n)]
    out = [f"<svg viewBox='0 0 {width} {height}' width='100%' xmlns='http://www.w3.org/2000/svg' font-size='12' font-family='inherit'>"]
    for k in range(5):
        y = pt + h - h * k / 4
        out.append(f"<line x1='{pl}' x2='{pl + w}' y1='{y:.1f}' y2='{y:.1f}' stroke='#D3DAE6'/><text x='{pl - 6}' y='{y + 3:.1f}' text-anchor='end' fill='#69707D'>{_short(vmax * k / 4)}</text>")
    for si, (_, vals) in enumerate(series):
        color = colors[si % len(colors)]
        run: list[tuple[float, float, float]] = []

        def flush() -> None:
            if len(run) >= 2:
                out.append("<polyline fill='none' stroke='{}' stroke-width='2' points='{}'/>".format(color, " ".join(f"{x:.1f},{y:.1f}" for x, y, _ in run)))
            for x, y, v in run:
                out.append(f"<circle cx='{x:.1f}' cy='{y:.1f}' r='2.2' fill='{color}'/>")
                if show_values and n <= 16:
                    out.append(f"<text x='{x:.1f}' y='{y - 6:.1f}' text-anchor='middle' fill='#343741'>{_short(v)}</text>")
            run.clear()

        padded = list(vals)[:n]
        padded += [None] * (n - len(padded))
        for i, v in enumerate(padded):
            if v is None:
                flush()
            else:
                run.append((xs[i], pt + h - h * float(v) / vmax, float(v)))
        flush()
    step = 2 if n > 14 else 1
    for i, c in enumerate(categories):
        if i % step and i != n - 1:
            continue
        out.append(f"<text x='{xs[i]:.1f}' y='{pt + h + 14}' text-anchor='middle' fill='#343741'>{esc(c)}</text>")
    out.append("</svg>")
    legend = _legend([name for name, _ in series if name], colors) if any(name for name, _ in series) else ""
    return "".join(out) + legend


def donut(items: list[tuple[str, float]], *, size: int = 170) -> str:
    items = [(l, float(v or 0)) for l, v in items if (v or 0) > 0]
    total = sum(v for _, v in items) or 1
    r, ri, c = size / 2 - 4, size / 2 - 30, size / 2
    out = [f"<svg viewBox='0 0 {size} {size}' width='{size}' height='{size}' xmlns='http://www.w3.org/2000/svg'>"]
    a0 = -math.pi / 2
    for i, (_, v) in enumerate(items):
        frac = v / total
        if frac >= 0.9999:
            out.append(f"<circle cx='{c}' cy='{c}' r='{(r + ri) / 2}' fill='none' stroke='{PALETTE[i % len(PALETTE)]}' stroke-width='{r - ri}'/>")
            break
        a1 = a0 + 2 * math.pi * frac
        large = 1 if frac > 0.5 else 0
        p = [(c + r * math.cos(a0), c + r * math.sin(a0)), (c + r * math.cos(a1), c + r * math.sin(a1)), (c + ri * math.cos(a1), c + ri * math.sin(a1)), (c + ri * math.cos(a0), c + ri * math.sin(a0))]
        out.append(f"<path d='M{p[0][0]:.2f},{p[0][1]:.2f} A{r},{r} 0 {large} 1 {p[1][0]:.2f},{p[1][1]:.2f} L{p[2][0]:.2f},{p[2][1]:.2f} A{ri},{ri} 0 {large} 0 {p[3][0]:.2f},{p[3][1]:.2f} Z' fill='{PALETTE[i % len(PALETTE)]}'/>")
        a0 = a1
    out.append("</svg>")
    legend = "<div class='legend col'>" + "".join(f"<span><i style='background:{PALETTE[i % len(PALETTE)]}'></i>{esc(l)} — {100 * v / total:.1f}%</span>" for i, (l, v) in enumerate(items)) + "</div>"
    return f"<div class='donut'>{''.join(out)}{legend}</div>"


def architecture_svg(groups: list[dict], projects: list[dict], *, width: int = 940, one_to_one: bool = False) -> str:
    """ECH deployments grouped by solution and region, each wired to its own serverless project.

    More than four pairs use two columns so the map stays on one landscape page.
    """
    if not groups or not projects:
        return ""
    sol_color = {"search": PALETTE[0], "observability": PALETTE[1], "security": PALETTE[3]}
    by_key = {(p.get("solution"), p.get("region")): p for p in projects}
    if one_to_one:
        # One serverless project per deployment: each group is one deployment and carries its own price.
        by_key = {}
    paired = one_to_one or all((g["solution"], g["region"]) in by_key for g in groups)
    n_regions = len({g["region"] for g in groups})
    cols = 2 if len(groups) > 4 else 1
    per = math.ceil(len(groups) / cols)
    gap_x = 14
    col_w = (width - 8 - gap_x * (cols - 1)) / cols
    if cols == 2:
        bh, gap, font = 26, 3, 10
        lw = col_w * 0.54
        rw = col_w * 0.38
        title_dy, sub_dy = 11, 21
    else:
        bh, gap, font = 36, 6, 11
        lw, rw = 380, 320
        title_dy, sub_dy = 14, 28
    head = 18
    height = head + per * (bh + gap) + 2
    out = [f"<svg class='arch-map' viewBox='0 0 {width} {height}' width='100%' xmlns='http://www.w3.org/2000/svg' font-size='{font}' font-family='inherit'>"]
    n_deps = sum(g.get("n") or 0 for g in groups)
    right_title = "Serverless: one project per deployment" if one_to_one else ("Serverless: one project per region" if n_regions > 1 and paired else "Serverless: one project per solution")
    out.append(f"<text x='4' y='12' font-weight='600' fill='#343741'>ECH today: {n_deps} deployments</text>")
    out.append(f"<text x='{width - 4}' y='12' text-anchor='end' font-weight='600' fill='#343741'>{right_title}</text>")
    for i, g in enumerate(groups):
        col_i = i % cols
        row = i // cols
        x0 = 4 + col_i * (col_w + gap_x)
        y = head + row * (bh + gap)
        lx = x0
        rx = x0 + col_w - rw
        col = sol_color.get(g["solution"], PALETTE[6])
        out.append(f"<rect x='{lx:.1f}' y='{y}' width='{lw:.1f}' height='{bh}' rx='6' fill='#F5F7FA' stroke='#D3DAE6'/>")
        out.append(f"<rect x='{lx:.1f}' y='{y}' width='5' height='{bh}' rx='2' fill='{col}'/>")
        left_title = esc(g.get("name")) if one_to_one else f"{esc(g['solution'].title())} · {esc(g['region'])}"
        out.append(f"<text x='{lx + 12:.1f}' y='{y + title_dy}' font-weight='600' fill='#343741'>{left_title}</text>")
        dep_word = "deployment" if g["n"] == 1 else "deployments"
        out.append(f"<text x='{lx + 12:.1f}' y='{y + sub_dy}' fill='#69707D'>{g['n']} {dep_word} · {n0(g.get('ech_ecu_mo'))} ECU/mo · {n0(g.get('stored_gb'))} GB</text>")
        if one_to_one:
            p = {"solution": g["solution"], "region": g["region"], "stored_gb": g.get("stored_gb"), "serverless_mo": g.get("serverless_mo")}
        else:
            p = by_key.get((g["solution"], g["region"])) if paired else None
        if p:
            mid_y = y + bh / 2
            out.append(f"<line x1='{lx + lw:.1f}' y1='{mid_y:.1f}' x2='{rx:.1f}' y2='{mid_y:.1f}' stroke='#98A2B3' stroke-width='1.4'/>")
            out.append(f"<rect x='{rx:.1f}' y='{y}' width='{rw:.1f}' height='{bh}' rx='6' fill='#ffffff' stroke='{col}' stroke-width='1.6'/>")
            out.append(f"<text x='{rx + 10:.1f}' y='{y + title_dy}' font-weight='700' fill='#343741'>{esc(p['solution'].title())} · {esc(p['region'])}</text>")
            price = f"{usd(p['serverless_mo'])}/mo estimate" if p.get("serverless_mo") is not None else "not priced"
            out.append(f"<text x='{rx + 10:.1f}' y='{y + sub_dy}' fill='#343741'>{n0(p.get('stored_gb'))} GB · {esc(price)}</text>")
    out.append("</svg>")
    return "".join(out)


def _gb(x) -> str:
    try:
        g = float(x)
    except (TypeError, ValueError):
        return "—"
    return f"{g:,.2f} GB" if g < 10 else f"{g:,.1f} GB"


def _kb(x) -> str:
    try:
        return f"{float(x):,.2f} KB"
    except (TypeError, ValueError):
        return "—"


def architecture_table(acc: dict) -> str:
    """One row per ECH deployment: ECU share of the lookback, plus stored size and documents."""
    cl = acc.get("cloud") or {}
    deps = [d for d in (cl.get("by_deployment") or []) if (d.get("platform") or "ech") != "serverless" and d.get("name")]
    if not deps:
        return ""
    lookback = float((acc.get("ecu") or {}).get("total_lookback") or 0)
    total = lookback if lookback > 0 else sum(float(d.get("ecu") or 0) for d in deps)
    stor = {r.get("name"): r for r in ((acc.get("storage") or {}).get("by_deployment") or [])}
    classified = {d.get("name"): d for d in ((acc.get("solutions") or {}).get("by_deployment") or [])}
    providers = {d.get("provider") for d in deps if d.get("provider")}
    deps.sort(key=lambda d: -float(d.get("ecu") or 0))
    headers = ["Deployment", "Version", "Region", "Solution", "AZ", "ECU", "Utilization", "Stored", "Documents", "Avg doc"]
    rows, tones = [], []
    for d in deps:
        name = d.get("name")
        info = classified.get(name) or {}
        solution = display_solution(info, d)
        size = stor.get(name) or {}
        zones = d.get("zones")
        ecu = float(d.get("ecu") or 0)
        share = round(100 * ecu / total, 1) if total else None
        region = d.get("region") or "—"
        if len(providers) > 1 and d.get("provider"):
            region = f"{d.get('provider')} {region}"
        row = [name, d.get("version") or "—", region]
        row += [
            solution.title(),
            f"{int(zones)} AZ" if isinstance(zones, (int, float)) else "—",
            n0(ecu),
            pct(share),
            _gb(size.get("data_stored_gb")) if name in stor else "—",
            n0(size.get("docs_count")) if name in stor else "—",
            _kb(size.get("avg_doc_kb")) if name in stor else "—",
        ]
        rows.append(row)
        tones.append("warning" if zones == 1 else None)
    n_left = 4
    align = ["left"] * n_left + ["right"] * (len(headers) - n_left)
    return table(headers, rows, align, tones, boxed=True)


def deployment_topology(acc: dict) -> str:
    """Region, then each deployment and the nodes on its Cloud SKUs."""
    cl = acc.get("cloud") or {}
    deps = [d for d in (cl.get("by_deployment") or []) if (d.get("platform") or "ech") != "serverless" and d.get("name")]
    if not deps:
        return ""
    summary = cl.get("summary") or {}
    regions = [r for r in (cl.get("regions") or []) if r.get("region")]
    if not regions:
        seen = []
        for d in deps:
            if d.get("region") and d.get("region") not in seen:
                seen.append(d["region"])
        regions = [{"region": r, "ecu": None, "pct": None} for r in seen]
    out = ["<h3>Nodes</h3><div class='topo'>"]
    shown_cap = 12
    hidden = 0
    for region in regions:
        rows = [d for d in deps if d.get("region") == region.get("region")]
        rows.sort(key=lambda d: -float(d.get("ecu") or 0))
        hidden += max(len(rows) - shown_cap, 0)
        provider = next((d.get("provider") for d in rows if d.get("provider")), summary.get("provider"))
        title = " ".join(p for p in (provider, region.get("region")) if p)
        share = f" · {region.get('pct')}%" if region.get("pct") is not None else ""
        body = []
        for dep in rows[:shown_cap]:
            nodes = component_summary(dep) or (f"{int(dep['zones'])} AZ" if isinstance(dep.get("zones"), (int, float)) else "—")
            body.append([dep.get("name"), nodes])
        out.append("<div class='region'>")
        out.append(f"<div class='rh'>{esc(title)} · {len(rows)} deployments · {n0(region.get('ecu'))} ECU{esc(share)}</div>")
        out.append(table(["Deployment", "Nodes"], body, ["left", "left"], boxed=True))
        out.append("</div>")
    out.append("</div>")
    note = "Node counts are the zone count on each component's Cloud SKU. ECH places one node in each zone. Extra autoscaled nodes are not a separate field."
    if hidden:
        note = f"Top {shown_cap} deployments in each region. " + note
    return "".join(out) + caption(note)


def regional_architecture_svg(acc: dict, *, width: int = 1040) -> str:
    """Provider, then each region, then deployments grouped by availability zone."""
    cl = acc.get("cloud") or {}
    deps = [d for d in (cl.get("by_deployment") or []) if (d.get("platform") or "ech") != "serverless" and d.get("name")]
    regions = [r for r in (cl.get("regions") or []) if r.get("region")]
    if not deps or not regions:
        return ""
    sol_by = {d.get("name"): (d.get("solution") or "") for d in ((acc.get("solutions") or {}).get("by_deployment") or [])}
    summary = cl.get("summary") or {}
    provider = " ".join(p for p in (summary.get("provider"), summary.get("plan")) if p) or "ECH"
    sol_color = {"search": PALETTE[0], "observability": PALETTE[1], "security": PALETTE[3]}
    sol_label = {"search": "Search", "observability": "Observability", "security": "Security"}

    def az_sort(z) -> int:
        return -(int(z) if isinstance(z, (int, float)) else -1)

    def grouped(rows: list) -> list[tuple]:
        buckets: dict = {}
        for d in rows:
            buckets.setdefault(d.get("zones"), []).append(d)
        for rows_ in buckets.values():
            rows_.sort(key=lambda d: -float(d.get("ecu") or 0))
        return sorted(buckets.items(), key=lambda kv: az_sort(kv[0]))

    cols = []
    for region in regions:
        rows = [d for d in deps if d.get("region") == region.get("region")]
        cols.append((region, grouped(rows), rows))
    multi = len(cols) > 1
    cap = 6 if multi else 8
    card_h, card_gap = (22, 4) if multi else (28, 6)
    head, pad = 24, 8

    def block_h(n: int) -> int:
        return head + pad + n * card_h + max(n - 1, 0) * card_gap + pad

    def box(x, y, w, h, fill, stroke) -> str:
        return f"<rect x='{x:.1f}' y='{y:.1f}' width='{w:.1f}' height='{h:.1f}' rx='6' fill='{fill}' stroke='{stroke}'/>"

    def text(x, y, value, *, anchor="start", weight="400", size=12, fill="#343741") -> str:
        return (
            f"<text x='{x:.1f}' y='{y:.1f}' text-anchor='{anchor}' font-size='{size}' "
            f"font-weight='{weight}' fill='{fill}'>{esc(value)}</text>"
        )

    def cards(x, y, w, rows, extra) -> tuple[str, int]:
        parts = []
        yy = y
        for dep in rows:
            solution = sol_by.get(dep.get("name")) or "search"
            parts.append(box(x, yy, w, card_h, "#ffffff", "#D3DAE6"))
            parts.append(f"<rect x='{x:.1f}' y='{yy:.1f}' width='4' height='{card_h}' fill='{sol_color.get(solution, PALETTE[6])}'/>")
            parts.append(text(x + 12, yy + card_h * 0.68, str(dep.get("name") or ""), size=12 if not multi else 11))
            ver = dep.get("version") or ""
            if ver:
                parts.append(text(x + w - 8, yy + card_h * 0.68, str(ver), anchor="end", size=11, fill="#69707D"))
            yy += card_h + card_gap
        if extra:
            parts.append(text(x + 12, yy + 14, f"+{extra} more", size=11, fill="#69707D"))
            yy += card_h
        return "".join(parts), yy

    present = []
    for dep in deps:
        sol = sol_by.get(dep.get("name")) or "search"
        if sol not in present:
            present.append(sol)
    one_az = any(d.get("zones") == 1 for d in deps)
    legend = "<div class='legend'>" + "".join(
        f"<span><i style='background:{sol_color.get(s, PALETTE[6])}'></i>{esc(sol_label.get(s, s.title()))}</span>" for s in present
    )
    if one_az:
        legend += f"<span><i style='background:{TONE['warning']}'></i>1 availability zone</span>"
    legend += "</div>"

    parts = []
    if not multi:
        region, groups, rows = cols[0]
        shown = [(z, g[:cap], max(len(g) - cap, 0)) for z, g in groups]
        n = max(len(shown), 1)
        gap = 16
        col_w = (width - gap * (n - 1)) / n
        max_h = max((block_h(len(g) + (1 if extra else 0)) for _, g, extra in shown), default=40)
        cloud_w, cloud_h, region_w, region_h, vgap = 300, 36, 460, 48, 20
        y_cloud, y_region = 2, 2 + cloud_h + vgap
        y_groups = y_region + region_h + vgap
        height = y_groups + max_h + 6
        parts.append(f"<svg viewBox='0 0 {width} {height}' width='100%' xmlns='http://www.w3.org/2000/svg' font-family='inherit'>")
        cx = (width - cloud_w) / 2
        parts.append(box(cx, y_cloud, cloud_w, cloud_h, "#F5F7FA", "#D3DAE6"))
        parts.append(text(width / 2, y_cloud + 23, f"{provider} · {len(deps)} deployments", anchor="middle", weight="700", size=13))
        parts.append(f"<line x1='{width / 2}' y1='{y_cloud + cloud_h}' x2='{width / 2}' y2='{y_region}' stroke='#D3DAE6' stroke-width='1.5'/>")
        rx = (width - region_w) / 2
        parts.append(box(rx, y_region, region_w, region_h, "#F5F7FA", PALETTE[0]))
        share = f" · {region.get('pct')}%" if region.get("pct") is not None else ""
        parts.append(text(width / 2, y_region + 20, str(region.get("region")), anchor="middle", weight="700", size=14))
        parts.append(text(width / 2, y_region + 38, f"{len(rows)} deployments · {n0(region.get('ecu'))} ECU{share}", anchor="middle", size=12, fill="#69707D"))
        bus = y_region + region_h + vgap / 2
        parts.append(f"<line x1='{width / 2}' y1='{y_region + region_h}' x2='{width / 2}' y2='{bus}' stroke='#D3DAE6' stroke-width='1.5'/>")
        xs = [i * (col_w + gap) for i in range(n)]
        if n > 1:
            parts.append(f"<line x1='{xs[0] + col_w / 2:.1f}' y1='{bus}' x2='{xs[-1] + col_w / 2:.1f}' y2='{bus}' stroke='#D3DAE6' stroke-width='1.5'/>")
        for i, (z, group_rows, extra) in enumerate(shown):
            x = xs[i]
            parts.append(f"<line x1='{x + col_w / 2:.1f}' y1='{bus}' x2='{x + col_w / 2:.1f}' y2='{y_groups}' stroke='#D3DAE6' stroke-width='1.5'/>")
            warn = z == 1
            parts.append(box(x, y_groups, col_w, max_h, "#FFF8E6" if warn else "#ffffff", TONE["warning"] if warn else "#D3DAE6"))
            label = f"{int(z)} availability zone" + ("s" if z != 1 else "") if isinstance(z, (int, float)) else "Availability zones"
            parts.append(text(x + 10, y_groups + 17, label, weight="700", size=12, fill=TONE["warning"] if warn else "#343741"))
            drawn, _ = cards(x + 8, y_groups + head, col_w - 16, group_rows, extra)
            parts.append(drawn)
        parts.append("</svg>")
        return "<div style='break-inside:avoid'>" + "".join(parts) + legend + "</div>"

    # Several regions in one row overlap. Wrap them so each name stays inside its card.
    blocks = ["<div class='topo-map'>"]
    blocks.append(
        "<div class='topo-cloud'>"
        + esc(f"{provider} · {len(deps)} deployments · {len(cols)} regions")
        + "</div><div class='topo-regions'>"
    )
    for region, groups, rows in cols:
        share = f" · {region.get('pct')}%" if region.get("pct") is not None else ""
        blocks.append("<section class='topo-region'>")
        blocks.append(f"<div class='topo-region-name'>{esc(region.get('region'))}</div>")
        blocks.append(
            "<div class='topo-region-meta'>"
            + esc(f"{len(rows)} deployments · {n0(region.get('ecu'))} ECU{share}")
            + "</div>"
        )
        shown = [(z, g[:12], max(len(g) - 12, 0)) for z, g in groups]
        for z, group_rows, extra in shown:
            warn = " warn" if z == 1 else ""
            if isinstance(z, (int, float)):
                label = f"{int(z)} availability zone" + ("" if int(z) == 1 else "s")
            else:
                label = "Availability zones"
            blocks.append(f"<div class='topo-az{warn}'>")
            blocks.append(f"<div class='topo-az-h'>{esc(label)}</div>")
            for dep in group_rows:
                solution = sol_by.get(dep.get("name")) or "search"
                color = sol_color.get(solution, PALETTE[6])
                ver = str(dep.get("version") or "")
                blocks.append(
                    "<div class='topo-dep'>"
                    f"<i style='background:{color}'></i>"
                    f"<span>{esc(dep.get('name') or '')}"
                    + (f" <em>{esc(ver)}</em>" if ver else "")
                    + "</span></div>"
                )
            if extra:
                blocks.append(f"<div class='topo-more'>+{extra} more</div>")
            blocks.append("</div>")
        blocks.append("</section>")
    blocks.append("</div>")
    blocks.append(legend)
    blocks.append("</div>")
    return "".join(blocks)


# --------------------------------------------------------------------------- page shell
CSS = """
@page { size: Letter landscape; margin: 11mm 12mm 11mm 12mm; }
* { box-sizing: border-box; }
body { font-family: Inter, 'Helvetica Neue', Arial, sans-serif; font-size: 12.5px; color: #343741; margin: 0; background: #fff; }
.masthead { background: #0B64DD; color: #fff; margin: 0 0 14px; padding: 12px 16px 10px; border-bottom: 4px solid #F04E98; border-radius: 6px; }
.masthead h1 { color: #fff; font-size: 22px; font-weight: 700; letter-spacing: -0.02em; margin: 0; }
.brand { font-size: 13px; font-weight: 800; letter-spacing: -0.03em; margin-bottom: 4px; }
.brand i { display: inline-block; width: 8px; height: 8px; margin-left: 6px; background: #F04E98; border-radius: 2px; vertical-align: 1px; }
.masthead .sub { color: rgba(255,255,255,.88); margin: 4px 0 0; }
h1 { font-size: 22px; margin: 0 0 4px; }
h2 { font-size: 15px; font-weight: 700; color: #0B64DD; margin: 0 0 10px; padding-bottom: 4px; border-bottom: 2px solid #0B64DD; break-after: avoid; }
h3 { font-size: 13px; font-weight: 700; color: #153385; margin: 0 0 6px; }
.sub { color: #69707D; margin-bottom: 2px; }
.cap { color: #69707D; font-size: 11px; margin: 4px 0 0; }
ul.notes { margin: 4px 0 8px 18px; padding: 0; color: #343741; font-size: 12px; }
ul.notes li { margin: 2px 0; }
ul.notes.cols2 { columns: 2; column-gap: 22px; font-size: 11px; line-height: 1.28; margin-bottom: 4px; }
ul.notes.cols3 { columns: 3; column-gap: 14px; font-size: 10.5px; line-height: 1.25; margin-bottom: 4px; }
ul.notes.cols4 { columns: 4; column-gap: 12px; font-size: 10px; line-height: 1.2; margin-bottom: 4px; }
ul.notes.cols2 li, ul.notes.cols3 li { break-inside: avoid; margin: 1px 0; }
ul.notes.cols4 li { break-inside: auto; margin: 0; }
ul.notes.cols5 { columns: 5; column-gap: 10px; font-size: 9px; line-height: 1.2; margin-bottom: 4px; }
ul.notes.cols5 li { break-inside: auto; margin: 0; }
.sec { margin: 0 0 2px; } .newpage { break-before: page; }
.page-break { break-before: page; }
.stats { display: grid; gap: 12px; margin: 0 0 12px; align-items: stretch; }
.stat { min-width: 0; display: flex; flex-direction: column; justify-content: flex-start; background: #fff; border: 1px solid #D3DAE6; border-top: 3px solid #0B64DD; border-radius: 6px; padding: 8px 10px 10px; break-inside: avoid; }
.stat .l { order: -1; color: #69707D; font-size: 10px; font-weight: 700; letter-spacing: .04em; text-transform: uppercase; line-height: 1.3; min-height: 2.6em; }
.stat .v { font-size: 16px; font-weight: 700; line-height: 1.25; color: #153385; margin-top: 2px; }
.stat .up { display: inline-block; width: 0; height: 0; margin: 0 5px 1px 0; border-left: 5px solid transparent; border-right: 5px solid transparent; border-bottom: 7px solid currentColor; vertical-align: middle; }
.stat .down { display: inline-block; width: 0; height: 0; margin: 0 5px 1px 0; border-left: 5px solid transparent; border-right: 5px solid transparent; border-top: 7px solid currentColor; vertical-align: middle; }
.stat .tag { display: inline-block; font-size: 9px; font-weight: 700; letter-spacing: .04em; text-transform: uppercase; border-radius: 3px; padding: 1px 5px; margin-left: 6px; vertical-align: 2px; color: #8A6100; background: #FFF8E6; }
.stat .tag.fact { color: #153385; background: #E6F0FF; }
.grid { display: grid; gap: 12px; align-items: stretch; margin: 0 0 12px; }
.grid > div { min-width: 0; display: flex; flex-direction: column; }
.grid > div > .panel, .grid > div > .card { flex: 1 1 auto; margin: 0; }
.grid > div:not(:has(.panel)):not(:has(.card)):not(:has(.grid)) { border: 1px solid #D3DAE6; border-radius: 6px; background: #fff; padding: 12px 14px; }
.panel { border: 1px solid #D3DAE6; border-radius: 6px; background: #fff; padding: 12px 14px; break-inside: avoid; margin: 0 0 12px; }
.panel h3 { margin-top: 0; }
table { width: 100%; margin: 2px 0 0; border: 1px solid #D3DAE6; border-radius: 4px; border-collapse: separate; border-spacing: 0; overflow: hidden; background: #fff; }
th, td { border-bottom: 1px solid #EEF2F7; padding: 3px 8px; vertical-align: top; line-height: 1.25; }
th { background: #E6F0FF; color: #153385; font-weight: 700; font-size: 10.5px; letter-spacing: .03em; text-transform: uppercase; }
td { font-size: 12px; }
tbody tr:last-child td { border-bottom: none; }
tr { break-inside: avoid; }
.callout { border: 1px solid #D3DAE6; border-left: 4px solid #0B64DD; border-radius: 4px; background: #F5F7FA; padding: 8px 10px; margin: 0 0 12px; break-inside: avoid; }
.callout div { margin-top: 2px; color: #343741; }
.rec { border: 1px solid #D3DAE6; border-left: 4px solid #0B64DD; border-radius: 6px; background: #fff; padding: 10px 14px; margin: 0 0 10px; break-inside: avoid; }
.rec.panel { background: #fff; margin: 0 0 10px; }
.rec .t { font-weight: 700; color: #153385; } .rec .sev { font-size: 10px; font-weight: 700; letter-spacing: .04em; margin-left: 6px; }
.rec .e { color: #343741; margin-top: 4px; } .rec .docs { margin-top: 6px; }
.card { border: 1px solid #D3DAE6; border-radius: 6px; background: #fff; padding: 10px 12px; break-inside: avoid; margin: 0; }
.card .hd { display: flex; justify-content: space-between; align-items: baseline; gap: 8px; font-weight: 700; color: #153385; margin-bottom: 6px; }
.card .hd span { color: #69707D; font-weight: 600; font-size: 11px; }
.topo-map { margin: 0 0 14px; }
.topo-cloud { background: #F5F7FA; border: 1px solid #D3DAE6; border-radius: 6px; text-align: center; font-weight: 700; padding: 8px 12px; margin-bottom: 10px; }
.topo-regions { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px; align-items: start; }
.topo-region { border: 1px solid #98A2B3; border-radius: 6px; background: #fff; padding: 8px 8px 6px; break-inside: avoid; min-width: 0; }
.topo-region-name { font-weight: 700; font-size: 12.5px; color: #153385; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.topo-region-meta { color: #69707D; font-size: 10.5px; line-height: 1.3; margin: 1px 0 2px; }
.topo-az { border: 1px solid #D3DAE6; border-radius: 4px; background: #F5F7FA; padding: 4px 6px 6px; margin-top: 6px; }
.topo-az.warn { background: #FFF8E6; border-color: #E6A817; }
.topo-az-h { font-weight: 700; font-size: 10.5px; margin-bottom: 2px; }
.topo-az.warn .topo-az-h { color: #8A6100; }
.topo-dep { display: flex; align-items: flex-start; gap: 5px; background: #fff; border: 1px solid #E3E8F0; border-radius: 3px; padding: 3px 5px; margin-top: 3px; min-width: 0; }
.topo-dep i { width: 4px; height: 12px; margin-top: 1px; border-radius: 1px; flex: 0 0 auto; }
.topo-dep span { flex: 1 1 auto; min-width: 0; font-size: 11px; line-height: 1.3; overflow-wrap: break-word; }
.topo-dep em { font-style: normal; color: #69707D; font-size: 10px; white-space: nowrap; }
.topo-more { color: #69707D; font-size: 10.5px; margin-top: 3px; }
.legend { display: flex; flex-wrap: wrap; gap: 4px 12px; font-size: 11px; color: #343741; margin-top: 6px; }
.legend.col { flex-direction: column; gap: 3px; }
.legend i { display: inline-block; width: 9px; height: 9px; margin-right: 4px; vertical-align: -1px; border-radius: 2px; }
.donut { display: flex; gap: 12px; align-items: center; }
svg { display: block; max-width: 100%; height: auto; }
a { color: #0B64DD; text-decoration: none; }
.topo { display: grid; gap: 12px; margin-top: 8px; }
.topo .region { border: 1px solid #D3DAE6; border-radius: 6px; background: #fff; padding: 8px 12px 4px; }
.topo .rh { font-weight: 700; color: #153385; margin-bottom: 2px; }
.topo table { table-layout: fixed; }
.topo td:first-child { width: 24%; overflow-wrap: anywhere; }
.foot { color: #69707D; font-size: 11px; border-top: 1px solid #D3DAE6; margin-top: 14px; padding-top: 6px; }
body.draft { position: relative; }
body.draft::before { content: "DRAFT"; position: fixed; left: 0; right: 0; top: 38%; text-align: center; font-size: 92px; font-weight: 700; letter-spacing: .18em; color: rgba(189, 39, 30, 0.16); transform: rotate(-18deg); pointer-events: none; z-index: 5; }
body.consolidation h3 { margin: 12px 0 8px; break-after: avoid; }
body.consolidation h2 + h3,
body.consolidation .panel > h3:first-child,
body.consolidation .card > h3:first-child,
body.consolidation .grid > div > h3:first-child { margin-top: 0; }
body.consolidation table { margin: 0; }
body.consolidation th, body.consolidation td { padding: 4px 8px; }
body.consolidation .tbl { margin: 0 0 12px; }
body.consolidation .tbl:last-child,
body.consolidation .tbl:has(+ .cap),
body.consolidation .panel .tbl:last-child,
body.consolidation .card .tbl:last-child { margin-bottom: 0; }
body.consolidation .cap { margin: 4px 0 12px; }
body.consolidation .panel,
body.consolidation .card { padding: 10px 12px; }
body.consolidation .grid { gap: 12px; margin: 0 0 12px; }
body.consolidation .grid > div:not(:has(.panel)):not(:has(.card)):not(:has(.grid)) { border: none; padding: 0; background: transparent; }
body.consolidation ul.notes { margin: 8px 0 12px 18px; }
body.consolidation .sec { margin: 0 0 6px; }
body.consolidation svg { break-inside: avoid; }
body.consolidation tr { break-inside: auto; }
body.consolidation { font-size: 14px; line-height: 1.45; }
body.consolidation .masthead { padding: 16px 18px 14px; margin-bottom: 18px; }
body.consolidation .masthead h1 { font-size: 24px; line-height: 1.25; }
body.consolidation .masthead .sub { font-size: 14px; line-height: 1.4; }
body.consolidation h2 { font-size: 18px; margin: 0 0 14px; padding-bottom: 6px; }
body.consolidation h3 { font-size: 15.5px; margin: 16px 0 10px; }
body.consolidation .cap { font-size: 13px; line-height: 1.4; margin: 8px 0 14px; }
body.consolidation ul.notes { font-size: 14px; line-height: 1.45; margin: 12px 0 16px 20px; }
body.consolidation ul.notes li { margin: 4px 0; }
body.consolidation ul.notes.cols2 { font-size: 13.5px; line-height: 1.45; column-gap: 28px; }
body.consolidation th { font-size: 12px; }
body.consolidation td { font-size: 13.5px; line-height: 1.4; }
body.consolidation th, body.consolidation td { padding: 7px 10px; }
body.consolidation .tbl { margin: 0 0 16px; }
body.consolidation .stat { padding: 12px 14px 14px; }
body.consolidation .stat .l { font-size: 11.5px; letter-spacing: .03em; }
body.consolidation .stat .v { font-size: 20px; }
body.consolidation .stats { gap: 14px; margin-bottom: 16px; }
body.consolidation .panel,
body.consolidation .card { padding: 14px 16px; }
body.consolidation .grid { gap: 18px; margin: 0 0 16px; }
body.consolidation .legend { font-size: 13px; gap: 6px 16px; margin-top: 8px; }
body.consolidation .callout { padding: 10px 14px; margin-bottom: 14px; }
body.consolidation .foot { font-size: 12.5px; margin-top: 18px; }
body.consolidation .sec { margin: 0 0 18px; }
body.consolidation .keep { break-inside: avoid; }
body.consolidation .cover { break-after: avoid; }
body.consolidation .cover .masthead { padding: 8px 12px 8px; margin-bottom: 8px; }
body.consolidation .cover .masthead h1 { font-size: 18px; line-height: 1.2; }
body.consolidation .cover .masthead .sub { font-size: 12px; line-height: 1.3; }
body.consolidation .cover .stats { gap: 8px; margin-bottom: 8px; }
body.consolidation .cover .stat { padding: 6px 8px 8px; }
body.consolidation .cover .stat .v { font-size: 16px; }
body.consolidation .cover h3 { margin: 4px 0 2px; font-size: 14px; }
body.consolidation .cover th { font-size: 10px; padding: 3px 8px; }
body.consolidation .cover td { font-size: 11px; line-height: 1.2; padding: 2px 8px; }
body.consolidation .cover .tbl { margin: 0 0 4px; }
body.consolidation .cover .cap { font-size: 10.5px; line-height: 1.3; margin: 3px 0; }
body.consolidation .cover .callout { padding: 6px 10px; margin-bottom: 6px; }
body.consolidation .cover ul.notes.cols2 { font-size: 11.5px; line-height: 1.3; column-gap: 16px; margin: 4px 0 0 14px; }
body.consolidation .sec.newpage {
  break-before: page;
  box-sizing: border-box;
  width: 100%;
  min-height: calc(8.5in - 22mm - 16px);
  margin: 0;
  padding: 12px 14px 14px;
  border: 1px solid #98A2B3;
  border-radius: 8px;
  background: #fff;
}
body.consolidation .sec.newpage h2 { margin: 0 0 8px; padding-bottom: 4px; }
body.consolidation .sec.newpage h3 { font-size: 14px; margin: 8px 0 4px; }
body.consolidation .sec.newpage .cap { font-size: 12px; line-height: 1.35; margin: 4px 0 6px; }
body.consolidation .sec.newpage ul.notes { font-size: 12px; line-height: 1.35; margin: 4px 0 6px 16px; }
body.consolidation .sec.newpage ul.notes li { margin: 1px 0; }
body.consolidation .sec.newpage ul.notes.cols2 { font-size: 11.5px; line-height: 1.3; column-gap: 16px; }
body.consolidation .sec.newpage th { font-size: 10.5px; }
body.consolidation .sec.newpage td { font-size: 12px; line-height: 1.3; }
body.consolidation .sec.newpage th,
body.consolidation .sec.newpage td { padding: 3px 7px; }
body.consolidation .sec.newpage .tbl { margin: 0 0 6px; }
body.consolidation .sec.newpage .grid { gap: 10px; margin: 0 0 8px; }
body.consolidation .sec.newpage .panel,
body.consolidation .sec.newpage .card { padding: 8px 10px; }
body.consolidation .sec.newpage .callout { padding: 6px 10px; margin-bottom: 6px; }
body.consolidation .sec.newpage .stat { padding: 8px 10px; }
body.consolidation .sec.newpage .stat .v { font-size: 16px; }
body.consolidation .sec.newpage .legend { font-size: 11px; margin-top: 4px; }
body.consolidation .sec.newpage .pc table { margin: 0; }
body.consolidation .sec.newpage .pc th { font-size: 9px; padding: 2px 6px; }
body.consolidation .sec.newpage .pc td { font-size: 9.5px; line-height: 1.1; padding: 1px 6px; }
body.consolidation .sec.newpage .pc .tbl { margin: 0 0 4px; }
body.consolidation .sec.newpage .pc + ul.notes { font-size: 10.5px; line-height: 1.25; margin: 2px 0 0 16px; }
body.consolidation .sec.newpage .foot { margin-top: 8px; font-size: 11px; }
body.consolidation .sec.newpage .rec { padding: 6px 10px; margin: 0 0 6px; font-size: 12px; line-height: 1.3; }
body.consolidation .sec.newpage .rec .e,
body.consolidation .sec.newpage .rec .docs { margin-top: 2px; }
body.consolidation .sec.newpage ul.notes.cols3 { font-size: 10.5px; line-height: 1.25; column-gap: 12px; }
body.consolidation .sec.newpage ul.notes.cols5 { font-size: 9px; line-height: 1.2; column-gap: 10px; margin: 4px 0 4px 14px; }
body.consolidation .sec.newpage .card td { font-size: 11px; line-height: 1.15; padding: 1px 7px; }
body.consolidation .sec.newpage .card th { font-size: 10px; padding: 2px 7px; }
body.consolidation .sec.newpage ul.notes.cols4 { font-size: 9.5px; line-height: 1.2; column-gap: 10px; margin: 4px 0 4px 14px; }
"""


def page(title: str, body: str, *, kind: str = "", draft: bool = False) -> str:
    classes = " ".join(part for part in (kind, "draft" if draft else "") if part)
    cls = f" class='{classes}'" if classes else ""
    return f"<!doctype html><html><head><meta charset='utf-8'><title>{esc(title)}</title><style>{CSS}</style></head><body{cls}>{body}</body></html>"


def consolidation_report_exists(acc: dict) -> bool:
    """Cost (§9) and sizing (§10) live on the consolidation PDF when that report ran."""
    c = acc.get("consolidation") or {}
    return bool((acc.get("sizing") or {}).get("triggered") and c and not c.get("error"))


def cost_sizing_sections(acc: dict, *, sizing: bool = True, new_page: bool = True, numbered: bool = False) -> list[str]:
    m = acc.get("meta") or {}
    an = acc.get("analysis") or {}
    sz = acc.get("sizing") or {}
    est = sz.get("estimators") or {}
    del numbered
    cost_title = "Cost-savings analysis"
    sizing_title = "Serverless sizing"
    out = [section(cost_title, recs(an.get("cost") or []), new_page=new_page)]
    if not sz.get("triggered"):
        body = f"<p>{'Skipped (' + esc(sz.get('skipped_reason')) + ')' if sz.get('skipped_reason') else 'Not triggered'} — ECH share {esc(sz.get('ech_share_pct'))}% (threshold {esc(sz.get('threshold_pct'))}%).</p>"
    else:
        cons = sz.get("consolidated") or {}
        body = f"<p>Triggered — ECH share {esc(sz.get('ech_share_pct'))}%. Local folder <code>{esc(sz.get('folder'))}</code>" + (f" · {link((sz.get('drive_folder') or {}).get('url'), 'Drive folder')}" if sz.get("drive_folder") else "") + "</p>"
        body += table(["Solution", "Deployments", "ECU/mo", "Stored GB", "Retention (mo)", "Daily raw GB", "GB estimated?"],
                      [[k.title(), v.get("deployments"), n0(v.get("ecu_monthly_avg")), n0(v.get("stored_gb")), v.get("retention_months"), n1(v.get("daily_raw_gb")), "yes" if v.get("gb_estimated_from_ecu_share") else "no"] for k, v in cons.items()])
        cards = []
        for k in ("observability", "security", "search"):
            x = est.get(k) or {}
            rb = x.get("readback") or {}
            status = x.get("status") or ("pending")
            inner = ""
            if rb:
                def _shown(v):
                    return usd(v) if isinstance(v, (int, float)) else v
                inner += "<div class='stats' style='grid-template-columns:repeat(3,1fr)'>" + "".join(stat(_shown(rb.get(kk)), lbl) for kk, lbl in (("monthly_steady_state", "monthly"), ("annual_year1", "year 1"), ("annual_steady_state", "steady state"), ("annual_year2", "year 2"), ("annual_year3", "year 3")) if rb.get(kk)) + "</div>"
            if x.get("region_match"):
                inner += caption(f"Region: {x['region_match']}")
            if x.get("note"):
                inner += caption(x["note"])
            inner += str(link(x.get("url"), "Open estimator")) if x.get("url") else caption(str(status))
            title = {"search": "Search Serverless", "observability": "Observability Serverless", "security": "Security Serverless"}.get(k, k.title())
            badge = "performant" if k == "search" and rb else ("Complete" if rb else "not priced")
            cards.append(f"<div class='card'><div class='hd'>{esc(title)}<span>{esc(badge)}</span></div>{inner}</div>")
        body += grid(*cards)
    body += f"<div class='foot'>Source: K360 cloud-tracker (billing, telemetry, features, organization_pivot) · generated {esc(m.get('generated_at'))} · only estimator read-backs are quotable $</div>"
    if sizing:
        out.append(section(sizing_title, body, new_page=new_page))
    return out


# Title phrases → live Elastic docs. First match wins per entry; a recommendation can collect several.
_DOC_LINKS: list[tuple[tuple[str, ...], list[tuple[str, str]]]] = [
    (("single-zone", "availability zone"), [
        ("Resiliency in Elastic Cloud Hosted", "https://www.elastic.co/docs/deploy-manage/production-guidance/availability-and-resilience/resilience-in-ech"),
        ("Fault tolerance", "https://www.elastic.co/docs/deploy-manage/deploy/elastic-cloud/ec-customize-deployment-components"),
    ]),
    (("upgrade", "lagging stack", "stack version"), [
        ("Upgrade a deployment", "https://www.elastic.co/docs/deploy-manage/upgrade"),
    ]),
    (("ingest", "autoscaling", "bursty"), [
        ("Autoscaling", "https://www.elastic.co/docs/deploy-manage/autoscaling"),
    ]),
    (("query cost", "qps", "shard"), [
        ("Size your shards", "https://www.elastic.co/docs/deploy-manage/production-guidance/optimize-performance/size-shards"),
    ]),
    (("small document", "tsds", "logsdb", "large average"), [
        ("Time series data stream", "https://www.elastic.co/docs/manage-data/data-store/data-streams/time-series-data-stream-tsds"),
        ("Logs data stream", "https://www.elastic.co/docs/manage-data/data-store/data-streams/logs-data-stream"),
    ]),
    (("frozen tier", "searchable snapshot", "index lifecycle", "ilm"), [
        ("Index lifecycle management", "https://www.elastic.co/docs/manage-data/lifecycle/index-lifecycle-management"),
    ]),
    (("ml node", "machine learning", "elser", "inference"), [
        ("Machine learning", "https://www.elastic.co/docs/explore-analyze/machine-learning"),
        ("Elastic Inference", "https://www.elastic.co/docs/explore-analyze/elastic-inference"),
    ]),
]


def doc_links(rec: dict) -> str:
    text = f"{rec.get('title') or ''} {rec.get('evidence') or ''} {rec.get('action') or ''}".lower()
    seen: set[str] = set()
    parts: list[str] = []
    for keys, items in _DOC_LINKS:
        if not any(k in text for k in keys):
            continue
        for label, url in items:
            if url in seen:
                continue
            seen.add(url)
            parts.append(str(link(url, label)))
    return " · ".join(parts)


def recs(items: list[dict]) -> str:
    if not items:
        return "<div class='cap'>No recommendations triggered.</div>"
    out = []
    for r in items:
        sev = (r.get("severity") or "low").lower()
        docs = doc_links(r)
        out.append(
            f"<div class='rec panel' style='border-left-color:{TONE.get(sev, '#69707D')}'>"
            f"<div><span class='t'>{esc(r.get('title'))}</span><span class='sev' style='color:{TONE.get(sev, '#69707D')}'>{esc(sev.upper())}</span></div>"
            f"<div class='e'>{esc(r.get('evidence'))}</div>"
            f"<div style='margin-top:4px'><b>Action.</b> {esc(r.get('action'))}</div>"
            + (f"<div class='cap'>Impact: {esc(r.get('impact'))}</div>" if r.get("impact") else "")
            + (f"<div class='docs'>Documentation: {docs}</div>" if docs else "")
            + "</div>"
        )
    return "".join(out)


# --------------------------------------------------------------------------- account analysis (§0–10)
def render_account_html(acc: dict) -> str:
    m, p, cl, e, d, st, so, ai, an = (acc.get(k) or {} for k in ("meta", "platform", "cloud", "ecu", "deployments", "storage", "solutions", "ai_ml", "analysis"))
    sz, wl = acc.get("sizing") or {}, acc.get("workload") or {}
    cs, org, lb = cl.get("summary") or {}, m.get("org") or {}, m.get("lookback") or {}
    bd = an.get("burndown") or {}
    con = e.get("contract") or {}
    sol = so.get("totals") or {}
    B: list[str] = []

    # header + snapshot
    contract = org.get("contract") or {}
    cterm = ""
    if contract.get("start"):
        cterm = f" · contract {str(contract['start'][0])[:10]} → {str((contract.get('end') or [''])[0])[:10]}"
    B.append("<header class='masthead'><div class='brand'>Elastic<i></i></div>"
             f"<h1>{esc(m.get('customer'))} — K360 account analysis</h1>"
             f"<div class='sub'>{esc(m.get('date'))} · lookback {esc(lb.get('start'))} → {esc(lb.get('end'))} ({esc(lb.get('days'))} d) · AE {esc(org.get('AE'))} · ARR {usd(org.get('ARR'))} · {esc(org.get('segment'))} {esc(org.get('geo'))}{esc(cterm)}</div></header>")
    sol_lbl = " / ".join(f"{lbl} {sol.get(k, {}).get('ecu_pct', 0):g}%" for k, lbl in (("observability", "O11y"), ("search", "Search"), ("security", "Sec")))
    B.append("<div class='stats' style='grid-template-columns:repeat(5,1fr)'>"
             + stat(p.get("label"), f"{p.get('ech_count')} ECH · {p.get('serverless_count')} serverless (ECH {p.get('ech_share_pct')}% of ECU)")
             + stat(n0(e.get("total_lookback")), f"ECU, {e.get('lookback_days')}-day lookback")
             + stat(f"{st.get('data_stored_tb')} TB", f"stored · as of {st.get('as_of')}")
             + stat(sol_lbl, "ECU by solution")
             + stat(bd.get("level"), f"rate {bd.get('consumption_rate')}× · runway {bd.get('runway_days')} d", "danger" if "OVERAGE" in str(bd.get("level")) else None)
             + "</div>")
    est = sz.get("estimators") or {}
    if sz.get("triggered"):
        o = est.get("observability") or {}
        rb = o.get("readback") or {}
        B.append(callout("Serverless sizing triggered (ECH > 50%)", f"Observability estimator: <b>{esc(rb.get('monthly_steady_state'))}/mo · {esc(rb.get('annual_year1'))} year 1</b> vs ≈{n0(e.get('monthly_avg_complete_months'))} ECU/mo on ECH. "
                         + (f"{link(o.get('url'), 'Open estimator')} · " if o.get("url") else "") + (link((sz.get("drive_folder") or {}).get("url"), "Drive folder") if sz.get("drive_folder") else ""), "warning"))

    # 1 platform
    b = [f"<p><b>{esc(p.get('label'))}</b> — {esc(p.get('ech_count'))} ECH deployments / {n0(p.get('ech_ecu'))} ECU; {esc(p.get('serverless_count'))} serverless / {n0(p.get('serverless_ecu'))} ECU. "
         f"{esc(cs.get('provider'))} {esc(cs.get('region'))}, plan {esc(cs.get('plan'))}, hot instance <b>{esc(cs.get('hot_instance'))}</b>, mostly {esc(cs.get('zones'))} AZ. Templates: "
         + esc(", ".join(f"{t['template']} ({t['deployments']})" for t in cl.get("templates") or [])) + "</p>"]
    tiers = [(t["tier"], t["ecu"]) for t in cl.get("tiers") or []]
    z1 = cl.get("single_zone") or []
    zones = cl.get("zones") or []
    right = "<h3>Availability zones</h3>" + table(
        ["Zones", "ECU", "%"],
        [[f"{z['zones']} AZ", n0(z["ecu"]), pct(z["pct"])] for z in zones],
        tones=["danger" if z.get("zones") == 1 else None for z in zones],
        boxed=True,
    )
    if z1:
        shown = ", ".join(r["name"] for r in z1[:4])
        more = f" +{len(z1) - 4} more" if len(z1) > 4 else ""
        right += caption(f"Warning: {len(z1)} deployment(s) in 1 AZ ({shown}{more}). A zone outage takes them offline.")
    right += "<h3>Non-capacity billing</h3>" + table(["Type", "ECU", "% of spend"], [[t["type"], n0(t["ecu"]), pct(t["pct"])] for t in cl.get("non_capacity") or [] if t.get("ecu")], boxed=True)
    b.append(grid(
        panel("<h3>Capacity ECU by tier</h3>" + hbar_chart(tiers, show_pct_of=cl.get("capacity_ecu")) + caption(f"Capacity ECU from Cloud-* SKUs · {n0(cl.get('capacity_ecu'))} total · Source: K360 billing")),
        panel(right),
        ratio="3fr 2fr",
    ))
    inst = cl.get("instances") or []
    shown = inst[:4]
    b.append(panel("<h3>Instance families" + (f" (top {len(shown)} of {len(inst)})" if len(inst) > len(shown) else "") + "</h3>" + table(["Instance", "Tier", "ECU", "% of capacity", "Deployments (hot)"], [[i["instance"], i["tier"], n0(i["ecu"]), pct(i["pct"]), i.get("deployments_hot") or "—"] for i in shown], ["left", "left", "right", "right", "right"], boxed=True)))
    projs = ((p.get("serverless") or {}).get("projects")) or []
    if projs:
        b.append(panel("<h3>Serverless projects</h3>" + table(["Project", "Solution", "ECU", "First bill", "Last bill"], [[x.get("project_id"), x.get("solution") or x.get("template"), n0(x.get("ecu")), x.get("first_bill"), x.get("last_bill")] for x in projs[:8]], ["left", "left", "right", "left", "left"], boxed=True)
                 + (caption(f"Top 8 of {len(projs)} projects by ECU") if len(projs) > 8 else "")))
    regions = [r for r in (cl.get("regions") or []) if r.get("region")]
    by_region: dict[str, int] = {}
    for dep in cl.get("by_deployment") or []:
        by_region[dep.get("region") or ""] = by_region.get(dep.get("region") or "", 0) + 1
    tallest = max(by_region.values()) if by_region else 0
    # A short fleet fits under the snapshot. A tall one keeps the table on its own page.
    share_cover = 0 < tallest <= 12
    arch = architecture_table(acc) if regions else ""
    if arch:
        as_of = st.get("as_of")
        B.append(section(
            "Current ECH architecture",
            caption(
                "Utilization is that deployment's share of lookback ECU. Stored size, documents, and average document size are the telemetry snapshot"
                + (f" as of {as_of}" if as_of else "")
                + ". A shaded row is one availability zone, with no zone failover."
            ) + arch,
            new_page=not share_cover,
        ))
        topo = regional_architecture_svg(acc) + deployment_topology(acc)
        if topo.strip():
            B.append(section("Topology", topo, new_page=True))
    B.append(section("Platform, cloud and instance footprint", "".join(b), new_page=True))

    # 2 + 3 share one page
    vs = d.get("version_summary") or {}
    byv = d.get("by_version") or []
    pie = [(v["version"], v["count"]) for v in byv[:6]] + ([("other", sum(v["count"] for v in byv[6:]))] if len(byv) > 6 else [])
    mo = e.get("monthly") or {}
    partial = set(mo.get("partial_months") or [])

    def _mlab(s: str) -> str:
        try:
            y, mm = s.split("-")
            return f"{int(mm)}/{y[2:]}" + ("*" if s in partial else "")
        except (ValueError, IndexError):
            return s

    cats = [_mlab(x) for x in mo.get("months") or []]
    pk, lo, dp = e.get("monthly_peak") or {}, e.get("monthly_low") or {}, e.get("daily_peak") or {}
    metrics = table(["Metric", "Value"], [
        ["Total (lookback)", n0(e.get("total_lookback"))],
        ["Monthly average", n0(e.get("monthly_avg_complete_months"))],
        ["Peak / low month", f"{pk.get('month')} {n0(pk.get('ecu'))} / {lo.get('month')} {n0(lo.get('ecu'))}"],
        ["Daily avg / peak", f"{n0(e.get('daily_avg'))} / {dp.get('day')} {n0(dp.get('ecu'))}"],
        ["Last 30 days", f"{n0(e.get('last_30d_daily_avg'))}/d · {(e.get('trend') or {}).get('last_30d_vs_lookback_avg_pct')}%"],
        ["Commit / required", f"{n0(con.get('commit_pace_ecu_per_day'))} / {n0(con.get('required_pace_ecu_per_day'))} ECU/d"],
    ])
    ot = ((d.get("over_time") or {}).get("month")) or {}
    tr = d.get("trend") or {}
    tone = "warning" if "significant" in str(tr.get("flag")) else "info"
    mom = tr.get("largest_mom_change") or {}
    trend_txt = (f"Average {tr.get('first_avg')} ({' – '.join(tr.get('first_period') or [])}) → {tr.get('last_avg')} ({' – '.join(tr.get('last_period') or [])}), Δ {tr.get('delta')} ({tr.get('delta_pct')}%). "
                 f"Peak {(tr.get('peak') or {}).get('count')} in {(tr.get('peak') or {}).get('month')}; largest change {mom.get('delta')} in {mom.get('month')}.")
    top = d.get("top") or []
    b = [grid(
        "<h3>Stack version</h3>" + donut(pie, size=132) + caption(f"{', '.join(f'{k}×{v}' for k, v in (vs.get('majors') or {}).items())} · reference {vs.get('reference_version')} · lagging {vs.get('lagging_count')} ({vs.get('lagging_ecu_pct')}% ECU)"),
        "<h3>Versions" + (f" (top 6 of {len(byv)})" if len(byv) > 6 else "") + "</h3>" + table(["Version", "Deps", "ECU", "%"], [[v["version"], v["count"], n0(v.get("ecu")), pct(v.get("ecu_pct"))] for v in byv[:6]]),
        "<h3>ECU metrics</h3>" + metrics,
        ratio="1.1fr 1fr 1.2fr")]
    b.append("<h3>Monthly ECU</h3>" + bar_chart(cats, [("ECU", mo.get("totals") or [])], height=148, ref=(float(e.get("monthly_avg_complete_months") or 0), "avg")) + caption("Month (* = partial) · Y: ECU · Source: K360 billing"))
    b.append("<h3>Top deployments by ECU" + (f" (6 of {d.get('count')})" if len(top) > 6 else "") + "</h3>" + table(
        ["Deployment", "Version", "Template", "ECU", "%", "ECU/mo", "Months"],
        [[t["name"], t.get("version"), t.get("template"), n0(t["ecu"]), pct(t.get("ecu_pct")), n0(t.get("ecu_monthly_avg")), t.get("months_active")] for t in top[:6]],
        ["left", "left", "left", "right", "right", "right", "right"]))
    B.append(section("Deployments, stack versions and ECU", "".join(b), new_page=True))

    # 3 + 4 share one page
    ser = bd.get("series") or {}
    sm = ser.get("months") or []
    burn = panel("<h3>Remaining ECU over time</h3>" + (
        line_chart(
            [_mlab(x) for x in sm],
            series=[("Implied balance", ser.get("implied_balance") or []), ("Commit-pace forecast", ser.get("commit_pace_balance") or [])],
            height=230, show_values=False, colors=[PALETTE[0], PALETTE[2]],
        ) + caption(ser.get("note") or "") if sm else "<div class='cap'>No balance series.</div>"
    ))
    flags = "".join(callout(f["flag"], esc(f.get("detail")), f.get("severity") or "info") for f in bd.get("flags") or []) or "<div class='cap'>No burndown flags.</div>"
    deps = panel(
        "<h3>Active deployments</h3>"
        + line_chart([_mlab(x) for x in ot.get("periods") or []], ot.get("count") or [], height=230, show_values=False)
        + caption("Deployments with billing ECU > 0 per month · Source: K360 billing")
    )
    metrics = panel("<h3>Balance</h3>" + table(["Metric", "Value"], [
        ["Level", bd.get("level")], ["Consumption rate", f"{bd.get('consumption_rate')}×"], ["Actual daily (30 d)", n0(bd.get("daily_30d"))],
        ["Commit / required pace", f"{n0(bd.get('commit_pace'))} / {n0(bd.get('required_pace'))} ECU/d"], ["ECU balance", n0(bd.get("ecu_balance"))],
        ["Runway", f"{bd.get('runway_days')} d → {bd.get('runout_date')}"], ["Contract end", bd.get("nearest_contract_end")], ["Annual projection", n0(bd.get("annual_projection"))],
    ] + [
        [f"Next {h.get('months')} months", _horizon_cell(h)] for h in ((an.get("projections") or {}).get("horizons") or [])
    ], boxed=True) + (f"<div class='cap'>{esc((an.get('projections') or {}).get('note'))}</div>" if (an.get("projections") or {}).get("note") else ""))
    B.append(section(
        "Burndown and deployments over time",
        grid(burn, deps, ratio="1.35fr 1fr", gap="28px")
        + grid(metrics, panel("<h3>What changed</h3>" + callout(str(tr.get("flag") or "trend").capitalize(), esc(trend_txt), tone) + flags), ratio="1.15fr 1fr", gap="28px"),
        new_page=True,
    ))

    # 5 storage and 6 ECU each get a page and a time chart. 7 is its own page.
    tm = st.get("tier_mix") or {}
    cc = so.get("cross_cutting") or {}
    fc = ai.get("feature_counts") or {}
    ai_deps = ai.get("by_deployment") or []
    sp, ig = (wl.get("search") or {}), (wl.get("ingest") or {})
    pk_, np_ = sp.get("peak") or {}, sp.get("nonpeak") or {}
    body46 = [grid(
        donut([(k.replace("data", ""), (v or {}).get("ecu")) for k, v in tm.items()], size=112),
        table(["Metric", "Value"], [
            ["Stored", f"{st.get('data_stored_tb')} TB"],
            ["Documents", n0(st.get("docs_count"))],
            ["Avg doc", f"{st.get('avg_doc_kb')} KB"],
            ["ECU / GB / mo", st.get("ecu_per_gb_mo_org")],
            ["Snapshot ECU", n0(st.get("snapshot_storage_ecu"))],
            ["Telemetry", f"{st.get('as_of')} ({st.get('telemetry_age_days')} d)"],
        ]),
        table(["Largest by data", "GB", "ECU/mo"], [[x["name"], n0(x.get("data_stored_gb")), n0(x.get("ecu_monthly_avg"))] for x in (st.get("by_deployment") or [])[:4]]),
        ratio="0.8fr 1fr 1.5fr")]
    hist = st.get("monthly") or {}
    hist_months = hist.get("months") or []
    hist_gb = hist.get("gb") or []
    if hist_months and hist_gb:
        body46.append(
            line_chart([_mlab(x) for x in hist_months], [float(v or 0) for v in hist_gb], height=260, show_values=False)
            + caption(hist.get("note") or "Monthly stored GB.")
            + caption(f"Y: GB · Source: {hist.get('source') or 'K360'}. The snapshot above is one day and can differ from the peak in that month.")
        )
    body6: list[str] = ["<h3 style='margin-top:0'>ECU by solution</h3>" + grid(
        donut([(k.title(), v.get("ecu")) for k, v in sol.items()], size=100),
        table(["Solution", "Deps", "ECU", "%", "ECU/mo", "GB"], [[k.title(), v.get("deployments"), n0(v.get("ecu")), pct(v.get("ecu_pct")), n0(v.get("ecu_monthly_avg")), n0(v.get("gb"))] for k, v in sol.items()])
        + caption(f"Of which ML nodes {n0(cc.get('ml_node_ecu'))} ECU, EIS {cc.get('genai_eis_inference_ecu')} ECU · " + ", ".join(f"{k} {v}" for k, v in (so.get("method_counts") or {}).items())),
        ratio="0.7fr 2fr")]
    commit = float((e.get("contract") or {}).get("commit_pace_ecu_per_day") or 0)
    rng = e.get("range") or {}
    start_s, end_s = str(rng.get("start") or "")[:10], str(rng.get("end") or "")[:10]
    util_months = mo.get("months") or []
    util_vals: list[float] = []
    for month, ecu_m in zip(util_months, mo.get("totals") or []):
        try:
            year, month_n = (int(x) for x in str(month).split("-"))
            first = date(year, month_n, 1)
            last = date(year, month_n, calendar.monthrange(year, month_n)[1])
            if start_s:
                first = max(first, date.fromisoformat(start_s))
            if end_s:
                last = min(last, date.fromisoformat(end_s))
            days = max((last - first).days + 1, 1)
        except ValueError:
            days = 30
        pace = commit * days
        util_vals.append(round(100 * float(ecu_m or 0) / pace, 1) if pace else float(ecu_m or 0))
    if util_months and commit:
        body6.append(
            line_chart([_mlab(x) for x in util_months], util_vals, height=280, show_values=False)
            + caption("Y: percent of the commit. Monthly billed ECU ÷ (commit ECU/day × days of that month inside the lookback). 100% matches the commit. Source: K360 billing.")
        )
    elif util_months:
        body6.append(
            line_chart([_mlab(x) for x in util_months], [float(v or 0) for v in (mo.get("totals") or [])], height=280, show_values=False)
            + caption("Y: ECU · No commit is on the contract, so this is monthly billed ECU. Source: K360 billing.")
        )
    body7: list[str] = []
    def _mtok(v) -> str:
        try:
            v = float(v)
        except (TypeError, ValueError):
            return "—"
        return f"{v:,.2f}" if abs(v) >= 0.1 else f"{v:,.4f}"

    tm = ai.get("token_meter") or {}
    meter_rows = tm.get("rows") or []
    def _models(x) -> str:
        labs = x.get("model_labels") or x.get("models") or []
        if not labs:
            return "—"
        shown_m = ", ".join(labs[:2])
        if len(labs) > 2:
            shown_m += f" +{len(labs) - 2}"
        return shown_m

    ai_rows = [[x["name"], n0(x.get("ml_node_ecu")), n1(x.get("eis_inference_ecu")), pct(x.get("ai_pct_of_dep")), "yes" if x.get("elser") else "—", "yes" if x.get("vector_mappings") or x.get("vectors") else "—", _models(x)] for x in ai_deps[:5]]
    eis_label = "EIS ECU"
    if meter_rows:
        eis_label = f"EIS ECU · {_mtok(tm.get('million_tokens'))}M tokens"
    body7.append("<div class='stats' style='grid-template-columns:repeat(5,1fr)'>"
                  + stat(n0(ai.get("ml_node_ecu")), f"ML node ECU ({ai.get('ml_node_pct_of_org')}%)")
                  + stat(ai.get("eis_inference_ecu"), eis_label)
                  + stat(fc.get("vector_mappings"), "vector deployments")
                  + stat(fc.get("elser"), "ELSER")
                  + stat(fc.get("ai_assistant"), "AI Assistant") + "</div>")
    if meter_rows:
        shown = meter_rows[:5]
        meter_tbl = table(
            ["Workload", "M tokens", "ECU", "ECU/M"],
            [[f"{(r.get('model_label') or ('Chat' if str(r.get('kind') or '').startswith('chat') else '—'))} · {(r.get('kind_label') or '').replace(' tokens', '')}", _mtok(r.get("million_tokens")), f"{float(r.get('ecu') or 0):,.2f}", "—" if r.get("ecu_per_million") is None else f"{float(r['ecu_per_million']):.2f}"] for r in shown]
            + [["Total", _mtok(tm.get("million_tokens")), f"{float(tm.get('ecu') or 0):,.2f}", ""]],
            ["left", "right", "right", "right"],
            tones=[None] * len(shown) + ["info"],
        )
        extra = f" Top {len(shown)} of {len(meter_rows)}; the rest is in the report." if len(meter_rows) > len(shown) else ""
        meter_tbl += caption("M tokens are millions. ECU/M is the billed rate." + extra)
        right = meter_tbl
    else:
        right = table(["Model", "Deps"], [[x["model"], x["deployments"]] for x in ai.get("model_counts") or []])
    body7.append(grid(
        table(["Deployment", "ML ECU", "EIS", "AI %", "ELSER", "Vectors", "Models"], ai_rows, ["left", "right", "right", "right", "center", "center", "left"]),
        right,
        ratio="1.2fr 1fr" if meter_rows else "3fr 1fr"))
    if sp:
        body7.append(caption(f"Workload ({wl.get('window_days')} d, {wl.get('indices')} indices): peak {pk_.get('qps')} QPS @ {pk_.get('complexity_ms')} ms; non-peak {np_.get('qps')} QPS; ingest ≈ {n0(ig.get('docs_per_sec'))} docs/s."))
    cons_pdf = ((acc.get("exports") or {}).get("consolidation") or {}).get("drive_url")
    rec_body = recs(an.get("performance") or [])
    if cons_pdf:
        rec_body += caption("Cost recommendations are on the consolidation report.") + f"<div class='docs'>{link(cons_pdf, 'Open the consolidation PDF')}</div>"
    B.append(section("Data storage", "".join(body46), new_page=True))
    B.append(section("ECU by solution", "".join(body6), new_page=True))
    B.append(section("ML, vectors and AI", "".join(body7), new_page=True))
    B.append(section("Current state analysis and recommendations", rec_body, new_page=True))
    if not consolidation_report_exists(acc):
        B.extend(cost_sizing_sections(acc))
    return page(f"{m.get('customer')} — K360 account analysis", "".join(B), draft=run_is_draft(acc))


def _p(text: str) -> str:
    return f"<p style='margin:4px 0 6px'>{esc(text)}</p>"


def consolidation_inputs_html(acc: dict) -> str:
    """Where each consolidation input came from, and the arithmetic that turns it into the headline."""
    e = acc.get("ecu") or {}
    st = acc.get("storage") or {}
    sol = (acc.get("solutions") or {}).get("totals") or {}
    wl = acc.get("workload") or {}
    c = acc.get("consolidation") or {}
    scope_unavailable = (c.get("ech_scope") or {}).get("status") == "unavailable"
    sv, cr, fr, b = (c.get(k) or {} for k in ("savings", "contract_rate", "fragmentation", "basis"))
    svl = c.get("serverless") or {}
    rng = e.get("range") or {}
    partial = (e.get("monthly") or {}).get("partial_months") or []
    notes = st.get("notes") or []
    search_wl = wl.get("search") or {}
    ingest = wl.get("ingest") or {}
    ret = b.get("retention_months") or {}
    ret_txt = ", ".join(f"{k} {v} mo" for k, v in ret.items() if v is not None) or "3 mo assumed"
    missing = (fr.get("n_deployments") or 0) - (fr.get("n_with_gb") if fr.get("n_with_gb") is not None else (fr.get("n_priced") or 0))
    by_sol = svl.get("by_solution") or {}
    split = " · ".join(
        f"{k}: {n1((sol.get(k) or {}).get('gb'))} GB, {(sol.get(k) or {}).get('deployments', 0)} deps, {(sol.get(k) or {}).get('ecu_pct', 0)}% of ECU"
        for k in ("search", "observability", "security")
    )
    avg_doc = ingest.get("avg_doc_bytes")
    from_diags = _from_diagnostics(acc)
    if from_diags:
        size_src = "Elasticsearch diagnostic bundle, local primary store. Searchable snapshots are left out. A deployment with no bundle is not sized."
        size_math = "Observability and Security GB/day is measured bulk index bytes per day. K360 has no raw ingest total; stored GB ÷ assumed retention is the --k360-ingest backup and can sit far below this bulk rate. Search disk is the diagnostic store size."
        ret_src = "Size-weighted ILM delete age, else data-stream retention, else the oldest index. Ingest-weighted across the solution. The estimator accepts 1–36 months."
        if e.get("quote_lookback_days") and _ingest_factor(acc):
            ret_math = (
                f"The GB/day written to the estimator is diagnostic bulk × {_ingest_factor(acc)}, "
                f"the {int(e['quote_lookback_days'])}-day pace divided by the complete-month pace. "
                "The sensitivity table still shows stored GB ÷ retention and does not reprice the estimate."
            )
        else:
            ret_math = "The GB/day written to the estimator is the measured bulk rate. The sensitivity table still shows stored GB ÷ retention and does not reprice the estimate."
    else:
        size_src = notes[0] if notes else "account storage block"
        size_math = "K360 does not provide a raw ingest total. Raw GB/day = stored GB ÷ (retention months × 30.416). This backup can sit far below measured bulk. Deployments with no row are absent from this total."
        ret_src = "run assumption (default 3 months), not measured from ILM or data streams"
        ret_math = "Changes the implied GB/day shown in the sensitivity table. The estimator was not re-run, so the quoted dollars stay put."
    if e.get("quote_lookback_days"):
        if scope_unavailable:
            ecu_math = (
                f"{int(e['quote_lookback_days'])}-day lookback is {n0(_window_bill(c))} ECU/mo for the whole org. "
                "A deployment-scoped ECH comparison is unavailable because daily deployment billing could not be verified."
            )
        else:
            ecu_math = (
            f"{int(e['quote_lookback_days'])}-day lookback is {n0(_window_bill(c))} ECU/mo for the whole org"
            + (f", and {n0(sv.get('ech_list_mo'))} ECU/mo of it is in the comparison. " if _scope_is_partial(c) else ". ")
            +
            f"Complete-month average is {n0(e.get('monthly_avg_complete_months'))} ECU/mo. "
            f"Partial months left out of that average: {', '.join(partial) if partial else 'none'}."
            )
    else:
        ecu_math = f"Headline ECH is {n0(sv.get('ech_list_mo'))} ECU/mo ({_headline_basis_text(sv)}). Partial months left out: {', '.join(partial) if partial else 'none'}."
    if sv.get("ech_contract_mo") is None:
        ecu_math += " ECH dollars are the K360 billing cost field as billed: 1 ECU is $1, and no ARR ÷ commit rate is applied."
    rows = [
        ["Lookback ECU", f"{n0(e.get('total_lookback'))} ECU, {rng.get('start') or '—'} → {rng.get('end') or '—'} ({e.get('lookback_days')} d)", "cloud-tracker-billing", ecu_math],
        ["Stored size", f"{n1(st.get('data_stored_gb'))} GB · {n0(st.get('docs_count'))} docs · as of {st.get('as_of')} · {st.get('deployments_with_telemetry')} deployments with a row", size_src, size_math],
        ["Solution split", split, "use case, then features, billing family, and name; GB joined by deployment name", "One serverless project per solution. A solution with no bulk and no stored GB is not priced."],
        ["Retention", ret_txt, ret_src, ret_math],
        ["Workload", f"{wl.get('window_days')} d · {wl.get('indices')} indices · peak {n1((search_wl.get('peak') or {}).get('qps'))} QPS for {(search_wl.get('peak') or {}).get('pct_hours_mo')}% of hours · ingest {n1(ingest.get('docs_per_sec'))} docs/s · active {n0(ingest.get('active_hours_mo'))} h/mo · avg doc {n0(avg_doc) if avg_doc is not None else 'missing'} B", "cloud-tracker-index_telemetry, day averages. Average document size is dataset_size_bytes / docs_count.", "Hour mix is the Search Serverless estimator's active search hours. Docs/s and QPS are both scaled by this project's diagnostic search store divided by diagnostic org store. A missing document size leaves Search ingest at $0."],
        ["Contract", f"ARR {usd(cr.get('arr'))} · commit {n0(cr.get('commit_ecu_per_day'))} ECU/day" + (f" · shown rate ${cr.get('implied_usd_per_ecu')}/ECU" if cr.get("implied_usd_per_ecu") is not None else ""), "organization pivot", cr.get("note") or "For reference. Not applied to the ECH dollars."],
        (["Deployments without a size row",
          f"{missing} of {fr.get('n_deployments')} have no size on {st.get('as_of')}. {fr.get('n_size_moved')} now report under a sibling name. {missing - (fr.get('n_size_moved') or 0)} have no current size.",
          "cloud-tracker-data_pivot, each name's last size day and the names that started after it",
          f"The renamed clusters' data is already in the stored-GB total under the new name. All {fr.get('n_deployments')} stay in the ECU totals."]
         if fr.get("size_gaps") else
         ["Deployments without a size row", f"{missing} of {fr.get('n_deployments')} have no stored GB (not sized, or no storage row)", "same size snapshot as the stored-GB total", "They stay in the roster ECU totals and out of the stored-GB total. They are not given a serverless price."]),
    ]
    if sv.get("ech_contract_mo") is not None:
        lines = [
            f"ECH at the contract rate is {usd(sv.get('ech_contract_mo'))}/mo: {n0(sv.get('ech_list_mo'))} ECU × ARR ÷ (commit ECU/day × 365), shown as ${cr.get('implied_usd_per_ecu')}/ECU and applied unrounded.",
            f"The serverless estimate is {usd(sv.get('serverless_mo'))}/mo. Against the contract rate that is {usd(sv.get('cost_mo'))}/mo lower ({sv.get('cost_pct')}%), or {usd(sv.get('cost_yr'))}/yr. Serverless is not discounted.",
        ]
    else:
        if sv.get("ech_list_mo") is None:
            lines = [f"The deployment-scoped ECH comparison is unavailable because daily Cloud Tracker deployment billing could not be verified. The serverless estimate is {usd(sv.get('serverless_mo'))}/mo; savings are not calculated."]
        else:
            lines = [f"ECH billed cost in K360 is {usd(sv.get('ech_list_mo'))}/mo ({_headline_basis_text(sv)}). The serverless estimate is {usd(sv.get('serverless_mo'))}/mo. The estimated {_delta_word(sv.get('list_mo'))} is {_delta_usd(sv.get('list_mo'))}/mo ({_delta_pct(sv.get('list_pct'))}), or {_delta_usd(sv.get('list_yr'))}/yr."]
    body = table(["Input", "Value used", "Where it came from", "How it enters the math"], rows, ["left", "left", "left", "left"])
    body += bullets([
        "Every serverless dollar is an estimate from the serverless estimators. It is not a quote or a bill.",
        "The component breakdown and the sizing inputs are in the estimate above.",
        *lines,
    ])
    search = by_sol.get("search") or {}
    if search.get("peak_vcu") is not None and not str(search.get("pricing") or "").startswith("es3-estimator"):
        mix = search.get("hour_mix") or {}
        on_floor = float(search.get("peak_vcu") or 0) <= 28.05 and float(search.get("idle_vcu") or 0) <= 28.05
        floor = " Both sit on the 28 VCU floor at this stored size." if on_floor else ""
        ingest_note = " Average document size is missing in this run, so ingest is the 4 VCU floor." if avg_doc is None else ""
        body += _p(
            f"Search model. Peak VCU = max(28, 1,352 × stored GB / 139,760) = {search.get('peak_vcu')}. "
            f"Idle VCU = max(28, 1,204 × stored GB / 139,760) = {search.get('idle_vcu')}.{floor} "
            f"Hour mix is peak {mix.get('peak_pct')}%, non-peak {mix.get('nonpeak_pct')}%, idle {mix.get('idle_pct')}% of 730 h, from the workload window. "
            f"Non-peak hours are charged at the peak VCU. Search $ = those hours × VCU × $0.09 = {usd(search.get('search_mo'))}. "
            f"Retention $ = {n1(search.get('storage_gb') or search.get('stored_gb'))} GB × $0.047 = {usd(search.get('retention_mo'))}. "
            f"Ingest VCU = 4 when docs/s or average bytes is missing, otherwise max(4, MB/s × 4), × active hours × $0.14 = {usd(search.get('ingest_mo'))}.{ingest_note} "
            f"Support = 15% of those three = {usd(search.get('support_mo'))}. Sum = {usd(search.get('total_mo'))}/mo. This is a model, not a sheet."
        )
    return "<h3>Data used, and how the headline is calculated</h3>" + body


def _roster_notes(c: dict, sz: dict, cons: dict) -> list[str]:
    """Which deployments the sizing counts, and which it leaves out."""
    roster_notes: list[str] = []
    diag_cov = sz.get("diagnostics") or {}
    if diag_cov.get("active_month"):
        month = diag_cov.get("active_month")
        partial = " That month is partial." if diag_cov.get("active_month_partial") else ""
        roster_notes = [
            f"Deployments are those with a bill in {month}: {n0(diag_cov.get('active_deployments'))}.{partial}",
        ]
        if diag_cov.get("inactive_excluded"):
            roster_notes.append(
                f"{n0(diag_cov.get('inactive_excluded'))} deployments had no bill that month. Their last stored snapshot, {n0(diag_cov.get('inactive_snapshot_gb'))} GB, is not in this sizing."
            )
        if diag_cov.get("ecu_month") and diag_cov.get("active_month_partial"):
            roster_notes.append(f"ECU/mo is {diag_cov.get('ecu_month')} billing for the active deployments, the last complete month.")
        if diag_cov.get("decommissioned"):
            n = int(float(diag_cov.get("decommissioned") or 0))
            names = [str(x) for x in (diag_cov.get("decommissioned_names") or []) if x]
            named = f" ({', '.join(names[:8])})" if names else ""
            roster_notes.append(f"{n0(n)} billed {'deployment is' if n == 1 else 'deployments are'} decommissioned, not in the admin console{named}. No diagnostic can be captured and {'it adds' if n == 1 else 'they add'} no ingest.")
        if diag_cov.get("missing_diagnostics") or diag_cov.get("k360_fallback"):
            n = int(float(diag_cov.get("missing_diagnostics") or diag_cov.get("k360_fallback") or 0))
            noun = "deployment" if n == 1 else "deployments"
            verb = "has" if n == 1 else "have"
            add = "adds" if n == 1 else "add"
            names = [str(name) for name in (diag_cov.get("fallback_names") or []) if name]
            named = f" ({', '.join(names[:8])})" if names else ""
            roster_notes.append(f"{n0(n)} active {noun} {verb} no diagnostic bundle{named} and {add} no ingest.")
        if c.get("retention_set_days") == 30 and (cons.get("search") or {}).get("retention_months") is not None:
            roster_notes.append(
                f"Search disk is the measured store scaled from {cons['search'].get('retention_months')} months to 1 month. "
                "Observability and Security on this page are written as 1 month."
            )
    return roster_notes


def serverless_component_slide(acc: dict, *, new_page: bool = True, bare: bool = False, beside: bool = False) -> str:
    """Component dollars and the sizing inputs. Bare HTML sits beside the deployment-count chart.

    `beside` is the two tables on the deployment-count page, under the chart.
    The per-region list stays on the reconciliation page.
    """
    c = acc.get("consolidation") or {}
    svl = c.get("serverless") or {}
    by_sol = svl.get("by_solution") or {}
    sz = acc.get("sizing") or {}
    comp_rows = []
    for k, v in by_sol.items():
        if not ((v.get("stored_gb") or 0) > 0 or (v.get("total_mo") or 0) > 0):
            continue
        region_rows = [
            r for r in (v.get("by_region") or [])
            if isinstance(r, dict) and r.get("monthly") is not None
        ]
        region_sum = sum(float(r.get("monthly") or 0) for r in region_rows)
        total = float(v.get("total_mo") or 0)
        piece_vals = [
            ("search VCU", v.get("search_mo")),
            ("ingest", v.get("ingest_mo")),
            ("retain", v.get("retention_mo")),
            ("EIS", v.get("eis_mo") or None),
            ("support 15%", v.get("support_mo")),
        ]
        piece_vals = [(label, float(val)) for label, val in piece_vals if val is not None]
        pieces_sum = sum(val for _label, val in piece_vals)
        regions_are_the_total = bool(region_rows) and total and abs(region_sum - total) <= 1.0
        pieces_are_the_total = bool(piece_vals) and total and abs(pieces_sum - total) <= 1.0
        if k in ("observability", "security") and regions_are_the_total and not pieces_are_the_total:
            parts = [f"{r.get('region')} {usd(r.get('monthly'))}" for r in region_rows]
        elif pieces_are_the_total:
            parts = [f"{label} {usd(val)}" for label, val in piece_vals]
        else:
            parts = []
        comp_rows.append([k.title(), " + ".join(parts) or "—", usd(v.get("total_mo")), estimator_label(v.get("pricing"))])
    ml_line = float((c.get("ml_eis_carryover") or {}).get("monthly") or 0)
    if ml_line:
        comp_rows.append(["ML capacity", f"ML-node ECU billed on ECH, carried over as an EIS estimate (1 ECU = $1)", usd(ml_line), "Placeholder, not an estimator read-back"])
    comp_table = "<h3>By component</h3>" + table(
        ["Project", "Components / mo", "Estimate / mo", "Estimator"], comp_rows, ["left", "left", "right", "left"],
    )
    cons = sz.get("consolidated") or {}
    right = "<h3>Sizing inputs</h3>" + table(
        ["Solution", "Deployments", "ECU/mo", "Stored GB", "Kept (mo)", "GB/day"],
        [[k.title(), v.get("deployments"), n0(v.get("ecu_monthly_avg")), n0(v.get("stored_gb")), v.get("retention_months"), n1(v.get("daily_raw_gb"))] for k, v in cons.items()],
        ["left", "right", "right", "right", "right", "right"],
    )
    if beside:
        return grid(comp_table, right, ratio="1.05fr 1.15fr", gap="12px")
    left = comp_table + bullets([
        "On a Search row, add the component dollars to get the monthly total. Support is 15% of the other Search components.",
        "Observability and Security list one read-back per region. Those regions add up to the estimate.",
    ])
    roster = _roster_notes(c, sz, cons)
    if roster:
        right += bullets(roster)
    est = sz.get("estimators") or {}
    project_rows = []
    for sol_name in ("search", "observability", "security"):
        for region_row in (by_sol.get(sol_name) or {}).get("by_region") or []:
            project_rows.append([
                f"{sol_name.title()} · {region_row.get('region')}",
                usd(region_row.get("sizing_monthly") if region_row.get("sizing_monthly") is not None else region_row.get("monthly")),
                usd(region_row.get("monthly")),
                link(region_row.get("url"), "Open sizing") if region_row.get("url") else "not priced",
            ])
    est_rows = []
    if not project_rows:
        for k in ("observability", "security", "search"):
            x = est.get(k) or {}
            if not x:
                continue
            rb = x.get("readback") or {}
            blk = by_sol.get(k) or {}
            name = {"search": "Search Serverless", "observability": "Observability Serverless", "security": "Security Serverless"}.get(k, k.title())
            if k == "search" and blk.get("by_region") and blk.get("total_mo") is not None:
                monthly = usd(blk.get("total_mo"))
                year1 = usd(float(blk["total_mo"]) * 12)
            elif rb:
                monthly = usd(rb.get("monthly_steady_state")) if isinstance(rb.get("monthly_steady_state"), (int, float)) else (rb.get("monthly_steady_state") or "—")
                year1 = usd(rb.get("annual_year1")) if isinstance(rb.get("annual_year1"), (int, float)) else (rb.get("annual_year1") or "—")
            else:
                monthly, year1 = "—", "—"
            est_rows.append([name, monthly, year1, link(x.get("url"), "Open estimator") if x.get("url") else "not priced"])
    body = left + right
    search = by_sol.get("search") or {}
    if project_rows:
        project_rows.append(["Total", "", usd(svl.get("total_mo")), ""])
        body += "<h3>One sizing per region</h3>" + table(["Project", "Sizing / mo", "In the estimate", ""], project_rows, ["left", "right", "right", "left"], tones=[None] * (len(project_rows) - 1) + ["info"])
    elif est_rows:
        body += "<h3>Estimator copies</h3>" + table(["Estimator", "Monthly", "Year 1", ""], est_rows, ["left", "right", "right", "left"])
    notes = []
    if project_rows:
        notes.append("Each link is that region's sizing. A Search sizing is the capacity estimate. The estimate column adds that region's EIS, and the total is the figure used in this report.")
    sec_status = str((est.get("security") or {}).get("status") or "")
    if "no security workload" in sec_status:
        notes.append("Security was not priced. There is no security workload.")
    elif "no diagnostic bulk" in sec_status:
        notes.append("Security was not priced. It has no diagnostic bulk to write a one-year estimate from.")
    body += bullets(notes)
    folder = (sz.get("drive_folder") or {}).get("url")
    if folder:
        body += f"<p style='margin:4px 0 0'>{link(folder, 'Drive folder')}</p>"
    if bare:
        return body
    return section("Estimated monthly serverless total, by component", body, new_page=new_page)


def _raw_cell(v: float) -> str:
    return "0" if v <= 0 else f"{v:,.3f}"


def _metered_cell(v: float) -> str:
    if v <= 0:
        return "0"
    if v < 0.01:
        return f"{v:.3f}"
    return f"{v:,.2f}"


def metered_rate_section(acc: dict) -> str:
    """Per-deployment Observability ingest rate. Not a D38 quote."""
    c = acc.get("consolidation") or {}
    rates = list(c.get("metered_rates") or [])
    if not rates and _from_diagnostics(acc):
        from skill_paths import find_skill, scripts_dir

        diag_scripts = scripts_dir(find_skill("diag-serverless-consolidation", Path(__file__).resolve().parent))
        if str(diag_scripts) not in sys.path:
            sys.path.insert(0, str(diag_scripts))
        from consolidation import observability_metered_rates
        rates = observability_metered_rates((acc.get("solutions") or {}).get("by_deployment") or [], 1.0)
    if not rates:
        return ""

    def row(r: dict) -> list:
        rate = r.get("usd_per_gb")
        return [
            r.get("name") or "",
            _raw_cell(float(r.get("raw_gb_day") or 0)),
            _metered_cell(float(r.get("metered_gb_day") or 0)),
            "—" if rate is None else f"${float(rate):.3f}",
        ]

    def at_top_rate(r: dict) -> bool:
        rate = r.get("usd_per_gb")
        return rate is not None and abs(float(rate) - 0.5) < 1e-6

    accounted = c.get("ingest_basis") == "compressioncalc_accounted_for"
    expansion = _metered_expansion(acc)
    headers = ["Deployment", "Accounted GB/day" if accounted else ("Bulk GB/day" if expansion == 1 else "Raw GB/day"), "Metered GB/day", "Metered rate"]
    align = ["left", "right", "right", "right"]
    mid = (len(rates) + 1) // 2
    left, right = rates[:mid], rates[mid:]
    if accounted:
        rate_lead = "The GB/day in this table is the write-phase bulk rate. Metered GB/day is that figure × 1.595. Logs are 90% and metrics are 10%. Each stream walks the Observability ingest bands on its own. The rate is that deployment's blended dollars per metered GB when it is its own project."
    elif expansion == 1:
        rate_lead = "Diagnostic bulk is the metered GB/day: it is measured after ingest pipelines and before compression, so no expansion factor is applied. Logs are taken as 90% and metrics as 10% in this band walk. Each stream walks the Observability ingest bands on its own. The rate is that deployment's blended dollars per metered GB when it is its own project."
    else:
        rate_lead = "Metered GB/day is raw bulk × 1.595. That 1.595 expansion is this band walk, not G29 or G30 on the Observability sheet. Logs are 90% and metrics are 10%. Each stream walks the Observability ingest bands on its own. The rate is that deployment's blended dollars per metered GB when it is its own project."
    body = bullets([
        rate_lead,
        "The first 50 metered GB/day are $0.50 per GB. The bands then step to $0.325, $0.225, $0.15, $0.105, $0.10, $0.095, and $0.0925. A deployment inside the first band on both streams is $0.500, and that row is marked in red. A deployment with no bulk has no rate.",
        "This rate is not the monthly quote. The monthly quote remains the Observability estimator read-back, which also includes retention and support.",
    ])
    body += grid(
        table(headers, [row(r) for r in left], align, ["danger" if at_top_rate(r) else None for r in left]),
        table(headers, [row(r) for r in right], align, ["danger" if at_top_rate(r) else None for r in right]),
        ratio="1fr 1fr",
    )
    return "<h3>Deployment consolidation analysis across metered ingest rates</h3>" + body


def _integrity_block(acc: dict) -> str:
    """Check, score, and pass for the Appendix. Not a serverless bill."""
    block = (acc.get("consolidation") or {}).get("integrity") or {}
    checks = block.get("checks") or []
    if not checks:
        return ""
    score = block.get("score")
    passed = block.get("passed")
    if score is None:
        headline = "Quote integrity was not scored."
    else:
        flagged = [row.get("check") for row in checks if row.get("score") is not None and row.get("passed") is False]
        warned = [row.get("check") for row in checks if row.get("warning")]
        mark = "Pass" if passed else "Fail"
        headline = f"Quote integrity {float(score):.3f} — {mark}."
        if warned:
            headline += " Warning: " + ", ".join(str(name) for name in warned) + "."
        if passed and flagged:
            headline += " Flagged: " + ", ".join(str(name) for name in flagged) + "."
    rows = []
    tones = []
    for row in checks:
        value = row.get("score")
        flag = row.get("passed")
        if row.get("warning"):
            shown = "—" if value is None else f"{float(value):.3f}"
            word, tone = "Warning", "warning"
        elif value is None:
            shown, word, tone = "—", "n/a", None
        else:
            shown = f"{float(value):.3f}"
            word = "Pass" if flag else "Fail"
            tone = "success" if flag else "danger"
        rows.append([row.get("check") or "", shown, word, row.get("detail") or ""])
        tones.append(tone)
    return (
        "<h3>Quote integrity</h3>"
        + _confidence_block(block)
        + bullets([
            headline,
            "The score is the mean of the checks that apply. A check that does not apply is n/a and stays out of the mean.",
            "The quote passes only when every scored check passes its own bar. One failed check fails it. The score is the mean and does not decide the verdict. An echo gap equal to the tolerance (0.1% of the written bulk, at least 0.02 GB/day) scores 0 on that component and still passes it. E73 must be 0.",
            "This scores whether the written inputs, the sheet echo, and the published totals agree. It is not a serverless bill.",
        ])
        + table(["Check", "Score", "Pass", "Measured"], rows, ["left", "right", "left", "left"], tones)
    )


_CONFIDENCE_TONE = {"High": "success", "Moderate": "warning", "Low": "danger"}


def _compared_share_cover(c: dict) -> str:
    """How much of the ECH bill the cover's comparison covers, and where the rest sits.

    A saving or an increase on a small part of the bill reads like one on the whole bill, so the
    share is on the page next to the numbers. Silent when the comparison is the whole window.
    """
    scope = (c or {}).get("ech_scope") or {}
    if scope.get("status") != "complete":
        return ""
    try:
        window = float(scope.get("window_mo") or 0)
        compared = float(scope.get("in_comparison_mo") or 0)
    except (TypeError, ValueError):
        return ""
    if window <= 0 or abs(window - compared) <= 0.5:
        return ""
    share = 100 * compared / window
    parts = [("Compared", compared, "#0B64DD")]
    if scope.get("scope") == "priced":
        parts += [
            ("Stays on ECH, region not offered on Serverless", float(scope.get("stays_on_ech_mo") or 0), "#69707D"),
            ("No serverless price", float(scope.get("unpriced_mo") or 0), "#C9CED6"),
            ("Existing serverless projects", float(scope.get("serverless_mo") or 0), "#98A2B3"),
            ("No deployment on the roster", float(scope.get("other_mo") or 0), "#E1E4E8"),
        ]
    else:
        parts += [("Stays on ECH, region not offered on Serverless", float(scope.get("stays_on_ech_mo") or 0), "#69707D")]
    parts = [p for p in parts if p[1] > 0.5]
    segs = "".join(
        f"<div title='{esc(name)} {usd(val)}/mo' style='width:{max(100 * val / window, 0.6):.2f}%;background:{color}'></div>"
        for name, val, color in parts
    )
    legend = " · ".join(f"<span style='white-space:nowrap'><i style='display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:4px;background:{color}'></i>{esc(name)} {usd(val)}/mo</span>" for name, val, color in parts)
    body = (
        f"The cover's saving or increase is on {share:.0f}% of the ECH bill: {usd(compared)} of {usd(window)}/mo billed in the window. "
        f"<div style='display:flex;height:10px;margin:6px 0 4px;border-radius:3px;overflow:hidden;background:#EEF2F7'>{segs}</div>"
        f"<div style='font-size:11px'>{legend}</div>"
    )
    return callout(f"Compared on {share:.0f}% of the ECH bill", body, "warning" if share < 50 else "info")


def _region_swap_cover(c: dict) -> str:
    """The cover callout for US deployments quoted in a different region of the same provider."""
    support = (c or {}).get("region_support") or {}
    rows = [r for r in (support.get("swapped") or []) if isinstance(r, dict)]
    if not rows:
        return ""
    total = support.get("swapped_ech_mo")
    pairs = sorted({f"{r.get('provider')} {r.get('from')} to {r.get('to')}" for r in rows})
    named = ", ".join(
        f"{esc(r.get('name'))} ({esc(r.get('from'))} to {esc(r.get('to'))}" + (f", {usd(r.get('ech_mo'))}/mo" if r.get("ech_mo") is not None else "") + ")"
        for r in rows[:6]
    ) + ("" if len(rows) <= 6 else f", and {len(rows) - 6} more")
    many = len(rows) != 1
    body = (
        f"Elastic Cloud Serverless is not offered in {'these regions' if len(pairs) > 1 else 'this region'}, so "
        f"{len(rows)} US ECH {'deployments are' if many else 'deployment is'} quoted in the nearest offered region of the same provider: "
        f"{esc('; '.join(pairs))}"
        + (f", {usd(total)}/mo of ECH billing" if total is not None else "")
        + f". {named}. The US has no data-residency constraint here, and staying on one provider keeps a marketplace purchase valid. "
        "Moving needs a region migration: a serverless project cannot change region after it is created, and latency, data transfer "
        "and cutover work are not in the estimate."
    )
    return callout("Region change assumed: quoted in a different region of the same provider", body, "warning")


def _stays_on_ech_cover(c: dict) -> str:
    """The cover callout for workloads in a region Elastic Cloud Serverless is not offered in."""
    support = (c or {}).get("region_support") or {}
    rows = [r for r in (support.get("stays_on_ech") or []) if isinstance(r, dict)]
    if not rows:
        return ""
    regions = sorted({f"{r.get('provider')} {r.get('region')}" for r in rows})
    total = support.get("stays_on_ech_mo")
    named = ", ".join(
        f"{esc(r.get('name'))} ({esc(r.get('region'))}" + (f", {usd(r.get('ech_mo'))}/mo" if r.get("ech_mo") is not None else "") + ")"
        for r in rows[:6]
    ) + ("" if len(rows) <= 6 else f", and {len(rows) - 6} more")
    many = len(rows) != 1
    body = (
        f"{len(rows)} ECH {'deployments run' if many else 'deployment runs'} in {', '.join(esc(x) for x in regions)}, "
        f"where Elastic Cloud Serverless is not offered. No serverless price is quoted for {'them' if many else 'it'}: "
        f"{'those workloads continue' if many else 'that workload continues'} on ECH"
        + (f" at {usd(total)}/mo" if total is not None else "")
        + f" and {'are' if many else 'is'} not in the comparison. {named}. "
        f"Supported regions are the <a href='{esc(support.get('source'))}'>Serverless regions page</a>, read {esc(support.get('source_read'))}."
    )
    carry = ""
    ws = support.get("with_stays") or {}
    if total is not None and ws:
        delta = float(ws.get("delta_mo") or 0)
        word = "saving" if delta > 0 else "increase"
        carry = (
            f"<div style='margin-top:6px'><b>How it carries over:</b> it keeps billing on ECH at the same cost. "
            f"With the serverless estimate, the quoted workload plus this part costs {usd(ws.get('serverless_plus_stays_mo'))}/mo "
            f"({usd((ws.get('serverless_plus_stays_mo') or 0) - (ws.get('stays_mo') if ws.get('stays_mo') is not None else total))} serverless + {usd(ws.get('stays_mo') if ws.get('stays_mo') is not None else total)} ECH), "
            f"against {usd(ws.get('ech_today_mo'))}/mo on ECH today: a {usd(abs(delta))}/mo {word}"
            + (f" ({abs(float(ws['delta_pct'])):.1f}%)" if ws.get("delta_pct") is not None else "")
            + ".</div>"
        )
    title = (f"Cannot be moved: {usd(total)}/mo stays on ECH, region not offered on Serverless" if total is not None
             else "Stays on ECH: region not offered on Serverless")
    return callout(title, body + carry, "warning")


# The estimator's support uplift by tier, and the tier names the sizing uses for each. The sizing
# defaults to Premium (the estimator's Enterprise), so the tier is an assumption unless --support set it.
_SUPPORT_UPLIFT = {"standard": 0.0, "gold": 0.05, "platinum": 0.10, "enterprise": 0.15}
_SUPPORT_ALIAS = {"limited": "standard", "base": "gold", "enhanced": "platinum", "premium": "enterprise"}
# A deployment is named when the uplift is at least this share of the amount serverless costs above ECH.
_SUPPORT_DRIVER_SHARE = 0.5


def support_uplift_drivers(rows: list[dict], tier: str | None, ech_plan: str | None = None) -> dict | None:
    """Priced deployments where serverless costs more than ECH and the support uplift is most of the gap.

    The uplift is a percentage on the whole estimator price, so a project's uplift is its price times
    pct / (1 + pct). The ECH figure is the K360 billed cost, which has no support line: the plan is in the SKU rate. None when
    the tier carries no uplift or no deployment costs more on serverless.

    `tier` is what the estimate carries: Serverless offers Enterprise support only. `ech_plan` is the account's own plan on ECH.
    When its percentage is lower, the estimate steps up, and `step_up_mo` is that step on these deployments: the part of the
    support dollars that the ECH rate, which carries the plan's premium, does not already hold.
    """
    key = str(tier or "Premium").strip().lower()
    key = _SUPPORT_ALIAS.get(key, key)
    pct = _SUPPORT_UPLIFT.get(key)
    if not pct:
        return None
    plan_key = _SUPPORT_ALIAS.get(str(ech_plan or "").strip().lower(), str(ech_plan or "").strip().lower())
    plan_pct = _SUPPORT_UPLIFT.get(plan_key)
    step = max(0.0, pct - plan_pct) if plan_pct is not None else None
    drivers = []
    for r in rows or []:
        if not isinstance(r, dict) or r.get("status") != "priced":
            continue
        ech, project = r.get("ech_peak_mo"), r.get("project_mo")
        if ech is None or project is None:
            continue
        gap = float(r.get("serverless_mo") if r.get("serverless_mo") is not None else project) - float(ech)
        uplift = float(project) * pct / (1 + pct)
        if gap > 0 and uplift >= _SUPPORT_DRIVER_SHARE * gap:
            drivers.append({
                "name": r.get("name"), "ech_mo": float(ech), "serverless_mo": float(project) + float(r.get("ml_mo") or 0),
                "gap_mo": gap, "uplift_mo": uplift, "gap_without_support_mo": gap - uplift,
                "step_up_mo": None if step is None else float(project) * step / (1 + pct),
            })
    if not drivers:
        return None
    drivers.sort(key=lambda d: -d["gap_mo"])
    return {"tier": key.title(), "pct": pct, "drivers": drivers,
            "gap_mo": sum(d["gap_mo"] for d in drivers), "uplift_mo": sum(d["uplift_mo"] for d in drivers),
            "ech_plan": plan_key.title() if plan_pct is not None else None, "ech_plan_pct": plan_pct,
            "step_up_mo": None if step is None else sum(d["step_up_mo"] for d in drivers)}


def _excluded_charges_cover(c: dict) -> str:
    """One line on the cover, beside the headline: what the ECH bill carries and the serverless estimate does not price.

    It is a line and not a callout box because the cover has to fit one printed page.
    """
    names = [str(n) for n in ((c or {}).get("excluded_from_estimate") or []) if n]
    if not names:
        return ""
    return (
        f"<div class='cap'><b>Not in the serverless estimate:</b> {esc(', '.join(names))}. "
        "The ECH figure is the K360 cost field and carries data transfer, so the comparison leans slightly toward serverless.</div>"
    )


def _support_uplift_cover(acc: dict, c: dict) -> str:
    """Cover callout: why a deployment costs more on serverless when the support uplift explains most of it.

    Fires for any tier that carries an uplift (Platinum 10%, Enterprise 15%, Gold 5%), so a Platinum
    account in the same position is flagged the same way, with its own percentage.
    """
    found = support_uplift_drivers(((c or {}).get("cost_by_deployment") or {}).get("rows") or [], (acc.get("sizing") or {}).get("support_tier"), (acc.get("sizing") or {}).get("ech_plan"))
    if not found:
        return ""
    d, pct = found["drivers"], int(round(found["pct"] * 100))
    named = "; ".join(
        f"{esc(x['name'])}: {usd(x['serverless_mo'])} serverless vs {usd(x['ech_mo'])} ECH, {usd(x['gap_mo'])}/mo above, "
        f"of which {usd(x['uplift_mo'])} is support ({'still ' + usd(x['gap_without_support_mo']) + ' above' if x['gap_without_support_mo'] > 0 else 'ECH is ' + usd(-x['gap_without_support_mo']) + ' higher without it'})"
        for x in d[:4]
    ) + ("" if len(d) <= 4 else f"; {len(d) - 4} more")
    sizing = acc.get("sizing") or {}
    plan, plan_pct = found.get("ech_plan"), found.get("ech_plan_pct")
    if plan and plan_pct is not None and plan_pct < found["pct"]:
        # The account is on a lower plan on ECH. Serverless offers Enterprise only, so moving steps the support up.
        tier_note = (
            f"This account is on {esc(plan)} on ECH ({int(round(plan_pct * 100))}%). Serverless offers Enterprise support only, so the estimate steps up "
            f"from {int(round(plan_pct * 100))}% to {pct}%: {usd(found['step_up_mo'])}/mo of the support figure is that step."
        )
    elif plan:
        tier_note = f"This account is on {esc(plan)} on ECH, the same support as the estimate."
    else:
        tier_note = "K360 gave no plan for this account."
    body = (
        f"{len(d)} {'deployments cost' if len(d) != 1 else 'deployment costs'} more on serverless mainly because the estimator adds "
        f"{esc(found['tier'])} support at {pct}% to the whole price. ECH capacity is billed by plan (every K360 capacity SKU is Cloud-&lt;plan&gt;_…) with no separate support line, so the ECH figure carries its plan inside the rate. "
        f"Support is {usd(found['uplift_mo'])} of the {usd(found['gap_mo'])}/mo these deployments cost above ECH. {named}. "
        f"{tier_note} Whether the premium inside the ECH rate matches the plan's percentage is not established from billing, so treat the support share as the part of the gap to check before presenting it as a platform cost difference."
    )
    return callout(f"Why serverless costs more here: {found['tier']} support adds {pct}%", body, "warning")


def ech_stack_shares(acc: dict, c: dict) -> list[tuple[str, float, str]] | None:
    """What the ECH bill is made of, as shares of one month: (name, share, colour). None when it is not known.

    K360 gives the composition for the whole lookback, not month by month, so every month is split at that mix.
    Data transfer is the data-transfer meters' share of the non-capacity bill. The rest of it is snapshots and other.
    """
    comp = (c or {}).get("ech_composition") or {}
    tiers, fixed, ml, non_cap = (float(comp.get(k) or 0) for k in ("data_tiers_mo", "fixed_overhead_mo", "ml_nodes_mo", "non_capacity_mo"))
    total = tiers + fixed + ml + non_cap
    if total <= 0:
        return None
    rows = [t for t in ((acc.get("cloud") or {}).get("non_capacity") or []) if isinstance(t, dict)]
    nc_total = sum(float(t.get("ecu") or 0) for t in rows)
    transfer = non_cap * sum(float(t.get("ecu") or 0) for t in rows if str(t.get("type")).startswith("data-transfer")) / nc_total if nc_total > 0 else 0.0
    parts = [
        ("ECH capacity", tiers, "#0B64DD"),
        ("ECH fixed overhead", fixed, "#48A0FF"),
        ("ECH ML nodes", ml, "#00BFB3"),
        ("ECH data transfer", transfer, "#007A73"),
        ("ECH snapshots, other", non_cap - transfer, "#153385"),
    ]
    return [(name, v / total, color) for name, v, color in parts if v / total > 0.0005]


def serverless_stack(c: dict, serverless_mo: float, support_label: str) -> list[tuple[str, float, str]] | None:
    """The serverless estimate split by the estimator's own cost lines: (name, $/mo, colour). None when it cannot be.

    Summed over the one-project-per-deployment sheets. The ML capacity carried over is its own piece, and whatever is
    left is named, never spread over the lines. None when the lines add to more than the estimate.
    """
    sheets = [e for e in ((c or {}).get("one_to_one_estimates") or []) if isinstance(e, dict) and e.get("components")]
    if not sheets:
        return None
    total = lambda key: round(sum(float((e["components"] or {}).get(key) or 0) for e in sheets), 2)  # noqa: E731
    parts = [
        ("Search VCU", total("search_monthly"), "#F04E98"),
        ("Ingest", total("ingest_monthly"), "#F5A700"),
        ("Storage", total("storage_monthly"), "#C78A00"),
        (support_label, total("support_monthly"), "#BD271E"),
        ("ML / EIS carried over", round(float(((c or {}).get("ml_eis_carryover") or {}).get("monthly") or 0), 2), "#9170B8"),
    ]
    rest = float(serverless_mo) - sum(v for _n, v, _c in parts)
    if rest < -1.0:
        return None
    if rest > 1.0:
        parts.append(("Other serverless", round(rest, 2), "#98A2B3"))
    return [p for p in parts if p[1] > 0.5]


def _text_on(color: str) -> str:
    """White text on a dark fill, dark text on a light one."""
    h = color.lstrip("#")
    try:
        r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return "#fff"
    return "#1A1C21" if 0.299 * r + 0.587 * g + 0.114 * b > 150 else "#fff"


# What each side of the cover's comparison is made of, mapped to categories a reader recognises. The ECH lines come
# from `ech_stack_shares` and the serverless lines from `serverless_stack`.
_CHANGE_CAPACITY = "Capacity → compute, ingest, storage"
_CHANGE_ML = "ML nodes → ML / EIS carry-over"
_CHANGE_OVERHEAD = "Fixed overhead (none on serverless)"
_CHANGE_TRANSFER = "Data transfer, snapshots (not priced)"
_CHANGE_OTHER_ECH = "Other ECH charges"


def change_categories(ech: dict[str, float], svl: dict[str, float]) -> list[tuple[str, float]]:
    """What changes between one ECH month and the serverless estimate: (category, $/month), largest change first.

    A positive change costs more on serverless. The categories pair what the two sides have in common (ECH capacity
    with the estimator's compute, ingest and storage; ML nodes with the ML and EIS carry-over) and name what only one
    side has: ECH's fixed overhead and data transfer, serverless support. The changes add up to the serverless total
    minus the ECH month. A line it does not know is kept under a category and never dropped.
    """
    totals: dict[str, float] = {}
    for name, value in ech.items():
        label = str(name)
        key = (
            _CHANGE_CAPACITY if label == "ECH capacity"
            else _CHANGE_ML if label == "ECH ML nodes"
            else _CHANGE_OVERHEAD if label == "ECH fixed overhead"
            else _CHANGE_TRANSFER if label in ("ECH data transfer", "ECH snapshots, other")
            else _CHANGE_OTHER_ECH
        )
        totals[key] = totals.get(key, 0.0) - float(value)
    for name, value in svl.items():
        label = str(name)
        key = label if label.startswith("Support") else (_CHANGE_ML if label == "ML / EIS carried over" else _CHANGE_CAPACITY)
        totals[key] = totals.get(key, 0.0) + float(value)
    rows = [(label, value) for label, value in totals.items() if abs(value) >= 0.5]
    rows.sort(key=lambda row: -abs(row[1]))
    return rows


def change_figure(months: list[tuple[str, float]], svl_total: float, changes: list[tuple[str, float]], *,
                  latest_label: str, neutral: bool = False, width: int = 940) -> str:
    """The cover's monthly cost figure: each ECH month against the serverless estimate, and what changes in the latest.

    Left, one column per compared ECH month with the serverless estimate as one dashed line. Right, the change in the
    latest month by category around zero (teal costs less on serverless, red costs more), ending in the net, which is the
    headline. The columns start at zero so a small gap is not exaggerated, and the changes carry the precision. It is
    kept short because the cover has to fit one printed page.
    """
    ink, muted, navy = "#1A1C21", "#69707D", PALETTE[3]
    blue, pink, up, down = PALETTE[0], PALETTE[2], TONE["danger"], TONE["success"]
    sign = lambda v: ("+" if v > 0 else "−") + usd(abs(v))  # noqa: E731
    latest = float(months[-1][1]) if months else 0.0
    net = float(svl_total) - latest
    out: list[str] = []

    # Left panel: columns, and the estimate as a dashed line labelled to its right so no label sits on a column.
    lx, lw, label_w, top, plot_h = 0, 340, 88, 28, 118
    cols_w = lw - label_w
    out.append(f"<text x='{lx}' y='12' font-size='11' font-weight='700' fill='{navy}'>Each month on ECH, against the serverless estimate</text>")
    peak = max([float(v) for _m, v in months] + [float(svl_total), 1.0]) * 1.12
    bw = min(78.0, cols_w / (max(len(months), 1) * 1.55))
    gap = (cols_w - bw * len(months)) / (len(months) + 1) if months else 0
    base = top + plot_h
    for i, (label, value) in enumerate(months):
        x = lx + gap + i * (bw + gap)
        h = plot_h * float(value) / peak
        out.append(f"<rect x='{x:.1f}' y='{base - h:.1f}' width='{bw:.1f}' height='{h:.1f}' fill='{blue}' rx='2'/>")
        # The value sits at the foot of the column, where the estimate line (near the tops) does not cross it.
        inside = h >= 24
        out.append(
            f"<text x='{x + bw / 2:.1f}' y='{(base - 8) if inside else (base - h - 6):.1f}' font-size='12' font-weight='700' "
            f"text-anchor='middle' fill='{'#fff' if inside else ink}'>{usd(value)}</text>"
        )
        out.append(f"<text x='{x + bw / 2:.1f}' y='{base + 15}' font-size='11' text-anchor='middle' fill='{muted}'>{esc(label)}</text>")
    ly = base - plot_h * float(svl_total) / peak
    out.append(f"<line x1='{lx}' y1='{ly:.1f}' x2='{cols_w + 4}' y2='{ly:.1f}' stroke='{pink}' stroke-width='2.4' stroke-dasharray='7 4'/>")
    ty = min(max(ly - 8, top + 8), base - 26)
    for k, (text, weight) in enumerate((("Serverless", "700"), ("estimate", "700"), (usd(svl_total), "700"))):
        out.append(f"<text x='{cols_w + 10}' y='{ty + 12 * k:.1f}' font-size='11' font-weight='{weight}' fill='{pink}'>{esc(text)}</text>")
    out.append(f"<line x1='{lx}' y1='{base}' x2='{lx + lw}' y2='{base}' stroke='#D3DAE6'/>")

    # Right panel: the change by category, around zero.
    rx, gutter, row_h, bar_h = 370, 220, 24, 18
    plot_x0 = rx + gutter
    zero = plot_x0 + (width - plot_x0) / 2
    scale = 0.62 * (width - plot_x0) / 2 / max([abs(v) for _l, v in changes] + [abs(net), 1.0])
    out.append(f"<text x='{rx}' y='12' font-size='11' font-weight='700' fill='{navy}'>What changes on serverless in {esc(latest_label)} ($ per month)</text>")

    def bar(y: float, value: float, size: str) -> None:
        color = up if value > 0 else down
        a, b = sorted((zero, zero + value * scale))
        out.append(f"<rect x='{a:.1f}' y='{y + 3:.1f}' width='{max(b - a, 2):.1f}' height='{bar_h}' fill='{color}' rx='2'/>")
        tx = zero + value * scale + (6 if value > 0 else -6)
        out.append(
            f"<text x='{tx:.1f}' y='{y + 16:.1f}' font-size='{size}' font-weight='700' "
            f"text-anchor='{'start' if value > 0 else 'end'}' fill='{color}'>{sign(value)}</text>"
        )

    for i, (label, value) in enumerate(changes):
        y = top - 4 + i * row_h
        out.append(f"<text x='{plot_x0 - 8}' y='{y + 16:.1f}' font-size='11' text-anchor='end' fill='{ink}'>{esc(label)}</text>")
        bar(y, value, "12")
    yn = top - 4 + len(changes) * row_h + 6
    out.append(f"<line x1='{plot_x0}' y1='{yn - 2:.1f}' x2='{width}' y2='{yn - 2:.1f}' stroke='#D3DAE6'/>")
    out.append(
        f"<text x='{plot_x0 - 8}' y='{yn + 16:.1f}' font-size='12' font-weight='700' text-anchor='end' fill='{ink}'>"
        f"{'Net difference' if neutral else 'Net, the headline'}</text>"
    )
    bar(yn, net, "13")
    out.append(f"<line x1='{zero:.1f}' y1='{top - 8}' x2='{zero:.1f}' y2='{yn + 25:.1f}' stroke='{muted}' stroke-width='1'/>")
    out.append(f"<text x='{zero - 8:.1f}' y='{yn + 38:.1f}' font-size='10' text-anchor='end' fill='{down}'>← cheaper on serverless</text>")
    out.append(f"<text x='{zero + 8:.1f}' y='{yn + 38:.1f}' font-size='10' fill='{up}'>costs more on serverless →</text>")
    height = max(base + 22, yn + 44)
    label = f"Monthly ECH cost by month against the serverless estimate, and the change by category in {latest_label}. Net {sign(net)} per month."
    return f"<svg viewBox='0 0 {width} {height:.0f}' width='100%' role='img' aria-label='{esc(label)}'>{''.join(out)}</svg>"


def hstack_chart(rows: list[tuple[str, str]], series: list[tuple[str, list[float]]], colors: list[str], *,
                 width: int = 940, label_w: int = 178, bar_h: int = 30, gap: int = 10, min_label_px: float = 44.0) -> str:
    """One horizontal bar per row, each stacked by what it is made of, all on one dollar scale.

    A segment is labelled with its dollars when it is wide enough to hold them. The row's total is at the end of the bar.
    The pieces are named in the legend and every amount is in the table under the chart.
    """
    n = len(rows)
    totals = [sum(float(vals[i] or 0) for _name, vals in series) for i in range(n)]
    pad_r = 74
    span = width - label_w - pad_r
    scale = span / (max(totals) or 1.0)
    pitch = bar_h + gap
    out = [f"<svg viewBox='0 0 {width} {pitch * n + 10}' width='100%' xmlns='http://www.w3.org/2000/svg' font-size='12' font-family='inherit'>"]
    for i, (label, sub) in enumerate(rows):
        y = 2 + i * pitch
        words, lines, cur = label.split(), [], ""
        for w in words:
            if cur and len(cur) + 1 + len(w) > 26:
                lines.append(cur)
                cur = w
            else:
                cur = f"{cur} {w}".strip()
        lines.append(cur)
        lines = lines[:2]
        if sub:
            lines.append(sub)
        top = y + bar_h / 2 - 7 * (len(lines) - 1) / 2 + 4
        for k, line in enumerate(lines):
            muted = " fill='#69707D' font-size='11'" if sub and k == len(lines) - 1 else " fill='#1A1C21'"
            out.append(f"<text x='0' y='{top + 14 * k - 1:.1f}'{muted}>{esc(line)}</text>")
        x = float(label_w)
        for (name, vals), color in zip(series, colors):
            v = float(vals[i] or 0)
            if v <= 0:
                continue
            w = v * scale
            out.append(f"<rect x='{x:.1f}' y='{y}' width='{max(w - 1, 0.5):.1f}' height='{bar_h}' fill='{color}'><title>{esc(name)} {usd(v)}/mo</title></rect>")
            if w >= min_label_px:
                out.append(f"<text x='{x + w / 2:.1f}' y='{y + bar_h / 2 + 4:.1f}' text-anchor='middle' fill='{_text_on(color)}' font-weight='600'>{usd(v)}</text>")
            x += w
        out.append(f"<text x='{x + 6:.1f}' y='{y + bar_h / 2 + 4:.1f}' font-weight='700' fill='#1A1C21'>{usd(totals[i])}</text>")
    out.append("</svg>")
    return "".join(out)


def stack_legend(series: list[tuple[str, list[float]]], colors: list[str]) -> str:
    """One key under a stacked chart: a swatch and a name for each piece that is drawn."""
    items = [
        f"<span style='white-space:nowrap;margin-right:12px'><i style='display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:4px;background:{color}'></i>{esc(name)}</span>"
        for (name, vals), color in zip(series, colors) if any((v or 0) > 0.5 for v in vals)
    ]
    return f"<div style='font-size:10px;line-height:1.5;margin:0 0 4px'>{''.join(items)}</div>"


def _confidence_cover(integrity: dict) -> str:
    """The confidence band on page 1, with the reason it is not High.

    The appendix carries the full weighted table. Here it is one sentence, because
    the reader of page 1 is deciding whether to put this number in front of a
    customer and needs to know what it rests on.
    """
    conf = (integrity or {}).get("confidence") or {}
    band, score = conf.get("band"), conf.get("score")
    if not band or score is None:
        return ""
    drivers = [row for row in (conf.get("drivers") or []) if isinstance(row, dict)]
    body = "How much of this estimate rests on measurement rather than assumption, weighted by what moves the price. It is not the same question as the integrity checks, which ask whether the quote adds up."
    if band != "High" and drivers:
        named = ", ".join(str(row.get("check")) for row in drivers[:2])
        more = len(drivers) - min(2, len(drivers))
        body += f" Held down mainly by: {named}{f', and {more} more' if more else ''}. Appendix A lists each one and what it costs."
    elif band == "High":
        body += " Every weighted input was measured or stated."
    return callout(
        f"Confidence {band} · {float(score):.2f}",
        esc(body),
        _CONFIDENCE_TONE.get(str(band), "neutral"),
    )


def _confidence_block(block: dict) -> str:
    """How much of the quoted price was measured, and what is holding it back.

    Separate from Pass and Fail, which say whether the quote assembled correctly.
    A quote can be correctly assembled from inputs that were largely assumed, and
    the reader has to be able to tell those apart.
    """
    conf = (block or {}).get("confidence") or {}
    band, score = conf.get("band"), conf.get("score")
    if not band or score is None:
        return ""
    tone = _CONFIDENCE_TONE.get(str(band), "neutral")
    lead = (
        callout(
            f"Confidence {band} · {float(score):.2f}",
            esc(
                "How much of this price rests on measurement rather than assumption. That is not the "
                "question Pass or Fail answers below: a quote can add up perfectly and still be built "
                "on a retention month nobody measured."
            ),
            tone,
        )
    )
    drivers = [row for row in (conf.get("drivers") or []) if isinstance(row, dict)]
    if not drivers:
        return lead + bullets(["Every evidence check scored full marks. Nothing is holding the confidence down."])
    rows = [
        [
            str(row.get("check") or ""),
            f"{float(row.get('score') or 0):.3f}",
            f"×{int(row.get('weight') or 0)}",
            f"−{float(row.get('cost') or 0) * 100:.1f} pts",
            str(row.get("detail") or ""),
        ]
        for row in drivers
    ]
    return (
        lead
        + bullets([
            "Weighted mean of the evidence checks: what the bundles could measure, how much of the "
            "fleet they cover, and where a sheet had to be written. A check is weighted by how much "
            "it moves the dollar — retention and coverage ×3, ingest, region, EIS and the measurement "
            "windows ×2, a flag beside a measured figure ×1.",
            "High is 0.85 and up, Moderate 0.60 and up, Low below that. The band is the figure to "
            "quote: two decimals of a weighted mean imply a precision these inputs do not have.",
            "The rows below are in the order worth acting on. Cost is what each one takes off the score.",
        ])
        + table(
            ["Holding confidence down", "Score", "Weight", "Cost", "Why"],
            rows, ["left", "right", "right", "right", "left"],
            [_CONFIDENCE_TONE.get(str(band), "neutral")] * len(rows),
        )
    )


def _search_estimated(acc: dict) -> bool:
    """True when Search itself was priced. A skipped Search estimator is not an estimate."""
    c = acc.get("consolidation") or {}
    search = ((c.get("serverless") or {}).get("by_solution") or {}).get("search") or {}
    est = ((acc.get("sizing") or {}).get("estimators") or {}).get("search") or {}
    status = str(est.get("status") or "")
    if status.startswith("skipped") or "no search workload" in status.lower():
        return False
    if search.get("regional_profiles"):
        return True
    if "quotable" in str(search.get("pricing") or ""):
        return True
    return bool(est.get("profiles"))


def _search_profile_fallback(acc: dict) -> str:
    """Estimator profiles when the search-power block was not built. Empty when Search was not estimated."""
    if not _search_estimated(acc):
        return ""
    c = acc.get("consolidation") or {}
    if (c.get("search_power") or {}).get("profiles"):
        return ""
    profiles = (
        (((c.get("serverless") or {}).get("by_solution") or {}).get("search") or {}).get("regional_profiles")
        or (((acc.get("sizing") or {}).get("estimators") or {}).get("search") or {}).get("profiles")
        or []
    )
    if not profiles:
        return ""
    regional_profiles = bool((((c.get("serverless") or {}).get("by_solution") or {}).get("search") or {}).get("regional_profiles"))
    eis_profile = float((((c.get("serverless") or {}).get("by_solution") or {}).get("search") or {}).get("eis_mo") or 0)
    headers = ["Profile", "$ / mo", "Provisioned VCU", "Idle VCU", "Search $", "Storage $", "Support $"]
    if eis_profile:
        headers.insert(6, "EIS $")
    rows = []
    for p in profiles:
        row = [p.get("Search Power Setting"), usd(p.get("Total $/month")), p.get("Provisioned Search VCU/h"), p.get("Idle Search VCU/h"), usd(p.get("Search $/month")), usd(p.get("Storage $/month")), usd(p.get("Support $/month"))]
        if eis_profile:
            row.insert(6, usd(eis_profile))
        rows.append(row)
    profile_monthly = [float(p.get("Total $/month") or 0) for p in profiles]
    profile_series = [("At list, $ / month", profile_monthly)]
    profile_colors = [PALETTE[2]]
    prof_table = table(
        headers,
        rows,
        ["left"] + ["right"] * (len(headers) - 1),
        tones=["success" if str(p.get("Search Power Setting")) == "performant" else None for p in profiles],
    )
    return (
        "<h3>Search Serverless price by profile</h3>"
        + bar_chart(
            [str(p.get("Search Power Setting") or "profile") for p in profiles],
            profile_series,
            width=640, height=200, show_values=True, prefix="$", colors=profile_colors,
        )
        + prof_table
        + bullets([
            "Performant is the sum of the regional Search projects used in this report. On-demand keeps less search capacity ready and high availability keeps more, so they cost less and more for the same GB." if regional_profiles else "Performant is the Search Serverless price used in this report. On-demand keeps less search capacity ready and high availability keeps more, so they cost less and more for the same GB.",
            "Y: dollars per month. X: Search Serverless power setting.",
            "Ingest is $0 on every profile when average document size is missing.",
            (f"EIS is {usd(eis_profile)} on every profile, and it is inside $ / mo. Search $ + storage $ + EIS $ + support $ = $ / mo." if eis_profile else ""),
        ])
    )


def search_power_section(acc: dict, *, new_page: bool = True) -> str:
    """Appendix A: inputs, metered rates, search power, then the quote integrity score."""
    profiles = ((acc.get("consolidation") or {}).get("search_power") or {}).get("profiles") or []
    if not _search_estimated(acc):
        profiles = []
    parts = [part for part in (consolidation_inputs_html(acc), metered_rate_section(acc), _search_profile_fallback(acc)) if part]
    if profiles:
        order = {"on-demand": 0, "performant": 1, "high availability": 2}
        profiles = sorted(profiles, key=lambda p: order.get(str(p.get("Search Power Setting") or "").lower(), 9))
        labels = [str(p.get("Search Power Setting") or "") for p in profiles]
        monthly = [float(p.get("Total $/month") or 0) for p in profiles]
        stored = ((acc.get("consolidation") or {}).get("basis") or {}).get("stored_gb")
        stored_bit = f"{float(stored):,.0f} GB" if stored else "the sized stored GB"
        power_series = [("At list, $ / month", monthly)]
        power_colors = [PALETTE[2]]
        body = "<h3>Monthly search-power estimate</h3>" + bar_chart(
            labels,
            power_series,
            width=700, height=230, show_values=True, prefix="$", exact_values=True, colors=power_colors,
        )
        power_headers = ["Search power", "At list, $ / month", "Steady annual", "Provisioned VCU", "Idle VCU", "Search $", "Ingest $", "Storage $", "Support $"]
        body += table(
            power_headers,
            [[
                p.get("Search Power Setting"),
                usd(p.get("Total $/month")),
                usd(float(p.get("Total $/month") or 0) * 12),
                p.get("Provisioned Search VCU/h"),
                p.get("Idle Search VCU/h"),
                usd(p.get("Search $/month")),
                usd(p.get("Ingest $/month")),
                usd(p.get("Storage $/month")),
                usd(p.get("Support $/month")),
            ] for p in profiles],
            ["left"] + ["right"] * (len(power_headers) - 1),
            ["success" if str(p.get("Search Power Setting")) == "performant" else None for p in profiles],
        )
        body += bullets([
            "On-demand, performant, and high availability are the three search-power settings, read from "
            + ("the es3 notebook" if search_on_notebook(acc) else "columns F, G and H of the Search estimator sheet")
            + ". High availability keeps the most search capacity ready.",
            f"The bars use {stored_bit}, the measured query rate, and Premium support. They are not added to the Observability ingest quote.",
            "Y: dollars per month. X: search power.",
        ])
        parts.append(body)
    integrity = _integrity_block(acc)
    if integrity:
        parts.append(integrity)
    if not parts:
        return ""
    return section("Appendix A", "".join(parts), new_page=new_page)


_INTEGRITY_FORMULA = {
    "Sheet echo": "Mean of the echo and E73 components over every sheet read, fleet or regional. echo component = 1 − min(|echo − written bulk| ÷ tolerance, 1), where the tolerance is 0.1% of the written bulk, at least 0.02 GB/day. A blank echo scores 0. E73 scores 1 when the parsed amount is 0, and 0 when it is blank or the amount is above 0.005.",
    "Bundle coverage": "Matched deployments ÷ active deployments. When the active count is absent, the denominator is matched bundles plus bundles that fell back.",
    "Retention basis": "Share of bulk with a configured retention policy. Store with no retention age is left out of the month, not given a default. Informational.",
    "Search EIS data": "1 when filtered Search EIS billing for the quote window is complete.",
    "Region fidelity": "1 when every written sheet is an exact or same-number alias match.",
    "Quote present": "1 when every solution with a workload has a serverless monthly price.",
    "Plan consistency": "1 when the Floor bar is within 1% plus $5 of the headline.",
    "Rate window": "1 when short-window bulk is 25% of bulk or less. Above that is a warning. The quote is still produced.",
    "Counter age": "1 when restarted-counter bulk is 25% of bulk or less. Above that is a warning. The quote is still produced.",
    "Billing window": "1 when every priced month is at least half the latest priced month. The comparison is then the latest month, and the earlier months are not averaged.",
    "Rated ingest": "1 − (store in indices that took bulk writes and have no rate ÷ local store). Those indices are not a data stream, a write alias, or an ILM rollover, or their write index has no write phase. Passes at 5% or less.",
    "Priced share": "Billed cost of the ECH deployments that got a serverless price ÷ billed cost of every ECH deployment on the roster, over the quote window. Passes at the --min-priced-ecu-pct bar, 90% unless set.",
    "Estimator monotone": "1 − (merge steps in the deployment-count plan that cost more than the step before them ÷ merge steps). A step rising more than 2% and $5 fails. The read-back stays the dollar.",
    "Direct read-back": "Solutions on their own read-back ÷ solutions with a workload. One region counts. A store split does not.",
    "Line agreement": "1 − min(|sum of quote lines − headline| / headline, 1). Both $0 scores 1.",
    "Year agreement": "For each quote line, 1 − min(|steady annual − 12 × unrounded monthly| / |steady annual|, 1), then the mean. Both sides are rounded to cents first.",
    "Search EIS data": "Passes only when the filtered per-deployment billing totals are complete. Daily quote-window totals are used only after reconciliation; otherwise complete fetched-period totals are a disclosed proxy. Incomplete totals are not priced and fail the quote integrity check.",
}


def _formula_num(x, places: int = 3) -> str | None:
    if x is None or x == "":
        return None
    try:
        value = float(x)
    except (TypeError, ValueError):
        return None
    if abs(value - round(value)) < 1e-9:
        return f"{value:,.0f}"
    text = f"{value:,.{places}f}".rstrip("0").rstrip(".")
    return text


def _formula_money(x) -> str | None:
    if x is None or x == "":
        return None
    try:
        return f"${float(x):,.2f}"
    except (TypeError, ValueError):
        return None


def _keep(row: list | None) -> list | None:
    if not row or row[-1] is None:
        return None
    return row


def _solution_measured(acc: dict) -> list[tuple[str, dict, dict]]:
    """Solutions that have a store, a bulk rate, or a written month on this run."""
    cons = (acc.get("sizing") or {}).get("consolidated") or {}
    priced = ((acc.get("consolidation") or {}).get("serverless") or {}).get("by_solution") or {}
    found = []
    for name in ("search", "observability", "security"):
        blk = cons.get(name) or {}
        if not isinstance(blk, dict):
            continue
        stored = float(blk.get("stored_gb") or 0)
        daily = float(blk.get("daily_raw_gb") or 0)
        if stored <= 0 and daily == 0 and blk.get("retention_months") is None:
            continue
        found.append((name, blk, priced.get(name) or {}))
    return found


def _compression_on(acc: dict) -> bool:
    c = acc.get("consolidation") or {}
    sz = acc.get("sizing") or {}
    return c.get("ingest_basis") == "compressioncalc_accounted_for" or sz.get("ingest_basis") == "compressioncalc_accounted_for"


def _quote_window_rows(acc: dict) -> list[list]:
    e = acc.get("ecu") or {}
    c = acc.get("consolidation") or {}
    b = c.get("basis") or {}
    sv = c.get("savings") or {}
    cr = c.get("contract_rate") or {}
    rows: list[list] = []
    days = e.get("quote_lookback_days")
    ech = _window_bill(c)
    if ech is None:
        ech = e.get("quote_monthly_ecu")
    if days and _formula_num(ech, 2):
        daily = _formula_num(e.get("quote_daily_avg"), 2)
        inputs = f"{int(days)} billed days"
        if daily:
            inputs += f", daily average {daily} ECU"
        rows.append([
            "ECH ECU/month",
            "Billed ECU over the quote window ÷ days × 30.416.",
            inputs,
            _formula_num(ech, 2),
        ])
        scope = c.get("ech_scope") or {}
        if scope:
            if scope.get("status") == "unavailable":
                how = "Unavailable: daily deployment billing could not be verified. " + str(scope.get("reason") or "")
                used = "No deployment-scoped comparison"
                value = None
            elif scope.get("scope") == "priced":
                how = "The direct daily Cloud Tracker billing for deployments with an accepted serverless price."
                used = f"{_count_label(scope.get('priced_deployments'), 'deployment')} priced, {_count_label(scope.get('unpriced_deployments'), 'deployment')} not"
                value = scope.get("in_comparison_mo")
            else:
                how = "The whole window" + ("." if scope.get("keep_serverless_spend") else ", less existing serverless projects.")
                used = f"serverless projects {_formula_money(scope.get('serverless_mo'))}"
                value = scope.get("in_comparison_mo")
            rows.append(["ECH in the comparison", how, used, _formula_num(value, 2)])
    factor = e.get("quote_usage_factor")
    if factor is not None:
        complete = _formula_num(e.get("monthly_avg_complete_months"), 2)
        inputs = f"pace factor {_formula_num(factor, 6)}"
        if complete:
            inputs += f". Complete-month average {complete} ECU/month"
        rows.append([
            "Pace factor",
            "Quote-window daily average ÷ complete-month daily average. It scales ECH ECU. Measured diagnostic bulk is not scaled by it.",
            inputs,
            _formula_num(factor, 6),
        ])
    by_sol = (c.get("serverless") or {}).get("by_solution") or {}
    for name, quote in by_sol.items():
        if "quotable" not in str((quote or {}).get("pricing") or ""):
            continue
        if name == "observability":
            formula = "Observability monthly is the D38 read-back. Quoted only when the sheet echo is within 0.1% of the written GB/day, at least 0.02 of the written bulk."
        elif name == "security":
            formula = "Security monthly is the E74 read-back. Quoted only when parsed E73 is 0."
        elif name == "search":
            formula = f"Search monthly is {search_source_text(acc)}."
        else:
            formula = "Estimator read-back."
        rows.append([f"{name.title()} monthly", formula, "Sheet read-back. Not recomputed here.", _formula_money(quote.get("total_mo"))])
    if cr.get("implied_usd_per_ecu") is not None:
        rows.append([
            "Contract rate",
            "ARR ÷ (commit ECU/day × 365), applied unrounded.",
            f"ARR {_formula_money(cr.get('arr'))} · commit {_formula_num(cr.get('commit_ecu_per_day'), 2)} ECU/day",
            f"${cr.get('implied_usd_per_ecu')}/ECU",
        ])
    if sv.get("ech_contract_mo") is not None:
        rows.append([
            "ECH $/month",
            "ECU/month × the contract rate.",
            f"{_formula_num(sv.get('ech_list_mo'), 2)} ECU/month × ${cr.get('implied_usd_per_ecu')}/ECU",
            _formula_money(sv.get("ech_contract_mo")),
        ])
        if sv.get("serverless_mo") is not None:
            rows.append([
                "Savings $/month",
                "ECH at the contract rate − the serverless read-back.",
                f"{_formula_money(sv.get('ech_contract_mo'))} − {_formula_money(sv.get('serverless_mo'))}",
                _formula_money(sv.get("cost_mo")),
            ])
            rows.append([
                "Savings %",
                "Savings $/month ÷ ECH at the contract rate.",
                f"{_formula_money(sv.get('cost_mo'))} ÷ {_formula_money(sv.get('ech_contract_mo'))}",
                None if sv.get("cost_pct") is None else f"{sv.get('cost_pct')}%",
            ])
            rows.append([
                "Savings $/year",
                "Savings $/month × 12.",
                _formula_money(sv.get("cost_mo")),
                _formula_money(sv.get("cost_yr")),
            ])
    elif sv.get("serverless_mo") is not None and sv.get("list_mo") is not None:
        rows.append([
            "Savings $/month",
            "ECH billed cost (the K360 cost field, as a month) − the serverless read-back. A negative result is an increase.",
            f"{_formula_money(sv.get('ech_list_mo'))} − {_formula_money(sv.get('serverless_mo'))}",
            _formula_money(sv.get("list_mo")),
        ])
        rows.append([
            "Savings %",
            "Savings $/month ÷ ECH billed cost.",
            f"{_formula_money(sv.get('list_mo'))} ÷ {_formula_money(sv.get('ech_list_mo'))}",
            None if sv.get("list_pct") is None else f"{sv.get('list_pct')}%",
        ])
        rows.append([
            "Savings $/year",
            "Savings $/month × 12.",
            _formula_money(sv.get("list_mo")),
            _formula_money(sv.get("list_yr")),
        ])
    return [row for row in rows if _keep(row)]


def _ingest_factor(acc: dict) -> float | None:
    """Factor applied to ingest before the estimators. None when ingest was written as measured.

    A diagnostic run writes bulk unscaled (`quote_ingest_factor` 1.0). An account
    saved before that field existed scaled ingest by `quote_usage_factor`.
    """
    e = acc.get("ecu") or {}
    raw = e.get("quote_ingest_factor") if e.get("quote_ingest_factor") is not None else e.get("quote_usage_factor")
    try:
        factor = float(raw) if raw else None
    except (TypeError, ValueError):
        return None
    if factor is None or abs(factor - 1.0) < 1e-9:
        return None
    return factor


def _bulk_rows(acc: dict) -> list[list]:
    c = acc.get("consolidation") or {}
    factor = _ingest_factor(acc)
    thirty = c.get("retention_set_days") == 30
    rows: list[list] = []
    for name, blk, _priced in _solution_measured(acc):
        label = name.title()
        daily = blk.get("daily_raw_gb")
        stored = blk.get("stored_gb")
        if name == "search" and float(stored or 0) > 0:
            rows.append([
                "Search disk",
                "Σ local primary store. Searchable snapshots stay out. This is not bulk GB/day.",
                "Diagnostic local store",
                f"{_formula_num(stored, 3)} GB",
            ])
        elif daily not in (None, "") and float(daily or 0) != 0:
            if factor is not None:
                formula = (
                    "Σ write-index index.primaries.bulk.est_bytes_per_day ÷ 1e9, then × the pace factor. "
                    "est_bytes_per_day = primaries.bulk.total_size_in_bytes × 86,400 ÷ write_phase_sec, truncated to a whole byte."
                )
                inputs = (
                    f"pace factor {_formula_num(factor, 6)}. The result is the GB/day written after that factor. "
                    "write_phase_sec is creation until rollover, in whole seconds, or the index age while the ILM action is rollover. "
                    "A missing or zero write phase is 0. The indexing rate uses primaries.store.size_in_bytes and is not this figure."
                )
            else:
                formula = (
                    "Σ write-index index.primaries.bulk.est_bytes_per_day ÷ 1e9. "
                    "est_bytes_per_day = primaries.bulk.total_size_in_bytes × 86,400 ÷ write_phase_sec, truncated to a whole byte."
                )
                inputs = (
                    "Write indices only: the last index of a data stream, or an alias marked is_write_index. "
                    "write_phase_sec is creation until rollover, in whole seconds, or the index age while the ILM action is rollover. "
                    "A missing or zero write phase is 0. The indexing rate uses primaries.store.size_in_bytes and is not this figure."
                )
            rows.append([f"{label} bulk GB/day", formula, inputs, f"{_formula_num(daily, 3)} GB/day"])
        measured = blk.get("retention_months_measured")
        written = blk.get("retention_months")
        if measured is not None:
            rows.append([
                f"{label} measured months",
                "Σ (bulk × retention_days) ÷ Σ bulk ÷ 30.416. Only a retention age above 0 enters the weight.",
                "Size-weighted ILM delete age, else data-stream retention, else the oldest index.",
                f"{_formula_num(measured, 2)} months",
            ])
        if written is not None:
            if thirty and name != "search":
                formula = "The 30-day sheet writes 1 month. Bulk does not change."
            else:
                formula = "Snap a remainder under 0.001 month down, round up, then clamp to 1–36."
            rows.append([f"{label} month written", formula, "The estimator prices retention only on the integers 1–36.", f"{_formula_num(written, 2)} months"])
        if blk.get("retention_unmeasured"):
            rows.append([
                f"{label} retention",
                "A solution with bulk and no measured age is not written.",
                "No retention_days above 0 on the rows that have bulk.",
                "not written",
            ])
    return [row for row in rows if _keep(row)]


def _scale_rows(acc: dict) -> list[list]:
    c = acc.get("consolidation") or {}
    sz = acc.get("sizing") or {}
    est = (sz.get("estimators") or {}).get("search") or {}
    search = ((sz.get("consolidated") or {}).get("search") or {})
    rows: list[list] = []
    compressed = _compression_on(acc)
    thirty = c.get("retention_set_days") == 30
    if compressed:
        for name, blk, _priced in _solution_measured(acc):
            if name == "search":
                continue
            daily = blk.get("daily_raw_gb")
            if daily in (None, "") or float(daily or 0) == 0:
                continue
            cells = ((sz.get("estimators") or {}).get(name) or {}).get("cells") or {}
            if name == "observability":
                bits = []
                measured_split = blk.get("mix_basis") in ("measured", "mixed", "product-defined")
                if cells.get("G23") is not None:
                    bits.append(f"logs G23 {_formula_num(cells.get('G23'), 2)} GB/day" + ("" if measured_split else " = 90% of the written GB/day"))
                if cells.get("G25") is not None:
                    bits.append(f"metrics G25 {_formula_num(cells.get('G25'), 2)} GB/day" + ("" if measured_split else " = 10%"))
                if measured_split and cells.get("G26"):
                    bits.append(f"traces G26 {_formula_num(cells.get('G26'), 3)} per minute")
                inputs = ". ".join(bits) or "Logs are 90% and metrics are 10% of the written GB/day."
                formula = (
                    "Observability writes the accounted GB/day, split into logs, metrics, and traces using the product-defined mix."
                    if measured_split else
                    "Observability writes the accounted GB/day. Logs = 0.90 × that rate. Metrics = 0.10 × that rate."
                )
            else:
                g4 = cells.get("G4")
                inputs = f"G4 {_formula_num(g4, 2)} GB/day" if g4 is not None else "Security takes all of the accounted GB/day on G4."
                formula = "Security writes the accounted GB/day. G4 is all of it."
            rows.append([f"{name.title()} accounted GB/day", formula, inputs, f"{_formula_num(daily, 3)} GB/day"])
    scale = est.get("store_scale")
    written = search.get("retention_months")
    if scale is not None and (float(search.get("stored_gb") or 0) > 0 or written is not None):
        parts = ["Full-retention bulk leaves the measured store unchanged."]
        if thirty:
            parts.append("A 30-day sheet multiplies disk by 1 ÷ written months.")
        parts.append("Org store uses the same scale, so the ingest share stays put. Query rate does not scale.")
        inputs = f"Written month {_formula_num(written, 2)}." if written is not None else "Measured store."
        if thirty:
            inputs += " Forced month 1."
        rows.append([
            "Search disk scale",
            " ".join(parts),
            inputs,
            _formula_num(scale, 4),
        ])
    return [row for row in rows if _keep(row)]


def _workload_rows(acc: dict) -> list[list]:
    if not _search_estimated(acc):
        return []
    wl = acc.get("workload") or {}
    search = wl.get("search") or {}
    peak = search.get("peak") or {}
    nonpeak = search.get("nonpeak") or {}
    ingest = wl.get("ingest") or {}
    if peak.get("qps") is None and nonpeak.get("qps") is None and ingest.get("docs_per_sec") is None:
        return []
    rows: list[list] = []
    window = wl.get("window_days")
    indices = wl.get("indices")
    window_bit = []
    if window is not None:
        window_bit.append(f"{window} days")
    if indices is not None:
        window_bit.append(f"{indices} indices")
    where = ", ".join(window_bit) or "cloud-tracker-index_telemetry"
    if peak.get("qps") is not None:
        rows.append([
            "Peak QPS",
            "A day QPS is Σ Δsearch_total ÷ 86,400. Peak QPS is the highest cleaned day. A day above max(4 × the median, median + 50) is dropped unless that drops more than half the days.",
            where + ". Day averages, not peak-second QPS.",
            f"{_formula_num(peak.get('qps'), 2)} QPS",
        ])
    if peak.get("pct_hours_mo") is not None:
        rows.append([
            "Peak % of the month",
            "100 × (days with QPS at or above the 75th percentile) ÷ days. The percentile index is round((p ÷ 100) × (len − 1)). Hours = that percent ÷ 100 × 730.",
            where,
            f"{_formula_num(peak.get('pct_hours_mo'), 1)}%",
        ])
    if nonpeak.get("qps") is not None:
        rows.append([
            "Non-peak QPS",
            "The cleaned day closest to the median daily QPS.",
            where,
            f"{_formula_num(nonpeak.get('qps'), 2)} QPS",
        ])
    if nonpeak.get("pct_hours_mo") is not None:
        rows.append([
            "Non-peak % of the month",
            "100 × (days − peak days − idle days) ÷ days. Idle days are counted only when some day is at or below 1 QPS, and then the days at or below the 10th percentile. Hours = that percent ÷ 100 × 730.",
            where,
            f"{_formula_num(nonpeak.get('pct_hours_mo'), 1)}%",
        ])
    if search.get("idle_pct_hours_mo") is not None:
        rows.append([
            "Idle % of the month",
            "100 × idle days ÷ days. Hours = that percent ÷ 100 × 730.",
            "Idle only when a day at or below 1 QPS exists.",
            f"{_formula_num(search.get('idle_pct_hours_mo'), 1)}%",
        ])
    inputs = ((acc.get("sizing") or {}).get("estimators") or {}).get("search") or {}
    written = (inputs.get("inputs") or {}).get("search_workloads") or []
    labels = ["Peak", "Non-peak"]
    for band, row in zip(labels, written):
        hours = row.get("active_hours_per_month") if isinstance(row, dict) else None
        if hours is None:
            continue
        rows.append([
            f"{band} hours",
            "Hours = percent ÷ 100 × 730. Shares that sum past 730 are scaled down to the month.",
            "730-hour month.",
            f"{_formula_num(hours, 2)} h",
        ])
    regions = (((acc.get("consolidation") or {}).get("serverless") or {}).get("by_solution") or {}).get("search") or {}
    region_rows = [r for r in (regions.get("by_region") or []) if isinstance(r, dict)]
    if len(region_rows) > 1 and peak.get("qps") is not None:
        bits = [f"{r.get('region')} {_formula_num(r.get('stored_gb'), 1)} GB" for r in region_rows]
        rows.append([
            "Regional query rate",
            "Peak QPS and non-peak QPS × that region's stored GB ÷ search stored GB. Hour percentages and query time are not scaled.",
            f"Org peak {_formula_num(peak.get('qps'), 2)} QPS. " + "; ".join(bits),
            "applied on each regional sheet",
        ])
    if ingest.get("docs_per_sec") is not None:
        rows.append([
            "Ingest docs/s",
            "Median daily Σ Δdocs_count ÷ 86,400. On the Search sheet this rate is × search store ÷ org store. The quote-window pace factor scales it first when that factor is set.",
            where,
            f"{_formula_num(ingest.get('docs_per_sec'), 3)} docs/s",
        ])
    if ingest.get("active_hours_mo") is not None:
        rows.append([
            "Ingest active hours",
            "(days with Δdocs above 1,000 ÷ days) × 730.",
            where,
            f"{_formula_num(ingest.get('active_hours_mo'), 1)} h/month",
        ])
    return [row for row in rows if _keep(row)]


def _metered_rows(acc: dict) -> list[list]:
    rates = list((acc.get("consolidation") or {}).get("metered_rates") or [])
    if not rates:
        return []
    priced = [r for r in rates if r.get("usd_per_gb") is not None]
    half = [r for r in priced if abs(float(r.get("usd_per_gb") or 0) - 0.5) < 1e-6]
    return [[
        "Metered ingest rate",
        ("Metered GB/day = bulk. " if _metered_expansion(acc) == 1 else "Metered GB/day = bulk × 1.595. ") + "Logs = 0.90 × metered. Metrics = 0.10 × metered. Rate = (tier(logs) + tier(metrics)) ÷ metered GB/day. Bands per metered GB: 0–50 at $0.50, then $0.325, $0.225, $0.15, $0.105, $0.10, $0.095, and $0.0925.",
        f"{len(priced)} deployments with a rate. {len(half)} sit at $0.50 because both streams are inside the first 50 GB/day.",
        "not the monthly quote",
    ]]


def _plan_n(plan: list) -> int | None:
    """Active Observability deployments. 100% is one project per deployment, so it is the largest count."""
    counts = []
    for row in plan:
        try:
            counts.append(int(row.get("projects")))
        except (TypeError, ValueError):
            continue
    return max(counts) if counts else None


def _cut_pct(label: str) -> int | None:
    text = str(label or "").strip().rstrip("%")
    try:
        return int(text)
    except ValueError:
        return None


def _plain_number(value: float) -> str:
    if abs(value - round(value)) < 1e-9:
        return str(int(round(value)))
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _plan_floor(acc: dict) -> int:
    """Fewest projects on the deployment-count plan. Older runs have no floor and stay at 1."""
    try:
        floor = int((((acc.get("sizing") or {}).get("deployment_plan") or {}).get("floor")) or 1)
    except (TypeError, ValueError):
        return 1
    return floor if floor > 0 else 1


def _floored_plan_count(n: int, pct: int, floor: int) -> tuple[int, int]:
    """Unfloored share of the 1:1 count, then the count after the floor."""
    if pct >= 100:
        raw = n
    elif pct <= 0:
        raw = 1
    else:
        raw = int(round(n * pct / 100))
    floor_n = min(max(int(floor or 1), 1), n)
    if raw <= 0 and floor_n <= 1:
        return raw, raw
    return raw, max(floor_n, raw)


def _plan_count_line(n: int, pct: int, floor: int = 1) -> str:
    """The project-count arithmetic for one step, with N filled in."""
    raw, kept = _floored_plan_count(n, pct, floor)
    if pct >= 100:
        return f"N = {n}. 100% is one serverless project per ECH deployment, so the count stays {n}."
    if pct <= 0 and floor <= 1:
        return f"N = {n}. 0% is the minimum and is held at 1 project."
    if pct <= 0:
        return (
            f"N = {n}. 0% is the minimum. "
            f"The floor is {floor} projects, so the count stays {kept}."
        )
    share = pct / 100
    product = n * share
    line = f"N = {n}. {n} × {share:.2f} = {_plain_number(product)}, which rounds to {raw}."
    if abs(product - int(product) - 0.5) < 1e-9:
        line += f" Half-to-even sends .5 to the even integer, so the count is {raw}."
    if kept != raw:
        line += f" The floor is {floor} projects, so the count stays {kept}."
    return line


def _plan_dollar_line(acc: dict, label: str, monthly) -> str:
    """Where that cut's dollar came from: the sheets in the cut, or the headline."""
    bars = ((acc.get("sizing") or {}).get("deployment_plan") or {}).get("bars") or []
    bar = next((b for b in bars if str(b.get("label") or "") == label), None) or {}
    if bar.get("reused_headline"):
        o11y = (((acc.get("consolidation") or {}).get("serverless") or {}).get("by_solution") or {}).get("observability") or {}
        regions = [r for r in (o11y.get("by_region") or []) if isinstance(r, dict) and r.get("monthly") is not None]
        if len(regions) > 1:
            bits = [f"{r.get('region')} {_formula_money(r.get('monthly'))}" for r in regions]
            return "Observability headline, one read-back per region: " + " + ".join(bits) + f" = {_formula_money(monthly)}. No combined sheet is filled."
        return f"Observability headline {_formula_money(monthly)}. No combined sheet is filled."
    groups = [g for g in (bar.get("groups") or []) if isinstance(g, dict)]
    bits = []
    monies = []
    for group in groups:
        names = ", ".join(group.get("names") or []) or "project"
        money = _formula_money(group.get("monthly"))
        bulk = group.get("bulk_gb_day")
        if money:
            monies.append(money)
        if bulk is not None and money:
            bits.append(f"{names}, {float(bulk):.3f} GB/day, D38 {money}")
        elif money:
            bits.append(f"{names}, D38 {money}")
    if len(monies) > 1:
        return "; ".join(bits) + ". " + " + ".join(monies) + f" = {_formula_money(monthly)}."
    if bits:
        return bits[0] + "."
    if monthly is not None and float(monthly or 0) == 0:
        return "No project is filled, so there is no D38 to add."
    return "Sum of the Observability D38 read-backs at this cut."


def _plan_rows(acc: dict) -> list[list]:
    plan = (acc.get("consolidation") or {}).get("deployment_plan") or []
    if not plan:
        return []
    thirty = (acc.get("consolidation") or {}).get("retention_set_days") == 30
    month = "Every project is written as 1 month." if thirty else "Retention on a project is that group's measured months, rounded up."
    n = _plan_n(plan)
    floor = _plan_floor(acc)
    n_bit = f" The ceiling is {n}, the cover count. {_roster_bit(acc.get('consolidation') or {})}" if n is not None else ""
    floor_bit = f" The floor is {floor}, one project per feature per region."
    rows = [[
        "Deployment-count steps",
        "Start at the ceiling. Each later bar is round(previous × 0.75). round is half-to-even, so .5 goes to the even integer. A result at or under the floor is the floor, and the series stops."
        + floor_bit,
        month + " Projects stay inside one region and one feature." + n_bit,
        f"{len(plan)} steps",
    ]]
    for row in plan:
        label = str(row.get("label") or "")
        projects = row.get("projects")
        prior = row.get("from_projects")
        if prior is None:
            formula = "Ceiling. One serverless project per ECH deployment, aligned to that deployment's feature."
            count_line = f"The count is {projects}."
        elif int(projects or 0) <= floor:
            formula = f"Floor. One project per feature per region. round({prior} × 0.75) is at or under {floor}, so the count stays {floor}."
            count_line = f"{prior} × 0.75 is at or under the floor of {floor}."
        else:
            product = float(prior) * 0.75
            formula = f"25% fewer than the previous bar. round({prior} × 0.75) = {projects}."
            count_line = f"{prior} × 0.75 = {_plain_number(product)}, which rounds to {projects}."
        count = _count_label(row.get("projects"), "project")
        money = _formula_money(row.get("monthly"))
        rows.append([
            f"{label} of deployments",
            formula,
            count_line + " " + _plan_dollar_line(acc, label, row.get("monthly")),
            f"{count}, {money}" if count and money else money,
        ])
    return [row for row in rows if _keep(row)]


def _fleet_rows(acc: dict) -> list[list]:
    fleet = (((acc.get("consolidation") or {}).get("sensitivity") or {}).get("fleet")) or []
    rows = []
    for row in fleet:
        label = str(row.get("scenario") or "")
        if "estimator basis" in label.lower():
            continue
        if row.get("serverless_mo") is None:
            continue
        rows.append([
            label,
            "Quote-window read-back × (that scenario's ECU ÷ the quote-window ECU). Not re-estimated. EIS stays at its own figure.",
            f"Scale {_formula_num(row.get('scale'), 3)}. ECH {_formula_num(row.get('ech_ecu_mo'), 2)} ECU/month"
            + (f" ({row.get('ech_basis')})." if row.get("ech_basis") else "."),
            _formula_money(row.get("serverless_mo")),
        ])
    return rows


def _integrity_rows(acc: dict) -> list[list]:
    block = (acc.get("consolidation") or {}).get("integrity") or {}
    rows = []
    for row in block.get("checks") or []:
        name = row.get("check") or ""
        formula = _INTEGRITY_FORMULA.get(name)
        if not formula:
            continue
        score = row.get("score")
        if score is None:
            result = "n/a"
        else:
            result = f"{float(score):.3f}"
            if row.get("warning"):
                result += " warning"
            elif row.get("passed") is True:
                result += " pass"
            elif row.get("passed") is False:
                result += " fail"
        rows.append([name, formula, row.get("detail") or "This check does not apply.", result])
    if block.get("score") is not None:
        passed = "Pass is every scored check passing its own bar. One failed check fails the quote."
        rows.append([
            "Quote integrity",
            "The score is the mean of the checks that apply. A check with no inputs is n/a and stays out of the mean. " + passed,
            "This scores the written inputs, the sheet echo, and the published totals. It is not a serverless bill.",
            f"{float(block['score']):.3f}" + (" pass" if block.get("passed") else " fail"),
        ])
    return rows


def _formula_group(title: str, rows: list[list]) -> str:
    if not rows:
        return ""
    return f"<h3>{esc(title)}</h3>" + table(
        ["Value", "Formula", "Inputs used", "Result"],
        rows,
        ["left", "left", "left", "left"],
    )


def appendix_b_section(acc: dict, *, new_page: bool = True) -> str:
    """Appendix B: each calculated value, its formula, the inputs, and the result already on this PDF."""
    groups = [
        _formula_group("Quote window", _quote_window_rows(acc)),
        _formula_group("Bulk and retention", _bulk_rows(acc)),
        _formula_group("Search disk scale", _scale_rows(acc)),
        _formula_group("Search workload", _workload_rows(acc)),
        _formula_group("Raw bulk ingest", _raw_ingest_rows(acc)),
        _formula_group("Metered ingest rate", _metered_rows(acc)),
        _formula_group("Deployment count", _plan_rows(acc)),
        _formula_group("Fleet scales", _fleet_rows(acc)),
        _formula_group("Quote integrity", _integrity_rows(acc)),
    ]
    body = "".join(part for part in groups if part)
    if not body:
        return ""
    lead = bullets([
        "Each result is the figure already used in this report. Sheet dollars are read-backs. This page does not reprice them.",
        "A value that was not calculated on this PDF is left out.",
    ])
    return section("Appendix B", lead + body, new_page=new_page)


def _count_label(n, singular: str) -> str:
    if n is None:
        return ""
    try:
        n = int(n)
    except (TypeError, ValueError):
        return ""
    word = singular if n == 1 else singular + "s"
    return f"{n:,} {word}"


def _priced_project_count(svl: dict) -> int | None:
    """Serverless projects in the headline estimate. One per priced solution, or one per priced region."""
    n = 0
    for v in (svl.get("by_solution") or {}).values():
        if not isinstance(v, dict):
            continue
        if not ((v.get("stored_gb") or 0) > 0 or (v.get("total_mo") or 0) > 0 or (v.get("ech_ecu_mo") or 0) > 0):
            continue
        regions = [
            r for r in (v.get("by_region") or [])
            if isinstance(r, dict) and ((r.get("monthly") or 0) > 0 or (r.get("sizing_monthly") or 0) > 0)
        ]
        n += len(regions) or 1
    return n or None


METERED_EXPANSION = 1.595


def _metered_expansion(acc: dict) -> float:
    """Factor from the GB/day in the report to metered GB/day. 1 when the report's bulk is already metered."""
    value = (acc.get("consolidation") or {}).get("metered_expansion")
    try:
        return float(value) if value else METERED_EXPANSION
    except (TypeError, ValueError):
        return METERED_EXPANSION
SHORT_UPTIME_DAYS = 2.0


def raw_ingest_by_deployment(acc: dict) -> dict:
    """Raw bulk GB/day for every sized deployment, measured and as written.

    `quoted` is what the estimators receive. `measured` is the Σ est_bytes_per_day
    from the bundle. The two are equal on a diagnostic run. They differ only on an
    account whose ingest was scaled by a pace factor.
    """
    factor = _ingest_factor(acc)
    rows = []
    for dep in (acc.get("solutions") or {}).get("by_deployment") or []:
        if not isinstance(dep, dict):
            continue
        # A serverless project has no diagnostic bundle and no ECH bill. Counting it
        # here put the deployment and by-solution counts one above the cover.
        if dep.get("platform") == "serverless":
            continue
        quoted = float(dep.get("daily_raw_gb") or 0)
        measured = quoted / factor if factor else quoted
        stored = dep.get("gb")
        stored = float(stored) if stored not in (None, "") else None
        hot_days = None
        if stored is not None and measured > 0:
            hot_days = stored / measured
        up = dep.get("uptime_days_min")
        rows.append({
            "name": dep.get("name") or "",
            "solution": dep.get("solution") or "",
            "source": dep.get("ingest_source") or "",
            "measured": measured,
            "quoted": quoted,
            "stored_gb": stored,
            "retention_days": dep.get("retention_days"),
            "uptime_days": float(up) if up not in (None, "") else None,
            "hot_days": hot_days,
        })
    rows.sort(key=lambda r: (-r["quoted"], r["name"].lower()))
    total_q = sum(r["quoted"] for r in rows)
    total_m = sum(r["measured"] for r in rows)
    by_solution: dict[str, dict] = {}
    for r in rows:
        s = by_solution.setdefault(r["solution"] or "other", {"measured": 0.0, "quoted": 0.0, "n": 0, "with_bulk": 0})
        s["measured"] += r["measured"]
        s["quoted"] += r["quoted"]
        s["n"] += 1
        s["with_bulk"] += 1 if r["quoted"] > 0 else 0
    for r in rows:
        r["share"] = (r["quoted"] / total_q) if total_q > 0 else 0.0
    return {
        "rows": rows,
        "factor": factor,
        "total_measured": total_m,
        "total_quoted": total_q,
        "by_solution": by_solution,
    }


def raw_ingest_chart(data: dict, *, width: int = 1060, accounted: bool = False) -> str:
    """Stacked horizontal bars: quoted GB/day per solution, one segment per deployment."""
    rows = [r for r in data["rows"] if r["quoted"] > 0]
    if not rows:
        return ""
    scale = 1.0
    named = [r["name"] for r in rows[:6]]
    colors = {n: PALETTE[i % len(PALETTE)] for i, n in enumerate(named)}
    other_color = "#C5CBD6"
    solutions = sorted({(r["solution"] or "other") for r in rows}, key=lambda s: -sum(r["quoted"] for r in rows if (r["solution"] or "other") == s))
    bars = []
    for s in solutions:
        segs, rest, n_rest = [], 0.0, 0
        for r in rows:
            if (r["solution"] or "other") != s:
                continue
            if r["name"] in colors:
                segs.append((r["name"], r["quoted"] * scale, colors[r["name"]]))
            else:
                rest += r["quoted"] * scale
                n_rest += 1
        if rest > 0:
            segs.append((f"Other {s} ({n_rest})", rest, other_color))
        bars.append((s.title(), segs))
    top = max(sum(v for _, v, _ in segs) for _, segs in bars)
    axis_max = _nice_max(top)
    left, right, bh, gap, head = 108, 150, 24, 8, 4
    plot = width - left - right
    height = head + len(bars) * (bh + gap) + 24
    out = [f"<svg viewBox='0 0 {width} {height}' width='100%' xmlns='http://www.w3.org/2000/svg' font-size='12' font-family='inherit'>"]
    for tick in range(0, 5):
        x = left + plot * tick / 4
        out.append(f"<line x1='{x:.1f}' y1='{head}' x2='{x:.1f}' y2='{height - 20}' stroke='#E3E8F0'/>")
        out.append(f"<text x='{x:.1f}' y='{height - 6}' text-anchor='middle' fill='#69707D'>{_short(axis_max * tick / 4)}</text>")
    for i, (label, segs) in enumerate(bars):
        y = head + i * (bh + gap)
        out.append(f"<text x='{left - 8}' y='{y + bh / 2 + 4:.1f}' text-anchor='end' font-weight='600' fill='#343741'>{esc(label)}</text>")
        x = float(left)
        total = 0.0
        for name, value, color in segs:
            w = plot * value / axis_max
            out.append(f"<rect x='{x:.1f}' y='{y}' width='{max(w, 0.5):.1f}' height='{bh}' fill='{color}' stroke='#fff' stroke-width='1'><title>{esc(name)}: {value:,.0f} GB/day</title></rect>")
            if w > 46:
                out.append(f"<text x='{x + w / 2:.1f}' y='{y + bh / 2 + 4:.1f}' text-anchor='middle' fill='#fff' font-weight='600'>{_short(value)}</text>")
            x += w
            total += value
        out.append(f"<text x='{x + 8:.1f}' y='{y + bh / 2 + 4:.1f}' fill='#343741' font-weight='600'>{total:,.0f} GB/day</text>")
    out.append("</svg>")
    names, cols = [], []
    for _, segs in bars:
        for name, _, color in segs:
            if name not in names:
                names.append(name)
                cols.append(color)
    return "".join(out) + _legend(names, cols)


def raw_ingest_section(acc: dict, *, new_page: bool = True) -> str:
    """Raw bulk ingest by deployment, with every calculation from bundle to estimator input."""
    data = raw_ingest_by_deployment(acc)
    rows = data["rows"]
    if not rows or data["total_quoted"] <= 0:
        return ""
    e = acc.get("ecu") or {}
    factor = data["factor"]
    days = e.get("quote_lookback_days")
    accounted = _compression_on(acc)
    top = [r for r in rows if r["quoted"] > 0]
    top4 = top[:4]
    top4_share = sum(r["quoted"] for r in top4) / data["total_quoted"] if top4 else 0.0
    shown = top[:12]
    rest = [r for r in top if r not in shown]
    # A deployment that is billing but has no bundle still gets a row, marked "no bundle",
    # so the page lists every sized deployment. Only one whose bundle measured zero bulk
    # is left to the count under the table.
    unbundled = [r for r in rows if r["quoted"] <= 0 and r["source"] in ("active_no_bundle", "decommissioned")]
    idle = [r for r in rows if r["quoted"] <= 0 and r["source"] not in ("active_no_bundle", "decommissioned")]

    def fmt(v, places=1):
        return "—" if v is None else f"{v:,.{places}f}"

    def line(r: dict) -> list:
        cells = [
            r["name"],
            (r["solution"] or "").title(),
            "no bundle" if r["source"] in ("active_no_bundle", "k360_fallback") else "decommissioned" if r["source"] == "decommissioned" else fmt(r["measured"]),
            "no bundle" if r["source"] == "active_no_bundle" else "decommissioned" if r["source"] == "decommissioned" else (fmt(r["quoted"]) + " from K360" if r["source"] == "k360_fallback" else fmt(r["quoted"])),
        ]
        cells += [
            f"{r['share'] * 100:.1f}%",
            fmt(r["stored_gb"], 0),
            fmt(float(r["retention_days"]), 1) if r["retention_days"] not in (None, "") else "—",
            fmt(r["uptime_days"], 1),
            fmt(r["hot_days"], 1),
        ]
        return cells

    headers = ["Deployment", "Solution", "Bundle GB/d", "Quoted GB/d"]
    align = ["left", "left", "right", "right"]
    headers += ["Share", "Stored GB", "Retention d", "Uptime d", "Days in store"]
    align += ["right"] * 5
    tones = ["warning" if (r["uptime_days"] is not None and r["uptime_days"] < SHORT_UPTIME_DAYS and r["quoted"] > 0) else None for r in shown]
    table_rows = [line(r) for r in shown]
    for r in unbundled:
        table_rows.append(line(r))
        tones.append(None)
    if rest:
        rest_q = sum(r["quoted"] for r in rest)
        rest_m = sum(r["measured"] for r in rest)
        pad = [f"{len(rest)} other deployments", "", fmt(rest_m), fmt(rest_q)]
        pad += [f"{(rest_q / data['total_quoted'] * 100):.1f}%", "", "", "", ""]
        table_rows.append(pad)
        tones.append(None)
    total = ["Total", "", fmt(data["total_measured"]), fmt(data["total_quoted"])]
    total += ["100.0%", "", "", "", ""]
    table_rows.append(total)
    tones.append(None)

    sol_rows = []
    for name, s in sorted(data["by_solution"].items()):
        sol_rows.append([name.title(), f"{s['with_bulk']} of {s['n']}", fmt(s["measured"]), fmt(s["quoted"])])
    sol_table = table(["Solution", "Deployments with bulk", "Bundle GB/day", "Quoted GB/day"], sol_rows, ["left", "right", "right", "right"])

    window = f"the last {int(days)} billed days" if days else "the quote window"
    lead = [
        "Raw bulk is the write-index request bytes before compression, the volume the Observability and Security estimators price. It is not stored GB.",
        (
            f"Quoted GB/day is bundle GB/day × the pace factor, and is what each estimator receives. Pace factor {factor:.6f} = {window} daily ECU average ÷ complete-month daily average."
            if factor else
            "Quoted GB/day is the bundle GB/day, as measured, and is what each estimator receives. The billing window does not scale it."
            + (" A row marked “from K360” belongs to the separately requested K360 scenario; its GB/day is derived from stored GB and assumed retention, not measured ingest." if any(r["source"] == "k360_fallback" for r in rows) else "")
        ),
        f"The four largest deployments are {top4_share * 100:.0f}% of quoted bulk: " + ", ".join(r["name"] for r in top4) + ".",
        "Days in store is stored GB ÷ bundle GB/day. It is an indicative figure: stored GB is compressed and bundle GB/day is not, so it reads high against true days held. A value far below Retention means most retained data sits outside that store, for example in searchable snapshots, or the stored-GB snapshot is older than the bundle.",
        "Shaded rows have a node up for under 2 days, so the rate is measured over a short window.",
    ]
    page_a = (
        bullets([lead[0], lead[1], lead[2]
                 + (f" {len(idle)} more measured no bulk." if idle else "")
                 + (f" {len(unbundled)} have no diagnostic bundle and add no ingest." if unbundled else "")])
        + table(headers, table_rows, align, tones)
        + f"<h3>Quoted GB/day by solution and deployment. Fleet total {fmt(data['total_quoted'])} GB/day, the same total as the table. Grey is every other deployment in that solution.</h3>"
        + raw_ingest_chart(data, accounted=accounted)
    )
    body = bullets([lead[3], lead[4]]) + "<h3>By solution</h3>" + sol_table

    # Calculations, in the order they run, with this account's numbers filled in.
    big = top[0]
    calc: list[list] = [[
        "1. Per write index",
        "bytes/day = primaries.bulk.total_size_in_bytes × 86,400 ÷ write_phase_sec, truncated to a whole byte. write_phase_sec is creation until rollover, or the index age while the ILM action is rollover. A missing or zero write phase is 0. Write indices are the last index of each data stream and any alias marked is_write_index.",
        "Elasticsearch diagnostic bundle: indices_stats, ilm_explain, data_stream, alias.",
        "per index",
    ], [
        "2. Per deployment",
        "Bundle GB/day = Σ write-index bytes/day ÷ 1e9.",
        f"{big['name']}: {fmt(big['measured'], 3)} GB/day",
        f"{fmt(big['measured'])} GB/day",
    ]]
    if factor:
        calc.append([
            "3. Pace factor",
            "Quote-window daily ECU average ÷ complete-month daily ECU average. Quoted GB/day = bundle GB/day × factor.",
            f"{fmt(big['measured'], 3)} × {factor:.6f} = {fmt(big['quoted'], 3)} GB/day for {big['name']}",
            f"{factor:.6f}",
        ])
    calc.append([
        "4. Fleet total",
        "Quoted GB/day = Σ deployments. A deployment with no bundle adds 0. Observability and Search are summed separately.",
        "; ".join(f"{n.title()} {fmt(s['quoted'])}" for n, s in sorted(data["by_solution"].items())),
        f"{fmt(data['total_quoted'])} GB/day",
    ])
    obs = (acc.get("sizing") or {}).get("consolidated", {}).get("observability") or {}
    if obs.get("logs_gb_day") is not None:
        calc.append([
            "5. Logs, metrics, and traces split",
            (
                "Each rated series is logs, metrics, or traces by its data stream name: metrics-* and time-series indices are metrics, traces-* are traces, the rest are logs. logs-kubernetes.* is the Kubernetes share of logs (G24). Traces are written as traces per minute (G26) through the sheet's own APM arithmetic."
                if obs.get("mix_basis") in ("measured", "mixed") else
                "Logs = 0.90 × Observability bulk. Metrics = 0.10 × Observability bulk."
            ),
            f"Observability bulk {fmt(obs.get('bulk_gb_day'))} GB/day" + (f", split {obs.get('mix_basis')}" if obs.get("mix_basis") else ""),
            f"logs {fmt(obs.get('logs_gb_day'))} · metrics {fmt(obs.get('metrics_gb_day'))}"
            + (f" · traces {fmt(obs.get('traces_gb_day'))}" if obs.get("traces_gb_day") else "")
            + (f" · Kubernetes {float(obs.get('k8s_logs_share') or 0) * 100:.1f}% of logs" if obs.get("k8s_logs_share") else ""),
        ])
        calc.append([
            "6. Metered ingest",
            (
                "Bulk GB/day is the metered GB/day. It is written to the sheet's Option 1 cells as monthly GB (GB/day × 730 ÷ 24), G19 for logs and traces and G20 for TSDS metrics, and the sheet applies no expansion factor. The monthly dollar is the estimator read-back."
                if _metered_expansion(acc) == 1 else
                f"Metered GB/day = bulk × {METERED_EXPANSION}. Each stream walks the Observability ingest bands on its own metered GB. The monthly dollar is the estimator read-back, not this arithmetic."
            ),
            f"{fmt(obs.get('bulk_gb_day'))} × {_metered_expansion(acc):g}",
            f"{fmt(float(obs.get('bulk_gb_day') or 0) * _metered_expansion(acc))} metered GB/day",
        ])
    calc.append([
        "Days in store",
        "Stored GB ÷ bundle GB/day (indicative: stored GB is compressed, bulk is not).",
        (f"{big['name']}: {fmt(big['stored_gb'], 0)} ÷ {fmt(big['measured'])}" if big["stored_gb"] is not None else "no stored GB for the largest deployment"),
        f"{fmt(big['hot_days'], 1)} days" if big["hot_days"] is not None else "—",
    ])
    body += "<h3>Calculation</h3>" + table(["Step", "Formula", "Inputs used", "Result"], calc, ["left", "left", "left", "left"])
    return (
        section("Raw bulk ingest by deployment", page_a, new_page=new_page)
        + section("Raw bulk ingest, calculation and cross-check", body, new_page=True)
    )


def _raw_ingest_rows(acc: dict) -> list[list]:
    """Appendix B rows for the raw bulk ingest section."""
    data = raw_ingest_by_deployment(acc)
    if not data["rows"] or data["total_quoted"] <= 0:
        return []
    out = [[
        "Bundle GB/day, per deployment",
        "Σ over write indices of primaries.bulk.total_size_in_bytes × 86,400 ÷ write_phase_sec ÷ 1e9.",
        f"{len([r for r in data['rows'] if r['quoted'] > 0])} deployments with bulk",
        f"{_formula_num(data['total_measured'], 1)} GB/day in total",
    ]]
    if data["factor"]:
        out.append([
            "Quoted GB/day, per deployment",
            "Bundle GB/day × pace factor.",
            f"pace factor {data['factor']:.6f}",
            f"{_formula_num(data['total_quoted'], 1)} GB/day in total",
        ])
    out.append([
        "Days in store",
        "Stored GB ÷ bundle GB/day (indicative: stored GB is compressed, bulk is not).",
        "Local primary store. Searchable snapshots stay out.",
        "per deployment, in Raw bulk ingest by deployment",
    ])
    return out


def deployment_spend_block(c: dict) -> str:
    """Top deployments by ECU. First page of consolidation section 1."""
    per_all = c.get("by_deployment") or []
    per = per_all[:10]
    if not per:
        return ""
    has_cost = any(r.get("ech_cost_mo") is not None for r in per)
    headers = ["Deployment", "Solution", "Stored GB", "ECU/mo", "Fixed ECU/mo", "Overhead %"]
    if has_cost:
        headers.insert(4, "Contract $/mo")
    rows, tones = [], []
    for r in per:
        gb_cell = n0(r["stored_gb"]) if r.get("gb_known") else (f"on {r['size_now_on']}" if r.get("size_now_on") else "no GB")
        row = [r["name"], r["solution"], gb_cell, n0(r["ech_ecu_mo"]), n0(r.get("fixed_overhead_ecu_mo")), pct(r.get("overhead_pct"))]
        if has_cost:
            row.insert(4, usd(r.get("ech_cost_mo")))
        rows.append(row)
        oh = r.get("overhead_pct")
        tones.append("warning" if oh is not None and float(oh) > 50 else None)
    body = table(headers, rows, ["left", "left"] + ["right"] * (len(headers) - 2), tones)
    if len(per_all) > len(per):
        body += caption(f"Top {len(per)} deployments by ECU.")
    if any(tones):
        body += caption("Shaded rows are fixed overhead above 50% of that deployment's ECU.")
    return body


def _plan_retention_line(c: dict) -> str:
    """The retention sentence under the deployment-count bars."""
    if "estimate_months" in c and c.get("estimate_months") is None:
        plan_ret = "No retention month could be ascertained, so Observability and Security are not priced on any bar. Search disk is the measured store."
    elif c.get("retention_set_days") == 30:
        plan_ret = "Observability on every serverless bar is 30 days, written as 1 month. Search disk is the measured store scaled to 1 month."
    else:
        kept_months = int(c.get("estimate_months") or 12)
        kept_days = c.get("retention_days")
        index_count = c.get("retention_index_count")
        index_days = c.get("retention_index_days")
        if kept_days and kept_months != 12:
            plan_ret = f"Retention on each serverless project is {int(kept_days)} days, written as {kept_months} months. The measured age is kept as a record."
        elif index_count:
            unit = "month" if kept_months == 1 else "months"
            plan_ret = (
                f"Retention on each serverless project is the average across {int(index_count):,} indexes, "
                f"{float(index_days):.1f} days, written as {kept_months} {unit}."
            )
        else:
            plan_ret = "Retention on each serverless project is 12 months. The measured age is kept as a record."
    return plan_ret


def deployment_plan_body(c: dict, sv: dict, *, alongside: str = "", width: int = 920, short: bool = False) -> str:
    """Deployment-count bars, caption, optional component tables, and the floor note."""
    plan = c.get("deployment_plan") or []
    if not plan:
        return ""
    # ML capacity carried to serverless is one constant line on every step, so each bar matches the cover total.
    ml_eis = float((c.get("ml_eis_carryover") or {}).get("monthly") or 0)
    rows = [
        (str(p.get("label") or ""), _count_label(p.get("projects"), "project"), float(p.get("monthly") or 0) + ml_eis)
        for p in plan
    ]
    # ECH billed on deployments with no diagnostic bundle, on the same window as the ECH bar.
    scope_row = c.get("ech_scope") or {}
    grey = round(sum(
        float(u.get("ecu_mo") or 0) for u in (scope_row.get("unpriced") or [])
        if isinstance(u, dict) and u.get("reason") == "no diagnostic bundle"
    ), 2) if scope_row.get("status") == "complete" else 0.0
    if sv.get("ech_contract_mo") is not None:
        # Not named with a month: the contract figure is not restated against the headline month.
        ech = (float(sv["ech_contract_mo"]), "ECH at contract rate")
    elif sv.get("ech_list_mo") is not None:
        ech = (float(sv["ech_list_mo"]), "ECH billed cost" + (f", {_headline_month(sv)}" if _headline_month(sv) else ""))
    else:
        ech = None
    plan_ret = _plan_retention_line(c)
    n = _plan_n(plan)
    n_bit = f" N = {n}." if n is not None else ""
    chart = plan_hbar(rows, width=width, ech=ech, compact=True, ech_grey=grey if ech is not None else 0.0)
    extra = ""
    if ml_eis:
        extra += f" Every serverless bar includes {usd(ml_eis)}/mo of ML capacity carried over from ECH ML nodes as an EIS estimate, the same on each step."
    if grey and ech is not None:
        extra += f" The grey part of the ECH bar is {usd(grey)}/mo billed on deployments with no diagnostic bundle. It is unvalidated and is not in the comparison."
    if short:
        chart += caption(
            "Ceiling matches the cover count."
            + n_bit
            + f" {_roster_bit(c)} "
            + "Each later bar is round(previous × 0.75). "
            + f"Floor is one project per feature per region, {int(c.get('deployment_plan_floor') or 1)}. "
            + "Upper bar is serverless at list; lower is the ECH bill. "
            + plan_ret
            + extra
        )
    else:
        chart += caption(
            "The project count is on the right. The arrow beside it points down the column."
            + n_bit
            + f" The ceiling matches the cover count: one serverless project per deployment with a bill in {_roster_days(c)}, aligned to that deployment's feature. "
            + f"The cover count and this ceiling are the same deployments. {_roster_bit(c)} "
            + "Each later bar is round(previous × 0.75), half-to-even. "
            + f"The floor is one project per feature per region, {int(c.get('deployment_plan_floor') or 1)} projects, and the series stops there. "
            + "The upper bar is serverless at list. The lower bar is the ECH bill, the same on every step. "
            + "The amount under the project count is that ECH bill minus serverless at list. "
            + plan_ret
            + extra
        )
    if alongside:
        chart += "<h3>Estimated monthly serverless total, by component</h3>" + alongside
    return f"<div class='keep'>{chart}</div>"


PER_CLUSTER_MAX_ROWS = 36


def bulk_cell(value) -> str:
    """GB/day to at most 2 decimals, trailing zeros dropped. A real rate under 0.005 shows as <0.01, a true zero as 0."""
    try:
        v = float(value or 0)
    except (TypeError, ValueError):
        return "—"
    if v <= 0:
        return "0"
    if v < 0.005:
        return "<0.01"
    return f"{v:,.2f}".rstrip("0").rstrip(".")


def per_cluster_section(c: dict, *, new_page: bool = True) -> str:
    """Serverless $/mo for every cluster as if each were its own project, then at each step down to the floor."""
    plan = c.get("per_cluster_plan") or {}
    if not c.get("deployment_plan"):
        return ""
    rows_in = plan.get("rows") or []
    steps = plan.get("steps") or []
    if not rows_in or not steps:
        return ""
    headers = ["Cluster", "Solution", "Region", "Bulk GB/day"] + [
        f"{st.get('label')}, {st.get('projects')} project{'' if st.get('projects') == 1 else 's'}" for st in steps
    ]
    rows, tones = [], []
    shown = rows_in
    folded: list[dict] = []
    unsized_folded: list[dict] = []
    if len(rows_in) > PER_CLUSTER_MAX_ROWS:
        # Only sized clusters fold into "smaller clusters". A cluster that was not sized is never
        # shown as $0: the ones that do not fit are counted and named under the table.
        sized_rows = [r for r in rows_in if r.get("status", "sized") == "sized"]
        other_rows = [r for r in rows_in if r.get("status", "sized") != "sized"]
        room = PER_CLUSTER_MAX_ROWS - 1
        keep_other = other_rows[: max(0, min(len(other_rows), room // 3))]
        unsized_folded = other_rows[len(keep_other):]
        keep_sized = sized_rows[: max(0, room - len(keep_other) - (1 if unsized_folded else 0))]
        folded = sized_rows[len(keep_sized):]
        shown = keep_sized + keep_other
    for r in shown:
        cells = [r.get("name"), str(r.get("solution") or "").title(), r.get("region") or "—", bulk_cell(r.get("bulk_gb_day"))]
        status = r.get("status")
        for cell in r.get("steps") or []:
            if status == "decommissioned":
                cells.append("decommissioned")
            elif status == "missing_diag":
                cells.append("missing diagnostic")
            elif status == "no_bulk" and (cell is None or cell.get("monthly") is None):
                cells.append("not sized")
            elif cell is None:
                cells.append("—")
            elif cell.get("pack", 1) > 1:
                cells.append(f"{usd(cell.get('monthly'))} (of {cell.get('pack')})")
            else:
                cells.append(usd(cell.get("monthly")))
        rows.append(cells)
        tones.append("warning" if r.get("status") == "missing_diag" else ("muted" if r.get("status") == "no_bulk" else None))
    if folded:
        rest = []
        for i in range(len(steps)):
            vals = [float((r["steps"][i] or {}).get("monthly") or 0) for r in folded]
            unpriced_n = sum(1 for r in folded if (r["steps"][i] or {}).get("unpriced"))
            # A cluster whose project has no price is not $0, so the fold says how many it leaves out.
            rest.append(usd(sum(vals)) + (f" + {unpriced_n} unpriced" if unpriced_n else ""))
        rows.append([f"{len(folded)} smaller clusters", "", "", bulk_cell(sum(float(r.get("bulk_gb_day") or 0) for r in folded))] + rest)
        tones.append("muted")
    if unsized_folded:
        rows.append([f"{len(unsized_folded)} more clusters not sized", "", "", ""] + ["not sized"] * len(steps))
        tones.append("warning")
    un = plan.get("unallocated") or []
    if any(float(v or 0) > 0.5 for v in un):
        rows.append(["Priced in the plan for projects with no sized cluster", "", "", ""] + [usd(v) if float(v or 0) > 0.5 else "—" for v in un])
        tones.append("muted")
    rows.append(["Total", "", "", bulk_cell(sum(float(r.get("bulk_gb_day") or 0) for r in rows_in))] + [usd(st.get("monthly")) for st in steps])
    tones.append(None)
    align = ["left", "left", "left", "right"] + ["right"] * len(steps)
    body = f"<div class='pc'>{table(headers, rows, align, tones)}</div>"
    notes = [
        "Ceiling is every cluster as its own serverless project. Each later step packs clusters into fewer projects, cutting the project count 25% at a time down to the floor.",
        "A cluster in a packed project shows its share of that project's price: by stored GB in a Search project, by bulk GB/day in an Observability or Security project. “(of N)” is the number of clusters sharing the project. Each column adds up to that step's bar on the previous page.",
    ]
    if any(r.get("status") == "no_bulk" for r in rows_in):
        notes.append("Grey “not sized” rows have a diagnostic bundle that measured no bulk. They are not sized and take no share of a packed project. When every cluster in a project is unsized, the project's plan price shows on its own line so each column still adds up to its bar.")
    if any(r.get("status") == "decommissioned" for r in rows_in):
        notes.append("Shaded “decommissioned” rows are billed deployments that are no longer in the admin console, so no diagnostic can be captured. They are not sized.")
    if any(r.get("status") == "missing_diag" for r in rows_in):
        notes.append("Shaded “missing diagnostic” rows are active deployments with no diagnostic bundle. Their ingest is not measured, so they are not sized.")
    if unsized_folded:
        label = {"missing_diag": "missing diagnostic", "decommissioned": "decommissioned", "no_bulk": "measured nothing to price"}
        named = ", ".join(f"{esc(r.get('name'))} ({label.get(r.get('status'), 'not sized')})" for r in unsized_folded[:20])
        more = "" if len(unsized_folded) <= 20 else f", and {len(unsized_folded) - 20} more"
        notes.append(f"Not sized and not in the table: {named}{more}.")
    return section("Serverless cost per cluster, from one project each down to the floor", body + bullets(notes), new_page=new_page)


def deployment_plan_section(c: dict, sv: dict, *, alongside: str = "", new_page: bool = True) -> str:
    """Deployment-count bars. On the consolidation cover they sit beside the usage chart."""
    body = deployment_plan_body(c, sv, alongside=alongside)
    if not body:
        return ""
    return section("Monthly estimate as deployments become projects", body, new_page=new_page)


def _contract_usd_per_ecu(cr: dict) -> float | None:
    """The applied ARR ÷ (commit ECU/day × 365) rate on an account written before ECH dollars became K360 billed cost.

    A current account has no applied rate (`implied_usd_per_ecu` is None, `basis` is
    `k360_cost`), and this returns None: ARR and commit are kept for reference only.
    """
    if cr.get("basis") == "k360_cost" or cr.get("implied_usd_per_ecu") is None:
        return None
    try:
        arr, commit = cr.get("arr"), cr.get("commit_ecu_per_day")
        if arr and commit:
            return float(arr) / (float(commit) * 365.0)
        if cr.get("implied_usd_per_ecu"):
            return float(cr["implied_usd_per_ecu"])
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    return None


def _serverless_data_out_price(solutions: set[str]) -> str:
    bits = []
    o11y, sec = "observability" in solutions, "security" in solutions
    if o11y and sec:
        bits.append("Observability and Security list data out at 50 GB free, then $0.05 per GB")
    elif o11y:
        bits.append("Observability lists data out at 50 GB free, then $0.05 per GB")
    elif sec:
        bits.append("Security lists data out at 50 GB free, then $0.05 per GB")
    elif not solutions:
        bits.append("Observability and Security list data out at 50 GB free, then $0.05 per GB")
    if "search" in solutions:
        bits.append("Elasticsearch Serverless lists data out as low as $0.05 per GB, with 50 GB free on vector profiles")
    if not bits:
        bits.append("Data out is a separate list meter, not inside the estimate")
    return ". ".join(bits) + "."


def egress_section(acc: dict) -> str:
    """Hosted data-transfer lines, and which of them are billed again on serverless."""
    cloud = acc.get("cloud") or {}
    nc = {str(t.get("type")): t for t in (cloud.get("non_capacity") or [])}
    c = acc.get("consolidation") or {}
    sv = c.get("savings") or {}
    days = float((acc.get("ecu") or {}).get("lookback_days") or (c.get("basis") or {}).get("lookback_days") or 0)
    months = days / 30.416 if days else 0
    rate = _contract_usd_per_ecu(c.get("contract_rate") or {})
    provider = str(((cloud.get("summary") or {}).get("provider")) or "").upper()
    solutions: set[str] = set()
    for key, val in ((c.get("serverless") or {}).get("by_solution") or {}).items():
        if isinstance(val, dict) and (float(val.get("total_mo") or 0) > 0 or float(val.get("deployments") or 0) > 0):
            solutions.add(str(key).lower())

    def month_ecu(key: str) -> float:
        ecu = float((nc.get(key) or {}).get("ecu") or 0)
        return ecu / months if months else 0.0

    def dollars(ecu_mo: float) -> str:
        return usd(ecu_mo * rate) if rate is not None else usd(ecu_mo)

    out_mo = month_ecu("data-transfer-out")
    out_pct = (nc.get("data-transfer-out") or {}).get("pct")
    money_hdr = "Contract $/mo" if rate is not None else "Billed $/mo"
    share = f", {pct(out_pct)} of the hosted bill" if out_pct is not None else ""
    priced = f"{dollars(out_mo)} at the contract rate" if rate is not None else f"{dollars(out_mo)} billed in K360"
    intro = (
        f"Data out is {n1(out_mo)} ECU/mo ({priced}){share}. "
        f"The {usd(sv.get('serverless_mo'))} estimate does not include it. "
        f"The comparison on the cover counts this hosted charge as going away."
    )
    rows = []
    for key, label in (
        ("data-transfer-in", "Data in"),
        ("data-transfer-out", "Data out"),
        ("data-transfer-inter-node", "Inter-node"),
    ):
        rec = nc.get(key) or {}
        ecu_mo = month_ecu(key)
        rows.append([label, n0(rec.get("ecu")), n1(ecu_mo), pct(rec.get("pct")), dollars(ecu_mo)])
    billed = table(
        ["Meter", "Lookback ECU", "ECU/mo", "Share", money_hdr],
        rows,
        ["left", "right", "right", "right", "right"],
    )
    if provider == "AZURE":
        inter_ech = "Waived on Azure. This account billed nothing for inter-node."
    elif month_ecu("data-transfer-inter-node"):
        inter_ech = "Billed. Traffic between the nodes of a deployment, including shard copies and Kibana."
    else:
        inter_ech = "This account billed nothing for inter-node."
    def meter(label: str) -> Raw:
        return Raw(f"<span style='white-space:nowrap'>{esc(label)}</span>")

    carry = table(
        ["Meter", "On ECH", "On serverless"],
        [
            [
                meter("Data in"),
                "Free. Index requests and queries into the deployment.",
                "Free. Ingest GB is a different meter, and it is already in the estimate.",
            ],
            [
                meter("Data out"),
                "Billed after 100 GB a month, shared with inter-node, across every deployment. Search results, monitoring, and Private Link count, to any destination.",
                "Carries over, outside the estimate. " + _serverless_data_out_price(solutions) + " Private Link counts the same way.",
            ],
            [
                meter("Inter-node"),
                inter_ech,
                "Does not carry over. Serverless does not bill traffic between the nodes Elastic runs.",
            ],
        ],
        ["left", "left", "left"],
    )
    rate_note = (
        "Contract $ is that monthly ECU × ARR ÷ (commit ECU/day × 365)."
        if rate is not None
        else "Billed $ is the K360 cost field: 1 ECU is $1."
    )
    notes = bullets([
        f"ECU/mo is lookback ECU ÷ ({n0(days)} / 30.416). {rate_note}",
        "Snapshot storage and snapshot API calls are separate from these three meters. They stay in the non-node total on the overhead page.",
        "The hosted bill records ECU, not GB. This page does not convert that ECU into a serverless dollar.",
    ])
    body = f"<p style='margin:0 0 8px'>{esc(intro)}</p><h3>What the hosted bill charged</h3>" + billed + "<h3>What changes on serverless</h3>" + carry + notes
    return section("Data egress, and what carries over to serverless", body, new_page=True)


# --------------------------------------------------------------------------- consolidation (§11)
def _month_label(ym: str) -> str:
    """'2026-08' -> 'Aug 2026'."""
    try:
        from datetime import datetime as _dt
        return _dt.strptime(str(ym), "%Y-%m").strftime("%b %Y")
    except ValueError:
        return str(ym)


def _headline_month(sv: dict) -> str:
    """The single month `savings.ech_list_mo` is, or '' when it is still a window average.

    Every label that prints that figure goes through here, so a page can never call one month an average.
    """
    peak = sv.get("ech_peak") if isinstance(sv.get("ech_peak"), dict) else None
    return _month_label(peak["month"]) if peak and peak.get("month") else ""


def _headline_basis_text(sv: dict) -> str:
    """How the headline ECH figure was taken, for prose that names the number."""
    month = _headline_month(sv)
    if not month:
        return "complete-month average"
    peak = sv.get("ech_peak") or {}
    if peak.get("at_peak", True):
        return f"{month}, the highest of the last {len(peak.get('months') or [])} complete months"
    return f"{month}, the latest complete month"


_COST_STATUS = {
    "priced": "1:1 project",
    "stays_on_ech": "Stays on ECH",
    "decommissioned": "Decommissioned",
    "no_bundle": "No bundle",
    "unpriced": "Not priced",
}


def cost_table_section(acc: dict, tail: list[str] | None = None) -> str:
    """Page 3: every ECH deployment with its bill and what replaces it, on the cover's basis."""
    c = acc.get("consolidation") or {}
    t = c.get("cost_by_deployment") or {}
    rows_in = t.get("rows") or []
    if not rows_in:
        return ""
    totals = t.get("totals") or {}
    peak = t.get("peak_month")
    peak_label = _month_label(peak) if peak else "window"

    def money(v) -> str:
        return "—" if v is None else usd(v)

    def signed(v) -> str:
        """A gap: a minus sign in front of the dollar sign when serverless costs more than ECH."""
        if v is None:
            return "—"
        return f"−${abs(float(v)):,.0f}" if round(float(v)) < 0 else usd(v)

    headers = [
        "Deployment", "Solution · region", "Status",
        f"ECH $/mo, {peak_label}" if peak else "ECH $/mo",
        "ECH $/mo, 90-day avg", "Serverless project $/mo", "ML carried $/mo", "Serverless 1:1 $/mo",
        "Reduction $/mo",
    ]
    align = ["left", "left", "left"] + ["right"] * 6
    rows, tones = [], []
    for r in rows_in:
        where = " · ".join(x for x in (str(r.get("solution") or "").title(), r.get("region")) if x)
        status = _COST_STATUS.get(r.get("status"), str(r.get("status") or ""))
        rows.append([
            r.get("name"), where, status,
            money(r.get("ech_peak_mo")), money(r.get("ech_avg_mo")), money(r.get("project_mo")),
            money(r.get("ml_mo")) if r.get("project_mo") is not None else "—",
            money(r.get("serverless_mo")),
            signed(r.get("delta_mo")),
        ])
        tones.append(None if r.get("status") == "priced" else "muted")
    d_total = (totals.get("priced_ech_peak_mo") or 0) - (totals.get("priced_serverless_mo") or 0)
    rows.append([
        "Compared (1:1 projects)", "", "", money(totals.get("priced_ech_peak_mo")), money(totals.get("priced_ech_avg_mo")),
        money(totals.get("priced_project_mo")), money(totals.get("priced_ml_mo")), money(totals.get("priced_serverless_mo")),
        signed(d_total),
    ])
    # The compared row is the one that has to tie to the cover. When it does not, it is the row to doubt.
    tones.append(None if t.get("reconciles") else "danger")
    # ML capacity carried over from deployments that are not in the compared set. It is in the cover's
    # serverless total but has no ECH bill beside it here, so it is its own row rather than a silent gap
    # between the rows and the cover.
    unallocated_ml = round(float(t.get("ml_unallocated_mo") or 0), 2)
    if unallocated_ml:
        rows.append([
            "ML capacity, deployments not compared", "", "", "", "", "",
            money(unallocated_ml), money(unallocated_ml), "",
        ])
        tones.append("warning")
    for label, peak_key, avg_key in (
        ("Stays on ECH, region not offered", "stays_ech_peak_mo", None),
        ("Not compared (decommissioned, no price)", "not_compared_ech_peak_mo", None),
    ):
        amount = totals.get(peak_key)
        if amount:
            rows.append([label, "", "", money(amount), "", "", "", "", ""])
            tones.append("muted")
    rows.append(["All ECH deployments", "", "", money(totals.get("all_ech_peak_mo")), money(totals.get("all_ech_avg_mo")), "", "", "", ""])
    tones.append(None)
    sv = c.get("savings") or {}
    notes = [
        f"ECH $/mo for {peak_label} is each deployment's own K360 billed cost in the month the cover compares, "
        + ("the highest of the last complete months. " if ((sv.get("ech_peak") or {}).get("at_peak", True))
           else "the latest complete month: an earlier month billed more, but that spend has since left the account. ")
        + "The 90-day average is the same deployment over the quote window.",
        "Serverless project $/mo is the estimator read-back for that deployment's own 1:1 project. ML carried is its ML-node ECU, an EIS estimate that is not an estimator read-back.",
        "Reduction is the deployment's ECH bill in that month minus its serverless 1:1 total. A negative figure means its project costs more than it bills on ECH today. "
        "A project's minimum capacity can make a small deployment cost more as its own project.",
    ]
    alloc = (c.get("search_allocation") or {}).get("regions") or {}
    if alloc:
        names = sorted({str(d.get("name")) for r in alloc.values() for d in r.get("deployments") or [] if d.get("name")})
        shown = ", ".join(esc(n) for n in names[:6]) + ("" if len(names) <= 6 else f" and {len(names) - 6} more")
        notes.append(
            "Search traffic is measured for each region's Search deployments together, then divided across them by share of Search store. "
            f"The Search project price of {shown} rests on that split: the regional total is measured, the deployment's own figure is an allocation."
        )
    if unallocated_ml:
        notes.append(
            f"ML capacity for deployments not compared is {usd(unallocated_ml)}/mo. Those deployments are decommissioned, "
            "or had no serverless price, so no ECH bill of theirs is in the compared column, but their ML-node capacity is "
            "carried over and is in the cover's serverless total. The compared serverless total plus that figure is the cover's."
        )
    warn = ""
    if t.get("reconciles"):
        notes.append(
            f"The compared rows add to the cover: ECH {usd(sv.get('ech_list_mo'))}/mo against serverless {usd(sv.get('serverless_mo'))}/mo with the ML capacity."
        )
    else:
        # A table that does not tie to the cover looks exactly like one that does, so it is said in a
        # callout above the figures as well as in the notes below them.
        warn = callout(
            "These rows do not add up to the cover",
            f"The compared row totals {money(totals.get('priced_ech_peak_mo'))}/mo of ECH against "
            f"{money(totals.get('priced_serverless_mo'))}/mo of serverless, and the cover compares "
            f"{usd(sv.get('ech_list_mo'))}/mo against {usd(sv.get('serverless_mo'))}/mo. A deployment's bill or price is "
            "missing from the split. The cover figures are the quote; this table is the breakdown and it is incomplete.",
            "danger",
        )
        notes.append(
            f"These rows do not add to the cover (ECH {usd(sv.get('ech_list_mo'))}/mo, serverless {usd(sv.get('serverless_mo'))}/mo). "
            "A deployment's bill or price is missing from the split, so read the cover figures, not this total."
        )
    body = warn + f"<div class='pc'>{table(headers, rows, align, tones)}</div>" + bullets(notes)
    if tail:
        # The tables and the captions that go with them sit side by side, so the page stays one page.
        tables = "".join(t for t in tail if not t.startswith("<div class='cap'"))
        captions = "".join(t for t in tail if t.startswith("<div class='cap'"))
        body += "<h3>What the cover's bars are made of</h3>" + (grid(tables, captions, ratio="1.3fr 1fr", gap="16px") if tables and captions else tables + captions)
    return section("Cost per deployment", body, new_page=True)


def _project_pricing_table(acc: dict) -> str | None:
    """Every 1:1 project with its own inputs and price, not a roll-up by solution or region.

    A Search project takes its region's measured query rates scaled by its share of the region's Search store,
    which is what its estimator sheet was given. None when there is no per-project price to show.
    """
    c = acc.get("consolidation") or {}
    est = [e for e in (c.get("one_to_one_estimates") or []) if isinstance(e, dict) and e.get("url")]
    if not est or (c.get("pricing_model") or {}).get("model") != "1to1":
        return None
    plan_rows = {r.get("name"): r for r in ((c.get("per_cluster_plan") or {}).get("rows") or []) if isinstance(r, dict)}
    cost_rows = {r.get("name"): r for r in ((c.get("cost_by_deployment") or {}).get("rows") or []) if isinstance(r, dict)}
    regions = (acc.get("workload") or {}).get("regions") or {}
    region_store: dict[str, float] = {}
    for r in plan_rows.values():
        if r.get("solution") == "search":
            region_store[str(r.get("region"))] = region_store.get(str(r.get("region")), 0.0) + float(r.get("stored_gb") or 0)
    months = c.get("estimate_months")
    rows, tones = [], []
    tot_project = tot_ml = 0.0
    for e in est:
        name = (e.get("names") or ["—"])[0]
        plan = plan_rows.get(name) or {}
        cost = cost_rows.get(name) or {}
        solution = str(e.get("solution") or "")
        stored = float(plan.get("stored_gb") or 0)
        peak = nonpeak = share = "—"
        if solution == "search":
            block = ((regions.get(str(e.get("region"))) or {}).get("search")) or {}
            total = region_store.get(str(e.get("region"))) or 0.0
            frac = (stored / total) if total else None
            if frac is not None and block:
                share = f"{100 * frac:.0f}%"
                peak = f"{float((block.get('peak') or {}).get('qps') or 0) * frac:,.1f}"
                nonpeak = f"{float((block.get('nonpeak') or {}).get('qps') or 0) * frac:,.1f}"
        ml = float(cost.get("ml_mo") or 0)
        tot_project += float(e.get("monthly") or 0)
        tot_ml += ml
        rows.append([
            name, solution.title(), e.get("region") or "—", n0(stored) if stored else "—",
            bulk_cell(plan.get("bulk_gb_day")) if solution != "search" else "—",
            str(months) if solution != "search" and months is not None else "—",
            share, peak, nonpeak,
            usd(e.get("monthly")), usd(ml) if ml else "—", usd(float(e.get("monthly") or 0) + ml),
            link(e.get("url"), "Open"),
        ])
        tones.append(None)
    rows.append(["Total", f"{len(est)} projects", "", n0(sum(float((plan_rows.get(((e.get('names') or ['—'])[0])) or {}).get('stored_gb') or 0) for e in est)), "", "", "", "", "",
                 usd(tot_project), usd(tot_ml), usd(tot_project + tot_ml), ""])
    tones.append(None)
    return "<div class='pc'><h3>Every 1:1 project: its inputs and its price</h3>" + table(
        ["Project", "Solution", "Region", "Stored GB", "Bulk GB/day", "Kept (mo)", "Share of region store", "Peak QPS", "Non-peak QPS",
         "Estimate $/mo", "ML carried $/mo", "Total $/mo", ""],
        rows, ["left", "left", "left", "right", "right", "right", "right", "right", "right", "right", "right", "right", "left"], tones,
    ) + "</div>"


def _without_excluded(acc: dict) -> dict:
    """The account with the deployments this quote excluded taken out of the cloud roster, and their ECU out of the regions."""
    ex = ((acc.get("meta") or {}).get("excluded_deployments") or {}).get("deployments") or []
    names = {str(e.get("name")) for e in ex if isinstance(e, dict) and e.get("name")}
    cl = acc.get("cloud") or {}
    if not names or not cl.get("by_deployment"):
        return acc
    gone = [d for d in cl["by_deployment"] if str(d.get("name")) in names]
    keep = [d for d in cl["by_deployment"] if str(d.get("name")) not in names]
    regions = []
    for r in cl.get("regions") or []:
        removed = sum(float(d.get("ecu") or 0) for d in gone if d.get("region") == r.get("region"))
        regions.append({**r, "ecu": round(float(r.get("ecu") or 0) - removed, 2)})
    total = sum(float(r["ecu"]) for r in regions)
    if total > 0:
        for r in regions:
            r["pct"] = round(100 * float(r["ecu"]) / total, 1)
    return {**acc, "cloud": {**cl, "by_deployment": keep, "regions": regions}}


def sizing_inputs_section(acc: dict) -> str:
    """Page 3: every input the estimators were given, by project, with the fleet totals they come from."""
    sz = acc.get("sizing") or {}
    c = acc.get("consolidation") or {}
    per_project = _project_pricing_table(acc)
    body = per_project if per_project else serverless_component_slide(acc, bare=True, beside=True)
    projects = [p for p in ((sz.get("estimators") or {}).get("projects") or []) if isinstance(p, dict)]

    def _num(v, places: int = 0) -> str:
        try:
            return f"{float(v):,.{places}f}"
        except (TypeError, ValueError):
            return "—"

    def _txt(v) -> str:
        return "—" if v in (None, "") else str(v)

    cell_rows = []
    for p in projects:
        kind = p.get("solution") or p.get("kind")
        cells = p.get("cells") or {}
        rb = p.get("readback") or {}
        if kind == "observability" and cells:
            kept = _txt(cells.get("G11")) if cells.get("G11") == cells.get("G12") else f"{_txt(cells.get('G11'))} / {_txt(cells.get('G12'))}"
            ingest = f"{_num(cells.get('G19'))} GB/mo logs and traces · {_num(cells.get('G20'))} GB/mo metrics"
            cell_rows.append(["Observability · " + _txt(p.get("region")), _txt(cells.get("G8")), _txt(cells.get("G4")), _txt(cells.get("G5")), kept, ingest, _num(rb.get("metered_gb_day"), 1), usd(rb.get("monthly_steady_state"))])
        elif kind == "security" and cells:
            ingest = f"{_num(cells.get('G4'), 1)} GB/day SIEM raw"
            cell_rows.append(["Security · " + _txt(p.get("region")), _txt(cells.get("G7")), _txt(cells.get("G8")), _txt(cells.get("G21")), _txt(cells.get("G6")), ingest, _num(rb.get("metered_gb_day"), 1), usd(rb.get("monthly_steady_state"))])
    if cell_rows:
        body += "<h3>Observability and Security: the cells written to each estimator copy</h3>" + table(
            ["Project", "Region option", "Tier", "Support", "Kept (mo)", "Ingest written", "Metered GB/day", "Estimate / mo"],
            cell_rows, ["left", "left", "left", "left", "right", "left", "right", "right"],
        )
    search_rows = []
    support = _txt(_SUPPORT_ALIAS.get(str(sz.get("support_tier") or "").lower(), sz.get("support_tier")).title() if sz.get("support_tier") else None)
    for p in projects:
        if per_project:
            break  # the per-project table above is the Search sizing: one row per project, not one per region
        if (p.get("solution") or p.get("kind")) != "search":
            continue
        rb = p.get("readback") or {}
        vcu = f"{_num(rb.get('provisioned_search_vcu'), 1)} / {_num(rb.get('idle_search_vcu'), 1)}"
        search_rows.append(["Search · " + _txt(p.get("region")), _txt(p.get("region_match")), _num(p.get("stored_gb")), _txt(rb.get("profile")), vcu, _num(rb.get("ingest_vcu"), 1), support, usd(rb.get("monthly_steady_state"))])
    if search_rows:
        body += "<div class='pc'><h3>Search: the sizing behind each regional estimate</h3>" + table(
            ["Project", "Region match", "Stored GB", "Profile", "Search VCU (provisioned / idle)", "Ingest VCU", "Support", "Estimate / mo"],
            search_rows, ["left", "left", "right", "left", "right", "right", "left", "right"],
        ) + "</div>"
    notes = []
    if cell_rows:
        notes.append("Observability monthly GB is bulk GB/day × 730 ÷ 24, written to the sheet's Option 1 cells, G19 for logs and traces and G20 for TSDS metrics. Kept is the store-weighted average index retention, rounded up to a whole month.")
    if per_project:
        notes.append(
            "Each row is one ECH deployment priced as its own serverless project on its own estimator sheet. A Search project takes its region's measured query rates "
            "from the service proxy request logs, scaled by its share of the region's Search store. Search disk is the measured local store. Ingest comes from the bundles; "
            "where a region's bundles measured no bulk rate it is written at a floor, so the price understates any real ingest. ML carried is an EIS estimate, not an estimator read-back."
        )
    if search_rows:
        notes.append("Search disk is the measured local store. Query rates, query complexity and hour shares come from the service proxy request logs, and docs/s and document size from the bundles. The VCU figures are the estimator's result for those inputs.")
    if sz.get("feature_tier"):
        notes.append(f"Feature tier {sz.get('feature_tier')}, support {support}.")
    # The topology chart from the account analysis sits beside the notes: region, availability zones, then each deployment.
    topo = regional_architecture_svg(_without_excluded(acc), width=760)
    if topo.strip() and notes:
        body += grid("<h3>Topology</h3>" + topo, "<h3>Notes</h3>" + bullets(notes), ratio="1.1fr 1fr", gap="16px")
    elif topo.strip():
        body += "<h3>Topology</h3>" + topo
    elif notes:
        body += bullets(notes)
    return section("Sizing inputs used in the estimates", body, new_page=True)


def _scenario_ech(c: dict, sv: dict) -> tuple[tuple[float, str] | None, float]:
    """The ECH bar for a scenario chart, and the grey part billed on deployments with no bundle."""
    scope_row = c.get("ech_scope") or {}
    grey = round(sum(
        float(u.get("ecu_mo") or 0) for u in (scope_row.get("unpriced") or [])
        if isinstance(u, dict) and u.get("reason") == "no diagnostic bundle"
    ), 2) if scope_row.get("status") == "complete" else 0.0
    if sv.get("ech_contract_mo") is not None:
        # Not named with a month: the contract figure is not restated against the headline month.
        return (float(sv["ech_contract_mo"]), "ECH at contract rate"), grey
    if sv.get("ech_list_mo") is not None:
        month = _headline_month(sv)
        return (float(sv["ech_list_mo"]), "ECH billed cost" + (f", {month}" if month else "")), grey
    return None, 0.0


def _ech_row_cost(row: dict | None) -> str:
    if not row:
        return "—"
    if row.get("ech_cost_mo") is not None:
        return usd(row.get("ech_cost_mo"))
    return usd(row.get("ech_ecu_mo")) if row.get("ech_ecu_mo") is not None else "—"


def _ceiling_rows(c: dict) -> tuple[list[list], list, list[dict]]:
    """One row per ECH deployment at the ceiling step: its own serverless project."""
    plan = c.get("per_cluster_plan") or {}
    rows_in = plan.get("rows") or []
    ech_by = {r.get("name"): r for r in (c.get("by_deployment") or [])}
    # The cover compares the peak month, so each row shows that month's bill. Without it the rows keep the window average.
    peak_by = {r.get("name"): r.get("ech_peak_mo") for r in ((c.get("cost_by_deployment") or {}).get("rows") or []) if r.get("ech_peak_mo") is not None}
    rows, tones = [], []
    shown = rows_in
    folded: list[dict] = []
    if len(rows_in) > PER_CLUSTER_MAX_ROWS:
        sized = [r for r in rows_in if r.get("status", "sized") == "sized"]
        other = [r for r in rows_in if r.get("status", "sized") != "sized"]
        keep_sized = sized[: max(0, PER_CLUSTER_MAX_ROWS - 1 - len(other))]
        folded = sized[len(keep_sized):]
        shown = keep_sized + other
    for r in shown:
        cell = (r.get("steps") or [None])[0]
        status = r.get("status")
        if status == "decommissioned":
            cost = "decommissioned"
        elif status == "missing_diag":
            cost = "missing diagnostic"
        elif status == "no_bulk" and (cell is None or cell.get("monthly") is None):
            cost = "not sized"
        elif cell is None or cell.get("monthly") is None:
            cost = "—"
        else:
            cost = usd(cell.get("monthly"))
        rows.append([r.get("name"), str(r.get("solution") or "").title(), r.get("region") or "—", bulk_cell(r.get("bulk_gb_day")), usd(peak_by[r.get("name")]) if r.get("name") in peak_by else _ech_row_cost(ech_by.get(r.get("name"))), cost])
        tones.append("warning" if status == "missing_diag" else ("muted" if status in ("no_bulk", "decommissioned") else None))
    if folded:
        rows.append([f"{len(folded)} smaller clusters", "", "", bulk_cell(sum(float(r.get("bulk_gb_day") or 0) for r in folded)),
                     usd(sum(float(peak_by[r.get("name")]) if r.get("name") in peak_by else float((ech_by.get(r.get("name")) or {}).get("ech_cost_mo") if (ech_by.get(r.get("name")) or {}).get("ech_cost_mo") is not None else (ech_by.get(r.get("name")) or {}).get("ech_ecu_mo") or 0) for r in folded)),
                     usd(sum(float(((r.get("steps") or [None])[0] or {}).get("monthly") or 0) for r in folded))
                     + (lambda n: f" + {n} unpriced" if n else "")(sum(1 for r in folded if ((r.get("steps") or [None])[0] or {}).get("unpriced")))])
        tones.append("muted")
    return rows, tones, rows_in


def scenario_sections(acc: dict, which: str) -> list[str]:
    """The ceiling (one project per ECH deployment) or the floor (one per solution and region):
    the bars, a table of what each deployment or project costs, and the map of ECH to serverless."""
    c = acc.get("consolidation") or {}
    sv = c.get("savings") or {}
    plan = c.get("deployment_plan") or []
    if not plan:
        return []
    ceiling = which == "ceiling"
    step = plan[0] if ceiling else plan[-1]
    ml_eis = float((c.get("ml_eis_carryover") or {}).get("monthly") or 0)
    ech, grey = _scenario_ech(c, sv)
    n_proj = step.get("projects")
    row = (str(step.get("label") or ("Ceiling" if ceiling else "Floor")), _count_label(n_proj, "project"), float(step.get("monthly") or 0) + ml_eis)
    chart = plan_hbar([row], width=920, ech=ech, compact=True, ech_grey=grey if ech is not None else 0.0)
    plan_ret = _plan_retention_line(c)
    base = (
        f"One serverless project per ECH deployment with a bill in {_roster_days(c)}, aligned to that deployment's feature: {n_proj} projects. "
        if ceiling else
        f"Consolidated to the fewest projects the sizing allows, one per feature per region: {n_proj} projects. "
    )
    cap = base + "The upper bar is serverless at list. The lower bar is the ECH bill, and the figure beside the project count is that ECH bill minus serverless at list. " + plan_ret
    if ml_eis:
        cap += f" The serverless bar includes {usd(ml_eis)}/mo of ML capacity carried over from ECH ML nodes as an EIS estimate."
    if grey and ech is not None:
        cap += f" The grey part of the ECH bar is {usd(grey)}/mo billed on deployments with no diagnostic bundle. It is unvalidated and is not in the comparison."
    pm_cap = c.get("pricing_model") or {}
    if pm_cap.get("model") == "1to1":
        fl = pm_cap.get("floor") or {}
        if ceiling:
            cap += f" This is the estimate on the cover: {usd(sv.get('serverless_mo'))}/mo with the ML capacity."
        elif fl.get("serverless_mo") is not None:
            saved = float(sv.get("serverless_mo") or 0) - float(fl["serverless_mo"])
            cap += (
                f" This is the consolidation option, not the estimate on the cover. Against the {usd(sv.get('serverless_mo'))}/mo of one project per deployment it is {usd(abs(saved))}/mo "
                f"{'lower' if saved >= 0 else 'higher'}"
                + (f", and the reduction against ECH billed cost would be {usd(fl.get('list_mo'))}/mo ({_delta_pct(fl.get('list_pct'))})." if fl.get("list_mo") is not None else ".")
            )
    arch = c.get("architecture") or {}
    ech_by = {r.get("name"): r for r in (c.get("by_deployment") or [])}
    out: list[str] = []
    if ceiling or not (arch.get("groups") and arch.get("projects")):
        idx = 0 if ceiling else -1
        if ceiling:
            rows, tones, rows_in = _ceiling_rows(c)
            headers = ["Deployment", "Solution", "Region", "Bulk GB/day", "ECH $/mo", "Serverless $/mo"]
            align = ["left", "left", "left", "right", "right", "right"]
        else:
            # No regional architecture on this account: show each cluster's share of its packed project.
            rows_in = (c.get("per_cluster_plan") or {}).get("rows") or []
            rows, tones = [], []
            for r in rows_in:
                cell = (r.get("steps") or [None])[idx]
                cost = "not sized" if cell is None or cell.get("monthly") is None else (f"{usd(cell.get('monthly'))} (of {cell.get('pack')})" if cell.get("pack", 1) > 1 else usd(cell.get("monthly")))
                rows.append([r.get("name"), str(r.get("solution") or "").title(), r.get("region") or "—", bulk_cell(r.get("bulk_gb_day")), _ech_row_cost(ech_by.get(r.get("name"))), cost])
                tones.append(None if cell and cell.get("monthly") is not None else "muted")
            headers = ["Deployment", "Solution", "Region", "Bulk GB/day", "ECH $/mo", "Share of its project $/mo"]
            align = ["left", "left", "left", "right", "right", "right"]
        if ml_eis:
            rows.append(["ML capacity carried over from ECH ML nodes (EIS estimate)", "", "", "", "", usd(ml_eis)])
            tones.append("muted")
        rows.append(["Total", "", "", bulk_cell(sum(float(r.get("bulk_gb_day") or 0) for r in rows_in)), usd(ech[0]) if ech is not None else "—", usd(float(step.get("monthly") or 0) + ml_eis)])
        tones.append(None)
        table_html = f"<div class='pc'>{table(headers, rows, align, tones)}</div>"
        notes = [
            "Each row is one ECH deployment priced as its own serverless project." if ceiling else "Each row is one deployment, with its share of the project it is packed into.",
            "ECH $/mo is the K360 billed cost over the quote window, as a month, shown for the largest deployments. The total is the ECH bill compared on the bar above. Not sized: the bundle measured no bulk to price. Decommissioned: billed but no longer in the admin console, so no diagnostic can be captured.",
        ]
    else:
        groups, proj = arch["groups"], {(p.get("solution"), p.get("region")): p for p in arch["projects"]}
        rows, tones = [], []
        tot_ech = tot_gb = tot_svl = 0.0
        for g in groups:
            p = proj.get((g["solution"], g["region"])) or {}
            names = list(g.get("deployments") or [])
            who = ", ".join(names[:5]) + (f", +{len(names) - 5} more" if len(names) > 5 else "")
            svl_mo = p.get("serverless_mo")
            rows.append([f"{g['solution'].title()} · {g['region']}", f"{g.get('n')}: {who}", n0(g.get("stored_gb")), usd(g.get("ech_ecu_mo")), usd(svl_mo) if svl_mo is not None else "not priced"])
            tones.append(None if svl_mo is not None else "muted")
            tot_ech += float(g.get("ech_ecu_mo") or 0)
            tot_gb += float(g.get("stored_gb") or 0)
            tot_svl += float(svl_mo or 0)
        if ml_eis:
            rows.append(["ML capacity carried over from ECH ML nodes (EIS estimate)", "", "", "", usd(ml_eis)])
            tones.append("muted")
        rows.append(["Total", f"{sum(int(g.get('n') or 0) for g in groups)} deployments", n0(tot_gb), usd(tot_ech), usd(tot_svl + ml_eis)])
        tones.append(None)
        table_html = f"<div class='pc'>{table(['Project', 'ECH deployments it replaces', 'Stored GB', 'ECH $/mo', 'Serverless $/mo'], rows, ['left', 'left', 'right', 'right', 'right'], tones)}</div>"
        notes = [
            "Each row is one serverless project and the ECH deployments that move into it. Its serverless $/mo is the estimator read-back for that project, plus EIS on Search.",
            "ECH $/mo is the K360 billed cost over the quote window, as a month, for those deployments. A project stays in its region.",
        ]
    pm = c.get("pricing_model") or {}
    if pm.get("model") == "1to1":
        title = "Estimated cost: one serverless project per ECH deployment (1:1)" if ceiling else "Consolidation option: the floor number of projects"
    else:
        title = (
            "If every ECH deployment became one serverless project (1:1)" if ceiling
            else "If the fleet were consolidated to the floor number of projects"
        )
    cost_html = "<div class='keep'>" + chart + caption(cap) + "</div>" + table_html + bullets(notes)
    # The map of ECH deployments to serverless projects. It shares the page with the cost above it.
    map_html = ""
    if ceiling:
        pairs = []
        for r in (c.get("per_cluster_plan") or {}).get("rows") or []:
            cell = (r.get("steps") or [None])[0]
            if r.get("status", "sized") != "sized" or not cell or cell.get("monthly") is None:
                continue
            e = ech_by.get(r.get("name")) or {}
            pairs.append({"name": r.get("name"), "solution": r.get("solution") or "search", "region": r.get("region") or "—", "n": 1,
                          "ech_ecu_mo": e.get("ech_ecu_mo"), "stored_gb": r.get("stored_gb"), "serverless_mo": cell.get("monthly")})
        if pairs:
            map_html = "<h3>How ECH deployments map to serverless projects, one each</h3>" + architecture_svg(pairs, [{}], one_to_one=True) + bullets(
                ["Each ECH deployment with a diagnostic size is one serverless project in its own region. Deployments with no measured bulk are not drawn."])
    elif arch.get("groups") and arch.get("projects"):
        arch_notes = ["Each row is one solution in one region, and the project it moves into. A serverless project stays in that region."]
        if arch.get("per_region"):
            arch_notes.append("Search is re-estimated in each region, with query load split by that region's share of stored GB. Observability is one sheet per region. Each extra project carries its own minimum capacity, so the regions together cost more than one combined project.")
            misses = [p for p in arch["projects"] if "provider_default" in str(p.get("region_match") or "")]
            if misses:
                arch_notes.append(" ".join(
                    (
                        f"Search {p['region']} is not in the Search price table, so that project is priced as {str(p.get('region_match')).split('(')[0].strip()}."
                        if p.get("solution") == "search"
                        else f"{str(p.get('solution') or '').title()} {p['region']} is not on the estimator region list, so that project is priced as {str(p.get('region_match')).split('(')[0].strip()}."
                    )
                    for p in misses
                ))
        arch_notes.append("Prod and non-prod can also be separate projects. Each extra project needs its own estimate.")
        map_html = "<h3>How ECH deployments map to serverless projects, at the floor</h3>" + architecture_svg(arch["groups"], arch["projects"]) + bullets(arch_notes, columns=2)
    out.append(section(title, cost_html + map_html, new_page=True))
    return out


def render_consolidation_html(acc: dict) -> str:
    m, c = acc.get("meta") or {}, acc.get("consolidation") or {}
    sv, comp, svl, fr, cr, b0 = (c.get(k) or {} for k in ("savings", "ech_composition", "serverless", "fragmentation", "contract_rate", "basis"))
    dom_key = svl.get("dominant_solution") or "observability"
    dom = (svl.get("by_solution") or {}).get(dom_key) or {}
    cloud = (acc.get("cloud") or {}).get("summary") or {}
    B: list[str] = []
    # What backs the cover's bars: the component table and the notes. The cover page has no room for them, so they go on
    # the cost-per-deployment page.
    cover_tail: list[str] = []
    diag = _from_diagnostics(acc)
    scope_unavailable = (c.get("ech_scope") or {}).get("status") == "unavailable"
    integrity = c.get("integrity") or {}
    integrity_failed = integrity.get("passed") is False
    priced_block = c.get("ech_recent_months_priced") or {}
    # The bars plot the scope the headline compares. An unverified scope, and a deployment scope
    # limited to the priced set, use only the deployments that received a price. Plotting the
    # whole account's months beside a priced-only headline made a saving look like a reduction.
    scope_row = c.get("ech_scope") or {}
    priced_scope = (not scope_unavailable) and scope_row.get("status") == "complete" \
        and scope_row.get("scope") == "priced" and bool(priced_block.get("months"))
    recent = (priced_block.get("months") or []) if (scope_unavailable or priced_scope) else ((c.get("ech_recent_months") or {}).get("months") or [])
    # None means no retention month could be ascertained: none is written and none is assumed.
    est_months = None if ("estimate_months" in c and c.get("estimate_months") is None) else int(c.get("estimate_months") or 12)
    ret_label = f"{est_months}-month retention" if est_months is not None else "no retention month"
    est_adj = f"{est_months}-month" if est_months is not None else "no-retention-month"
    est_text = f"{est_months} months" if est_months is not None else "no month (none could be ascertained)"
    month_pairs = []
    for row in recent:
        try:
            month_pairs.append((_month_label(row["month"]), float(row["cost"])))
        except (TypeError, ValueError, KeyError):
            continue
    if scope_unavailable:
        month_avg = priced_block.get("comparison")
        if month_avg is None:
            month_avg = priced_block.get("average")
    else:
        month_avg = sum(v for _label, v in month_pairs) / len(month_pairs) if month_pairs else None
    window_unstable = scope_unavailable and priced_block.get("stable") is False
    svl_total = sv.get("serverless_mo")
    # Page 1 keeps the spreadsheet or notebook read-back when the deployment-scoped bill cannot be verified.
    # Without a priced-only average there is no difference and no percentage.
    cover_from_months = (
        scope_unavailable and svl_total is not None and month_avg is not None and bool(month_pairs)
    ) or (
        not scope_unavailable and sv.get("ech_list_mo") is None and svl_total is not None and month_avg is not None
    )
    if cover_from_months:
        cover_delta = float(month_avg) - float(svl_total)
        cover_pct = round(100 * cover_delta / float(month_avg), 1) if month_avg else None
    elif scope_unavailable:
        cover_delta = None
        cover_pct = None
    else:
        cover_delta = sv.get("list_mo")
        cover_pct = sv.get("list_pct")
    _change = sv.get("cost_mo") if sv.get("cost_mo") is not None else cover_delta
    # An unverified comparison (integrity failed, scope not measured) carries no saving and no reduction.
    hide_saving_words = bool((integrity_failed and scope_unavailable) or m.get("draft"))
    # A failed integrity check never titles the page as a saving. An unverified comparison has no difference.
    neutral_title = integrity_failed or _change is None or bool(m.get("draft"))
    _outcome = "estimated cost increase from" if _increase(_change) else ("estimated difference from" if hide_saving_words else "estimated savings from")
    change_tag = "unverified" if integrity_failed else "estimate"
    _verb = "moving to" if (c.get("pricing_model") or {}).get("model") == "1to1" else "consolidating on"
    headline = (
        f"{esc(m.get('customer'))} — serverless estimate for {_verb} {esc(dom_key.title())} Serverless"
        if neutral_title else
        f"{esc(m.get('customer'))} — {_outcome} {_verb} {esc(dom_key.title())} Serverless"
    )
    if diag:
        headline += ", measured from cluster diagnostics"
    scenario = c.get("retention_scenario")
    search_mo = float(((svl.get("by_solution") or {}).get("search") or {}).get("total_mo") or 0)
    o11y_mo = float(((svl.get("by_solution") or {}).get("observability") or {}).get("total_mo") or 0)
    sec_mo = float(((svl.get("by_solution") or {}).get("security") or {}).get("total_mo") or 0)
    if scenario == "30d":
        named = [label for label, amount in (("Observability", o11y_mo), ("Security", sec_mo)) if amount]
        bits = []
        if named:
            bits.append(" and ".join(named) + " at 30 days")
        if search_mo:
            bits.append("Search at full retention")
        headline += " — " + (", ".join(bits) if bits else "retention 30 days")
    elif scenario == "rounded":
        if est_months is None:
            headline += " — no retention month ascertained, Observability and Security not quoted"
        elif c.get("retention_days") and est_months != 12:
            headline += f" — {int(c.get('retention_days'))}-day ({est_adj}) retention estimate"
        elif c.get("retention_index_count"):
            headline += f" — {ret_label} estimate, the index average rounded up"
        elif est_months == 12:
            headline += " — one-year (12-month retention) estimate"
        else:
            headline += f" — {ret_label} estimate"
    if c.get("ingest_basis") == "compressioncalc_accounted_for":
        headline += " — compressioncalc_accounted_for"
    source_bit = " · ingest and retention from Elasticsearch diagnostics" if diag else " · K360 backup: stored GB ÷ assumed retention"
    dep_n = n0(b0.get("deployments"))
    active_cov = ((acc.get("sizing") or {}).get("diagnostics") or {})
    quote_days = b0.get("quote_lookback_days")
    ecu_basis = f"{int(quote_days)}-day lookback" if quote_days else "complete-month avg"
    ecu_src = _window_bill(c)
    if active_cov.get("window_days"):
        dep_label = f"{dep_n} deployments in the last {int(active_cov['window_days'])} days"
        ecu_label = f"{n0(ecu_src)} ECU/mo account bill ({ecu_basis})"
    elif active_cov.get("inactive_excluded"):
        dep_label = f"{dep_n} active deployments"
        ecu_label = f"{n0(ecu_src)} ECU/mo account bill ({ecu_basis})"
    else:
        dep_label = f"{dep_n} ECH deployments"
        ecu_label = f"{n0(ecu_src)} ECU/mo ({ecu_basis})"
    cover_idx = len(B)  # the warnings page is inserted here, ahead of the cover
    B.append("<div class='cover page-break'><header class='masthead'><div class='brand'>Elastic<i></i></div>"
             f"<h1>{headline}</h1>"
             f"<div class='sub'>{dep_label} · {ecu_label} · {n0(b0.get('stored_gb'))} GB stored · {esc(cloud.get('provider'))} {esc(cloud.get('region'))} · {esc(m.get('date'))}{source_bit}</div></header>")
    if integrity_failed:
        failed_names = [
            str(row.get("check"))
            for row in (integrity.get("checks") or [])
            if isinstance(row, dict) and row.get("passed") is False and row.get("check")
        ]
        B.append(callout(
            "Unverified",
            "This estimate did not pass every integrity check"
            + (": " + ", ".join(failed_names) if failed_names else ".")
            + ("" if failed_names else ""),
            "danger",
        ))
    # The quote warnings (integrity warning, region swap, stays on ECH, compared share) and the
    # notes are page 2. The cover keeps the reduction, the annual cost and the confidence score.
    warned = [
        row for row in (integrity.get("checks") or [])
        if isinstance(row, dict) and row.get("warning") and row.get("detail")
    ]
    rc = c.get("reconciliation") or {}
    pm = c.get("pricing_model") or {}
    one_to_one = pm.get("model") == "1to1"
    project_n = pm.get("projects") if one_to_one else _priced_project_count(svl)
    _scope = c.get("ech_scope") or {}
    # The ECH bar is labelled with the deployments it bills for, not the whole roster.
    compared_n = None if _scope.get("status") == "unavailable" else (_scope.get("priced_deployments") if _scope.get("scope") == "priced" else b0.get("deployments"))
    compare_subs = [
        _count_label(compared_n, "deployment"),
        _count_label(project_n, "project"),
    ]
    if not any(compare_subs):
        compare_subs = None
    peak_block = sv.get("ech_peak") if isinstance(sv.get("ech_peak"), dict) else None
    peak_label = _month_label(peak_block.get("month")) if peak_block and peak_block.get("month") else ""
    if peak_label:
        # The headline ECH is one month, not the quote window. The chart legend, the chart title and every
        # stat label read from these, so the month is resolved before any of them is built: a legend reading
        # "last 90 billed days" beside a bar plotting a single month had the cover contradicting itself.
        window = (
            f"peak of the last {len(peak_block.get('months') or [])} complete months, {peak_label}"
            if peak_block.get("at_peak", True) else f"latest complete month, {peak_label}"
        )
        chart_title = f"ECH in {peak_label} vs. the serverless estimate"
        ech_cat = f"ECH at contract rate, {peak_label}" if sv.get("cost_mo") is not None else f"ECH, {peak_label}"
        svl_cat = "Serverless estimate"
    elif quote_days:
        window = f"last {int(quote_days)} billed days"
        chart_title = f"Last {int(quote_days)} days of billed usage"
        ech_cat = f"ECH, {window}"
        svl_cat = f"Serverless, {window}"
    else:
        window = ""
        chart_title = "ECH cost today vs. the serverless estimate"
        ech_cat = "ECH at contract rate" if sv.get("cost_mo") is not None else "ECH billed cost"
        svl_cat = "Serverless estimate"
    cover_rate = _contract_usd_per_ecu(cr) if sv.get("cost_mo") is not None else None
    if sv.get("cost_mo") is not None:
        list_mo = float(sv.get("serverless_mo") or 0)
        ech_c = float(sv.get("ech_contract_mo") or 0)
        ech_stat = "Monthly ECH cost at the contract rate" + (f", {window}" if window else "")
        svl_stat = f"Estimated monthly serverless cost at list, {ret_label}" + (f", {window}" if window else "")
        word = _delta_word(sv.get("cost_mo"), neutral=hide_saving_words)
        save_stat = f"Estimated monthly {word} at the contract rate" + (f", {window}" if window else "")
        pct_stat = f"Estimated {word} at the contract rate" + (f", {window}" if window else "")
        dtone = _delta_tone(sv.get("cost_mo"))
        stats = [
            stat(usd(sv.get("ech_contract_mo")), ech_stat, tag="calculated"),
            stat(usd(sv.get("serverless_mo")), svl_stat, "success", tag="estimate", estimate=True),
                stat(_delta_usd(sv.get("cost_mo")), save_stat, dtone, tag=change_tag, estimate=True),
            stat(_delta_pct(sv.get("cost_pct")), pct_stat, dtone, tag=change_tag, estimate=True, down=_reduction(sv.get("cost_pct")), up=_increase(sv.get("cost_pct"))),
        ]
        if cover_rate is not None:
            ech_cat, svl_cat = "ECH at contract rate", "Serverless at list"
        chart_cats = [ech_cat, svl_cat]
        chart_series = [(ech_cat, [ech_c, 0.0]), (svl_cat, [0.0, list_mo])]
        chart_colors = [PALETTE[0], PALETTE[2]]
        chart_subs = compare_subs
    else:
        if cover_from_months:
            word = _delta_word(cover_delta, neutral=hide_saving_words)
            if window_unstable:
                latest_label = month_pairs[-1][0]
                ech_stat = f"ECH billed cost, {latest_label}"
                svl_stat = f"Estimated monthly serverless cost, {ret_label}"
                save_stat = f"Estimated monthly {word}, {latest_label} versus the estimate"
                pct_stat = f"Estimated {word}, {latest_label} versus the estimate"
            else:
                ech_stat = f"Average ECH billed cost, last {len(month_pairs)} complete months"
                svl_stat = f"Estimated monthly serverless cost, {ret_label}"
                save_stat = f"Estimated monthly {word}, {len(month_pairs)}-month average versus the estimate"
                pct_stat = f"Estimated {word}, {len(month_pairs)}-month average versus the estimate"
            dtone = _delta_tone(cover_delta)
            stats = [
                stat(usd(month_avg), ech_stat, tag="billed"),
                stat(usd(svl_total), svl_stat, "success", tag="estimate", estimate=True),
                stat(_delta_usd(cover_delta), save_stat, dtone, tag=change_tag, estimate=True),
                stat(_delta_pct(cover_pct), pct_stat, dtone, tag=change_tag, estimate=True, down=_reduction(cover_pct), up=_increase(cover_pct)),
            ]
            chart_cats = [f"ECH, last {len(month_pairs)} complete months", "Serverless estimate"]
            chart_series = [(chart_cats[0], [float(month_avg), 0.0]), (chart_cats[1], [0.0, float(svl_total)])]
        elif svl_total is None:
            bill_avg = (c.get("ech_recent_months") or {}).get("average")
            stats = [stat(usd(bill_avg), "ECH billed cost, complete months", tag="billed")]
            chart_cats = []
            chart_series = []
        elif cover_delta is None and sv.get("list_mo") is None:
            svl_stat = f"Estimated monthly serverless cost, {ret_label}" + (f", {window}" if window else "")
            stats = [
                stat(usd(svl_total), svl_stat, "success", tag="estimate", estimate=True),
            ]
            chart_cats = [ech_cat, svl_cat]
            chart_series = [(ech_cat, [0.0, 0.0]), (svl_cat, [0.0, float(svl_total or 0)])]
        else:
            ech_stat = "Monthly ECH billed cost (K360)" + (f", {window}" if window else "")
            svl_stat = f"Estimated monthly serverless cost, {ret_label}" + (f", {window}" if window else "")
            word = _delta_word(sv.get("list_mo"), neutral=hide_saving_words)
            save_stat = f"Estimated monthly {word} versus ECH billed cost" + (f", {window}" if window else "")
            pct_stat = f"Estimated {word} versus ECH billed cost" + (f", {window}" if window else "")
            dtone = _delta_tone(sv.get("list_mo"))
            stats = [
                stat(usd(sv.get("ech_list_mo")), ech_stat, tag="billed"),
                stat(usd(sv.get("serverless_mo")), svl_stat, "success", tag="estimate", estimate=True),
                stat(_delta_usd(sv.get("list_mo")), save_stat, dtone, tag=change_tag, estimate=True),
                stat(_delta_pct(sv.get("list_pct")), pct_stat, dtone, tag=change_tag, estimate=True, down=_reduction(sv.get("list_pct")), up=_increase(sv.get("list_pct"))),
            ]
            chart_cats = [ech_cat, svl_cat]
            chart_series = [(ech_cat, [float(sv.get("ech_list_mo") or 0), 0.0]), (svl_cat, [0.0, float(sv.get("serverless_mo") or 0)])]
        chart_colors = [PALETTE[0], PALETTE[2]]
        chart_subs = compare_subs
    # The cover keeps one box for the estimated reduction, then the annual cost from the estimator
    # read-backs. The ECH billed, serverless and carried-over totals are in the chart and on page 2.
    cover_stats: list[str] = []
    if isinstance(stats, list) and len(stats) >= 4:
        cover_stats.extend(stats[2:4])  # the reduction in dollars and in percent
    quotes_cover = [q for q in (rc.get("quotes") or []) if isinstance(q, dict)]
    y1 = steady = None
    if one_to_one:
        # The sheets' own annual cells for the one-project-per-deployment plan, summed. None when a sheet had none.
        y1, steady = pm.get("annual_year1"), pm.get("annual_steady_state")
    elif quotes_cover and all(isinstance(q.get("annual_year1"), (int, float)) and isinstance(q.get("annual_steady_state"), (int, float)) for q in quotes_cover):
        y1 = sum(float(q["annual_year1"]) for q in quotes_cover)
        steady = sum(float(q["annual_steady_state"]) for q in quotes_cover)
    if y1 is not None and steady is not None:
        basis = "estimator read-backs, one project per deployment" if one_to_one else "estimator read-back"
        cover_stats.append(stat(usd(y1), f"Annual cost, first year ({basis})", "success", tag="estimate", estimate=True))
        cover_stats.append(stat(usd(steady), f"Annual cost, steady state ({basis})", "success", tag="estimate", estimate=True))
    if cover_stats:
        B.append(f"<div class='stats' style='grid-template-columns:repeat({len(cover_stats)},1fr)'>{''.join(cover_stats)}</div>")
    B.append(_confidence_cover(integrity))
    B.append(_support_uplift_cover(acc, c))
    B.append(_excluded_charges_cover(c))
    rate_label = ""
    if cover_rate is not None and cr.get("implied_usd_per_ecu") is not None:
        rate_label = caption(f"Contract rate ${cr.get('implied_usd_per_ecu')} per ECU")
    if month_pairs and svl_total is not None:
        # Last complete months of ECH spend, month by month, beside the one-year serverless estimate.
        usd_per_ecu = float(cr.get("implied_usd_per_ecu") or 1) if cover_rate is not None else 1.0
        costs = [(_month_label(r["month"]), float(r["cost"]) * usd_per_ecu) for r in recent]
        avg_cost = sum(v for _m, v in costs) / len(costs)
        svl_cat = f"Serverless, {est_adj} estimate"
        m_cats = [f"ECH {label}" for label, _v in costs] + [svl_cat]
        m_series = [
            ("ECH billed cost" if cover_rate is None else "ECH at contract rate", [v for _m, v in costs] + [0.0]),
            (svl_cat, [0.0] * len(costs) + [float(svl_total)]),
        ]
        # Each bar is a stacked monthly total. The ECH months stack the compared deployments, the ECH that cannot move to
        # Serverless (region not offered), and the no-bundle deployments greyed out as unvalidated. The last bar is the
        # same scope after consolidation: serverless plus the ECH that carries over plus the unvalidated part. Every bar
        # label is its stack total, so before and after are the same scope.
        use_priced = scope_unavailable or priced_scope
        month_rows = {str(r.get("month")): r for r in (priced_block.get("months") or [])} if use_priced else {}
        grey = [float((month_rows.get(str(r.get("month"))) or {}).get("unvalidated") or 0) * usd_per_ecu for r in recent]
        stay = [float((month_rows.get(str(r.get("month"))) or {}).get("stays_on_ech") or 0) * usd_per_ecu for r in recent]
        support = c.get("region_support") or {}
        stay_after = float(((support.get("with_stays") or {}).get("stays_mo")) if (support.get("with_stays") or {}).get("stays_mo") is not None else (support.get("stays_on_ech_mo") or 0)) * usd_per_ecu
        scope_unpriced = [u for u in ((c.get("ech_scope") or {}).get("unpriced") or []) if isinstance(u, dict)]
        grey_after = (
            sum(float(u.get("ecu_mo") or 0) for u in scope_unpriced if u.get("reason") == "no diagnostic bundle")
            if (c.get("ech_scope") or {}).get("status") == "complete"
            else float((priced_block.get("unvalidated") or {}).get("avg_mo") or 0)
        ) * usd_per_ecu
        subs_m = ([compare_subs[0] or ""] * len(costs) + [compare_subs[1] or ""]) if compare_subs else None
        # Stack each bar by what it is made of: the ECH months at the lookback's mix, the serverless bar by the estimators' own lines.
        sup_tier = str((acc.get("sizing") or {}).get("support_tier") or "Premium").strip().lower()
        sup_tier = _SUPPORT_ALIAS.get(sup_tier, sup_tier)
        sup_pct = int(round(_SUPPORT_UPLIFT.get(sup_tier, 0.15) * 100))
        ech_split = ech_stack_shares(acc, c)
        svl_split = serverless_stack(c, float(svl_total), f"Support ({sup_tier.title()} {sup_pct}%)")
        stack_rows: list[tuple[str, list[float]]] = []
        change_rows = None
        if ech_split or svl_split:
            m_series, chart_colors_m = [], []
            if ech_split:
                for name, share, color in ech_split:
                    m_series.append((name, [v * share for _m, v in costs] + [0.0]))
                    chart_colors_m.append(color)
            else:
                m_series.append(("ECH billed cost" if cover_rate is None else "ECH at contract rate", [v for _m, v in costs] + [0.0]))
                chart_colors_m.append(PALETTE[0])
            if svl_split:
                for name, val, color in svl_split:
                    m_series.append((name, [0.0] * len(costs) + [val]))
                    chart_colors_m.append(color)
            else:
                m_series.append((svl_cat, [0.0] * len(costs) + [float(svl_total)]))
                chart_colors_m.append(PALETTE[2])
            stack_rows = list(m_series)
        has_stay = any(v > 0 for v in stay) or stay_after > 0
        has_grey = any(v > 0 for v in grey) or grey_after > 0
        if not stack_rows:
            chart_colors_m = [PALETTE[0], PALETTE[2]]
        if has_stay:
            m_series.append(("ECH carried over, region not offered on Serverless", stay + [stay_after]))
            chart_colors_m.append("#69707D")
        if has_grey:
            m_series.append(("No diagnostic bundle, unvalidated", grey + [grey_after]))
            chart_colors_m.append("#C9CED6")
        if has_stay and subs_m:
            subs_m = subs_m[:-1] + [f"{subs_m[-1]} + ECH that stays".strip()]
        heading = (
            f"Monthly spend: last {len(costs)} months on ECH, and after consolidation (the {est_adj} serverless estimate plus the ECH that stays)"
            if has_stay else
            f"Last {len(costs)} months of ECH spend vs. the {est_adj} serverless estimate"
        )
        if stack_rows:
            # One row per bar, stacked by what it is made of. Wide segments carry their dollars, and the table below has them all.
            row_labels = [(c_, (subs_m[i] if subs_m else "")) for i, c_ in enumerate(m_cats)]
            row_labels[-1] = ("Serverless estimate", ", ".join(x for x in ((subs_m[-1] if subs_m else ""), ret_label) if x))
            # The compared month against the estimate, in categories that match across the two sides. It needs the
            # deployment-scoped comparison (so the ECH month is the headline's) and components that close on the headline.
            if ech_split and svl_split and priced_scope and costs:
                norm = sum(sh for _n, sh, _c in ech_split) or 1.0
                ech_month = {n: costs[-1][1] * sh / norm for n, sh, _c in ech_split}
                rows_ = change_categories(ech_month, {n: v for n, v, _c in svl_split})
                if abs(sum(v for _l, v in rows_) - (float(svl_total) - costs[-1][1])) <= max(1.0, 0.002 * abs(costs[-1][1])):
                    change_rows = rows_
            if change_rows:
                B.append(change_figure(costs, float(svl_total), change_rows, latest_label=costs[-1][0], neutral=hide_saving_words) + rate_label)
            else:
                B.append(f"<h3>{heading}</h3>" + hstack_chart(row_labels, m_series, chart_colors_m) + stack_legend(m_series, chart_colors_m) + rate_label)
        else:
            B.append(f"<h3>{heading}</h3>" + bar_chart(
                m_cats, m_series, stacked=True, width=940, height=200, show_values=True, prefix="$", exact_values=True,
                colors=chart_colors_m, sublabels=subs_m, flat=True) + rate_label)
        if has_stay or has_grey:
            # The stack amounts go in a small table. Long sublabels under the bars ran into each other.
            head = ["Month", "Compared / serverless"] + (["Stays on ECH"] if has_stay else []) + (["Unvalidated"] if has_grey else []) + ["Total"]
            rows_t = []
            for k, (label, v) in enumerate(costs):
                row = [f"ECH {label}", usd(v)] + ([usd(stay[k])] if has_stay else []) + ([usd(grey[k])] if has_grey else [])
                row.append(usd(v + (stay[k] if has_stay else 0) + (grey[k] if has_grey else 0)))
                rows_t.append(row)
            after_row = ["After consolidation", usd(float(svl_total))] + ([usd(stay_after)] if has_stay else []) + ([usd(grey_after)] if has_grey else [])
            after_row.append(usd(float(svl_total) + (stay_after if has_stay else 0) + (grey_after if has_grey else 0)))
            rows_t.append(after_row)
            cover_tail.append(table(head, rows_t, ["left"] + ["right"] * (len(head) - 1)))
        chart_notes = []
        shown_as_change = bool(stack_rows and change_rows)
        if has_stay:
            n_stay = len(support.get("stays_on_ech") or [])
            chart_notes.append(
                f"ECH on {n_stay} {'deployment' if n_stay == 1 else 'deployments'} that cannot move because Serverless is not offered in the region keeps billing on ECH ({usd(stay[-1])} in {costs[-1][0]}). It is left out of both sides of the figure."
                if shown_as_change else
                f"Dark grey is ECH on {n_stay} {'deployment' if n_stay == 1 else 'deployments'} that cannot move because Serverless is not offered in the region. It keeps billing on ECH, so it is in the after bar too."
            )
        if has_grey:
            n_grey = len((priced_block.get("unvalidated") or {}).get("names") or [])
            chart_notes.append(
                f"ECH on {n_grey} {'deployment' if n_grey == 1 else 'deployments'} with no diagnostic bundle ({usd(grey[-1])} in {costs[-1][0]}) is unvalidated: no serverless price was computed for it, so it is not in the comparison."
                if shown_as_change else
                f"Light grey is ECH on {n_grey} {'deployment' if n_grey == 1 else 'deployments'} with no diagnostic bundle. It is unvalidated: no serverless price was computed for it, so it is not in the comparison."
            )
        if shown_as_change:
            chart_notes.append(
                "The ECH changes use the lookback's mix of capacity, fixed overhead, ML and data transfer, because K360 gives that mix for the whole account and not month by month, so each ECH figure is an approximation. "
                "The serverless side is the sum of the estimators' own cost lines. ECH data transfer and snapshots have no counterpart in the estimate. "
                "ECH has no support line, so the support change is serverless support against none: the ECH rate carries its plan."
            )
            comp_head = ["Component"] + [f"ECH {label}" for label, _v in costs] + ["Serverless estimate"]
            comp_rows = [[name] + [usd(v) if v > 0.5 else "—" for v in vals] for name, vals in stack_rows]
            cover_tail.append(table(comp_head, comp_rows, ["left"] + ["right"] * (len(comp_head) - 1)))
        elif stack_rows:
            chart_notes.append(
                ("The ECH months are split at the lookback's mix of capacity, fixed overhead, ML and data transfer: K360 gives that mix for the whole account, not month by month, so each month's split is an approximation. " if ech_split else "")
                + ("The serverless bar is the sum of the estimators' own cost lines for each project. The estimate has no data-out line, so ECH data transfer has no counterpart in it. " if svl_split else "")
                + "ECH has no support line: the billed cost is the K360 cost field."
            )
            comp_head = ["Component"] + [f"ECH {label}" for label, _v in costs] + ["Serverless estimate"]
            comp_rows = [[name] + [usd(v) if v > 0.5 else "—" for v in vals] for name, vals in stack_rows]
            cover_tail.append(table(comp_head, comp_rows, ["left"] + ["right"] * (len(comp_head) - 1)))
        if chart_notes:
            cover_tail.append(caption(" ".join(chart_notes) + ("" if shown_as_change else " Each bar's label is its stack total.")))
        compare_cost = costs[-1][1] if window_unstable else avg_cost
        diff = compare_cost - float(svl_total)  # positive is a saving, as everywhere else on the cover
        rows = [[label, usd(v), "—"] for label, v in costs]
        if window_unstable:
            rows.append([f"Comparison, {costs[-1][0]}", usd(compare_cost), usd(svl_total)])
            rows.append([
                f"Estimated monthly {_delta_word(diff, neutral=hide_saving_words)}, {costs[-1][0]} vs. the {est_adj} estimate",
                _delta_usd(diff),
                "—",
            ])
            month_note = " Earlier months are under half the latest month, so they are not averaged into the comparison."
        else:
            rows.append([f"{len(costs)}-month average", usd(avg_cost), usd(svl_total)])
            rows.append([
                f"Estimated monthly {_delta_word(diff, neutral=hide_saving_words)}, average vs. the {est_adj} estimate",
                _delta_usd(diff),
                "—",
            ])
            month_note = (
                " The deployment-scoped comparison is unavailable, so this row is the complete-month average minus the spreadsheet or notebook read-back."
                if scope_unavailable else ""
            )
        cover_tail.append(caption(
            f"ECH months are complete calendar months of billed cost. The serverless figure is the estimator's monthly price with retention written as {est_text}"
            + (
                f" (the average across {int(c.get('retention_index_count')):,} indexes, rounded up)"
                if c.get("retention_index_count") and not c.get("retention_days")
                else (" (a one-year estimate)" if est_months == 12 else "")
            )
            + ", the total reported by the spreadsheet or notebook."
            + (f" The comparison covers {usd(sv.get('ech_list_mo'))}/mo of the account's billing; the rest is named below as not compared." if _scope_is_partial(c) else "")
            + (" The bars are the compared deployments' calendar months, not the whole account's." if priced_scope else "")
            + month_note))
        unpriced_rows = priced_block.get("unpriced") or []
        if scope_unavailable and unpriced_rows:
            named = ", ".join(
                f"{row.get('name')} {usd(row.get('avg_mo'))}/mo ({row.get('reason')})"
                for row in unpriced_rows if isinstance(row, dict)
            )
            cover_tail.append(caption(f"Left out of the priced-only average: {named}."))
    elif svl_total is None:
        bill_rows = []
        for row in (c.get("ech_recent_months") or {}).get("months") or []:
            try:
                bill_rows.append((_month_label(row["month"]), float(row["cost"])))
            except (TypeError, ValueError, KeyError):
                continue
        if bill_rows:
            B.append("<h3>ECH bill, no serverless price</h3>" + bar_chart(
                [label for label, _value in bill_rows],
                [("ECH billed cost", [value for _label, value in bill_rows])],
                stacked=True, width=940, height=168, show_values=True, prefix="$", exact_values=True,
                colors=[PALETTE[0]],
            ))
            B.append(caption("No serverless price was returned. These are complete months of the ECH bill. They are not a comparison."))
        else:
            B.append(caption("No serverless price was returned, so there is no comparison on this page."))
    else:
        B.append(f"<h3>{esc(chart_title)}</h3>" + bar_chart(
            chart_cats, chart_series,
            stacked=True, width=940, height=168, show_values=True, prefix="$", exact_values=True, colors=chart_colors,
            sublabels=chart_subs) + rate_label)
    quote_bits = []
    for q in rc.get("quotes") or []:
        quote_bits.append(f"{estimator_label(q.get('source'))} {usd(q.get('monthly'))}/mo")
    floor_opt = pm.get("floor") or {}
    solo_line = "The serverless estimate is one project per solution."
    if one_to_one:
        quote_bits = []
        solo_line = (
            f"The serverless estimate is one serverless project per ECH deployment, {pm.get('projects')} projects, each priced on its own estimator sheet."
            + (f" Consolidating to {floor_opt.get('projects')} projects is the option on its own page: {usd(floor_opt.get('serverless_mo'))}/mo." if floor_opt.get("serverless_mo") is not None else "")
        )
    if sv.get("cost_mo") is not None and quote_days:
        cover_notes = [
            f"Calculated: the last {int(quote_days)} days of billed ECU, as a month (that total ÷ {int(quote_days)} × 30.416), at the contract rate, ARR ÷ (commit ECU per day × 365). Serverless at list is the estimator total at that same pace. The {_delta_word(sv.get('cost_mo'))} is the difference between ECH at the contract rate and serverless at list.",
            ("The serverless estimate is " + " plus ".join(quote_bits) + ".") if quote_bits else solo_line,
            f"The rate is ${cr.get('implied_usd_per_ecu')} per ECU, shown rounded and applied unrounded. Those {int(quote_days)} days put ECH at {usd(sv.get('ech_contract_mo'))}/mo. Serverless at list is {usd(sv.get('serverless_mo'))}/mo. The {_delta_word(sv.get('cost_mo'))} is {_delta_usd(sv.get('cost_mo'))}/mo, {_delta_pct(sv.get('cost_pct'))}.",
        ]
    elif sv.get("cost_mo") is not None:
        cover_notes = [
            f"Calculated: ECU at the contract rate, ARR ÷ (commit ECU per day × 365). Serverless at list is the estimator total. The {_delta_word(sv.get('cost_mo'))} is the difference between ECH at the contract rate and serverless at list.",
            ("The serverless estimate is " + " plus ".join(quote_bits) + ".") if quote_bits else solo_line,
            f"The rate is ${cr.get('implied_usd_per_ecu')} per ECU, shown rounded and applied unrounded. That puts ECH at {usd(sv.get('ech_contract_mo'))}/mo. Serverless at list is {usd(sv.get('serverless_mo'))}/mo. The {_delta_word(sv.get('cost_mo'))} is {_delta_usd(sv.get('cost_mo'))}/mo, {_delta_pct(sv.get('cost_pct'))}.",
        ]
    elif cover_from_months:
        if window_unstable:
            latest_label = month_pairs[-1][0]
            billed_line = (
                f"Billed: {latest_label} is the comparison because an earlier complete month is under half of it. "
                "No contract rate is applied. Estimate: the monthly total reported by the serverless spreadsheet or notebook, "
                f"with retention written as {est_text}."
            )
            figure_line = (
                f"{latest_label} is {usd(month_avg)}/mo. The estimator read-back is {usd(svl_total)}/mo. "
                f"The {_delta_word(cover_delta, neutral=hide_saving_words)} is {_delta_usd(cover_delta)}/mo, {_delta_pct(cover_pct)}."
            )
        else:
            billed_line = (
                f"Billed: the last {len(month_pairs)} complete calendar months of the K360 billing cost field. No contract rate is applied. "
                f"Estimate: the monthly total reported by the serverless spreadsheet or notebook, with retention written as {est_text}."
            )
            figure_line = (
                f"The {len(month_pairs)}-month average is {usd(month_avg)}/mo. The estimator read-back is {usd(svl_total)}/mo. "
                f"The {_delta_word(cover_delta, neutral=hide_saving_words)} is {_delta_usd(cover_delta)}/mo, {_delta_pct(cover_pct)}."
            )
        cover_notes = [
            billed_line,
            ("The serverless estimate is " + " plus ".join(quote_bits) + ".") if quote_bits else (solo_line if one_to_one else "The serverless estimate is the estimator read-back."),
            figure_line,
            "The deployment-scoped comparison of the quote window is unavailable because daily deployment billing could not be verified. It is not the figure on this page.",
        ]
    elif peak_block:
        cover_notes = [
            "Billed: the K360 billing cost field for "
            + (f"the highest of the last {len(peak_block.get('months') or [])} complete months, "
               if peak_block.get("at_peak", True)
               else f"the latest of the last {len(peak_block.get('months') or [])} complete months, ")
            + f"{_month_label(peak_block.get('month'))}, not their average (the {int(quote_days or 90)}-day average is {usd(peak_block.get('window_avg_mo'))}/mo). "
            f"No contract rate is applied to it. Estimate: the serverless estimators at list. The {_delta_word(sv.get('list_mo'))} is ECH billed cost minus that estimate.",
            ("The serverless estimate is " + " plus ".join(quote_bits) + ".") if quote_bits else solo_line,
        ]
    elif quote_days:
        cover_notes = [
            f"Billed: the K360 billing cost field over the last {int(quote_days)} billed days, as a month (that total ÷ {int(quote_days)} × 30.416). No contract rate is applied to it. Estimate: the serverless estimators at list. The {_delta_word(sv.get('list_mo'))} is ECH billed cost minus that estimate.",
            ("The serverless estimate is " + " plus ".join(quote_bits) + ".") if quote_bits else solo_line,
        ]
    else:
        cover_notes = [
            "Billed: the K360 billing cost field, with no contract rate applied. Estimate: from the serverless estimators, not a quote or a bill.",
            ("The serverless estimate is " + " plus ".join(quote_bits) + ".") if quote_bits else solo_line,
        ]
    cover_notes.append(
        f"The roster count in the heading and the ceiling on the deployment-count page are the same deployments. {_roster_bit(c)}"
        + (" The ECH bar bills for the priced ones only." if _scope_is_partial(c) and (c.get("ech_scope") or {}).get("scope") == "priced" else "")
    )
    scope_note = _scope_note(c)
    if scope_note:
        cover_notes.insert(1, scope_note)
    if diag and c.get("ingest_basis") == "compressioncalc_accounted_for":
        cover_notes.append(
            f"Ingest is the write-phase bulk rate: {c.get('bulk_gb_day')} GB/day. "
            "On-disk bytes are not a second ingest figure. Search disk is the measured store."
        )
        thirty = c.get("thirty_day") or {}
        if c.get("retention_set_days") == 30:
            cover_notes.append(
                "Observability and Security are written as 1 month. Search disk is the compressed store scaled to 1 month, on its own 30-day sheet."
            )
        elif thirty.get("monthly") is not None:
            cover_notes.append(
                f"The same compression-accounted ingest at 30 days is written as 1 month and reads {usd(thirty.get('monthly'))}/mo, year 1 {usd(thirty.get('annual_year1'))}. The saved sheet stays at the rounded measured month."
            )
    elif diag:
        cover_notes.append("Ingest is bulk GB/day from the diagnostic bundles. K360 does not provide a raw ingest total. Stored GB ÷ assumed retention is the --k360-ingest backup and can sit far below this bulk rate.")
        thirty = c.get("thirty_day") or {}
        if c.get("retention_set_days") == 30:
            cover_notes.append(
                "Observability and Security are written as 1 month. Search disk is the measured store scaled to 1 month, on its own 30-day sheet."
            )
        elif thirty.get("monthly") is not None:
            cover_notes.append(
                f"The same bulk at 30 days is written as 1 month and reads {usd(thirty.get('monthly'))}/mo, year 1 {usd(thirty.get('annual_year1'))}. The saved sheet stays at the rounded measured month."
            )
    else:
        cover_notes.append("Ingest is the K360 backup: stored GB ÷ assumed retention. K360 does not provide a raw ingest total, so this can sit far below the bulk payload the cluster accepted.")
    cover_notes.extend(_missing_diag_notes(active_cov))
    cover_notes.extend(_estimation_limit_notes(active_cov))
    cover_notes.extend(_excluded_notes(m.get("excluded_deployments")))
    B.append("</div>")
    # Page 2: every quote warning, then the notes that go with the cover figures.
    warn_parts = []
    if warned:
        warn_parts.append(callout("Warning", " ".join(str(row["detail"]) for row in warned), "warning"))
    warn_parts.append(_region_swap_cover(c))
    warn_parts.append(_stays_on_ech_cover(c))
    warn_parts.append(_compared_share_cover(c))
    # Page 3: every ECH deployment with its bill and its serverless cost.
    # The warnings open the report, ahead of the cover. Every input written to the estimators follows the cover, with the
    # topology, then the cost of each deployment.
    B.append(sizing_inputs_section(acc))
    cost_html = cost_table_section(acc, tail=cover_tail)
    if cost_html:
        B.append(cost_html)
    elif cover_tail:
        B.append(section("Monthly cost breakdown", "".join(cover_tail), new_page=True))
    B.insert(cover_idx, section("Quote warnings and notes", "".join(warn_parts) + bullets(cover_notes, columns=4)))
    # Pages 4 to 7: the cost at the ceiling (one project per deployment) and at the floor.
    B.extend(scenario_sections(acc, "ceiling"))
    B.extend(scenario_sections(acc, "floor"))

    # 1
    if dom.get("daily_metered_gb") or dom.get("sheet_metered_gb_day"):
        metered_v = dom.get("sheet_metered_gb_day")
        if metered_v is None:
            metered_v = dom.get("daily_metered_gb")
        volume = f"{n0(metered_v)} GB/d metered"
        _months = ((c.get("basis") or {}).get("retention_months") or {}).get(dom_key)
        try:
            # Retained GB is the metered rate kept for the month the sheet was written at.
            if _months:
                volume += f" · {n0(float(metered_v) * float(_months) * 30.416)} GB retained at {int(float(_months))} months"
        except (TypeError, ValueError):
            pass
        rate_bits = []
        if svl.get("eff_ingest_usd_per_gb") is not None:
            rate_bits.append(f"${svl.get('eff_ingest_usd_per_gb')}/GB ingest")
        if svl.get("eff_retain_usd_per_gb_mo") is not None:
            rate_bits.append(f"${svl.get('eff_retain_usd_per_gb_mo')}/GB-mo retain")
        rates = " · ".join(rate_bits) if rate_bits else "One monthly total"
        billed = "Metered ingest GB + retained GB (+ support)"
    elif str(dom.get("pricing") or "").startswith("es3-estimator"):
        od = next((p for p in (dom.get("regional_profiles") or []) if str(p.get("Search Power Setting")) == "performant"), None)
        vcu = (od or {}).get("Provisioned Search VCU/h", dom.get("peak_vcu"))
        volume = f"{n1(dom.get('storage_gb') or dom.get('stored_gb'))} GB stored · {vcu} provisioned search VCU"
        rates = "Search Serverless, performant"
        billed = "Search VCU-hours + storage + support"
    elif dom.get("peak_vcu") is not None:
        volume = f"{n1(dom.get('storage_gb') or dom.get('stored_gb'))} GB stored · {dom.get('peak_vcu')} search VCU"
        rates = "Storage-floored VCU, not a per-GB ingest rate"
        billed = "Search VCU-hours + $0.047/GB retain + ingest VCU (+ 15% support)"
    else:
        volume, rates, billed = "—", "—", "Metered usage"
    unit = table(["", "ECH (monthly, billed)", "Serverless (monthly, estimate)"], [
        ["What is billed", "RAM-hours × tier × zones + snapshots + transfer", billed],
        ["Volume basis", f"{n0(sv.get('ech_list_mo'))} ECU", volume],
        ["Cost per stored GB-month", f"{svl.get('ech_ecu_per_stored_gb_mo')} ECU", f"${svl.get('eff_usd_per_stored_gb_mo')}"],
        ["Effective unit rates", "—", rates],
        ["Tiering", "Customer-managed, each tier billed", "Not applicable — one price"],
        ["Capacity headroom", "Paid for 24×7", "None provisioned"],
    ], ["left", "left", "left"])
    by_sol_bars = svl.get("by_solution") or {}
    contract_rate = (float(sv["ech_contract_mo"]) / float(sv["ech_list_mo"])) if sv.get("ech_contract_mo") and sv.get("ech_list_mo") else None
    def _ech(v):
        v = float(v or 0)
        return round(v * contract_rate, 2) if contract_rate else v
    lookback_total = None
    if quote_days:
        raw_total = sv.get("ech_contract_mo") if contract_rate else sv.get("ech_list_mo")
        if raw_total is not None:
            lookback_total = float(raw_total)
    list_i = 2 if lookback_total is not None else 1
    slots = list_i + 1

    def _bars(ech: float, serverless: float) -> list[float]:
        vals = [0.0] * slots
        vals[0] = ech
        vals[list_i] = serverless
        return vals

    pieces = [
        ("Data tiers", _ech(comp.get("data_tiers_mo")), 0.0),
        ("Fixed overhead", _ech(comp.get("fixed_overhead_mo")), 0.0),
        ("ML nodes", _ech(comp.get("ml_nodes_mo")), 0.0),
        ("Snapshots + transfer", _ech(comp.get("non_capacity_mo")), 0.0),
        ("Ingest", 0.0, sum((v or {}).get("ingest_mo") or 0 for v in by_sol_bars.values())),
        ("Retention", 0.0, sum((v or {}).get("retention_mo") or 0 for v in by_sol_bars.values())),
        ("Search VCU", 0.0, sum((v or {}).get("search_mo") or 0 for v in by_sol_bars.values())),
        ("EIS", 0.0, sum((v or {}).get("eis_mo") or 0 for v in by_sol_bars.values())),
        ("Support", 0.0, sum((v or {}).get("support_mo") or 0 for v in by_sol_bars.values())),
    ]
    for _sol_name, sol_blk in by_sol_bars.items():
        if "sheet" in str((sol_blk or {}).get("pricing") or "") and (sol_blk.get("total_mo") or 0) > 0:
            pieces.append((estimator_label(sol_blk.get("pricing")), 0.0, float(sol_blk.get("total_mo") or 0)))
    # The serverless bar has to stack to the estimate. When the parts do not, draw one segment per
    # solution at its quoted total instead of parts that are not parts of that price.
    svl_parts = sum(serverless for _name, _ech_v, serverless in pieces)
    if sv.get("serverless_mo") is not None and svl_parts > float(sv.get("serverless_mo") or 0) + 1:
        pieces = [(name, ech, 0.0) for name, ech, _serverless in pieces if ech]
        for sol_name, sol_blk in by_sol_bars.items():
            if float((sol_blk or {}).get("total_mo") or 0) > 0:
                pieces.append((f"{str(sol_name).title()} Serverless", 0.0, float(sol_blk["total_mo"])))
    ser = [(name, _bars(ech, serverless)) for name, ech, serverless in pieces]
    other = (sv.get("serverless_mo") or 0) - sum(vals[list_i] for _name, vals in ser)
    if other > 1:
        ser.append(("Other serverless", _bars(0.0, other)))
    if lookback_total is not None:
        usage = [0.0] * slots
        usage[1] = lookback_total
        ser.append((f"{int(quote_days)}-day usage", usage))
    ser = [s for s in ser if any((v or 0) > 0.5 for v in s[1])]
    categories = ["Full lookback"]
    if lookback_total is not None:
        categories.append(f"{int(quote_days)}-day lookback")
    categories.append("Serverless at list" if cover_rate is not None else "Serverless")
    chart = bar_chart(categories, ser, stacked=True, width=520, height=260, show_values=True)
    projects = table(["Project", "Deps", "Stored GB", "Raw GB/d", "Metered GB/d", "Total $/mo", "ECH ECU/mo", "Pricing"],
                     [[k.title(), v.get("deployments"), n0(v.get("stored_gb")), n1(v.get("daily_raw_gb")), n0(v.get("daily_metered_gb")), usd(v.get("total_mo")), n0(v.get("ech_ecu_mo")), estimator_label(v.get("pricing"))] for k, v in (svl.get("by_solution") or {}).items() if (v.get("stored_gb") or 0) > 0 or (v.get("ech_ecu_mo") or 0) > 0],
                     ["left", "right", "right", "right", "right", "right", "right", "left"])
    per_spend = c.get("by_deployment") or []
    callouts_html = "".join(callout(x["title"], esc(x["detail"]), x.get("tone") or "info") for x in c.get("callouts") or [])
    if quote_days:
        if c.get("by_deployment_basis") == "daily_deployment_billing":
            spend_notes = [f"ECU/mo and Fixed ECU/mo are each deployment's directly measured Cloud Tracker cost over the last {int(quote_days)} billed days, monthly-normalized."]
        elif (c.get("ech_scope") or {}).get("status") == "unavailable":
            spend_notes = ["Daily deployment billing is incomplete or unreconciled. These rows use lookback averages at the fleet's quote-window pace and are not used for the ECH comparison."]
        else:
            spend_notes = [f"ECU/mo and Fixed ECU/mo are each deployment's lookback average at the fleet's {int(quote_days)}-day pace. This account has no per-deployment months, so they are an approximation of the window."]
        reminder = _scope_reminder(c)
        if reminder:
            spend_notes.append(reminder)
    else:
        spend_notes = ["ECU/mo is lookback ECU ÷ (lookback days / 30.416)."]
    spend_notes.append("Overhead % is fixed-role ECU ÷ that deployment’s ECU. Fixed roles are master, Kibana, coordinating, integrations server, enterprise search, and APM.")
    if any((r.get("ech_cost_mo") is not None) for r in per_spend[:10]):
        spend_notes.append(f"Contract $/mo multiplies ECU/mo by ARR ÷ (commit × 365). The rate is shown rounded as ${cr.get('implied_usd_per_ecu')}.")
    if fr.get("size_gaps"):
        spend_notes.append("“on <name>” means this cluster’s size now reports under that name, and the GB is counted there. “no GB” means no current size.")
    elif per_spend:
        spend_notes.append("“no GB” means the deployment was not sized: it had no diagnostic bundle, it is decommissioned, or the size snapshot had no row. It is not given a serverless price.")
    spend_table = deployment_spend_block(c)
    spend_detail = callouts_html + bullets(spend_notes)
    spend_body = spend_table + spend_detail
    if spend_body:
        B.append(section("Where ECH spend sits", spend_body, new_page=True))
    if diag:
        raw_ingest = raw_ingest_section(acc, new_page=True)
        if raw_ingest:
            B.append(raw_ingest)
    if lookback_total is not None and contract_rate:
        build_notes = [
            f"Full lookback: ECU over {n0(b0.get('lookback_days'))} days, divided into a month and split by tier, at the contract rate.",
            f"{int(quote_days)}-day lookback: the usage total on the cover, {usd(lookback_total)}. It is not split by tier.",
            "Serverless at list: dollars per month from the estimator at that lookback." if cover_rate is not None else "Serverless: dollars per month from the estimator at that lookback.",
            "All three bars are dollars.",
        ]
        build_notes = [note for note in build_notes if note]
    elif lookback_total is not None:
        build_notes = [
            f"Full lookback: ECU over {n0(b0.get('lookback_days'))} days, divided into a month and split by tier.",
            f"{int(quote_days)}-day lookback: {n0(lookback_total)} ECU/mo, the ECH figure on the cover. It is not split by tier."
            + (" It is the deployments in the comparison only, so it is not the same fleet as the Full lookback bar." if _scope_is_partial(c) else ""),
            "Serverless: dollars per month from the estimator at that lookback.",
            "The ECH bars are the K360 billed cost in ECU, and 1 ECU is $1. The serverless bar is dollars.",
        ]
    elif contract_rate:
        build_notes = [
            f"Full lookback: those ECU at the contract rate. It includes partial months, so it will not equal the {usd(sv.get('ech_contract_mo'))} complete-month contract cost in the headline.",
            "Serverless at list: dollars per month from the serverless build-up." if cover_rate is not None else "Serverless: dollars per month from the serverless build-up.",
            "Both bars are dollars.",
        ]
        build_notes = [note for note in build_notes if note]
    else:
        build_notes = [
            f"Full lookback: Cloud-* tier ECU ÷ ({b0.get('lookback_days')} / 30.416). It includes partial months, so it will not equal the {n0(sv.get('ech_list_mo'))} in the headline ({_headline_basis_text(sv)}).",
            "Serverless: dollars per month from the serverless build-up.",
            "The ECH bars are the K360 billed cost in ECU, and 1 ECU is $1.",
        ]
    if one_to_one:
        build_notes.append("The serverless side of this page is the consolidation option, one project per solution per region. The cover is one project per deployment.")
    B.append(section("What you pay for today, and what replaces it", grid(unit, "<h3>Monthly build-up</h3>" + chart, ratio="1.05fr 1fr") + "<h3>Projects</h3>" + projects + bullets(build_notes), new_page=True))

    search_blk = (svl.get("by_solution") or {}).get("search") or {}
    eis_rows = search_blk.get("eis_workloads") or []
    if eis_rows:
        exact_eis = search_blk.get("eis_usage_basis") == "quote_window_daily"
        period_label = "quote window" if exact_eis else "fetched period"
        period_desc = (
            f"the exact {int(search_blk.get('eis_usage_days') or 0)}-day quote window, monthly-normalized"
            if exact_eis else "the fetched-period monthly average scaled by the account quote-usage factor"
        )
        def _tok(w: dict) -> str:
            v = w.get("million_tokens")
            return "—" if v is None else f"{float(v):,.4f}"
        eis_ecu_sum = sum(float(w.get("ecu") or 0) for w in eis_rows)
        eis_mo_sum = sum(float(w.get("monthly") or 0) for w in eis_rows)
        eis_table = table(
            ["EIS workload", "What moves", f"Million tokens, {period_label}", f"ECU, {period_label}", "$ / mo"],
            [[w["model"], w["kind"], _tok(w), f"{float(w.get('ecu') or 0):,.2f}", f"${float(w.get('monthly') or 0):,.2f}"] for w in eis_rows]
            + [["Total", "", "", f"{eis_ecu_sum:,.2f}", f"${eis_mo_sum:,.2f}"]],
            ["left", "left", "right", "right", "right"],
            tones=[None] * len(eis_rows) + ["info"],
        )
        B.append(section(
            "Search inference, priced as EIS",
            callout(
                "This EIS load is inside the estimate",
                f"This EIS line covers the sized ECH Search deployments in the accepted Search estimate; existing Serverless projects are excluded. "
                f"Billed inference ECU and tokens use {period_desc}: ${eis_mo_sum:,.2f}/mo before support. "
                f"ML-node ECU on these deployments is {n0(search_blk.get('ml_node_ecu_mo'))} ECU/mo and is carried to the serverless total as a separate ML line, not in EIS. "
                f"The EIS amount is included in regional Search totals and every Search profile. "
                f"The EIS amount is held constant in quieter and busier sensitivity rows. "
                "The node ECU is the capacity on the same deployment, not a per-model meter.",
            ) + eis_table,
            new_page=True,
        ))

    B.append(egress_section(acc))

    # 6
    quotes = rc.get("quotes") or []
    one_est = [e for e in (c.get("one_to_one_estimates") or []) if isinstance(e, dict) and e.get("url")] if one_to_one else []
    if one_est:
        # One project per deployment is the estimate: each project's own estimator sheet is linked. The floor is a
        # hypothetical consolidation, so it is a calculation from its project prices and has no sheet link here.
        _ml = float((c.get("ml_eis_carryover") or {}).get("monthly") or 0)
        quote_rows = [
            [
                str(e.get("solution") or "").title(),
                ", ".join(e.get("names") or []) + (f" ({e.get('region')})" if e.get("region") else ""),
                usd(e.get("monthly")), usd(e.get("annual_year1")), usd(e.get("annual_steady_state")),
                link(e.get("url"), "Open"),
            ]
            for e in one_est
        ]
        est_total = sum(float(e.get("monthly") or 0) for e in one_est)
        quote_rows.append([f"Estimator total, {len(one_est)} projects", "one estimator sheet per project", usd(est_total), "—", "—", ""])
        if _ml:
            quote_rows.append(["ML capacity", "carried over as an EIS estimate", usd(_ml), "—", "—", ""])
        quote_rows.append([
            "Serverless total", f"the cover figure, one project per deployment ({pm.get('projects')} projects)", usd(sv.get("serverless_mo")),
            usd(pm.get("annual_year1")) if pm.get("annual_year1") is not None else "—",
            usd(pm.get("annual_steady_state")) if pm.get("annual_steady_state") is not None else "—", "",
        ])
        _fl = pm.get("floor") or {}
        if _fl.get("serverless_mo") is not None:
            _parts = " + ".join(usd(q.get("monthly")) for q in (_fl.get("quotes") or []) if q.get("monthly") is not None)
            quote_rows.append([
                "Floor, hypothetical", f"calculation, {_fl.get('projects')} projects: {_parts}" + (f" + ML {usd(_ml)}" if _ml else ""),
                usd(_fl.get("serverless_mo")), "—", "—", "",
            ])
        card = ("<div class='card'><div class='hd'>Serverless estimators<span>the prices in this report</span></div>"
                + table(
                    ["Solution", "Estimator", "$ / mo", "Year 1", "Steady annual", ""],
                    quote_rows,
                    ["left", "left", "right", "right", "right", "left"],
                )
                + "</div>")
    elif quotes:
        quote_rows = [
            [
                q.get("solution", "").title(),
                estimator_label(q.get("source")),
                usd(q.get("monthly")),
                usd(q.get("annual_year1")),
                usd(q.get("annual_steady_state")),
                link(q.get("url"), "Open") if q.get("url") else "",
            ]
            for q in quotes
        ]
        quote_rows.append(["Estimator total", "both estimators", usd(rc.get("total_mo")), "—", "—", ""])
        _ml_row = float((c.get("ml_eis_carryover") or {}).get("monthly") or 0)
        if _ml_row:
            quote_rows.append(["ML capacity", "carried over as an EIS estimate", usd(_ml_row), "—", "—", ""])
            quote_rows.append(["Serverless total", "consolidation option, not the cover figure" if one_to_one else "the cover figure", usd(float(rc.get("total_mo") or 0) + _ml_row), "—", "—", ""])
        if one_to_one:
            quote_rows.append(["One project per deployment", f"the cover figure, {pm.get('projects')} projects", usd(sv.get("serverless_mo")), usd(pm.get("annual_year1")) if pm.get("annual_year1") is not None else "—", usd(pm.get("annual_steady_state")) if pm.get("annual_steady_state") is not None else "—", ""])
        card = ("<div class='card'><div class='hd'>Serverless estimators<span>the prices in this report</span></div>"
                + table(
                    ["Solution", "Estimator", "$ / mo", "Year 1", "Steady annual", ""],
                    quote_rows,
                    ["left", "left", "right", "right", "right", "left"],
                )
                + "</div>")
    elif rc:
        est = ((acc.get("sizing") or {}).get("estimators") or {})
        o11y_est = est.get("observability") or {}
        rb = o11y_est.get("readback") or {}
        cells = o11y_est.get("cells") or {}
        o11y_model = ((svl.get("by_solution") or {}).get("observability") or {}).get("total_mo")
        if rb:
            written = ", ".join(f"{k}={v}" for k, v in cells.items())
            card = ("<div class='card'><div class='hd'>Observability sheet<span>only quotable $</span></div>"
                    + table(["", "Sheet read-back", "Ladder model"], [
                        ["Raw GB/day written", rb.get("total_raw_gb_day"), n1(((svl.get("by_solution") or {}).get("observability") or {}).get("daily_raw_gb"))],
                        ["Metered GB/day", rb.get("metered_gb_day"), n1(((svl.get("by_solution") or {}).get("observability") or {}).get("daily_metered_gb"))],
                        ["Monthly", rb.get("monthly_steady_state"), usd(o11y_model)],
                        ["Year 1", rb.get("annual_year1"), "—"],
                        ["Steady annual", rb.get("annual_steady_state"), usd((o11y_model or 0) * 12)],
                    ])
                    + (str(link(o11y_est.get("url"), "Open Observability estimator")) if o11y_est.get("url") else "")
                    + bullets([
                        f"The headline was not matched to this sheet. The dominant solution is {dom_key}.",
                        "Quote the Observability sheet for that slice.",
                        f"Quote {search_source_text(acc)} for Search, not the storage-floor model.",
                        "Cells written: " + written,
                    ]) + "</div>")
        else:
            card = "<div class='card'>No estimator read-back available (sizing step skipped or failed).</div>"
    else:
        card = "<div class='card'>No estimator read-back available (sizing step skipped or failed).</div>"
    contract_items: list[str] = []
    if cr.get("implied_usd_per_ecu"):
        contract_items.extend([
            f"ARR {usd(cr.get('arr'))} against {n0(cr.get('commit_ecu_per_day'))} ECU/day is ${cr.get('implied_usd_per_ecu')}/ECU.",
            f"The same {n0(sv.get('ech_list_mo'))} ECU/mo is {usd(sv.get('ech_contract_mo'))} at that rate.",
            "The rate is ARR ÷ (commit ECU/day × 365), applied unrounded and shown rounded.",
            "Serverless is the estimator price and is not discounted. Verify the contract with the AE.",
        ])
    note_items = [x for x in (c.get("caveats") or []) + (c.get("notes") or []) if x]
    estimates_note = (
        "These are the estimates for the consolidation option. The cover is one project per deployment, in the last row."
        if one_to_one else "These are the serverless estimates. They add up to the headline."
    )
    historical_fleet_rows = [
        row for row in (((c.get("sensitivity") or {}).get("fleet")) or [])
        if str(row.get("scenario") or "").startswith(("Quietest month", "Complete-month average", "Last 30 days run-rate"))
    ]
    if historical_fleet_rows:
        estimates_note += " The diagnostic fleet sensitivity includes historical billing comparisons; those rows are not re-estimated."
    if contract_items and quotes:
        contract_items.insert(0, estimates_note)
    if contract_items:
        recon = grid(card, "<h3>Before you quote</h3>" + bullets(contract_items), ratio="3.4fr 0.9fr", gap="10px")
    else:
        recon = card
    if note_items:
        recon += bullets(note_items, columns=5)
    foot_src = "Elasticsearch diagnostics joined to K360 billing" if _from_diagnostics(acc) else "K360 cloud-tracker billing + telemetry"
    B.extend(cost_sizing_sections(acc, sizing=False, new_page=True, numbered=False))
    pricing_src = re.sub(r"\s*parent \S+ \([^)]*\)", "", str(svl.get("pricing_source") or "")).strip(" ·")
    B.append(section("Reconciliation and what to confirm before quoting", recon + f"<div class='foot'>Source: {foot_src}{(' · ' + esc(pricing_src)) if pricing_src else ''} · generated {esc(m.get('generated_at'))}{_method_bit(m)} · only estimator read-backs are quotable $</div>", new_page=True))
    # A quote that fails its own integrity checks is not verified, so it is stamped like a dirty tree is.
    draft = run_is_draft(acc) or integrity_failed
    title = f"{m.get('customer')} — serverless consolidation estimate" if hide_saving_words else f"{m.get('customer')} — serverless consolidation savings"
    return page(title, "".join(B), kind="consolidation", draft=draft)


def render_appendix_html(acc: dict) -> str:
    """Appendix A and Appendix B in one document. The consolidation PDFs do not repeat them."""
    m = acc.get("meta") or {}
    parts = [
        part for part in (
            search_power_section(acc, new_page=False),
            appendix_b_section(acc, new_page=True),
        ) if part
    ]
    body = "".join(parts) or section("Appendix", "This run did not calculate an appendix.")
    return page(
        f"{m.get('customer')} — serverless consolidation analysis appendix",
        body,
        kind="consolidation",
        draft=run_is_draft(acc),
    )


# --------------------------------------------------------------------------- chrome
def find_chrome() -> str | None:
    for cand in (os.environ.get("CHROME_PATH"), "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "/Applications/Chromium.app/Contents/MacOS/Chromium", "/usr/bin/google-chrome", "/usr/bin/chromium"):
        if cand and Path(cand).is_file():
            return cand
    return None


def chrome_pdf(html_path: Path, pdf_path: Path, chrome: str | None = None) -> None:
    chrome = chrome or find_chrome()
    if not chrome:
        raise FileNotFoundError("Chrome not found — set CHROME_PATH. The HTML file is the report.")
    tmp = pdf_path.with_suffix(".pdf.part")
    try:
        with tempfile.TemporaryDirectory(prefix="k360-chrome-") as prof:
            cmd = [chrome, "--headless", "--disable-gpu", "--no-pdf-header-footer", "--no-first-run", f"--user-data-dir={prof}", f"--print-to-pdf={tmp}", html_path.resolve().as_uri()]
            subprocess.run(cmd, check=True, capture_output=True, timeout=120)
        if not tmp.is_file() or tmp.stat().st_size < 1000:
            raise RuntimeError(f"Chrome produced no PDF at {pdf_path}")
        tmp.replace(pdf_path)
        _seal_file(pdf_path)
    finally:
        tmp.unlink(missing_ok=True)


def _seal_file(path: Path) -> None:
    try:
        path.chmod(0o600)
    except OSError:
        return


def _seal_dir(path: Path) -> None:
    try:
        path.chmod(0o700)
    except OSError:
        return


def export_documents(docs: list[tuple[dict, str]], folder: Path, *, skip_pdf: bool = False) -> dict:
    """Render every document, then print the PDFs on one Chrome pool.

    Each item is (account, kind). kind is `account`, `appendix`, or a consolidation
    kind: `consolidation`, or `consolidation_k360` for the K360 backup.
    """
    out: dict = {}
    pending: list[tuple[str, Path, Path]] = []
    folder.mkdir(parents=True, exist_ok=True)
    _seal_dir(folder)
    retire_legacy_pdf_folders(folder)
    for acc, kind in docs:
        if kind != "account" and (not acc.get("consolidation") or (acc.get("consolidation") or {}).get("error")):
            continue
        key = acc["meta"]["run_key"]
        if kind == "account":
            fn = render_account_html
        elif kind == "appendix":
            fn = render_appendix_html
        else:
            fn = render_consolidation_html
        if kind == "account":
            stem = f"{key}_{ACCOUNT_SUFFIX}"
        elif kind == "appendix":
            stem = f"{key}_{APPENDIX_SUFFIX}"
        else:
            stem = consolidation_pdf_stem(key, kind)
        html_path = folder / f"{stem}.html"
        pdf_path = folder / f"{stem}.pdf"
        try:
            html_path.write_text(fn(acc))
            _seal_file(html_path)
        except Exception as ex:  # one document does not drop the rest of the batch
            out[kind] = {"title": stem, "error": repr(ex)}
            continue
        out[kind] = {"title": stem, "html": str(html_path)}
        if not skip_pdf:
            pending.append((kind, html_path, pdf_path))
    if pending:
        chrome = find_chrome()
        if not chrome:
            for kind, _html_path, _pdf_path in pending:
                out[kind]["error"] = "Chrome not found — set CHROME_PATH. The HTML file is the report."
            return out
        with ThreadPoolExecutor(max_workers=len(pending)) as pool:
            futs = {pool.submit(chrome_pdf, html_path, pdf_path, chrome): (kind, pdf_path) for kind, html_path, pdf_path in pending}
            for fut in as_completed(futs):
                kind, pdf_path = futs[fut]
                try:
                    fut.result()
                    out[kind]["pdf"] = str(pdf_path)
                except Exception as ex:  # HTML still useful
                    out[kind]["error"] = repr(ex)
    return out


def export(acc: dict, folder: Path, *, skip_pdf: bool = False, only: str | None = None, consolidation_suffix: str | None = None, consolidation_kind: str = "consolidation") -> dict:
    docs: list[tuple[dict, str]] = []
    if only in (None, "account"):
        docs.append((acc, "account"))
    if only in (None, "consolidation") and acc.get("consolidation") and not (acc["consolidation"] or {}).get("error"):
        docs.append((acc, consolidation_kind))
    del consolidation_suffix
    return export_documents(docs, folder, skip_pdf=skip_pdf)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--account-json", required=True)
    ap.add_argument("--out-dir", default=None, help="default: folder of the account JSON")
    ap.add_argument("--skip-pdf", action="store_true", help="HTML only")
    ap.add_argument("--only", choices=("account", "consolidation"), default=None)
    args = ap.parse_args()
    src = Path(args.account_json)
    acc = json.loads(src.read_text())
    res = export(acc, Path(args.out_dir) if args.out_dir else src.parent, skip_pdf=args.skip_pdf, only=args.only)
    acc.setdefault("exports", {}).update(res)
    src.write_text(json.dumps(acc, indent=2))
    _seal_file(src)
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
