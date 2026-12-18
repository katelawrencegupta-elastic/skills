#!/usr/bin/env python3
"""Diagnostic Serverless consolidation.

Reuses the account-summary fetch, then prices Observability and Security from
diagnostic bundles. Search disk is the local store. The K360 stored-GB backup
is a separate document.

  python run_consolidation.py --org "Acme Corp" --reuse serverless_analyzer/diag_artifacts/<key>/<key>_org_report.json
  python run_consolidation.py --org "Acme Corp" --diags-dir serverless_analyzer/diag_artifacts/<org_id>_diags_<date>

The quote window is the last 90 billed days (--lookback-days, maximum 365). The account fetch stays a year.
ECH dollars are the K360 billing cost field for that window, as a month. One consolidation PDF is
written at the average index retention, rounded up to a whole month.

Run from the project root that holds `.env` (KIBANA_URL, ELASTIC_API_KEY, FOUND_ADMIN_API_KEY).
The account summary stays on run_account_analysis.py --skip-diags --skip-sizing.
"""
from __future__ import annotations

import contextlib
import copy
import datetime as dt
import functools
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from skill_paths import artifacts_root, find_skill, scripts_dir  # noqa: E402

_account_root = find_skill("k360-account-analysis", HERE)
K360_SCRIPTS = scripts_dir(_account_root)
sys.path.insert(0, str(K360_SCRIPTS))

from consolidation import apply_quote_lookback, build_consolidation as _build_consolidation  # noqa: E402
from diag_inputs import ESTIMATE_MONTHS, written_month  # noqa: E402
from privacy import seal_text  # noqa: E402
from render_pdf import export_documents, support_uplift_drivers  # noqa: E402
from report_md import render  # noqa: E402
from run_account_analysis import (  # noqa: E402
    _est,
    _run as _run_command,
    _sheets_py,
    agent_brief,
    finish_account,
    parse_args,
    prepare_account,
)


from constants import DIAGNOSTIC_STALE_DAYS, EXCLUDED_FROM_ESTIMATE, PER_DEPLOYMENT_TELEMETRY_BUDGET_S, QUOTE_TELEMETRY_ATTEMPTS, QUOTE_TELEMETRY_BUDGET_S, QUOTE_TELEMETRY_GRACE_S, TEMPLATE_MISMATCH_EXIT  # noqa: E402


class StageTimer:
    """Wall-clock time for each stage of a run, in the order the stages started.

    Stages nest: a row carries its `depth`, so a stage that contains others (the diagnostic quote) shows its own
    total and its parts. Rows go to stderr as they finish, to the run manifest as `timings`, and to a table at the
    end of the run. Timing changes nothing the quote reads.
    """

    def __init__(self) -> None:
        self.rows: list[dict] = []
        self._depth = 0

    def reset(self) -> None:
        self.rows.clear()
        self._depth = 0

    @contextlib.contextmanager
    def measure(self, name: str):
        row = {"stage": name, "depth": self._depth, "sec": None}
        self.rows.append(row)
        self._depth += 1
        began = time.monotonic()
        try:
            yield
        finally:
            self._depth -= 1
            row["sec"] = round(time.monotonic() - began, 1)
            print(f"TIME: {'  ' * row['depth']}{name} {row['sec']:.1f}s", file=sys.stderr, flush=True)

    def table(self, elapsed: float | None = None) -> list[str]:
        """The stages as lines, plus the time no stage accounts for."""
        lines = [f"  {'  ' * r['depth']}{r['stage']:<{max(8, 46 - 2 * r['depth'])}} {float(r['sec'] or 0):>8.1f}s" for r in self.rows]
        if elapsed is not None:
            top = sum(float(r["sec"] or 0) for r in self.rows if r["depth"] == 0)
            lines.append(f"  {'top-level stages':<46} {top:>8.1f}s")
            lines.append(f"  {'not in any stage':<46} {max(0.0, elapsed - top):>8.1f}s")
        return lines


TIMER = StageTimer()


def timed_stage_decorator(name: str):
    return lambda fn: timed(name, fn)


def timed(name: str, fn):
    """`fn` wrapped so each call is one timed stage called `name`."""
    @functools.wraps(fn)
    def run(*args, **kwargs):
        with TIMER.measure(name):
            return fn(*args, **kwargs)
    return run


def build_consolidation(acc: dict, infra: dict | None) -> dict:
    """`consolidation.build_consolidation`, timed. A run builds it more than once, and each build is its own row."""
    with TIMER.measure("build_consolidation"):
        return _build_consolidation(acc, infra)


def _stage_label(cmd: list[str]) -> str:
    """A readable name for a subprocess step: the script and the mode flags that say which pass it is."""
    script = Path(str(cmd[1])).name if len(cmd) > 1 else "step"
    modes = [c for c in cmd if c in ("--projects", "--deployment-plan", "--dedupe")]
    return " ".join([script, *modes])


def _run(cmd: list[str]) -> None:
    """Run one step. A template mismatch stops the whole run instead of quoting without it."""
    try:
        with TIMER.measure(_stage_label(cmd)):
            _run_command(cmd)
    except subprocess.CalledProcessError as exc:
        if exc.returncode == TEMPLATE_MISMATCH_EXIT:
            raise SystemExit(
                "ERROR: an estimator copy does not match the layout this skill writes (see the message above). "
                "The run stopped before a quote was written."
            ) from exc
        raise


def fetch_with_budget(fetch, budget_s: float = QUOTE_TELEMETRY_BUDGET_S, attempts: int = QUOTE_TELEMETRY_ATTEMPTS):
    """Run `fetch` on a worker thread, give each attempt `budget_s`, and retry a timeout or failure.

    The quote-window telemetry fetch is many Elasticsearch calls in sequence. One slow call used
    to spend the whole budget and lose Search's price with no second try. A timed-out attempt's
    thread is abandoned (it is a daemon), so a retry starts a fresh one. Raises the last error.
    """
    import threading

    last: BaseException | None = None
    for attempt in range(1, max(1, int(attempts)) + 1):
        box: dict = {}

        def _run() -> None:
            try:
                box["value"] = fetch()
            except BaseException as exc:  # noqa: BLE001 - carried to the caller
                box["error"] = exc

        worker = threading.Thread(target=_run, daemon=True)
        print(f"NOTE: telemetry fetch attempt {attempt} of {attempts} started (limit {int(budget_s)}s)", file=sys.stderr, flush=True)
        began = time.monotonic()
        worker.start()
        worker.join(budget_s)
        print(f"NOTE: telemetry fetch attempt {attempt} ended after {time.monotonic() - began:.0f}s "
              f"({'still running, abandoned' if worker.is_alive() else 'failed' if 'error' in box else 'ok'})",
              file=sys.stderr, flush=True)
        if worker.is_alive():
            last = TimeoutError(f"quote-window telemetry fetch exceeded {int(budget_s)}s (attempt {attempt} of {attempts})")
        elif "error" in box:
            last = box["error"]
        else:
            return box["value"]
        print(f"NOTE: {last}", file=sys.stderr)
    raise last if last is not None else RuntimeError("quote-window telemetry fetch did not run")


class telemetry_lock:
    """One telemetry fetch at a time across runs on this machine.

    Parallel runs hit the same Elasticsearch cluster and each pushed the others past the
    time limit. The lock makes a second run wait its turn instead of failing.
    """

    def __init__(self, path: Path):
        self.path = Path(path)
        self.fh = None

    def __enter__(self):
        try:
            import fcntl

            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.fh = open(self.path, "a+")
            try:
                fcntl.flock(self.fh, fcntl.LOCK_EX)
            except OSError:
                self.fh.close()
                self.fh = None
        except (ImportError, OSError):
            self.fh = None
        return self

    def __exit__(self, *exc):
        if self.fh:
            try:
                import fcntl

                fcntl.flock(self.fh, fcntl.LOCK_UN)
            finally:
                self.fh.close()
        return False


@timed_stage_decorator("search: proxy-log reads")
def fetch_proxy_workloads(read, *, lock_path: Path, budget_s: float = QUOTE_TELEMETRY_BUDGET_S,
                          grace_s: float = QUOTE_TELEMETRY_GRACE_S, attempts: int = QUOTE_TELEMETRY_ATTEMPTS):
    """Read the Search workload from the proxy logs: one run at a time on this machine, inside a time budget.

    `read(deadline)` takes a `time.monotonic()` instant. The deadline is what stops the reads: past it no
    call is made, so a region still unread comes back in `errors` and the regions read before it are kept.
    `fetch_with_budget` is the backstop for a call that hangs past its own socket timeout, so its limit is
    the deadline plus `grace_s`. The deadline starts when the lock is held, not while this run waits for it.
    """
    def attempt() -> dict:
        return read(time.monotonic() + budget_s)

    waited = time.monotonic()
    with telemetry_lock(lock_path):
        print(f"NOTE: telemetry lock acquired after waiting {time.monotonic() - waited:.0f}s", file=sys.stderr, flush=True)
        return fetch_with_budget(attempt, budget_s=budget_s + grace_s, attempts=attempts)


def note_limit(acc_or_sz: dict, code: str, detail: str, severity: str = "high") -> None:
    """Record a degraded step on the quote, not only on stderr.

    A warning that changes what the quote contains has to reach the artifact: the
    brief's `limits`, the chat bullets and the PDF all read
    `sizing.diagnostics.estimation_limits`. A message that only went to stderr is
    invisible to anyone reading the run afterwards, which is how a sizing step
    that never ran can look like a finished quote.
    """
    sz = acc_or_sz.get("sizing") if isinstance(acc_or_sz.get("sizing"), dict) else acc_or_sz
    limits = sz.setdefault("diagnostics", {}).setdefault("estimation_limits", [])
    for row in limits:
        if isinstance(row, dict) and row.get("code") == code:
            # One entry per code, because readers key on it. A second cause for the same code (another
            # organization's failed pull, another region) is kept in the detail instead of being dropped.
            if detail and detail not in str(row.get("detail") or ""):
                row["detail"] = f"{row.get('detail')} | {detail}" if row.get("detail") else detail
            rank = {"low": 0, "medium": 1, "high": 2}
            if rank.get(severity, 2) > rank.get(str(row.get("severity")), 2):
                row["severity"] = severity
            return
    limits.append({"code": code, "detail": detail, "severity": severity})


def warn(acc_or_sz: dict | None, code: str, detail: str, severity: str = "high") -> None:
    """Print a degradation to stderr and record it on the quote."""
    print(f"WARN: {detail}", file=sys.stderr)
    if acc_or_sz is not None:
        note_limit(acc_or_sz, code, detail, severity)


def _retention_label(diagnostic: bool, retention_months: int | None, retention_days: int | None, *, index_average: bool = False) -> str:
    if not diagnostic:
        return "assumed month"
    if retention_months is None:
        return "not ascertained, no month written"
    if index_average:
        unit = "month" if int(retention_months) == 1 else "months"
        return f"index average rounded up to {int(retention_months)} {unit}"
    if retention_days and int(retention_months) != 12:
        return f"{int(retention_days)} days ({int(retention_months)} months)"
    return "one year (12 months)"


def method_stamp(lookback_days: int, *, diagnostic: bool = True, retention_months: int | None = 12, retention_days: int | None = None, index_average: bool = False, search_per_deployment: bool = False) -> dict:
    """Which code and which rules produced this run.

    Two runs of one customer can only be compared when they carry the same stamp.
    `commit` is the checkout the scripts ran from. `uncommitted_changes` is true
    when that checkout held a change that could alter what the scripts do: a
    modification to a tracked file, or an untracked `.py` under a skill's
    `scripts/`, which an import can pick up. An untracked file that cannot change
    behaviour — a review note, a scratch document — is listed in
    `untracked_ignored` instead of blocking the run. Both are None when the
    scripts are not in a git checkout.
    """
    root = HERE.parent.parent

    def git(*argv: str) -> str | None:
        try:
            out = subprocess.run(["git", "-C", str(root), *argv], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return out.stdout.strip() if out.returncode == 0 else None

    tracked = git("status", "--porcelain", "--untracked-files=no", "--", ".")
    everything = git("status", "--porcelain", "--untracked-files=all", "--", ".")
    untracked = [
        line[3:].strip() for line in (everything or "").splitlines()
        if line.startswith("?? ")
    ]
    importable = sorted(name for name in untracked if name.endswith(".py") and "/scripts/" in f"/{name}")
    ignored = sorted(name for name in untracked if name not in importable)
    dirty = None if tracked is None else bool(tracked) or bool(importable)
    return {
        "commit": git("rev-parse", "--short", "HEAD") or None,
        "uncommitted_changes": dirty,
        "untracked_importable": importable,
        "untracked_ignored": ignored,
        "ingest_basis": "metered diagnostic bulk" if diagnostic else "K360 stored GB ÷ assumed retention",
        "ech_dollars": "k360_cost",
        # Two quotes are comparable only when this matches: one reads each deployment's own Search traffic, the other
        # divides its region's by store share.
        "search_traffic": "measured per deployment" if search_per_deployment else "region, split by store share",
        "quote_window_days": int(lookback_days),
        "retention": _retention_label(diagnostic, retention_months, retention_days, index_average=index_average),
        "integrity_pass": "every check",
    }


def preflight(args, *, network: bool = True) -> list[dict]:
    """Check everything a run needs, before it downloads anything.

    Each of these used to surface one at a time, mid-run, as a stderr line after
    minutes of work: a missing Sheets venv only showed up once there was a quote
    to fill, and a missing es3 interpreter only when a Search region came to be
    priced. Rows are `{check, ok, detail}`; `ok` None is "could not tell".
    """
    rows: list[dict] = []

    def row(check: str, ok: bool | None, detail: str) -> None:
        rows.append({"check": check, "ok": ok, "detail": detail})

    stamp = method_stamp(int(getattr(args, "lookback_days", 90) or 90))
    dirty = stamp.get("uncommitted_changes")
    if dirty is None:
        row("git checkout", None, "not a git checkout, so the tree cannot be proven clean")
    elif dirty:
        extra = stamp.get("untracked_importable") or []
        row("git checkout", False, "uncommitted changes" + (f", including untracked scripts: {', '.join(extra)}" if extra else ""))
    else:
        ignored = stamp.get("untracked_ignored") or []
        note = f" ({len(ignored)} untracked file(s) that cannot change behaviour)" if ignored else ""
        row("git checkout", True, f"clean at {stamp.get('commit')}{note}")

    env_path = Path(getattr(args, "env", ".env") or ".env")
    env: dict[str, str] = {}
    if not env_path.is_file():
        row(".env", False, f"not found at {env_path.resolve()}")
    else:
        try:
            from fetch_org import load_env
            env = load_env(env_path)
        except Exception as exc:  # noqa: BLE001
            row(".env", False, f"could not be read ({exc!r})")
        else:
            missing = [
                name for name, alts in (
                    ("KIBANA_URL", ("KIBANA_URL", "ELASTIC_KIBANA_URL")),
                    ("ELASTIC_API_KEY", ("ELASTIC_API_KEY", "ES_API_KEY")),
                    ("FOUND_ADMIN_API_KEY", ("FOUND_ADMIN_API_KEY",)),
                ) if not any(env.get(alt) for alt in alts)
            ]
            row(".env", not missing, f"missing {', '.join(missing)}" if missing else f"{env_path} has the keys a run needs")
            # Search is quoted from the service proxy request logs, so a run with Search needs them too.
            absent = [name for name in ("PROXY_LOGS_URL", "PROXY_LOGS_API_KEY") if not (env.get(name) or os.environ.get(name))]
            # Only an account with Search needs them, and the preflight cannot see that, so this warns (None), not fails.
            row("Proxy logs", None if absent else True, f"missing {', '.join(absent)} in .env and the environment: Search is left unquoted without them" if absent else "PROXY_LOGS_URL and PROXY_LOGS_API_KEY are set")

    py = _sheets_py()
    row("Sheets venv", py.is_file(), str(py) if py.is_file() else f"missing at {py} — no estimator copy can be filled (references/setup.md)")

    # Search is priced on the Search estimator sheet. The es3 notebook is needed only for --search-notebook.
    if getattr(args, "search_notebook", False):
        from consolidation_regional import es3_estimator_missing, es3_estimator_python
        gone = es3_estimator_missing()
        row("es3 estimator", gone is None, es3_estimator_python() if gone is None else f"missing at {gone} — --search-notebook cannot price Search")

    reuse = getattr(args, "reuse", None)
    if reuse:
        path = Path(reuse)
        if not path.is_file():
            row("org report", False, f"--reuse not found: {path}")
        else:
            try:
                report = json.loads(path.read_text())
                # An account JSON keeps the series at ecu.daily_totals. A raw fetch_org.py report
                # (the file --reuse takes) keeps it as chart.days at day grain.
                daily = (report.get("ecu") or {}).get("daily_totals")
                if not daily and (report.get("chart") or {}).get("grain") == "day":
                    daily = (report.get("chart") or {}).get("days")
            except Exception as exc:  # noqa: BLE001
                row("org report", False, f"could not be read ({exc!r})")
            else:
                row("org report", bool(daily), f"{len(daily)} daily billing days" if daily else "no daily billing series: fetched at week grain, so there is no quote window")

    from serverless_regions import SERVERLESS_REGIONS_READ, region_table_age_days, region_table_is_stale
    age = region_table_age_days()
    if age is None:
        row("region table", None, "the date it was read could not be parsed")
    elif region_table_is_stale():
        row("region table", False, f"Serverless regions read {SERVERLESS_REGIONS_READ}, {age} days ago: refresh serverless_regions.py if the page added regions")
    else:
        row("region table", True, f"Serverless regions read {SERVERLESS_REGIONS_READ}, {age} days ago")

    if network:
        from serverless_regions import check_against_page
        status, detail = check_against_page()
        row("region page", {"match": True, "changed": False}.get(status), detail)

    if network and env and not getattr(args, "skip_vpn_check", False):
        try:
            from urllib.parse import urlsplit
            from admin_diags import admin_base
            from vpn_check import aviatrix_status
            host = urlsplit(admin_base(env)).hostname or "admin.found.no"
            up, detail = aviatrix_status(host)
            row("admin access", bool(up), detail or host)
        except Exception as exc:  # noqa: BLE001
            row("admin access", None, f"could not be checked ({exc!r})")
    return rows


def print_preflight(rows: list[dict]) -> bool:
    """Print the table. True when nothing failed."""
    mark = {True: "ok  ", False: "FAIL", None: "?   "}
    width = max((len(r["check"]) for r in rows), default=10)
    for r in rows:
        print(f"  {mark[r['ok']]} {r['check']:<{width}}  {r['detail']}")
    failed = [r["check"] for r in rows if r["ok"] is False]
    print(f"preflight: {len(rows) - len(failed)}/{len(rows)} ok" + (f" — failed: {', '.join(failed)}" if failed else ""))
    return not failed


def run_manifest(args, acc: dict, started: float, *, preflight_rows: list[dict] | None = None) -> dict:
    """What this run was, in one file, so a finished batch can be audited.

    Reading a background run used to mean inferring from file timestamps and the
    wording of a note which code produced which artifact. This records it.
    """
    sz = acc.get("sizing") or {}
    meta = acc.get("meta") or {}
    cons = acc.get("consolidation") or {}
    integrity = cons.get("integrity") or {}
    org = meta.get("org") or {}
    redacted = {"env", "reuse", "diags_dir", "artifacts_root", "org"}
    return {
        "run_key": meta.get("run_key"),
        "started": dt.datetime.fromtimestamp(started, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "elapsed_sec": round(time.time() - started, 1),
        "command": Path(sys.argv[0]).name,
        # Paths and the customer name stay out: the flags that shape the quote do not.
        "options": {
            key: value for key, value in sorted(vars(args).items())
            if key not in redacted and not key.startswith("_") and value not in (None, False)
        },
        "organization_ids": [str(i) for i in (org.get("ids") or []) if i],
        "method": meta.get("method"),
        "draft": bool(draft_reasons_of(meta, cons)),
        "draft_reasons": draft_reasons_of(meta, cons),
        "ingest_source": sz.get("ingest_source"),
        "diagnostics_status": sz.get("diagnostics_status"),
        "preflight": preflight_rows or [],
        "limits": [
            {"code": row.get("code"), "severity": row.get("severity")}
            for row in ((sz.get("diagnostics") or {}).get("estimation_limits") or [])
            if isinstance(row, dict)
        ],
        "integrity": {
            "passed": integrity.get("passed"),
            "score": integrity.get("score"),
            "failed": [r.get("check") for r in (integrity.get("checks") or []) if r.get("passed") is False],
            "warnings": [r.get("check") for r in (integrity.get("checks") or []) if r.get("warning")],
        },
        "savings": cons.get("savings"),
        "exports": sorted((acc.get("exports") or {}).keys()),
        # Seconds per stage, in start order; `depth` 1 and up are parts of the stage above them.
        "timings": [dict(row) for row in TIMER.rows],
    }


def quote_options_from(args) -> dict:
    """The comparison flags, stored on the account so the consolidation is a pure function of it."""
    return {
        "ech_scope": getattr(args, "ech_scope", "priced") or "priced",
        "unmeasured": getattr(args, "unmeasured", "exclude") or "exclude",
        "min_priced_ecu_pct": float(getattr(args, "min_priced_ecu_pct", 90.0)),
        "keep_serverless_spend": bool(getattr(args, "keep_serverless_spend", False)),
    }


def _half_dollar(rate) -> bool:
    try:
        return rate is not None and abs(float(rate) - 0.50) < 0.0001
    except (TypeError, ValueError):
        return False


def _estimator_quote(entry: dict) -> dict:
    keep = ("title", "url", "status", "readback", "region_match", "echo_gate", "readback_rejected", "cells")
    return {k: entry[k] for k in keep if k in entry}


def _search_power_brief(block: dict | None) -> dict | None:
    if not isinstance(block, dict):
        return None
    profiles = []
    for row in block.get("profiles") or []:
        if not isinstance(row, dict):
            continue
        monthly = row.get("Total $/month")
        if monthly is None:
            monthly = row.get("monthly") if row.get("monthly") is not None else row.get("monthly_steady_state")
        profiles.append({
            "profile": row.get("Search Power Setting") or row.get("profile") or row.get("name"),
            "monthly": monthly,
        })
    if not profiles:
        return None
    out = {"profiles": profiles}
    if block.get("region_match"):
        out["region_match"] = block["region_match"]
    return out


def _integrity_brief(block: dict | None) -> dict | None:
    if not isinstance(block, dict) or not (block.get("checks") or "score" in block):
        return None
    failed = [
        {"check": row.get("check"), "detail": row.get("detail"), "score": row.get("score")}
        for row in (block.get("checks") or [])
        if row.get("passed") is False
    ]
    warnings = [
        {"check": row.get("check"), "detail": row.get("detail"), "score": row.get("score")}
        for row in (block.get("checks") or [])
        if row.get("warning")
    ]
    return {
        "score": block.get("score"),
        "passed": block.get("passed"),
        "confidence": block.get("confidence"),
        "failed": failed,
        "warnings": warnings,
    }


def _plan_brief(plan) -> list[dict]:
    rows = plan.get("bars") if isinstance(plan, dict) else plan
    out = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        out.append({"label": row.get("label") or "", "monthly": row.get("monthly"), "projects": row.get("projects")})
    return out


def _ordered_notes(cons: dict, sz: dict) -> list:
    """Estimation limits, then gate notes, then the rest. Nothing is dropped."""
    limits = ((sz.get("diagnostics") or {}).get("estimation_limits")) or []
    first = []
    for row in limits:
        if isinstance(row, dict):
            text = row.get("detail") or row.get("code")
            if text:
                first.append(str(text))
        elif row:
            first.append(str(row))
    gate_words = ("echo", "gate", "not quoted", "estimator list", "unverified")
    gate = []
    rest = []
    for note in cons.get("notes") or []:
        text = str(note)
        if any(word in text.lower() for word in gate_words):
            gate.append(note)
        else:
            rest.append(note)
    return first + gate + rest


def _region_matches(estimators: dict) -> list[dict]:
    rows = []
    for key, entry in (estimators or {}).items():
        if key == "projects" or not isinstance(entry, dict):
            continue
        if entry.get("region_match") or entry.get("readback_rejected"):
            rows.append({
                "solution": key,
                "region": entry.get("region"),
                "region_match": entry.get("region_match"),
                "readback_rejected": entry.get("readback_rejected"),
            })
    for entry in (estimators or {}).get("projects") or []:
        if isinstance(entry, dict) and entry.get("role") != "measured_retention" and (entry.get("region_match") or entry.get("readback_rejected")):
            rows.append({
                "solution": entry.get("solution"),
                "region": entry.get("region"),
                "region_match": entry.get("region_match"),
                "readback_rejected": entry.get("readback_rejected"),
            })
    return rows


# EXCLUDED_FROM_ESTIMATE (constants.py) names the charges the ECH bill carries and the serverless estimate does not
# price. Every brief carries it so a summary cannot state the number without them.


def draft_reasons_of(meta: dict | None, consolidation: dict | None) -> list[str]:
    """Why a run is a draft, in the order a reader should act on them. Empty when it is verified.

    A dirty checkout, a partial run (a failed sizing step the run went on from) and a quote that fails its own
    integrity checks are all "not verified", and the PDF and the brief say so the same way.
    """
    meta = meta or {}
    reasons = []
    if (meta.get("method") or {}).get("uncommitted_changes"):
        reasons.append("uncommitted changes")
    if meta.get("draft"):
        reasons.append("partial run")
    if meta.get("ingest_overrides"):
        reasons.append("ingest override")
    if ((consolidation or {}).get("integrity") or {}).get("passed") is False:
        reasons.append("integrity failed")
    return reasons


def consolidation_brief(acc: dict) -> dict:
    """Quote slice for the diagnostic skill. The account-summary brief stays separate."""
    m = acc.get("meta") or {}
    sz = acc.get("sizing") or {}
    cons = acc.get("consolidation") or {}
    draft_reasons = draft_reasons_of(m, cons)
    est_in = sz.get("estimators") if isinstance(sz.get("estimators"), dict) else {}
    estimators = {}
    for key, entry in est_in.items():
        if key == "projects" or not isinstance(entry, dict):
            continue
        estimators[key] = _estimator_quote(entry)
    projects = []
    for entry in est_in.get("projects") or []:
        if isinstance(entry, dict):
            projects.append(_estimator_quote(entry) | {
                "solution": entry.get("solution"),
                "region": entry.get("region"),
            })
    if projects:
        estimators["projects"] = projects
    exports = acc.get("exports") or {}
    rates = [
        {
            "name": row.get("name") or "",
            "raw_gb_day": row.get("raw_gb_day"),
            "metered_gb_day": row.get("metered_gb_day"),
            "usd_per_gb": row.get("usd_per_gb"),
            "at_half_dollar": _half_dollar(row.get("usd_per_gb")),
        }
        for row in (cons.get("metered_rates") or [])
        if isinstance(row, dict)
    ]
    out = {
        "customer": m.get("customer"),
        "run_key": m.get("run_key"),
        "date": m.get("date"),
        "ingest_source": cons.get("source") or sz.get("ingest_source") or "k360",
        "savings": {k: (cons.get("savings") or {}).get(k) for k in ("ech_basis", "ech_list_mo", "serverless_mo", "list_mo", "list_yr", "list_pct") if (cons.get("savings") or {}).get(k) is not None},
        "pricing_model": cons.get("pricing_model"),
        "quotes": ((cons.get("reconciliation") or {}).get("quotes")) or [],
        "fleet": ((cons.get("sensitivity") or {}).get("fleet")) or [],
        "contract_rate": cons.get("contract_rate"),
        "ech_scope": cons.get("ech_scope"),
        "ml_eis_carryover": cons.get("ml_eis_carryover"),
        "region_support": cons.get("region_support"),
        "ech_recent_months": cons.get("ech_recent_months"),
        "ech_recent_months_priced": _priced_months_brief(cons.get("ech_recent_months_priced")),
        "estimate_months": cons.get("estimate_months"),
        "draft": bool(draft_reasons),
        "draft_reasons": draft_reasons,
        "notes": _ordered_notes(cons, sz),
        "limits": list(((sz.get("diagnostics") or {}).get("estimation_limits")) or []),
        "region_matches": _region_matches(est_in),
        "per_cluster_plan": cons.get("per_cluster_plan"),
        "diagnostics_coverage": sz.get("diagnostics") if (cons.get("source") == "diagnostics" or sz.get("ingest_source") == "diagnostics") else None,
        "excluded_deployments": m.get("excluded_deployments"),
        "method": m.get("method"),
        "deployment_plan": _plan_brief(cons.get("deployment_plan")),
        "metered_rates": rates,
        "estimators": estimators,
        "links": {
            "folder": sz.get("folder"),
            "drive": (sz.get("drive_folder") or {}).get("url"),
            "pdfs": {
                k: {field: v.get(field) for field in ("pdf", "html", "drive_url") if v.get(field)}
                for k, v in exports.items() if isinstance(v, dict)
            },
        },
    }
    org_ids = [str(i) for i in ((m.get("org") or {}).get("ids") or []) if i]
    if org_ids:
        out["organization_id"] = (m.get("org") or {}).get("id")
        out["organization_ids"] = org_ids
    out["support_tier"] = sz.get("support_tier")
    out["support_tier_source"] = "--support" if sz.get("support_tier_set") else (sz.get("support_tier_source") or "default")
    out["ech_plan"] = sz.get("ech_plan")
    out["support_uplift"] = support_uplift_drivers(((cons.get("cost_by_deployment") or {}).get("rows")) or [], sz.get("support_tier"), sz.get("ech_plan"))
    out["search_allocation"] = cons.get("search_allocation")
    out["excluded_from_estimate"] = list(EXCLUDED_FROM_ESTIMATE)
    power = _search_power_brief(cons.get("search_power"))
    if power:
        out["search_power"] = power
    integrity = _integrity_brief(cons.get("integrity"))
    if integrity:
        out["integrity"] = integrity
    return out


def _priced_months_brief(block) -> dict | None:
    """The page-1 comparison when deployment billing is unavailable."""
    if not isinstance(block, dict):
        return None
    return {
        "months": block.get("months") or [],
        "average": block.get("average"),
        "comparison": block.get("comparison"),
        "comparison_basis": block.get("comparison_basis"),
        "stable": block.get("stable"),
        "unpriced": block.get("unpriced") or [],
        "unvalidated": block.get("unvalidated") or {},
        "stays_on_ech_names": block.get("stays_on_ech_names") or [],
    }


def chat_lines(brief: dict) -> list[str]:
    """At most six lines: the headline, why confidence is held back, failed checks, limits, links.

    The links are the one line the reader cannot reconstruct, so they are kept and
    the limits give up their place first. The confidence line replaces the generic
    warning list, because every warning check is a weighted confidence driver and
    the drivers are already in the order worth acting on.
    """
    savings = brief.get("savings") or {}
    monthly = savings.get("serverless_mo")
    integrity = brief.get("integrity") or {}
    failed = [
        str(row.get("check"))
        for row in (integrity.get("failed") or [])
        if isinstance(row, dict) and row.get("check")
    ]
    draft = bool(brief.get("draft") or ((brief.get("method") or {}).get("uncommitted_changes")))
    conf = integrity.get("confidence") or {}
    band = conf.get("band")

    head: list[str] = []
    # "Verified" has to be shown, not assumed. A missing integrity block, or one that scored no check, has
    # `passed` None, and a $0 monthly is no quote, so neither may print a price as if it were verified.
    has_price = monthly is not None and float(monthly) > 0
    if not has_price or integrity.get("passed") is not True or failed or draft:
        head.append("not verified")
    elif band:
        head.append(f"Serverless ${float(monthly):,.0f}/mo · confidence {band} ({conf.get('score')})")
    else:
        head.append(f"Serverless ${float(monthly):,.0f}/mo")

    share = (brief.get("ech_scope") or {}).get("compared_share_pct")
    if share is not None and float(share) < 99.5:
        head[0] += f" · compared on {float(share):.0f}% of the ECH bill"

    drivers = [row for row in (conf.get("drivers") or []) if isinstance(row, dict)]
    warnings = [
        str(row.get("check"))
        for row in (integrity.get("warnings") or [])
        if isinstance(row, dict) and row.get("check")
    ]
    if band and band != "High" and drivers:
        named = [str(row.get("check")) for row in drivers[:2]]
        more = len(drivers) - len(named)
        tail = f", and {more} more" if more > 0 else ""
        head.append(f"Confidence {band} mainly on: {', '.join(named)}{tail}. The quote is still produced.")
    elif warnings:
        head.append("Warning: " + ", ".join(warnings) + ". The quote is still produced.")
    if failed:
        head.append("Failed checks: " + ", ".join(failed))

    uplift = brief.get("support_uplift")
    if isinstance(uplift, dict) and uplift.get("drivers"):
        n = len(uplift["drivers"])
        head.append(
            f"Support: {uplift.get('tier')} at {int(round(float(uplift.get('pct') or 0) * 100))}% is ${float(uplift.get('uplift_mo') or 0):,.0f}/mo "
            f"of the ${float(uplift.get('gap_mo') or 0):,.0f}/mo that {n} deployment{'s' if n != 1 else ''} cost above ECH ({brief.get('support_tier_source')})."
            + (
                f" The account is on {uplift['ech_plan']} on ECH, so the step up to Enterprise is ${float(uplift.get('step_up_mo') or 0):,.0f}/mo of it."
                if uplift.get("ech_plan") and uplift.get("step_up_mo") else ""
            )
        )

    links = brief.get("links") or {}
    shown = [links.get("drive")] if links.get("drive") else []
    # The consolidation PDF is the deliverable. The account PDF and the appendix are not linked here.
    cons_pdf = (links.get("pdfs") or {}).get("consolidation")
    if isinstance(cons_pdf, dict) and (cons_pdf.get("drive_url") or cons_pdf.get("pdf")):
        shown.append(cons_pdf.get("drive_url") or cons_pdf.get("pdf"))
    tail_lines = ["Links: " + " ".join(shown)] if shown else []

    limits = [row for row in (brief.get("limits") or []) if isinstance(row, dict)]
    rank = {"high": 0, "medium": 1, "low": 2}
    limits.sort(key=lambda row: rank.get(str(row.get("severity") or "low"), 3))
    # The contract is the top three limits by severity, and no more than six bullets in all.
    room = min(3, max(0, 6 - len(head) - len(tail_lines)))
    middle = [str(row.get("detail") or row.get("code") or "limit") for row in limits[:room]]
    return (head + middle + tail_lines)[:6]


def _with_appendix(docs: list[tuple[dict, str]]) -> list[tuple[dict, str]]:
    """One appendix document, from the full-retention bulk quote, in the run folder."""
    source = next((doc for doc, kind in docs if kind == "consolidation"), None)
    if source is None:
        return docs
    return docs + [(source, "appendix")]


def quote_pdf_jobs(account: dict, diagnostic: dict | None, extras: list[tuple[dict | None, str]]) -> list[tuple[dict, str]]:
    """Account PDF plus each consolidation scenario that finished. One pool prints them."""
    diag_cons = (diagnostic or {}).get("consolidation") or {}
    if diagnostic is None or not diag_cons or diag_cons.get("error"):
        docs = [(account, "account")]
        cons = account.get("consolidation") or {}
        if cons and not cons.get("error"):
            docs.append((account, "consolidation"))
        return _with_appendix(docs)
    docs: list[tuple[dict, str]] = [(account, "account"), (diagnostic, "consolidation")]
    for doc, kind in extras:
        cons = (doc or {}).get("consolidation") or {}
        if doc is not None and cons and not cons.get("error"):
            docs.append((doc, kind))
    return _with_appendix(docs)


def _quote_block(acc: dict) -> dict:
    cons = acc.get("consolidation") or {}
    return {
        "source": cons.get("source") or "k360",
        "savings": {k: (cons.get("savings") or {}).get(k) for k in ("ech_basis", "ech_list_mo", "serverless_mo", "list_mo", "list_yr", "list_pct") if (cons.get("savings") or {}).get(k) is not None},
        "quotes": ((cons.get("reconciliation") or {}).get("quotes")) or [],
        "notes": (cons.get("notes") or [])[:4],
        "contract_rate": cons.get("contract_rate"),
        "coverage": (acc.get("sizing") or {}).get("diagnostics") or None,
    }


def _apply_diagnostic_report_view(acc: dict, diag_acc: dict) -> None:
    """Overlay diagnostic sizing fields in the report artifact without replacing billing/workload data."""
    for key in ("storage", "solutions"):
        if isinstance(diag_acc.get(key), dict):
            acc[key] = diag_acc[key]
    source_map = (diag_acc.get("sizing") or {}).get("source_precedence")
    if source_map:
        acc.setdefault("sizing", {})["source_precedence"] = source_map


def _money_note(diag_mo, k360_mo) -> str:
    return (
        f"Discrepancy: diagnostic bulk prices serverless at ${float(diag_mo):,.0f}/mo. "
        f"The K360 backup, stored GB ÷ assumed retention, prices it at ${float(k360_mo):,.0f}/mo. "
        "K360 does not provide a raw ingest total, so those two figures are not interchangeable."
    )


def _written_months(diag: dict, args) -> int | None:
    """The month written to the Observability and Security sheets, or None when none could be ascertained.

    `retention_month_basis` `unascertained` means no index had a retention age and no delete age was
    measured. No default month stands in for that.
    """
    # `args.estimate_months` is the K360 backup's own month and never stands in for the diagnostic quote's.
    return written_month(diag.get("meta"))


def apply_ingest_overrides(rows: list[dict], overrides: dict[str, float]) -> list[dict]:
    """Replace the measured bulk GB/day of the named deployments. Returns what changed, for the limit.

    The bundle's mix (logs, metrics, traces) is scaled to the new total so the Observability sheet keeps its
    split. A bundle with no mix is written as logs. The restart, short-window and fallback flags describe the
    measured rate, so they are zeroed on an overridden row rather than left beside a figure they do not explain.
    A name that matches no bundle stops the run and lists the names that do.
    """
    wanted = {name.strip().lower(): (name, gb_day) for name, gb_day in overrides.items()}
    if len(wanted) != len(overrides):
        raise SystemExit("ERROR: --ingest-override names the same deployment more than once (names match without regard to case).")
    by_name: dict[str, list[dict]] = {}
    for row in rows:
        by_name.setdefault(str(row.get("name") or "").lower(), []).append(row)
    missing = [orig for low, (orig, _gb) in wanted.items() if low not in by_name]
    if missing:
        known = ", ".join(sorted({str(r.get("name")) for r in rows if r.get("name")}))
        raise SystemExit(f"ERROR: --ingest-override names no bundle: {', '.join(missing)}. Bundles: {known}")
    shared = [orig for low, (orig, _gb) in wanted.items() if len({str(r.get("id") or id(r)).lower() for r in by_name[low]}) > 1]
    if shared:
        raise SystemExit(f"ERROR: --ingest-override {', '.join(shared)} names more than one bundle, and each would take the full GB/day. Name a deployment with one bundle.")
    changed: list[dict] = []
    for low, (orig, gb_day) in wanted.items():
        for row in by_name[low]:
            measured = float(row.get("bulk_gb_day") or 0)
            mix = row.get("bulk_mix") if isinstance(row.get("bulk_mix"), dict) else {}
            total = sum(float(v or 0) for v in mix.values())
            if total > 0:
                row["bulk_mix"] = {kind: round(float(v or 0) * gb_day / total, 3) for kind, v in mix.items()}
            else:
                row["bulk_mix"] = {"logs": round(gb_day, 3), "k8s_logs": 0.0, "metrics": 0.0, "traces": 0.0}
            row["bulk_gb_day"] = round(gb_day, 3)
            for flag in ("bulk_restart_gb_day", "bulk_short_window_gb_day", "bulk_fallback_gb_day"):
                if flag in row:
                    row[flag] = 0.0
            row["ingest_override_gb_day"] = round(gb_day, 3)
            changed.append({"name": row.get("name"), "measured_gb_day": round(measured, 3), "override_gb_day": round(gb_day, 3)})
    return changed


def _diagnostics_document(acc: dict, infra: dict, folder: Path, env: dict, args) -> dict | None:
    """Default consolidation: measured ingest and retention from admin-console diagnostics."""
    sz = acc.setdefault("sizing", {})
    if not sz.get("triggered") or args.skip_diags:
        if args.skip_diags:
            sz["diagnostics_status"] = "skipped via --skip-diags"
        return None
    from admin_diags import parse_diagnostics, pull_diagnostics
    from diag_account import apply_diagnostics

    org_meta = (acc.get("meta") or {}).get("org") or {}
    org_id = org_meta.get("id")
    org_ids = [str(i) for i in (org_meta.get("ids") or []) if i]
    if org_id and str(org_id) not in org_ids:
        org_ids.insert(0, str(org_id))
    if not org_ids and org_id:
        org_ids = [str(org_id)]
    when = (acc.get("meta") or {}).get("date")
    download_failed: list[dict] = []
    # apply_diagnostics rebuilds sizing.diagnostics from the bundles, so a limit recorded
    # before that call is discarded. Stage these and replay them onto the diagnostic account.
    pending: list[dict] = []

    def stage(code: str, detail: str, severity: str = "high") -> None:
        print(f"WARN: {detail}", file=sys.stderr)
        pending.append({"code": code, "detail": detail, "severity": severity})

    relaxed = ((((acc.get("ecu") or {}).get("daily_deployment_costs") or {}).get("status") or {}).get("reconciliation_relaxed"))
    if relaxed:
        stage(
            "billing_reconciliation_outside_window",
            f"daily deployment billing mismatched org billing on {relaxed['mismatch_days_total']} day(s), "
            f"{relaxed['mismatch_days_in_window']} of them inside the {relaxed['window_days']}-day quote window. "
            f"That is {relaxed['mismatch_days_in_window'] / relaxed['window_days']:.1%} of the window, under the 5% tolerance, "
            "so the ECH comparison was kept. The unattributed billing on those days is not in the comparison.",
            "medium",
        )

    if args.diags_dir:
        out_dir = Path(args.diags_dir)
        if not out_dir.is_dir():
            print(f"WARN: --diags-dir not found: {out_dir}", file=sys.stderr)
            sz["diagnostics_status"] = f"--diags-dir not found: {out_dir}"
            return None
    else:
        if not org_ids:
            print("WARN: no organization id — diagnostic consolidation unavailable", file=sys.stderr)
            sz["diagnostics_status"] = "no organization id"
            return None
        label = "+".join(org_ids) if len(org_ids) > 1 else org_ids[0]
        out_dir = folder.parent / f"{label}_diags_{when}"
        pull = True
        if not args.skip_vpn_check:
            from urllib.parse import urlsplit
            from admin_diags import admin_base
            from vpn_check import aviatrix_status
            try:
                host = urlsplit(admin_base(env)).hostname or "admin.found.no"
                vpn_up, vpn_detail = aviatrix_status(host)
            except (RuntimeError, ValueError) as ex:
                vpn_up, vpn_detail = False, str(ex)
            if not vpn_up:
                print(f"WARN: {vpn_detail}", file=sys.stderr)
                if not any(out_dir.glob("*.zip")):
                    sz["diagnostics_status"] = vpn_detail
                    return None
                stage(
                    "stale_diagnostic_bundles",
                    f"no fresh diagnostics could be pulled ({vpn_detail}), so the quote was measured from the "
                    f"diagnostic zips already in {out_dir}. Those bundles may predate the quote window.",
                )
                pull = False
        if pull:
            errors = []
            for oid in org_ids:
                try:
                    pulled = timed(f"diagnostics: pull {oid}", pull_diagnostics)(env, oid, out_dir, exclude_ids=set(getattr(args, "exclude_ids", None) or []))
                    download_failed.extend(
                        {"name": r.get("name"), "id": r.get("id"), "error": r.get("error"), "attempts": r.get("attempts")}
                        for r in pulled if r.get("result") == "error"
                    )
                except Exception as ex:
                    errors.append(f"{oid}: {ex!r}")
                    stage("diagnostic_pull_failed", f"diagnostic pull failed for {oid} ({ex!r}). Deployments in that organization may have no bundle.")
            if download_failed and not getattr(args, "allow_missing_diags", False):
                names = ", ".join(str(r["name"]) for r in download_failed)
                raise SystemExit(
                    f"ERROR: {len(download_failed)} diagnostic download(s) failed after retries: {names}. "
                    "Rerun to collect them, or pass --allow-missing-diags to quote without them."
                )
            if errors and not getattr(args, "allow_missing_diags", False):
                raise SystemExit(
                    f"ERROR: the diagnostic pull failed: {'; '.join(errors)}. Deployments with no bundle on disk would be "
                    "left out of the quote. Rerun, or pass --allow-missing-diags to quote what is already on disk."
                )
            if errors and not any(out_dir.glob("*.zip")):
                sz["diagnostics_status"] = "; ".join(errors)
                return None
    zips = list(out_dir.glob("*.zip"))
    if not zips:
        print("WARN: no diagnostic bundles — no diagnostic Serverless estimate will be produced", file=sys.stderr)
        sz["diagnostics_status"] = "no diagnostic bundles"
        return None
    captured = datetime.fromtimestamp(max(p.stat().st_mtime for p in zips), timezone.utc)
    # Bundles from --diags-dir, or any zips already on disk, are never compared with the billing window
    # unless the VPN branch above already said so. A bundle is a snapshot: months-old ones price an old fleet.
    now_utc = datetime.now(timezone.utc)
    ages = {p.name: (now_utc - datetime.fromtimestamp(p.stat().st_mtime, timezone.utc)).days for p in zips}
    old = {name: age for name, age in ages.items() if age > DIAGNOSTIC_STALE_DAYS}
    if old and not any(p["code"] == "stale_diagnostic_bundles" for p in pending):
        stage(
            "stale_diagnostic_bundles",
            f"{len(old)} of {len(zips)} diagnostic zips in {out_dir} were written more than {DIAGNOSTIC_STALE_DAYS} days ago "
            f"(the oldest {max(old.values())} days: {', '.join(sorted(old)[:4])}), so the quote measures those deployments as they "
            "were then, against a current billing window. A copied or re-downloaded zip carries a newer date than its capture.",
        )
    try:
        rows = timed("diagnostics: parse bundles", parse_diagnostics)(out_dir, captured=captured, exclude_ids=set(getattr(args, "exclude_ids", None) or []))
    except Exception as ex:
        print(f"WARN: diagnostic parse failed ({ex!r})", file=sys.stderr)
        sz["diagnostics_status"] = f"diagnostic parse failed ({ex!r})"
        return None
    if not rows:
        sz["diagnostics_status"] = "no diagnostic rows"
        return None
    read_ids = {str(r.get("id") or "").lower() for r in rows}
    excluded_ids = {str(i).lower() for i in (getattr(args, "exclude_ids", None) or [])}
    unreadable = sorted(
        p.name for p in zips
        if p.stem.split("__")[-1].lower() not in read_ids | excluded_ids
    )
    if unreadable:
        stage(
            "diagnostic_bundle_unreadable",
            f"{len(unreadable)} diagnostic zip(s) could not be read and are not in the quote: {', '.join(unreadable[:6])}. "
            "Their deployments are counted as having no bundle. Capture them again.",
        )
    overridden = apply_ingest_overrides(rows, getattr(args, "ingest_overrides", None) or {})
    if overridden:
        stage(
            "ingest_override",
            "bulk ingest was set by hand, not measured, for " + "; ".join(
                f"{r['name']} {r['measured_gb_day']:g} -> {r['override_gb_day']:g} GB/day" for r in overridden
            ) + ". This quote is a sensitivity case.",
        )
    admin_names = None
    try:
        from admin_diags import admin_base, list_deployments
        base = admin_base(env)
        key = env.get("FOUND_ADMIN_API_KEY")
        names: set[str] = set()
        for oid in org_ids:
            names.update(str(x.get("name")) for x in timed("diagnostics: admin deployment list", list_deployments)(base, key, oid) if x.get("name"))
        admin_names = names or None
    except Exception as ex:
        stage(
            "admin_list_unavailable",
            f"the admin deployment list could not be read ({ex!r}), so a billed deployment with no bundle is "
            "counted as missing a diagnostic rather than decommissioned. Bundle coverage and priced share are "
            "understated by any deployment that no longer exists.",
        )
    options = quote_options_from(args)
    diag = timed("diagnostics: join bundles to billing", apply_diagnostics)(
        acc, rows, admin_names,
        unmeasured=options["unmeasured"],
    )
    missing = (diag["sizing"].get("diagnostics") or {}).get("fallback_names") or []
    if options["unmeasured"] == "fail" and missing:
        raise SystemExit(
            f"ERROR: {len(missing)} active deployment(s) have no diagnostic bundle: {', '.join(str(n) for n in missing)}. "
            "--unmeasured fail stops the run. Collect the diagnostic bundles or pass --unmeasured exclude."
        )
    for row in pending:
        note_limit(diag, **row)
    diag["sizing"]["quote_options"] = options
    if overridden:
        diag.setdefault("meta", {})["ingest_overrides"] = overridden
    diag.setdefault("meta", {})["method"] = method_stamp(
        args.lookback_days,
        retention_months=_written_months(diag, args),
        retention_days=(diag.get("meta") or {}).get("retention_days"),
        index_average=bool((diag.get("meta") or {}).get("retention_index_count")),
        search_per_deployment=bool(getattr(args, "search_per_deployment", False)),
    )
    if download_failed:
        diag["sizing"].setdefault("diagnostics", {})["download_failed"] = download_failed
        names = ", ".join(str(row.get("name")) for row in download_failed)
        note_limit(
            diag, "diagnostic_download_failed",
            f"{len(download_failed)} diagnostic download(s) failed after retries and the run continued with "
            f"--allow-missing-diags: {names}. Those deployments add no ingest and no stored GB.",
        )
    apply_quote_lookback(diag, args.lookback_days)
    # Refresh only workload telemetry for the exact billed quote window. The
    # account report's usual 21-day workload sample cannot stand in for a
    # different billing window.
    try:
        # Search traffic is read from the service proxy request logs for each region's own Search deployments,
        # and ingest from the diagnostic bundles. A project that holds part of a region takes its store share of
        # the regional rate (search_inputs.project_inputs); the allocation is recorded and reported.
        import search_inputs

        base, key = search_inputs.settings(env)
        # Each region gets its own budget, so one slow region cannot leave the next ones unread. The whole
        # read's budget is that many budgets, and fetch_with_budget's backstop follows it.
        region_rows = search_inputs.search_region_rows(diag)
        regions_to_read = max(1, len(region_rows))
        per_deployment = bool(getattr(args, "search_per_deployment", False))
        # Each deployment of a region with two or more Search deployments gets a read of its own on top.
        deployments_to_read = sum(len(r.get("deps") or {}) for r in region_rows.values() if len(r.get("deps") or {}) >= 2) if per_deployment else 0
        fetched = fetch_proxy_workloads(
            lambda deadline: search_inputs.regional_workloads(
                diag, base, key, days=int(getattr(args, "proxy_days", 7)), deadline=deadline,
                region_budget_s=QUOTE_TELEMETRY_BUDGET_S,
                cache_dir=folder.parent / ".proxy_cache", use_cache=not args.fresh,
                per_deployment=per_deployment, deployment_budget_s=PER_DEPLOYMENT_TELEMETRY_BUDGET_S,
            ),
            lock_path=folder.parent / ".telemetry.lock",
            budget_s=QUOTE_TELEMETRY_BUDGET_S * regions_to_read + PER_DEPLOYMENT_TELEMETRY_BUDGET_S * deployments_to_read,
        )
        cached = sum(int(b.get("cached_days") or 0) for b in (fetched.get("regions") or {}).values())
        if cached:
            print(f"NOTE: {cached} Search proxy-log day(s) came from the cache of an earlier run (--fresh re-reads them).", file=sys.stderr)
        diag["workload"] = fetched
        (diag.get("sizing") or {}).get("consolidated", {}).setdefault("search", {})["workload"] = diag["workload"]
        for region, why in (fetched.get("errors") or {}).items():
            note_limit(diag, "search_proxy_workload_missing", f"Search in {region} was left unquoted: {why}")
        for region, detail in search_inputs.ingest_basis_limits(fetched):
            note_limit(diag, "search_docs_rate_from_stored_size", detail, severity="medium")
        for region, detail in search_inputs.peak_window_limits(fetched):
            note_limit(diag, "search_nonpeak_exceeds_peak", detail, severity="low")
        for region, detail in search_inputs.approximate_peak_limits(fetched):
            note_limit(diag, "search_peak_qps_approximate", detail, severity="medium")
        for region, block in (fetched.get("regions") or {}).items():
            if (block.get("ingest") or {}).get("ingest_unmeasured"):
                note_limit(
                    diag, "search_ingest_unmeasured",
                    f"Search in {region} is quoted with ingest at the floor: its bundles measured no bulk rate "
                    "(plain indices, no data stream or rollover). Traffic is measured from the proxy logs, "
                    "so the price understates any real ingest.",
                    severity="medium",
                )
    except (Exception, SystemExit) as ex:
        failed_workload = diag.setdefault("workload", {})
        failed_workload["quote_window_fetch_error"] = str(ex)
        failed_workload["quote_window_telemetry"] = {
            "status": "incomplete",
            "reason": f"proxy-log Search workload failed: {ex}",
        }
        (diag.get("sizing") or {}).get("consolidated", {}).setdefault("search", {})["workload"] = failed_workload
    apply_quote_lookback(diag, args.lookback_days)
    diag_path = folder / f"{acc['meta']['run_key']}_diags_account.json"
    seal_text(diag_path, json.dumps(diag, indent=2))
    py = _sheets_py()
    sizing_ran = False
    # The written month is the index average rounded up. --retention-days replaces it. With no month
    # ascertained none is forced: the sizing step leaves Observability and Security unfilled.
    written_months = _written_months(diag, args)
    extra = ["--sizing-json", "sizing.json"]
    if written_months is not None:
        extra += ["--force-months", str(written_months)]
    if args.fresh:
        extra.append("--fresh")
    if getattr(args, "search_notebook", False):
        # The projects and deployment-plan steps reuse `extra`, so the flag has to ride on it.
        extra.append("--search-notebook")
    if getattr(args, "support", None):
        # Every size_serverless step reuses `extra`, so the tier is written to each estimator copy.
        extra += ["--support", str(args.support)]
    if getattr(args, "allow_nearest_region", False):
        extra.append("--allow-nearest-region")
    if py.is_file():
        cmd = [str(py), str(HERE / "size_serverless.py"), "--account-json", str(diag_path), *extra]
        if args.xlsx:
            cmd.append("--xlsx")
        if args.always_copy:
            cmd.append("--always-copy")
        if args.fresh:
            cmd.append("--fresh")
        try:
            _run(cmd)
            sizing_ran = True
            diag = json.loads(diag_path.read_text())
        except subprocess.CalledProcessError as e:
            if not getattr(args, "allow_partial", False):
                print(f"ERROR: diagnostics sizing failed ({e}). The run stopped.", file=sys.stderr)
                raise SystemExit(2) from e
            warn(diag, "sizing_step_failed", f"the estimator sizing step failed ({e}), so no sheet read-back was collected. The document keeps the measured inputs and is a draft.")
            diag.setdefault("meta", {})["draft"] = True
    else:
        warn(diag, "sheets_venv_missing", f"the Sheets virtualenv is missing at {py}, so no estimator copy was filled and the quote has no sheet read-back. See references/setup.md.")
    try:
        diag["consolidation"] = build_consolidation(diag, infra)
    except Exception as ex:
        warn(diag, "consolidation_failed", f"building the consolidation failed ({ex!r}). No quote was produced.")
        diag["consolidation"] = {"triggered": True, "source": "diagnostics", "error": repr(ex)}
    seal_text(diag_path, json.dumps(diag, indent=2))
    if sizing_ran and (diag.get("consolidation") or {}).get("architecture", {}).get("per_region") and not (diag.get("consolidation") or {}).get("error"):
        try:
            cmd = [str(py), str(HERE / "size_serverless.py"), "--account-json", str(diag_path), "--projects", *extra]
            if args.xlsx:
                cmd.append("--xlsx")
            _run(cmd)
            diag = json.loads(diag_path.read_text())
            diag["consolidation"] = build_consolidation(diag, infra)
            seal_text(diag_path, json.dumps(diag, indent=2))
        except subprocess.CalledProcessError as e:
            if not getattr(args, "allow_partial", False):
                print(f"ERROR: diagnostics regional sizing failed ({e}). The run stopped.", file=sys.stderr)
                raise SystemExit(2) from e
            warn(diag, "regional_sizing_failed", f"per-region sizing failed ({e}), so each region is a stored-GB share of one fleet read-back instead of its own. The document is a draft.")
            diag.setdefault("meta", {})["draft"] = True
            # The deployment-plan step below reads the account back from disk, so the limit and the draft flag
            # have to be on disk first or that reload drops them.
            seal_text(diag_path, json.dumps(diag, indent=2))
    if sizing_ran and py.is_file() and not (diag.get("consolidation") or {}).get("error"):
        if not args.skip_deployment_plan:
            plan_cmd = [str(py), str(HERE / "size_serverless.py"), "--account-json", str(diag_path), "--deployment-plan", *extra]
            if args.xlsx:
                plan_cmd.append("--xlsx")
            try:
                _run(plan_cmd)
            except subprocess.CalledProcessError as e:
                if not getattr(args, "allow_partial", False):
                    print(f"ERROR: deployment-count plan failed ({e}). The run stopped.", file=sys.stderr)
                    raise SystemExit(2) from e
                diag = json.loads(diag_path.read_text())
                warn(diag, "deployment_plan_failed", f"the deployment-count plan was not priced ({e}), so the quote has no consolidation bars and no per-cluster split. The document is a draft.")
                diag.setdefault("meta", {})["draft"] = True
                diag.setdefault("sizing", {})["deployment_plan"] = {
                    "bars": [],
                    "error": f"Observability deployment-count plan was not priced ({e}).",
                }
                seal_text(diag_path, json.dumps(diag, indent=2))
            diag = json.loads(diag_path.read_text())
            try:
                diag["consolidation"] = build_consolidation(diag, infra)
            except Exception as ex:
                warn(diag, "consolidation_failed", f"rebuilding the consolidation after the deployment plan failed ({ex!r}). No quote was produced.")
                diag["consolidation"] = {"triggered": True, "source": "diagnostics", "error": repr(ex)}
        if not (diag.get("consolidation") or {}).get("error"):
            diag.setdefault("consolidation", {})["retention_scenario"] = "rounded"
        seal_text(diag_path, json.dumps(diag, indent=2))
    seal_text(diag_path, json.dumps(diag, indent=2))
    sz["diagnostics_status"] = "ok"
    sz["diagnostics_dir"] = str(out_dir)
    return diag



def main() -> None:
    started = time.time()
    TIMER.reset()
    args = parse_args(description=__doc__)
    from diag_inputs import whole_months
    from constants import DAYS_PER_MONTH
    proxy_days = getattr(args, "proxy_days", None)
    if proxy_days is not None and not 1 <= int(proxy_days) <= 90:
        raise SystemExit("--proxy-days must be from 1 to 90")
    if getattr(args, "retention_days", None) is not None:
        if not 1 <= int(args.retention_days) <= 1095:
            raise SystemExit("--retention-days must be from 1 to 1095")
        args.estimate_months = whole_months(int(args.retention_days) / DAYS_PER_MONTH)
    else:
        args.estimate_months = ESTIMATE_MONTHS
    if getattr(args, "preflight", False):
        raise SystemExit(0 if print_preflight(preflight(args)) else 2)
    stamp = method_stamp(int(args.lookback_days))
    if not getattr(args, "allow_dirty", False):
        state = stamp.get("uncommitted_changes")
        if state is None:
            print(
                "ERROR: these scripts are not in a git checkout, so the tree cannot be proven clean. "
                "Pass --allow-dirty to mark the PDF DRAFT.",
                file=sys.stderr,
            )
            raise SystemExit(2)
        if state:
            extra = stamp.get("untracked_importable") or []
            detail = f" Untracked scripts an import could pick up: {', '.join(extra)}." if extra else ""
            print(
                "ERROR: uncommitted changes under serverless_analyzer."
                f"{detail} Commit them, or pass --allow-dirty to mark the PDF DRAFT.",
                file=sys.stderr,
            )
            raise SystemExit(2)
    if stamp.get("untracked_ignored"):
        print(
            f"NOTE: {len(stamp['untracked_ignored'])} untracked file(s) under serverless_analyzer cannot "
            "change what the scripts do, so they do not mark the run dirty. They are listed on the method stamp.",
            file=sys.stderr,
        )
    # --lookback-days and --min-priced-ecu-pct are validated by parse_args, which reports
    # them through argparse. A second copy here was unreachable and drifted out of step.
    checks = preflight(args, network=False)
    for row in checks:
        if row["ok"] is False and row["check"] in {".env", "org report"}:
            raise SystemExit(f"ERROR: {row['check']}: {row['detail']}")
        if row["ok"] is False and row["check"] in {"Sheets venv", "es3 estimator"}:
            print(f"WARN: {row['check']}: {row['detail']}", file=sys.stderr)
    if args.keep_serverless_spend and args.ech_scope == "priced":
        print("NOTE: --keep-serverless-spend has no effect with --ech-scope priced; only priced deployments are compared.", file=sys.stderr)
    # A consolidation run leaves stack-monitoring clusters out. The account summary does not.
    args.auto_exclude_monitoring = not getattr(args, "keep_monitoring", False)
    acc, infra, folder, env, acc_path = timed("account: fetch and prepare", prepare_account)(args)
    # Until a diagnostic quote replaces it, this account is the K360 backup.
    acc.setdefault("meta", {})["method"] = method_stamp(args.lookback_days, diagnostic=False)
    acc.setdefault("sizing", {})["quote_options"] = quote_options_from(args)
    if args.skip_diags and args.skip_sizing:
        finish_account(acc, folder, acc_path, args)
        return
    if not (acc.get("ecu") or {}).get("daily_totals"):
        raise SystemExit(
            "ERROR: this org report has no daily billing series, so there is no quote window to price. "
            "It was fetched at week grain (run_org_report.py writes that). Run without --reuse, or reuse an "
            "org report written by run_account_analysis.py or run_consolidation.py."
        )
    # 4. Diagnostics are the default ingest. K360 stored-GB ÷ retention is the backup.
    diag_acc = None
    diag_failed = False
    if acc["sizing"]["triggered"] and not args.skip_diags:
        try:
            diag_acc = timed("diagnostic quote (all its stages)", _diagnostics_document)(acc, infra, folder, env, args)
        except Exception as ex:
            warn(acc, "diagnostics_unavailable", f"the diagnostic consolidation failed ({ex!r}). No measured quote was produced.")
            acc["sizing"]["diagnostics_status"] = f"diagnostics consolidation failed ({ex!r})"
            diag_acc = None
            diag_failed = True
    if not args.skip_diags and not diag_failed:
        if not acc["sizing"]["triggered"]:
            warn(acc, "sizing_not_triggered", "ECH is not above the sizing threshold of the account, so no Serverless quote was produced. "
                 "Run run_account_analysis.py --force-sizing to quote it anyway.", "medium")
        elif diag_acc is None:
            why = acc["sizing"].get("diagnostics_status") or "no reason was recorded"
            warn(acc, "diagnostics_unavailable", f"no measured quote was produced: {why}. This run carries the account report only.")
    seal_text(acc_path, json.dumps(acc, indent=2))

    k360_for_pdf = None
    quote_k360 = acc["sizing"]["triggered"] and args.k360_ingest
    if quote_k360:
        acc.setdefault("sizing", {})["ingest_source"] = "k360"
        # The backup is priced on the same billing window as a diagnostic quote, so --lookback-days
        # and --ech-scope mean the same thing on both. Its stored-GB ingest takes the window's pace.
        apply_quote_lookback(acc, args.lookback_days)
        backup = diag_acc is not None
        extra = ["--name-suffix", "from_k360", "--sizing-json", "sizing_from_k360.json"] if backup else []
        # The backup is compared with the diagnostic quote, so it carries the same support tier and region switch.
        if getattr(args, "support", None):
            extra += ["--support", str(args.support)]
        if getattr(args, "allow_nearest_region", False):
            extra.append("--allow-nearest-region")
        sizing_ran = False
        py = _sheets_py()
        if not py.is_file():
            warn(acc, "sheets_venv_missing", f"the Sheets virtualenv is missing at {py}, so no estimator copy was filled. See references/setup.md.")
            acc["sizing"]["estimators"] = {"error": f"sheets venv missing: {py}"}
            seal_text(acc_path, json.dumps(acc, indent=2))
        else:
            cmd = [str(py), str(HERE / "size_serverless.py"), "--account-json", str(acc_path), *extra]
            if args.xlsx:
                cmd.append("--xlsx")
            if args.always_copy:
                cmd.append("--always-copy")
            if args.fresh:
                cmd.append("--fresh")
            try:
                _run(cmd)
                sizing_ran = True
                acc = json.loads(acc_path.read_text())
            except subprocess.CalledProcessError as e:
                if not getattr(args, "allow_partial", False):
                    print(f"ERROR: K360 sizing step failed ({e}). The run stopped.", file=sys.stderr)
                    raise SystemExit(2) from e
                warn(acc, "sizing_step_failed", f"the K360 backup sizing step failed ({e}), so it has no sheet read-back. The report is a draft.")
                acc.setdefault("meta", {})["draft"] = True
                acc["sizing"]["estimators"] = {"error": f"size_serverless.py exit {e.returncode}"}
                seal_text(acc_path, json.dumps(acc, indent=2))
        try:
            acc["consolidation"] = build_consolidation(acc, infra)
        except Exception as ex:
            warn(acc, "consolidation_failed", f"building the K360 backup consolidation failed ({ex!r}).")
            acc["consolidation"] = {"triggered": True, "source": "k360", "error": repr(ex)}
        if diag_acc is None:
            why = (acc.get("sizing") or {}).get("diagnostics_status") or "diagnostic bundles were not available"
            notes = (acc.get("consolidation") or {}).setdefault("notes", [])
            notes.insert(0, f"Diagnostic bundles were not used ({why}). This quote is the K360 backup.")
        seal_text(acc_path, json.dumps(acc, indent=2))
        if sizing_ran and (acc.get("consolidation") or {}).get("architecture", {}).get("per_region") and not (acc.get("consolidation") or {}).get("error"):
            try:
                cmd = [str(py), str(HERE / "size_serverless.py"), "--account-json", str(acc_path), "--projects", *extra]
                if args.xlsx:
                    cmd.append("--xlsx")
                _run(cmd)
                acc = json.loads(acc_path.read_text())
                acc["consolidation"] = build_consolidation(acc, infra)
                if diag_acc is None:
                    why = (acc.get("sizing") or {}).get("diagnostics_status") or "diagnostic bundles were not available"
                    acc["consolidation"].setdefault("notes", []).insert(0, f"Diagnostic bundles were not used ({why}). This quote is the K360 backup.")
                seal_text(acc_path, json.dumps(acc, indent=2))
            except subprocess.CalledProcessError as e:
                if not getattr(args, "allow_partial", False):
                    print(f"ERROR: regional project sizing failed ({e}). The run stopped.", file=sys.stderr)
                    raise SystemExit(2) from e
                warn(acc, "regional_sizing_failed", f"per-region sizing failed ({e}), so each region is a stored-GB share of one fleet read-back. The report is a draft.")
                acc.setdefault("meta", {})["draft"] = True
        if backup:
            acc["k360_ingest"] = _quote_block(acc)
    elif acc["sizing"]["triggered"] and diag_acc is None:
        why = (acc.get("sizing") or {}).get("diagnostics_status") or "diagnostic bundles were not available"
        acc["consolidation"] = {
            "triggered": True,
            "source": "unavailable",
            "error": f"No measured ingest quote was produced: {why}. K360-derived ingest fallback is disabled.",
            "quotes": [],
            "notes": [
                f"No diagnostic ingest measurement was available ({why}). No Serverless estimate is quoted."
            ],
        }
        acc.setdefault("sizing", {})["ingest_source"] = "unavailable"
        seal_text(acc_path, json.dumps(acc, indent=2))

    if diag_acc is not None and acc.get("k360_ingest"):
        diag_mo = ((diag_acc.get("consolidation") or {}).get("savings") or {}).get("serverless_mo")
        k360_mo = (acc["k360_ingest"].get("savings") or {}).get("serverless_mo")
        if diag_mo is not None and k360_mo is not None:
            note = _money_note(diag_mo, k360_mo)
            acc["k360_ingest"].setdefault("notes", []).insert(0, note)
            (diag_acc.get("consolidation") or {}).setdefault("notes", []).insert(0, note)
            (acc.get("consolidation") or {}).setdefault("notes", []).insert(0, note)
        k360_for_pdf = copy.deepcopy(acc)

    if diag_acc is not None and (diag_acc.get("consolidation") or {}).get("error"):
        warn(acc, "consolidation_failed", f"the diagnostic consolidation was not built ({diag_acc['consolidation']['error']}), so this run has no consolidation quote. The account report is all it carries.")
        acc.setdefault("meta", {})["draft"] = True
    if diag_acc is not None and not (diag_acc.get("consolidation") or {}).get("error"):
        dsz = diag_acc.get("sizing") or {}
        sz = acc.setdefault("sizing", {})
        for key in (
            "estimators", "consolidated", "notes", "diagnostics", "drive_folder", "drive_root",
            "sized_at", "source_precedence",
        ):
            if dsz.get(key) not in (None, {}, []):
                sz[key] = dsz[key]
        sz["ingest_source"] = "diagnostics"
        # Keep report-visible sizing measurements on the same diagnostic view as
        # the quote. Billing, roster, workload rates, and infrastructure metadata
        # remain from Cloud Tracker because diagnostics do not measure them.
        _apply_diagnostic_report_view(acc, diag_acc)
        acc["consolidation"] = diag_acc.get("consolidation")
        acc.setdefault("meta", {})["method"] = (diag_acc.get("meta") or {}).get("method")
        # The brief and the PDF read their draft reasons from this account, not from the diagnostic one.
        # A partial run's limit is already on the diagnostic account. Only the flag is carried here.
        acc["meta"]["draft"] = bool((diag_acc.get("meta") or {}).get("draft") or acc["meta"].get("draft"))
        if (diag_acc.get("meta") or {}).get("ingest_overrides"):
            acc["meta"]["ingest_overrides"] = diag_acc["meta"]["ingest_overrides"]
        # The account now carries the diagnostic quote, so it carries that quote's window figures too.
        for key in ("quote_lookback_requested", "quote_lookback_days", "quote_daily_avg", "quote_monthly_ecu", "quote_usage_factor", "quote_ingest_factor"):
            if key in (diag_acc.get("ecu") or {}):
                acc.setdefault("ecu", {})[key] = diag_acc["ecu"][key]
        cost = (diag_acc.get("analysis") or {}).get("cost")
        if cost:
            acc.setdefault("analysis", {})["cost"] = cost
        seal_text(acc_path, json.dumps(acc, indent=2))

    # 4b. One estimate per title: after every sizing pass, trash older same-titled sheets.
    dedupe_py = _sheets_py()
    sized_acc = diag_acc if diag_acc is not None else acc
    if dedupe_py.is_file() and (sized_acc.get("sizing") or {}).get("drive_folder"):
        dedupe_src = folder / f"{acc['meta']['run_key']}_diags_account.json"
        if not dedupe_src.is_file():
            dedupe_src = acc_path
        try:
            _run([str(dedupe_py), str(HERE / "size_serverless.py"), "--account-json", str(dedupe_src), "--dedupe"])
        except subprocess.CalledProcessError as e:
            warn(acc, "estimate_dedupe_failed", f"removing older same-titled estimates failed ({e}). The Drive folder may hold more than one copy of a title.", "low")

    # 5. report
    run_key = acc["meta"]["run_key"]
    report_path = folder / f"{run_key}_account_report.md"
    seal_text(report_path, timed("report: markdown", render)(acc))

    # 6. PDF export. Every finished scenario is printed on one Chrome pool.
    if not args.skip_pdf:
        try:
            k360_doc = k360_for_pdf if k360_for_pdf and (k360_for_pdf.get("consolidation") or {}).get("source") == "k360" and not (k360_for_pdf.get("consolidation") or {}).get("error") else None
            if diag_acc is not None and not (diag_acc.get("consolidation") or {}).get("error"):
                jobs = quote_pdf_jobs(acc, diag_acc, [
                    (k360_doc, "consolidation_k360"),
                ])
            else:
                jobs = quote_pdf_jobs(acc, None, [])
            acc["exports"] = timed("pdf: render and export", export_documents)(jobs, folder)
            for kind, e in acc["exports"].items():
                if isinstance(e, dict) and e.get("error") and not e.get("pdf"):
                    warn(acc, "pdf_export_failed", f"the {kind} PDF was not written ({e['error']}). Any PDF of that name on disk or in Drive is from an earlier run.", "medium")
            for kind, e in acc["exports"].items():
                if isinstance(e, dict) and e.get("pdf"):
                    print(f"{kind} PDF → {e['pdf']}", flush=True)
                elif isinstance(e, dict) and e.get("html"):
                    print(f"{kind} HTML → {e['html']}", flush=True)
                else:
                    print(f"{kind} → {e.get('error') if isinstance(e, dict) else e}", flush=True)
        except Exception as ex:
            warn(acc, "pdf_export_failed", f"the PDF export failed ({ex!r}).", "medium")
            acc["exports"] = {"error": repr(ex)}
        seal_text(acc_path, json.dumps(acc, indent=2))
        py = _sheets_py()
        if not args.skip_pdf_upload and (acc["sizing"].get("drive_folder") or {}).get("id") and py.is_file() and any((e or {}).get("pdf") for e in acc["exports"].values() if isinstance(e, dict)):
            try:
                _run([str(py), str(K360_SCRIPTS / "upload_pdfs.py"), "--account-json", str(acc_path)])
                acc = json.loads(acc_path.read_text())
            except subprocess.CalledProcessError as e:
                warn(acc, "pdf_upload_failed", f"the PDF upload to Drive failed ({e}). The PDFs are on disk only.", "low")

    brief = agent_brief(acc)
    brief_path = folder / f"{run_key}_brief.json"
    seal_text(brief_path, json.dumps(brief, separators=(",", ":")))
    printed = brief_path
    bullets = brief["chat_bullets"]
    if brief.get("ingest_source") == "diagnostics" or (acc.get("sizing") or {}).get("ingest_source") == "diagnostics":
        quote = consolidation_brief(acc)
        printed = folder / f"{run_key}_consolidation_brief.json"
        seal_text(printed, json.dumps(quote, separators=(",", ":")))
        bullets = chat_lines(quote)
    est_in = acc["sizing"].get("estimators") if isinstance(acc["sizing"].get("estimators"), dict) else {}
    seal_text(folder / f"{run_key}_summary.json", json.dumps({
        "run_key": run_key,
        "chat_bullets": bullets,
        "brief": str(printed),
        "links": brief["links"],
        "estimators": {k: view for k, v in est_in.items() if (view := _est(v))},
        "savings": brief["savings"],
        "ingest_source": brief.get("ingest_source"),
        "k360_ingest": brief.get("k360_ingest"),
    }, separators=(",", ":")))
    print("TIMINGS (seconds)", file=sys.stderr)
    for line in TIMER.table(time.time() - started):
        print(line, file=sys.stderr)
    manifest_path = folder / f"{run_key}_run.json"
    seal_text(manifest_path, json.dumps(run_manifest(args, acc, started, preflight_rows=checks), indent=2))
    print(f"brief {printed}", flush=True)
    print(f"run {manifest_path}", flush=True)


if __name__ == "__main__":
    main()
