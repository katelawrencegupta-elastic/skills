"""Quote tests for the diagnostic quote. No Google and no sheets."""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
import unittest
from unittest import mock
import zipfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
import sys

sys.path.insert(0, str(HERE))
from skill_paths import find_skill, scripts_dir  # noqa: E402

K360 = scripts_dir(find_skill("k360-account-analysis", HERE))
sys.path.insert(0, str(K360))

from analyze import active_deployment_set  # noqa: E402
from admin_diags import _parse_zip, parse_diagnostics, pull_diagnostics  # noqa: E402
from consolidation import apply_quote_lookback, build_consolidation  # noqa: E402
from quote_checks import echo_gate  # noqa: E402
from run_consolidation import (  # noqa: E402
    _estimator_flags,
    consolidation_brief,
    method_stamp,
    quote_pdf_jobs,
)
from render_pdf import deployment_plan_section, render_appendix_html, render_consolidation_html  # noqa: E402
from size_serverless import assemble_plan_bars, map_in_order  # noqa: E402

from _test_support import HERE, K360, _quote_account, _stamp_reconciled_billing, scope_account  # noqa: E402


class DeploymentCountTests(unittest.TestCase):
    def test_plan_counts_every_deployment_down_to_region_and_feature(self):
        from diag_inputs import region_feature_plans
        rows = []
        for i in range(3):
            rows.append({"name": f"o{i}", "solution": "observability", "region": "east", "bulk_gb_day": 10, "store_gb": 10})
        for i in range(2):
            rows.append({"name": f"s{i}", "solution": "search", "region": "east", "bulk_gb_day": 1, "store_gb": 5})
        rows.append({"name": "west", "solution": "search", "region": "west", "bulk_gb_day": 1, "store_gb": 1})
        plans = region_feature_plans(rows)
        self.assertEqual([plan["projects"] for plan in plans], [6, 3])
        self.assertEqual([plan["label"] for plan in plans], ["Ceiling", "Floor"])
        self.assertEqual(plans[1]["from_projects"], 6)
        mixed = [set(row.get("solution") for row in group) for group in plans[-1]["groups"]]
        self.assertTrue(all(len(sols) == 1 for sols in mixed))
        one = [
            {"name": str(i), "solution": "observability", "region": "eastus2", "bulk_gb_day": 1, "store_gb": 1}
            for i in range(43)
        ]
        self.assertEqual(
            [plan["projects"] for plan in region_feature_plans(one)],
            [43, 1],
        )

    def test_the_plan_is_two_bars_whatever_the_fleet_size(self):
        import diag_inputs
        from diag_inputs import region_feature_plans
        rows = [{"name": f"d{i}", "solution": "observability", "region": "aws-us-east-1", "bulk_gb_day": 5 + i, "store_gb": 10 + i} for i in range(20)]
        plans = region_feature_plans(rows)
        self.assertEqual([(p["label"], p["projects"]) for p in plans], [("Ceiling", 20), ("Floor", 1)])
        self.assertEqual(plans[1]["from_projects"], 20)
        self.assertEqual(sorted(len(g) for g in plans[0]["groups"]), [1] * 20)
        self.assertEqual(len(plans[1]["groups"]), 1)
        self.assertEqual(len(plans[1]["groups"][0]), 20)
        # The 25%-step series is gone, not just hidden.
        self.assertFalse(hasattr(diag_inputs, "reduction_counts"))

    def test_a_fleet_with_one_pair_per_deployment_has_only_the_ceiling(self):
        from diag_inputs import region_feature_plans
        rows = [
            {"name": "a", "solution": "observability", "region": "east", "bulk_gb_day": 1, "store_gb": 1},
            {"name": "b", "solution": "search", "region": "east", "bulk_gb_day": 1, "store_gb": 1},
        ]
        plans = region_feature_plans(rows)
        self.assertEqual([(p["label"], p["projects"]) for p in plans], [("Ceiling", 2)])
        self.assertEqual([(p["label"], p["projects"]) for p in region_feature_plans(rows[:1])], [("Ceiling", 1)])
        self.assertEqual(region_feature_plans([]), [])

    def test_the_ceiling_puts_the_largest_bulk_first_and_the_floor_the_largest_store_first(self):
        from diag_inputs import region_feature_plans
        rows = [
            {"name": "small", "solution": "observability", "region": "east", "bulk_gb_day": 1, "store_gb": 100},
            {"name": "big", "solution": "observability", "region": "east", "bulk_gb_day": 9, "store_gb": 5},
            {"name": "w", "solution": "search", "region": "west", "bulk_gb_day": 1, "store_gb": 1},
        ]
        plans = region_feature_plans(rows)
        self.assertEqual([g[0]["name"] for g in plans[0]["groups"]], ["big", "small", "w"])
        self.assertEqual([sorted(r["name"] for r in g) for g in plans[1]["groups"]], [["big", "small"], ["w"]])

    def test_ceiling_roster_matches_the_cover_count(self):
        from size_serverless import plan_roster
        acc = {
            "deployments": {"active": {"names": ["a", "b"], "window_days": 30}},
            "cloud": {"by_deployment": [
                {"name": "a", "platform": "ech", "region": "east"},
                {"name": "b", "platform": "ech", "region": "west"},
                {"name": "old", "platform": "ech", "region": "east"},
            ]},
            "solutions": {"by_deployment": [
                {"name": "a", "platform": "ech"},
                {"name": "b", "platform": "ech"},
                {"name": "old", "platform": "ech", "ingest_source": "inactive"},
            ]},
        }
        self.assertEqual([row["name"] for row in plan_roster(acc)], ["a", "b"])

    def test_floor_section_has_no_monthly_price_cutoff(self):
        html = deployment_plan_section({
            "deployment_plan": [
                {"label": "Ceiling", "projects": 3, "monthly": 120},
                {"label": "Floor", "projects": 2, "monthly": 80},
            ],
            "deployment_plan_floor": 2,
            "basis": {"quote_lookback_days": 90},
        }, {})
        self.assertIn("Monthly estimate as deployments become projects", html)
        self.assertIn("The floor is one project per feature per region, 2 projects, and the series stops there.", html)
        self.assertIn("90 days of complete billing", html)
        self.assertNotIn("30 days", html)
        self.assertIn("The cover count and this ceiling are the same deployments.", html)
        self.assertNotIn("$10/mo", html)


class EfficiencyTests(unittest.TestCase):
    def test_plan_bars_keep_cut_order_and_a_gate_miss_clears_them(self):
        specs = [
            {
                "cut_pct": 0,
                "label": "0%",
                "projects": 2,
                "groups": [
                    {"sheet": 1, "names": ["b"], "bulk_gb_day": 1, "months_written": 1},
                    {"sheet": 0, "names": ["a"], "bulk_gb_day": 10, "months_written": 3},
                ],
            },
            {"cut_pct": 25, "label": "25%", "projects": 1, "groups": [
                {"sheet": 2, "names": ["a", "b"], "bulk_gb_day": 11, "months_written": 3},
            ]},
            {"cut_pct": 100, "label": "100%", "projects": 1, "reused_headline": True, "groups": []},
        ]
        fills = [
            {"monthly": 20, "url": "http://a"},
            {"monthly": 5, "url": "http://b"},
            {"monthly": 22, "url": "http://ab"},
        ]
        built = assemble_plan_bars(specs, fills)
        self.assertEqual([row["label"] for row in built["bars"]], ["0%", "25%", "100%"])
        self.assertEqual(built["bars"][0]["groups"][0]["names"], ["b"])
        self.assertEqual(built["bars"][0]["groups"][0]["monthly"], 5)
        self.assertEqual(built["bars"][0]["monthly"], 25)
        self.assertEqual(built["bars"][1]["monthly"], 22)
        self.assertTrue(built["bars"][2]["reused_headline"])
        missed = assemble_plan_bars(specs, [fills[0], {"error": "G28 is 11 GB/day against 10 written."}, fills[2]])
        self.assertIsNone(missed["bars"][0]["monthly"])
        self.assertEqual(missed["bars"][0]["unpriced_reason"], "G28 is 11 GB/day against 10 written.")
        self.assertEqual(missed["bars"][1]["monthly"], 22)
        self.assertTrue(missed["bars"][0].get("gap"))

    def test_sheet_pool_keeps_input_order(self):
        os.environ["SHEET_WORKERS"] = "4"

        def slow(item):
            if item == 0:
                time.sleep(0.05)
            return item

        self.assertEqual(map_in_order(slow, [0, 1, 2]), [0, 1, 2])

    def test_consolidation_brief_is_the_quote_slice(self):
        acc = _quote_account(g28=10, e73=0)
        acc["analysis"] = {"burndown": {"level": "ok", "series": {"months": []}}}
        acc["platform"] = {"label": "ECH"}
        acc["sizing"]["diagnostics"] = {"inactive_excluded": 2, "snapshot_gb": 0, "k360_fallback": 1}
        acc["sizing"]["estimators"]["observability"]["echo_gate"] = {
            "accepted": True, "written_bulk": 10, "sheet_gb_day": 10.1,
        }
        acc["sizing"]["estimators"]["observability"]["cells"] = {"G11": 1, "G21": 9, "G23": 1}
        acc["compressioncalc_accounted_for"] = {"gb_day": 6, "compression_ratio": 0.6, "bulk_gb_day": 10, "monthly": 40}
        cons = build_consolidation(acc, None)
        cons["deployment_plan"] = [
            {"label": "0%", "monthly": 40, "projects": 4, "groups": [{"url": "http://sheet", "names": ["hidden"]}]},
            {"label": "100%", "monthly": 100, "projects": 1},
        ]
        cons["thirty_day"] = {"monthly": 50, "annual_year1": 600}
        cons["metered_rates"] = [{"name": "alpha", "raw_gb_day": 1, "metered_gb_day": 1.595, "usd_per_gb": 0.5}]
        cons["search_power"] = {"profiles": [{"Search Power Setting": "performant", "Total $/month": 12}]}
        acc["consolidation"] = cons
        brief = consolidation_brief(acc)
        self.assertNotIn("burndown", brief)
        self.assertNotIn("platform", brief)
        self.assertEqual(brief["ingest_source"], "diagnostics")
        self.assertEqual(brief["deployment_plan"], [
            {"label": "0%", "monthly": 40, "projects": 4},
            {"label": "100%", "monthly": 100, "projects": 1},
        ])
        # The 30-day read and the retired compression-applied set are not part of the brief.
        self.assertNotIn("thirty_day", brief)
        self.assertNotIn("compressioncalc_accounted_for", brief)
        self.assertNotIn("drive_30d", brief["links"])
        self.assertTrue(brief["estimators"]["observability"]["echo_gate"]["accepted"])
        self.assertEqual(brief["estimators"]["observability"]["cells"]["G21"], 9)
        self.assertNotIn("url", brief["deployment_plan"][0])
        self.assertTrue(brief["metered_rates"][0]["at_half_dollar"])
        self.assertEqual(brief["search_power"]["profiles"][0]["monthly"], 12)
        self.assertIn("score", brief["integrity"])
        self.assertIn("passed", brief["integrity"])
        self.assertIn("failed", brief["integrity"])
        self.assertEqual(brief["diagnostics_coverage"]["inactive_excluded"], 2)

    def test_quote_pdf_jobs_batch_the_finished_scenarios(self):
        account = {"meta": {"run_key": "a"}, "consolidation": {"source": "k360"}}
        diag = {"meta": {"run_key": "a"}, "consolidation": {"source": "diagnostics"}}
        ok = {"meta": {"run_key": "a"}, "consolidation": {"source": "diagnostics"}}
        bad = {"meta": {"run_key": "a"}, "consolidation": {"error": "sheet failed"}}
        jobs = quote_pdf_jobs(account, diag, [
            (bad, "consolidation_compressioncalc"),
            (ok, "consolidation_k360"),
        ])
        self.assertEqual(
            [kind for _doc, kind in jobs],
            ["account", "consolidation", "consolidation_k360", "appendix"],
        )

    def test_every_run_is_stamped_with_its_method(self):
        stamp = method_stamp(90)
        self.assertEqual(stamp["quote_window_days"], 90)
        self.assertEqual(stamp["ech_dollars"], "k360_cost")
        self.assertEqual(stamp["ingest_basis"], "metered diagnostic bulk")
        self.assertEqual(stamp["integrity_pass"], "every check")
        # In this checkout the commit resolves. Outside one both fields are None, never a guess.
        self.assertIn("commit", stamp)
        self.assertIn(stamp["uncommitted_changes"], (True, False, None))
        acc = _quote_account(g28=10, e73=0)
        acc["meta"]["method"] = {"commit": "abc1234", "uncommitted_changes": True}
        acc["consolidation"] = build_consolidation(acc, None)
        self.assertEqual(consolidation_brief(acc)["method"]["commit"], "abc1234")
        self.assertIn("method abc1234 + uncommitted changes", render_consolidation_html(acc))

    def test_xlsx_export_is_off_unless_asked(self):
        class Args:
            xlsx = False
            always_copy = False

        self.assertEqual(_estimator_flags(Args()), [])
        Args.xlsx = True
        self.assertEqual(_estimator_flags(Args()), ["--xlsx"])

    def test_two_zip_parse_matches_the_serial_rows(self):
        captured = datetime(2026, 11, 1, tzinfo=timezone.utc)

        def write_zip(path: Path, nbytes: int) -> None:
            body = {"indices": {"logs-000001": {"primaries": {"store": {"size_in_bytes": nbytes}}}}}
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("diag/indices_stats.json", json.dumps(body))
                archive.writestr("diag/nodes_stats.json", json.dumps({"nodes": {"n1": {"timestamp": 1_800_000_000_000}}}))

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            write_zip(folder / "small__aaa.zip", 2_000_000_000)
            write_zip(folder / "large__bbb.zip", 5_000_000_000)
            (folder / "broken__ccc.zip").write_text("not a zip")
            when = captured.isoformat()
            names = {}
            payloads = [(str(path), when, names) for path in sorted(folder.glob("*.zip"))]
            serial = []
            for payload in payloads:
                item = _parse_zip(payload)
                if not item.get("warn"):
                    serial.append(item)
            serial.sort(key=lambda row: -(row.get("bulk_gb_day") or 0))
            pooled = parse_diagnostics(folder, captured=captured, workers=2)
        self.assertEqual([(row["id"], row["store_gb"]) for row in pooled], [(row["id"], row["store_gb"]) for row in serial])
        self.assertEqual({row["id"] for row in pooled}, {"aaa", "bbb"})
        self.assertNotIn("ccc", {row["id"] for row in pooled})


class ConsolidationLayoutTests(unittest.TestCase):
    def test_body_flows_and_the_appendix_is_its_own_document(self):
        acc = _quote_account(g28=10, e73=0)
        acc["consolidation"] = build_consolidation(acc, None)
        html = render_consolidation_html(acc)
        appendix = render_appendix_html(acc)
        self.assertEqual(html.count("<h2>Appendix A</h2>"), 0)
        self.assertEqual(html.count("<h2>Appendix B</h2>"), 0)
        self.assertIn("Reconciliation and what to confirm", html)
        self.assertEqual(appendix.count("<h2>Appendix A</h2>"), 1)
        self.assertEqual(appendix.count("<h2>Appendix B</h2>"), 1)
        self.assertGreater(appendix.rfind("<h2>Appendix B</h2>"), appendix.rfind("<h2>Appendix A</h2>"))
        self.assertNotIn("<h2>1. ", html)
        self.assertNotIn("<h2>6. ", html)
        self.assertNotIn("<h2>9. ", html)
        self.assertNotIn("<div class='page-break'>", html)
        self.assertIn("class='cover page-break'", html)
        # The warnings page opens the report, ahead of the cover. Every other section starts its own page.
        self.assertLess(html.find("<h2>Quote warnings and notes</h2>"), html.find("class='cover page-break'"))
        self.assertEqual(html.count("<section class='sec'>"), 1)
        self.assertEqual(html.count("sec newpage"), html.count("<h2>") - 1)
        # architecture map: more than four region pairs use two columns
        from render_pdf import architecture_svg
        groups = [{"solution": "search", "region": f"r{i}", "n": 1, "ech_ecu_mo": 1, "stored_gb": 1} for i in range(5)]
        projects = [{"solution": "search", "region": f"r{i}", "stored_gb": 1, "serverless_mo": 10} for i in range(5)]
        svg = architecture_svg(groups, projects)
        self.assertIn("viewBox='0 0 940 ", svg)
        # two columns → three rows for five pairs; height under a one-column layout
        h = float(re.search(r"viewBox='0 0 940 ([0-9.]+)'", svg).group(1))
        self.assertLess(h, 200)
        self.assertIn("<section class='sec'><h2>Appendix A</h2>", appendix)
        self.assertIn("<section class='sec newpage'><h2>Appendix B</h2>", appendix)
        self.assertIn("class='tbl'", html)
        self.assertIn("class='consolidation", html)
        self.assertLess(appendix.find("Data used, and how the headline is calculated"), appendix.find("Quote integrity"))

    def test_raw_bulk_ingest_section_lists_each_deployment_with_its_calculation(self):
        from render_pdf import raw_ingest_by_deployment, raw_ingest_section
        acc = {
            "ecu": {"quote_usage_factor": 1.25},
            "sizing": {"consolidated": {"observability": {"bulk_gb_day": 125.0, "logs_gb_day": 112.5, "metrics_gb_day": 12.5}}},
            "solutions": {"by_deployment": [
                {"name": "big", "solution": "observability", "daily_raw_gb": 100.0, "gb": 60.0, "retention_days": 10,
                 "uptime_days_min": 30, "ingest_source": "diagnostics"},
                {"name": "fresh", "solution": "observability", "daily_raw_gb": 25.0, "gb": 5.0, "retention_days": 3,
                 "uptime_days_min": 0.5, "ingest_source": "diagnostics"},
                {"name": "nobundle", "solution": "search", "daily_raw_gb": 0.0, "ingest_source": "active_no_bundle"},
                {"name": "a-serverless-project", "solution": "observability", "platform": "serverless"},
            ]},
        }
        data = raw_ingest_by_deployment(acc)
        # The serverless project has no bundle and no ECH bill, so it is not a row and
        # is not counted in the by-solution deployment count.
        self.assertEqual([r["name"] for r in data["rows"]], ["big", "fresh", "nobundle"])
        self.assertEqual(data["by_solution"]["observability"]["n"], 2)
        self.assertEqual(data["by_solution"]["search"]["n"], 1)
        self.assertAlmostEqual(data["rows"][0]["measured"], 80.0)   # 100 ÷ 1.25
        self.assertAlmostEqual(data["total_quoted"], 125.0)
        self.assertAlmostEqual(data["total_measured"], 100.0)
        self.assertAlmostEqual(data["rows"][0]["hot_days"], 60.0 / 80.0)
        html = raw_ingest_section(acc)
        self.assertIn("<h2>Raw bulk ingest by deployment</h2>", html)
        self.assertIn("1.250000", html)
        # The active deployment with no bundle is a row of its own, not only a count.
        self.assertIn("'>nobundle</td>", html)
        self.assertIn("'>no bundle</td>", html)
        self.assertNotIn("a-serverless-project", html)
        self.assertIn("Fleet total 125.0 GB/day", html)
        self.assertIn("background:#FFF8E6", html)   # fresh: node up under 2 days
        self.assertIn("× 1.595", html)
        # A diagnostic run writes bulk as measured: no pace factor, quoted equals measured.
        unscaled = json.loads(json.dumps(acc))
        unscaled["ecu"] = {"quote_usage_factor": 1.25, "quote_ingest_factor": 1.0, "quote_lookback_days": 30}
        flat = raw_ingest_by_deployment(unscaled)
        self.assertIsNone(flat["factor"])
        self.assertAlmostEqual(flat["rows"][0]["measured"], 100.0)
        self.assertAlmostEqual(flat["total_measured"], flat["total_quoted"])
        flat_html = raw_ingest_section(unscaled)
        self.assertIn("The billing window does not scale it.", flat_html)
        self.assertNotIn("1.250000", flat_html)
        comp = json.loads(json.dumps(acc))
        comp["consolidation"] = {"ingest_basis": "compressioncalc_accounted_for"}
        self.assertAlmostEqual(raw_ingest_by_deployment(comp)["total_quoted"], 125.0)
        self.assertNotIn("× 0.60", raw_ingest_section(comp))
        self.assertEqual(raw_ingest_section({"solutions": {"by_deployment": []}}), "")

    def test_appendix_b_prints_formulas_and_skips_an_unpriced_solution(self):
        acc = _quote_account(g28=10, e73=0)
        acc["workload"] = {
            "window_days": 21,
            "indices": 40,
            "search": {
                "peak": {"qps": 12.5, "pct_hours_mo": 25.0},
                "nonpeak": {"qps": 4.0, "pct_hours_mo": 60.0},
                "idle_pct_hours_mo": 15.0,
            },
            "ingest": {"docs_per_sec": 8.0, "active_hours_mo": 500},
        }
        acc["sizing"]["consolidated"]["security"] = {"stored_gb": 0, "daily_raw_gb": 0, "deployments": 0}
        acc["sizing"]["estimators"]["security"] = {"status": "skipped — no security workload detected"}
        acc["sizing"]["consolidated"]["search"] = {
            "stored_gb": 400, "daily_raw_gb": 0, "retention_months": 4,
            "retention_months_measured": 3.7, "deployments": 1, "has_workload": True,
        }
        acc["sizing"]["estimators"]["search"]["status"] = "estimated"
        acc["sizing"]["estimators"]["search"]["store_scale"] = 0.6
        acc["sizing"]["ingest_basis"] = "compressioncalc_accounted_for"
        acc["consolidation"] = build_consolidation(acc, None)
        acc["consolidation"]["ingest_basis"] = "compressioncalc_accounted_for"
        html = render_appendix_html(acc)
        appendix_b = html.split("<h2>Appendix B</h2>", 1)[1]
        self.assertIn("Σ Δsearch_total ÷ 86,400", appendix_b)
        self.assertIn("percent ÷ 100 × 730", appendix_b)
        self.assertNotIn("0.60", appendix_b)
        self.assertIn("primaries.bulk.total_size_in_bytes", appendix_b)
        self.assertIn("primaries.store.size_in_bytes and is not this figure", appendix_b)
        self.assertIn("12.5 QPS", appendix_b)
        self.assertNotIn("Security bulk", appendix_b)
        self.assertNotIn("Security monthly", appendix_b)

    def test_a_30_day_roster_is_the_last_30_billed_days(self):
        days = [f"2026-10-{d:02d}" for d in range(1, 32)] + [f"2026-11-{d:02d}" for d in range(1, 11)]
        total = [1.0] * 40 + [0.0]
        old = [1.0 if i <= 9 else 0.0 for i in range(41)]
        current = [1.0 if value else 0.0 for value in total]
        org = {
            "range": {"start": "2025-11-11"},
            "chart": {
                "grain": "day",
                "days": days,
                "total": total,
                "series_names": ["old-elastic", "new-search", "Other"],
                "ecu_series": [old, current, [0.0] * 41],
            },
            "monthly": {
                "months": ["2026-09", "2026-10", "2026-11"],
                "by_deployment": {
                    "old-elastic": {"ecu": [0, 100, 0]},
                    "new-search": {"ecu": [0, 50, 20]},
                    "october-only": {"ecu": [0, 40, 0]},
                    "september-only": {"ecu": [10, 0, 0]},
                    "november-only": {"ecu": [0, 0, 5]},
                },
            },
        }
        active = active_deployment_set(org, 30)
        self.assertFalse(active["partial"])
        self.assertEqual(active["window_start"], "2026-10-11")
        self.assertEqual(active["window_end"], "2026-11-09")
        self.assertEqual(active["window_days"], 30)
        self.assertEqual(active["names"], ["new-search", "november-only", "october-only"])
        saved = dict(org)
        saved["chart"] = {
            "billed_window": {"start": "2026-10-11", "end": "2026-11-09", "days": 30, "names": ["kept"]},
        }
        exact = active_deployment_set(saved, 30)
        self.assertEqual(exact["names"], ["kept"])
        self.assertFalse(exact["partial"])

    def test_page_one_roster_defaults_to_the_last_90_billed_days(self):
        from datetime import date, timedelta
        first = date(2026, 7, 1)
        days = [(first + timedelta(days=i)).isoformat() for i in range(121)]
        total = [1.0] * 120 + [0.0]                       # the last day has no bill and is not in the window
        early = [1.0 if i < 20 else 0.0 for i in range(121)]     # stopped 100 days before the end
        recent = [1.0 if 40 <= i < 60 else 0.0 for i in range(121)]  # billed 60 to 80 days back
        steady = [1.0 if i < 120 else 0.0 for i in range(121)]
        org = {
            "range": {"start": "2025-11-11"},
            "chart": {"grain": "day", "days": days, "total": total,
                      "series_names": ["early", "recent", "steady", "Other"],
                      "ecu_series": [early, recent, steady, [0.0] * 121]},
            "monthly": {"months": ["2026-07", "2026-08", "2026-09", "2026-10"],
                        "by_deployment": {"early": {"ecu": [20, 0, 0, 0]}, "recent": {"ecu": [0, 20, 0, 0]},
                                          "steady": {"ecu": [31, 31, 30, 28]}}},
        }
        active = active_deployment_set(org)
        self.assertEqual(active["window_days"], 90)
        self.assertEqual(active["window_end"], days[119])
        self.assertEqual(active["window_start"], days[30])
        # "recent" has no bill in the last 30 days and is on the 90-day roster. "early" is off both.
        self.assertEqual(active["names"], ["recent", "steady"])
        self.assertEqual(active_deployment_set(org, 30)["names"], ["steady"])
        # A roster saved for 90 days is used as is. One saved only for 30 days is not stretched to 90.
        saved = dict(org)
        saved["chart"] = dict(org["chart"], billed_windows={"90": {"start": days[30], "end": days[119], "days": 90, "names": ["kept"]}})
        self.assertEqual(active_deployment_set(saved)["names"], ["kept"])
        legacy = dict(org)
        legacy["chart"] = dict(org["chart"], billed_window={"start": days[90], "end": days[119], "days": 30, "names": ["thirty-only"]})
        self.assertEqual(active_deployment_set(legacy)["names"], ["recent", "steady"])
        self.assertEqual(active_deployment_set(legacy, 30)["names"], ["thirty-only"])

    def test_quote_window_defaults_to_90_days(self):
        acc = _quote_account(g28=10, e73=0)
        acc["ecu"]["daily_totals"] = [1.0] * 275 + [0.5] * 90 + [0.0]
        apply_quote_lookback(acc)
        self.assertEqual(acc["ecu"]["quote_lookback_days"], 90)
        self.assertAlmostEqual(acc["ecu"]["quote_monthly_ecu"], round(0.5 * 30.416, 2))

    def test_k360_backup_ingest_still_takes_the_billing_pace(self):
        acc = _quote_account(g28=10, e73=0)
        acc["sizing"]["ingest_source"] = "k360"
        acc["ecu"]["daily_totals"] = [1.0] * 335 + [0.2] * 30 + [0.0]
        factor = apply_quote_lookback(acc, 30)
        expected = 0.2 / (10 / 30.416)
        self.assertAlmostEqual(acc["ecu"]["quote_ingest_factor"], factor, places=6)
        self.assertAlmostEqual(
            acc["sizing"]["consolidated"]["observability"]["daily_raw_gb"], round(10 * expected, 3), places=3,
        )
        apply_quote_lookback(acc, 30)
        self.assertAlmostEqual(
            acc["sizing"]["consolidated"]["observability"]["daily_raw_gb"], round(10 * expected, 3), places=3,
        )

    def test_default_lookback_prices_ech_at_30_days_and_leaves_measured_bulk_alone(self):
        acc = _quote_account(g28=10, e73=0)
        acc["ecu"]["last_30d_daily_avg"] = 0.2
        acc["ecu"]["daily_totals"] = [1.0] * 335 + [0.2] * 30 + [0.0]
        acc["workload"] = {"ingest": {"docs_per_sec": 100.0}}
        acc["solutions"]["by_deployment"] = [{"name": "d", "daily_raw_gb": 10.0, "compressioncalc_accounted_for": 6.0}]
        factor = apply_quote_lookback(acc, 30)
        expected = 0.2 / (10 / 30.416)
        # The billing pace is still the ECH factor. It no longer touches measured bulk.
        self.assertAlmostEqual(factor, expected, places=4)
        self.assertEqual(acc["ecu"]["quote_ingest_factor"], 1.0)
        self.assertEqual(acc["sizing"]["consolidated"]["observability"]["daily_raw_gb"], 10)
        self.assertEqual(acc["sizing"]["consolidated"]["security"]["daily_raw_gb"], 4)
        self.assertEqual(acc["solutions"]["by_deployment"][0]["daily_raw_gb"], 10.0)
        self.assertEqual(acc["solutions"]["by_deployment"][0]["compressioncalc_accounted_for"], 6.0)
        # Billing pace scales ECH only. Search docs/s stays the measured rate.
        self.assertEqual(acc["workload"]["ingest"]["docs_per_sec"], 100)
        again = apply_quote_lookback(acc, 30)
        self.assertAlmostEqual(again, factor, places=4)
        self.assertEqual(acc["sizing"]["consolidated"]["observability"]["daily_raw_gb"], 10)
        self.assertEqual(acc["workload"]["ingest"]["docs_per_sec"], 100)
        with self.assertRaises(ValueError):
            apply_quote_lookback(acc, 366)
        acc["consolidation"] = build_consolidation(acc, None)
        self.assertAlmostEqual(acc["consolidation"]["basis"]["ech_monthly_ecu"], round(0.2 * 30.416, 2))
        html = render_consolidation_html(acc)
        header = html.split("</header>", 1)[0]
        self.assertIn("30-day lookback", header)
        self.assertNotIn("complete-month", header)
        self.assertIn("Each is 30 days of complete billing.", html)
        self.assertIn("30-day lookback", html)
        self.assertIn("Last 30 days of billed usage", html)
        self.assertIn("ECH, last 30 billed days", html)
        self.assertIn("Serverless, last 30 billed days", html)
        build = html.split("What you pay for today", 1)[1].split("<h2>", 1)[0]
        self.assertIn("Full lookback", build)
        self.assertNotIn("ECH today", build)

    def test_cover_flips_reduction_to_increase_when_serverless_costs_more(self):
        acc = _quote_account(g28=10, e73=0)
        _stamp_reconciled_billing(acc)
        acc["sizing"]["quote_options"] = {"ech_scope": "all", "keep_serverless_spend": True, "min_priced_ecu_pct": 90, "unmeasured": "exclude"}
        acc["consolidation"] = build_consolidation(acc, None)
        html = render_consolidation_html(acc)
        cover = html.split("<section class='sec newpage'>", 1)[0]
        sv = acc["consolidation"]["savings"]
        self.assertLess(sv["list_mo"], 0)
        self.assertIn("estimated cost increase from", cover)
        self.assertIn("Estimated monthly increase versus ECH billed cost", cover)
        self.assertIn("Estimated increase versus ECH billed cost", cover)
        self.assertNotIn("Estimated monthly reduction", cover)
        self.assertIn("class='up'", cover)
        self.assertNotIn("class='down'", cover.split("<style>")[-1].split("</style>")[-1])
        self.assertNotIn("-$", cover.split("</style>")[-1])

    def test_cover_keeps_reduction_when_serverless_costs_less(self):
        acc = _quote_account(g28=10, e73=0)
        _stamp_reconciled_billing(acc)
        acc["sizing"]["quote_options"] = {"ech_scope": "all", "keep_serverless_spend": True, "min_priced_ecu_pct": 90, "unmeasured": "exclude"}
        acc["consolidation"] = build_consolidation(acc, None)
        sv = acc["consolidation"]["savings"]
        sv["list_mo"], sv["list_pct"] = 50.0, 20.0
        cover = render_consolidation_html(acc).split("<section class='sec newpage'>", 1)[0]
        self.assertIn("estimated savings from", cover)
        self.assertIn("Estimated monthly reduction versus ECH billed cost", cover)
        self.assertIn("class='down'", cover.split("</style>")[-1])
        self.assertNotIn("class='up'", cover.split("</style>")[-1])

    def test_ech_dollars_are_the_k360_billed_cost_not_an_arr_rate(self):
        # ARR 1825 over a commit of 10 ECU/day is $0.50 per ECU. It must not touch the ECH dollars.
        acc = _quote_account(g28=10, e73=0)
        _stamp_reconciled_billing(acc)
        acc["sizing"]["quote_options"] = {"ech_scope": "all", "keep_serverless_spend": True, "min_priced_ecu_pct": 90, "unmeasured": "exclude"}
        acc["meta"]["org"]["ARR"] = 1825
        acc["ecu"]["contract"] = {"commit_pace_ecu_per_day": 10}
        cons = acc["consolidation"] = build_consolidation(acc, None)
        sv = cons["savings"]
        self.assertEqual(sv["ech_basis"], "k360_cost")
        self.assertEqual(sv["ech_list_mo"], cons["basis"]["ech_monthly_ecu"])
        self.assertAlmostEqual(sv["list_mo"], sv["ech_list_mo"] - sv["serverless_mo"], places=2)
        for key in ("ech_contract_mo", "cost_mo", "cost_yr", "cost_pct", "below_list_mo"):
            self.assertNotIn(key, sv)
        self.assertIsNone(cons["contract_rate"]["implied_usd_per_ecu"])
        self.assertEqual(cons["contract_rate"]["basis"], "k360_cost")
        self.assertTrue(all("ech_cost_mo" not in row for row in cons["by_deployment"]))
        self.assertTrue(all("ech_cost_mo" not in row and "save_vs_contract_mo" not in row for row in cons["sensitivity"]["fleet"]))
        html = render_consolidation_html(acc)
        self.assertIn("ECH billed cost", html)
        for gone in ("ECH at contract rate", "Contract rate $", "at the contract rate", "Savings vs. contract rate", "ECH at list", "$1 per ECU"):
            self.assertNotIn(gone, html)
        brief = consolidation_brief(acc)
        self.assertEqual(brief["savings"]["ech_list_mo"], sv["ech_list_mo"])
        self.assertEqual(brief["savings"]["list_mo"], sv["list_mo"])
        self.assertEqual(brief["savings"]["ech_basis"], "k360_cost")

    def test_cover_stays_on_the_complete_month_average_without_a_30_day_rate(self):
        acc = _quote_account(g28=10, e73=0)
        acc["consolidation"] = build_consolidation(acc, None)
        html = render_consolidation_html(acc)
        header = html.split("</header>", 1)[0]
        self.assertIn("complete-month avg", header)
        self.assertIn("ECH cost today vs. the serverless estimate", html)
        self.assertNotIn("last 30 billed days", html)
        build = html.split("What you pay for today", 1)[1].split("<h2>", 1)[0]
        self.assertIn("Full lookback", build)
        self.assertNotIn("30-day lookback", build)
        self.assertNotIn("ECH today", build)


class PerClusterPlanTests(unittest.TestCase):
    def _sz(self):
        def bar(label, groups):
            return {"label": label, "projects": len(groups), "monthly": sum(g["monthly"] for g in groups), "groups": groups}
        return {"deployment_plan": {"bars": [
            bar("Ceiling", [{"names": ["a"], "monthly": 90.0}, {"names": ["b"], "monthly": 9.0}, {"names": ["c"], "monthly": 1.0}]),
            bar("Floor", [{"names": ["a", "b", "c"], "monthly": 80.0}]),
        ]}}

    def _acc(self):
        return {"solutions": {"by_deployment": [
            {"name": "a", "solution": "observability", "daily_raw_gb": 80},
            {"name": "b", "solution": "observability", "daily_raw_gb": 15},
            {"name": "c", "solution": "observability", "daily_raw_gb": 5},
        ]}, "cloud": {"by_deployment": [{"name": "a", "region": "eastus"}]}}

    def test_each_cluster_is_priced_alone_then_packed_to_the_floor(self):
        from consolidation import per_cluster_plan
        plan = per_cluster_plan(self._sz(), self._acc(), None)
        rows = {r["name"]: r for r in plan["rows"]}
        self.assertEqual([r["name"] for r in plan["rows"]], ["a", "b", "c"])
        self.assertEqual(rows["a"]["steps"][0]["monthly"], 90.0)
        self.assertEqual(rows["a"]["steps"][1]["monthly"], 64.0)
        self.assertEqual(rows["b"]["steps"][1]["pack"], 3)
        for i, step in enumerate(plan["steps"]):
            self.assertAlmostEqual(sum(r["steps"][i]["monthly"] for r in plan["rows"]), step["monthly"], places=1)

    def test_zero_bulk_with_a_bundle_is_not_sized_and_no_bundle_is_flagged(self):
        from consolidation import per_cluster_plan
        from render_pdf import per_cluster_section
        acc = self._acc()
        for d in acc["solutions"]["by_deployment"]:
            d["ingest_source"] = "diagnostics"
        acc["solutions"]["by_deployment"][1].update({"daily_raw_gb": 0, "ingest_source": "diagnostics"})
        acc["solutions"]["by_deployment"][2].update({"daily_raw_gb": 0, "ingest_source": "active_no_bundle"})
        plan = per_cluster_plan(self._sz(), acc, None)
        rows = {r["name"]: r for r in plan["rows"]}
        self.assertEqual((rows["b"]["status"], rows["c"]["status"]), ("no_bulk", "missing_diag"))
        self.assertEqual(rows["a"]["steps"][1]["monthly"], 80.0)
        self.assertIsNone(rows["b"]["steps"][1]["monthly"])
        self.assertEqual([r["name"] for r in plan["rows"]][0], "a")
        html = per_cluster_section({"per_cluster_plan": plan, "deployment_plan": [1]})
        self.assertIn("not sized", html)
        self.assertIn("missing diagnostic", html)

    def test_a_long_fleet_folds_its_smallest_clusters_into_one_row(self):
        from render_pdf import per_cluster_section, PER_CLUSTER_MAX_ROWS
        rows = [{"name": f"c{i}", "solution": "search", "region": "r", "bulk_gb_day": 1,
                 "steps": [{"monthly": 100.0 - i, "pack": 1}]} for i in range(PER_CLUSTER_MAX_ROWS + 10)]
        plan = {"steps": [{"label": "Ceiling", "projects": len(rows), "monthly": 1}], "rows": rows}
        html = per_cluster_section({"per_cluster_plan": plan, "deployment_plan": [1]})
        self.assertIn("11 smaller clusters", html)
        self.assertNotIn(">c45<", html)

    def test_unsized_clusters_are_never_folded_into_a_zero_dollar_row(self):
        from render_pdf import per_cluster_section, PER_CLUSTER_MAX_ROWS
        sized = [{"name": f"c{i}", "solution": "observability", "region": "r", "bulk_gb_day": 1, "status": "sized",
                  "steps": [{"monthly": 100.0 - i, "pack": 1}]} for i in range(PER_CLUSTER_MAX_ROWS)]
        missing = [{"name": f"m{i}", "solution": "observability", "region": "r", "bulk_gb_day": 0, "status": "missing_diag",
                    "steps": [{"monthly": None, "pack": 1}]} for i in range(20)]
        plan = {"steps": [{"label": "Ceiling", "projects": len(sized) + 20, "monthly": 1}], "rows": sized + missing}
        html = per_cluster_section({"per_cluster_plan": plan, "deployment_plan": [1]})
        self.assertIn("smaller clusters", html)
        self.assertIn("more clusters not sized", html)
        self.assertIn("Not sized and not in the table:", html)
        self.assertIn("m19 (missing diagnostic)", html)

    def test_a_search_project_is_shared_by_stored_gb(self):
        from consolidation import per_cluster_plan
        acc = {"solutions": {"by_deployment": [
            {"name": "big", "solution": "search", "gb": 900, "daily_raw_gb": 0, "ingest_source": "diagnostics"},
            {"name": "small", "solution": "search", "gb": 100, "daily_raw_gb": 5, "ingest_source": "diagnostics"},
            {"name": "empty", "solution": "search", "gb": 0, "daily_raw_gb": 0, "ingest_source": "diagnostics"},
        ]}}
        sz = {"deployment_plan": {"bars": [
            {"label": "Floor", "projects": 1, "monthly": 1000, "groups": [{"names": ["big", "small", "empty"], "monthly": 1000}]},
        ]}}
        plan = per_cluster_plan(sz, acc, None)
        rows = {r["name"]: r for r in plan["rows"]}
        # The cluster with no write-index bulk holds 90% of the store and carries 90% of the project.
        self.assertEqual(rows["big"]["steps"][0]["monthly"], 900.0)
        self.assertEqual(rows["small"]["steps"][0]["monthly"], 100.0)
        self.assertEqual((rows["big"]["status"], rows["big"]["share_basis"]), ("sized", "stored GB"))
        self.assertEqual(rows["empty"]["status"], "no_bulk")
        self.assertEqual(plan["unallocated"], [0.0])

    def test_no_plan_when_the_bars_have_no_groups(self):
        from consolidation import per_cluster_plan
        sz = self._sz()
        sz["deployment_plan"]["bars"][0].pop("groups")
        self.assertIsNone(per_cluster_plan(sz, self._acc(), None))

    def test_page_lists_clusters_with_grey_rows_and_totals(self):
        from consolidation import per_cluster_plan
        from render_pdf import per_cluster_section
        plan = per_cluster_plan(self._sz(), self._acc(), None)
        html = per_cluster_section({"per_cluster_plan": plan, "deployment_plan": [1]})
        self.assertIn("Serverless cost per cluster", html)
        self.assertIn("Floor, 1 project", html)
        self.assertIn("(of 3)", html)
        self.assertEqual(html.count("background:#EEF0F3"), 0)
        self.assertIn("Total", html)
        self.assertEqual(per_cluster_section({"per_cluster_plan": plan}), "")


class EchScopeTests(unittest.TestCase):
    """Which billed cost is the ECH side of the comparison, and how much of it has a serverless price."""

    def _account(self, **options) -> dict:
        return scope_account(**options)

    def test_priced_scope_compares_only_deployments_with_a_serverless_price(self):
        acc = self._account(ech_scope="priced", keep_serverless_spend=False, min_priced_ecu_pct=90)
        cons = build_consolidation(acc, None)
        scope = cons["ech_scope"]
        month = 30.416
        self.assertAlmostEqual(scope["window_mo"], 10 * month, places=1)
        self.assertAlmostEqual(scope["priced_mo"], 6 * month, places=1)            # o11y 5 + sec 1
        self.assertAlmostEqual(scope["unpriced_mo"], 2 * month, places=1)
        self.assertAlmostEqual(scope["serverless_mo"], 1 * month, places=1)
        self.assertAlmostEqual(scope["other_mo"], 1 * month, places=1)             # off-roster 0.5 + unnamed 0.5
        self.assertAlmostEqual(scope["in_comparison_mo"], 6 * month, places=1)
        self.assertEqual([row["name"] for row in scope["unpriced"]], ["nobundle"])
        self.assertEqual(scope["unpriced"][0]["reason"], "no diagnostic bundle")
        self.assertEqual((scope["priced_deployments"], scope["unpriced_deployments"]), (2, 1))
        self.assertAlmostEqual(scope["priced_share_pct"], 75.0, places=1)          # 6 of the 8 a day that ECH deployments bill
        sv = cons["savings"]
        # The headline ECH is the highest of the last complete months, the window average stays beside it.
        self.assertAlmostEqual(sv["ech_window_mo"], 6 * month, places=1)
        peak = max(row["cost"] for row in cons["ech_recent_months_priced"]["months"])
        self.assertAlmostEqual(sv["ech_list_mo"], peak, places=2)
        self.assertGreaterEqual(sv["ech_list_mo"], sv["ech_window_mo"] - 1e-6)
        self.assertAlmostEqual(sv["list_mo"], sv["ech_list_mo"] - sv["serverless_mo"], places=2)
        self.assertAlmostEqual(cons["basis"]["ech_window_ecu"], 10 * month, places=1)
        # 75% is under the 90% bar: the check fails, and one failed check fails the quote.
        row = next(r for r in cons["integrity"]["checks"] if r["check"] == "Priced share")
        self.assertEqual(row["score"], 0.75)
        self.assertFalse(row["passed"])
        self.assertFalse(cons["integrity"]["passed"])
        html = render_consolidation_html({**acc, "consolidation": cons})
        self.assertIn("2 deployments that got a serverless price", html)
        self.assertIn("Not compared:", html)
        self.assertIn("nobundle (no diagnostic bundle", html)
        self.assertEqual(consolidation_brief({**acc, "consolidation": cons})["ech_scope"]["scope"], "priced")

    def test_all_scope_drops_existing_serverless_spend_unless_it_is_kept(self):
        month = 30.416
        dropped = build_consolidation(self._account(ech_scope="all", keep_serverless_spend=False), None)
        self.assertAlmostEqual(dropped["savings"]["ech_list_mo"], 9 * month, places=1)
        self.assertIn("so the saving is overstated by their bill", " ".join(dropped["notes"]))
        kept = build_consolidation(self._account(ech_scope="all", keep_serverless_spend=True), None)
        self.assertAlmostEqual(kept["savings"]["ech_list_mo"], 10 * month, places=1)
        # An account with no options is one written before they existed: the whole window, as it was priced then.
        legacy = build_consolidation(self._account(), None)
        self.assertAlmostEqual(legacy["savings"]["ech_list_mo"], 10 * month, places=1)
        self.assertEqual(legacy["ech_scope"]["scope"], "all")

    def test_the_priced_share_bar_is_a_parameter(self):
        loose = build_consolidation(self._account(ech_scope="priced", min_priced_ecu_pct=70), None)
        row = next(r for r in loose["integrity"]["checks"] if r["check"] == "Priced share")
        self.assertTrue(row["passed"])
        self.assertIn("The bar is 70%", row["detail"])

    def test_a_rejected_solution_is_not_priced(self):
        acc = self._account(ech_scope="priced")
        acc["sizing"]["estimators"]["security"]["readback"]["cps_addon_monthly"] = 25      # E73 blocks Security
        cons = build_consolidation(acc, None)
        reasons = {row["name"]: row["reason"] for row in cons["ech_scope"]["unpriced"]}
        self.assertEqual(reasons["sec"], "Security has no accepted estimator read-back")
        self.assertAlmostEqual(cons["ech_scope"]["priced_mo"], 5 * 30.416, places=1)

    def test_no_scope_without_per_deployment_months(self):
        acc = _quote_account(g28=10, e73=0)
        cons = build_consolidation(acc, None)
        self.assertEqual(cons["ech_scope"]["status"], "unavailable")
        row = next(r for r in cons["integrity"]["checks"] if r["check"] == "Priced share")
        self.assertFalse(row["passed"])

    def test_flag_defaults(self):
        import run_account_analysis as ra
        from run_consolidation import quote_options_from
        args = ra.parse_args(["--org", "X"])
        self.assertEqual(quote_options_from(args), {
            "ech_scope": "priced", "unmeasured": "exclude", "min_priced_ecu_pct": 90.0, "keep_serverless_spend": False,
        })
        self.assertEqual(args.lookback_days, 90)
        with self.assertRaises(SystemExit):
            ra.parse_args(["--org", "X", "--unmeasured", "guess"])


class ExcludeDeploymentTests(unittest.TestCase):
    def _acc(self):
        return {
            "meta": {"run_key": "Acme_2026-11-12"},
            "ecu": {
                "monthly": {"months": ["2026-09", "2026-10", "2026-11"], "totals": [100.0, 100.0, 50.0], "partial_months": ["2026-11"]},
                "monthly_avg_complete_months": 100.0, "monthly_avg_all": 83.33, "total_lookback": 250.0, "total_lookback_ech_named": 250.0,
                "daily_days": ["2026-10-30", "2026-10-31", "2026-11-01"], "daily_totals": [4.0, 4.0, 2.0],
                "daily_avg": 3.33, "daily_avg_active_days": 3.33, "last_30d_total": 10.0, "last_30d_daily_avg": 3.33,
                "monthly_peak": {"month": "2026-09", "ecu": 100.0}, "monthly_low": {"month": "2026-11", "ecu": 50.0},
                "daily_peak": {"day": "2026-10-30", "ecu": 4.0},
            },
            "deployments": {"count": 3, "ech_count": 3, "top": [{"name": "keep"}, {"name": "drop"}], "active": {"names": ["keep", "drop"], "count": 2}},
            "solutions": {"by_deployment": [{"name": "keep", "platform": "ech"}, {"name": "drop", "platform": "ech"}]},
            "storage": {"by_deployment": [{"name": "keep"}, {"name": "drop"}], "size_gaps": [{"name": "drop"}]},
        }

    def test_ids_must_be_deployment_ids(self):
        from exclusions import parse_ids
        good = "A" * 32
        self.assertEqual(parse_ids([good, good.lower() + "," + "b" * 32]), ["a" * 32, "b" * 32])
        with self.assertRaises(SystemExit):
            parse_ids(["not-an-id"])

    def test_unknown_id_stops_the_run(self):
        from exclusions import resolve_names
        with self.assertRaises(SystemExit):
            resolve_names(["a" * 32], {"b" * 32: "other"})
        self.assertEqual(resolve_names(["a" * 32], {"a" * 32: "drop"}), [{"id": "a" * 32, "name": "drop"}])

    def test_excluded_deployment_leaves_billing_roster_and_counts(self):
        from exclusions import apply_exclusions
        acc = self._acc()
        org = {"monthly": {"by_deployment": {"drop": {"months": ["2026-09", "2026-10", "2026-11"], "ecu": [40.0, 25.0, 10.0]}}}}
        rec = apply_exclusions(acc, org, [{"id": "a" * 32, "name": "drop"}])
        e = acc["ecu"]
        self.assertEqual(e["monthly"]["totals"], [60.0, 75.0, 40.0])
        self.assertEqual(rec["ecu_removed_over_lookback"], 75.0)
        self.assertEqual(e["daily_totals"], [4.0, 4.0, 2.0])
        self.assertEqual(e["monthly_avg_complete_months"], 67.5)
        self.assertEqual(acc["deployments"]["count"], 2)
        self.assertEqual(acc["deployments"]["active"]["names"], ["keep"])
        self.assertEqual([d["name"] for d in acc["solutions"]["by_deployment"]], ["keep"])
        self.assertEqual(acc["storage"]["size_gaps"], [])
        self.assertEqual(acc["meta"]["excluded_deployments"]["deployments"][0]["name"], "drop")

    def test_an_excluded_id_removes_its_own_label_not_the_deployment_that_shares_its_name(self):
        from exclusions import apply_exclusions
        acc = self._acc()
        a, b = "a" * 32, "b" * 32
        acc["deployments"]["active"]["names"] = ["prod [aaaaaaaa]", "prod [bbbbbbbb]"]
        acc["deployments"]["top"] = [{"name": "prod [aaaaaaaa]"}, {"name": "prod [bbbbbbbb]"}]
        acc["solutions"]["by_deployment"] = [{"name": "prod [aaaaaaaa]", "platform": "ech"}, {"name": "prod [bbbbbbbb]", "platform": "ech"}]
        acc["storage"] = {"by_deployment": [{"name": "prod [aaaaaaaa]"}, {"name": "prod [bbbbbbbb]"}], "size_gaps": []}
        org = {"deployment_ids": {"prod [aaaaaaaa]": a, "prod [bbbbbbbb]": b},
               "monthly": {"by_deployment": {"prod [bbbbbbbb]": {"months": ["2026-09", "2026-10", "2026-11"], "ecu": [40.0, 25.0, 10.0]}}}}
        # The manifest and the admin list know the deployment by its name, which both share.
        rec = apply_exclusions(acc, org, [{"id": b, "name": "prod"}])
        self.assertEqual([d["name"] for d in acc["solutions"]["by_deployment"]], ["prod [aaaaaaaa]"])
        self.assertEqual(acc["deployments"]["active"]["names"], ["prod [aaaaaaaa]"])
        self.assertEqual(acc["ecu"]["monthly"]["totals"], [60.0, 75.0, 40.0])
        self.assertEqual(rec["ecu_removed_over_lookback"], 75.0)

    def test_a_report_without_the_id_map_still_excludes_by_name(self):
        from exclusions import apply_exclusions
        acc = self._acc()
        apply_exclusions(acc, {"monthly": {"by_deployment": {}}}, [{"id": "a" * 32, "name": "drop"}])
        self.assertEqual([d["name"] for d in acc["solutions"]["by_deployment"]], ["keep"])

    def test_monitoring_clusters_are_resolved_to_ids_through_their_labels(self):
        from exclusions import ids_for_names
        a, b = "a" * 32, "b" * 32
        labels = {"monitoring [aaaaaaaa]": a, "monitoring [bbbbbbbb]": b, "solo-monitoring": "c" * 32}
        ids, unresolved = ids_for_names(list(labels), {a: "monitoring", b: "monitoring", "c" * 32: "solo-monitoring"}, labels)
        self.assertEqual(sorted(ids), sorted(labels.values()))
        self.assertEqual(unresolved, [])
        # With no map (an old report) a name shared by several deployments still gives every id.
        ids, unresolved = ids_for_names(["monitoring"], {a: "monitoring", b: "monitoring"})
        self.assertEqual(sorted(ids), [a, b])

    def test_diagnostics_rows_of_excluded_ids_are_not_parsed(self):
        import admin_diags
        self.assertIn("exclude_ids", admin_diags.parse_diagnostics.__code__.co_varnames)
        self.assertIn("exclude_ids", admin_diags.pull_diagnostics.__code__.co_varnames)

    def test_cover_names_excluded_deployments(self):
        from render_pdf import _excluded_notes
        self.assertEqual(_excluded_notes(None), [])
        note = _excluded_notes({"deployments": [{"id": "a" * 32, "name": "drop"}]})[0]
        self.assertIn("drop", note)
        self.assertIn("Excluded by id", note)


class MonitoringExclusionTests(unittest.TestCase):
    def test_monitoring_is_a_name_part(self):
        from exclusions import is_monitoring_name, monitoring_names
        for name in ("monitoring", "prod-monitoring", "ES_Monitoring_01", "stack monitoring"):
            self.assertTrue(is_monitoring_name(name), name)
        for name in ("monitor", "monitoringx", "demonitoring", "search-prod", "", None):
            self.assertFalse(is_monitoring_name(name), name)
        self.assertEqual(monitoring_names(["a", "monitoring", "monitoring", "b-monitoring"]), ["monitoring", "b-monitoring"])

    def test_ids_follow_names_and_report_the_unresolved(self):
        from exclusions import ids_for_names
        ids, missing = ids_for_names(["m1", "m2", "gone"], {"A" * 32: "m1", "b" * 32: "m1", "c" * 32: "m2", "d" * 32: "other"})
        self.assertEqual(ids, ["a" * 32, "b" * 32, "c" * 32])
        self.assertEqual(missing, ["gone"])

    def test_auto_exclusion_is_consolidation_only_and_can_be_kept(self):
        import run_account_analysis as ra
        acc = {"solutions": {"by_deployment": [{"name": "monitoring", "platform": "ech"}, {"name": "prod", "platform": "ech"}]}}
        args = type("A", (), {"diags_dir": None, "org_id": None, "exclude_ids": None})()
        with mock.patch.object(ra, "load_id_to_name", return_value={"a" * 32: "monitoring"}):
            self.assertEqual(ra.auto_exclude_monitoring(args, {}, {}, acc), [])           # account summary: off
            args.auto_exclude_monitoring = True
            self.assertEqual(ra.auto_exclude_monitoring(args, {}, {}, acc), ["monitoring"])
            self.assertEqual(args.exclude_ids, ["a" * 32])
        keep = ra.parse_args(["--org", "X", "--keep-monitoring"])
        self.assertTrue(keep.keep_monitoring)


class OverheadBucketTests(unittest.TestCase):
    def test_buckets_do_not_overlap_when_the_tail_line_is_low(self):
        """A 1% line under 5k used to put the last two buckets on top of the first two."""
        acc = _quote_account(g28=10, e73=0)
        acc["ecu"]["total_lookback"] = 200_000          # 1% = 2,000, between the 1k and 5k edges
        acc["solutions"]["by_deployment"] = [
            {"name": f"d{i}", "solution": "observability", "platform": "ech", "ecu": ecu, "gb": 1}
            for i, ecu in enumerate([500, 1_500, 3_000, 9_000, 60_000])
        ]
        buckets = build_consolidation(acc, None)["overhead_buckets"]
        counted = sum(b["deployments"] for b in buckets)
        self.assertEqual(counted, 5, f"deployments counted more than once: {buckets}")
        edges = [b["bucket"] for b in buckets]
        self.assertEqual(len(edges), len(set(edges)))


class ReconciliationWindowTests(unittest.TestCase):
    """Mismatches outside the quote window must not withhold the ECH comparison."""

    REASON = "deployment costs do not reconcile to org daily billing on {} day(s)"

    def _acc(self, bad_days, reason=None, days=120):
        labels = [f"d{i:03d}" for i in range(days)]
        mm = [{"day": labels[i]} for i in bad_days]
        return {"ecu": {"daily_days": labels, "daily_deployment_costs": {
            "days": labels, "complete": False,
            "status": {"complete": False, "reason": reason or self.REASON.format(len(mm)), "reconciliation_mismatches": mm}}}}

    def _run(self, acc, window=90):
        from analyze import relax_reconciliation
        relax_reconciliation(acc, window)
        return acc["ecu"]["daily_deployment_costs"]

    def test_mismatches_only_before_the_window_are_accepted(self):
        d = self._run(self._acc(range(0, 25)))
        self.assertTrue(d["complete"] and d["status"]["complete"])
        self.assertEqual(d["status"]["reconciliation_relaxed"]["mismatch_days_in_window"], 0)

    def test_four_in_ninety_days_is_inside_five_percent(self):
        d = self._run(self._acc([116, 117, 118, 119]))
        self.assertTrue(d["complete"])
        self.assertEqual(d["status"]["reconciliation_relaxed"]["mismatch_days_in_window"], 4)

    def test_five_in_ninety_days_is_over_five_percent(self):
        self.assertFalse(self._run(self._acc(range(115, 120)))["complete"])

    def test_another_incomplete_reason_is_never_relaxed(self):
        acc = self._acc([], reason="page cap hit; " + self.REASON.format(3))
        self.assertFalse(self._run(acc)["complete"])


class PeakMonthHeadlineTests(unittest.TestCase):
    MONTHS = {"months": [
        {"month": "2026-09", "cost": 685.03, "stays_on_ech": 2425.09},
        {"month": "2026-10", "cost": 8138.43, "stays_on_ech": 3570.92},
        {"month": "2026-11", "cost": 14256.55, "stays_on_ech": 4544.05},
    ]}

    def build(self):
        savings = {"serverless_mo": 10036.27, "ech_list_mo": 7792.18, "list_mo": -2244.09, "list_pct": -28.8}
        support = {"stays_on_ech_mo": 3534.91, "with_stays": {"old": True}}
        model = {"floor": {"serverless_mo": 7623.51, "list_mo": 168.67, "with_stays": {"old": True}}}
        return savings, support, model

    def test_headline_is_the_peak_month_not_the_average(self):
        from consolidation_headline import apply_peak_month
        savings, support, model = self.build()
        peak = apply_peak_month(savings, support, model, self.MONTHS)
        self.assertEqual(peak["month"], "2026-11")
        self.assertEqual(savings["ech_list_mo"], 14256.55)
        self.assertEqual(savings["ech_window_mo"], 7792.18)
        self.assertAlmostEqual(savings["list_mo"], 14256.55 - 10036.27, places=2)
        self.assertGreater(savings["list_mo"], 0)  # a reduction against the peak, an increase against the average
        self.assertAlmostEqual(savings["list_pct"], 29.6, places=1)

    def test_with_stays_and_the_floor_use_the_same_month(self):
        from consolidation_headline import apply_peak_month
        savings, support, model = self.build()
        apply_peak_month(savings, support, model, self.MONTHS)
        self.assertAlmostEqual(support["with_stays"]["ech_today_mo"], 14256.55 + 4544.05, places=2)
        self.assertAlmostEqual(support["with_stays"]["serverless_plus_stays_mo"], 10036.27 + 4544.05, places=2)
        self.assertAlmostEqual(model["floor"]["list_mo"], 14256.55 - 7623.51, places=2)
        self.assertEqual(support["stays_on_ech_mo"], 3534.91)  # the per-deployment callout keeps its own figure

    def test_nothing_changes_without_priced_months(self):
        from consolidation_headline import apply_peak_month
        savings, support, model = self.build()
        before = dict(savings)
        self.assertIsNone(apply_peak_month(savings, support, model, {"months": []}))
        self.assertEqual(savings, before)


class BillingWindowPeakTests(unittest.TestCase):
    def test_an_unstable_window_passes_when_the_headline_is_the_peak_month(self):
        from quote_checks import _billing_window_row
        months = [{"month": "2026-09", "cost": 685.03}, {"month": "2026-10", "cost": 8138.43}, {"month": "2026-11", "cost": 14256.55}]
        unstable = {"months": months, "stable": False}
        # Neither shape blocks the quote: the comparison is already the latest month. Both are warnings.
        plain = _billing_window_row(unstable)
        self.assertTrue(plain["passed"])
        self.assertTrue(plain["warning"])
        peak = _billing_window_row({**unstable, "comparison_basis": "peak_complete_month"})
        self.assertTrue(peak["passed"])
        self.assertTrue(peak["warning"])
        self.assertEqual(peak["score"], 1.0)
        self.assertIn("highest month", peak["detail"])


class ComparisonBasisInTheBriefTests(unittest.TestCase):
    """`ech_recent_months_priced` names the figure the cover compares, and agrees with `savings.ech_peak`."""

    def window(self, costs, stable, comparison=None, basis="three_complete_months"):
        months = [{"month": f"2026-{9 + i:02d}", "cost": c, "stays_on_ech": 0} for i, c in enumerate(costs)]
        return {"months": months, "stable": stable, "average": sum(costs) / len(costs), "comparison": comparison, "comparison_basis": basis}

    def run_peak(self, priced):
        from consolidation_headline import apply_peak_month
        savings = {"serverless_mo": 80000.0, "ech_list_mo": 95000.0, "list_mo": 15000.0, "list_pct": 15.8}
        peak = apply_peak_month(savings, {}, {"floor": {}}, priced)
        return savings, peak

    def test_a_stable_window_no_longer_says_three_month_average(self):
        priced = self.window([90000.0, 95000.0, 100000.0], True, comparison=95000.0)
        savings, peak = self.run_peak(priced)
        self.assertEqual(savings["ech_list_mo"], 100000.0)
        self.assertEqual(priced["comparison"], 100000.0)
        self.assertEqual(priced["comparison_basis"], "peak_complete_month")
        self.assertEqual(priced["comparison_basis"], peak["basis"])
        self.assertEqual(priced["average"], 95000.0)  # the average stays on the record

    def test_a_bill_that_fell_back_says_latest_complete_month(self):
        priced = self.window([120000.0, 118000.0, 70000.0], False, comparison=70000.0, basis="latest_complete_month")
        savings, peak = self.run_peak(priced)
        self.assertEqual(priced["comparison"], 70000.0)
        self.assertEqual(priced["comparison_basis"], "latest_complete_month")
        self.assertFalse(peak["at_peak"])
        self.assertNotIn("headline_basis", priced)

    def test_nothing_is_written_when_there_is_nothing_to_restate(self):
        priced = self.window([90000.0, 95000.0, 100000.0], True, comparison=95000.0)
        from consolidation_headline import apply_peak_month
        self.assertIsNone(apply_peak_month({"serverless_mo": None, "ech_list_mo": 1.0}, {}, {}, priced))
        self.assertEqual(priced["comparison"], 95000.0)
        self.assertEqual(priced["comparison_basis"], "three_complete_months")

    def test_the_whole_window_scope_says_window_average(self):
        from consolidation_headline import apply_window_average
        priced = self.window([90000.0, 95000.0, 100000.0], True, comparison=95000.0)
        apply_window_average({"ech_list_mo": 88000.0}, priced)
        self.assertEqual(priced["comparison_basis"], "window_average")
        self.assertEqual(priced["comparison"], 88000.0)

    def test_an_unstable_whole_window_comparison_is_a_warning_that_says_so(self):
        from quote_checks import _billing_window_row
        priced = self.window([20000.0, 80000.0, 100000.0], False, comparison=88000.0, basis="window_average")
        row = _billing_window_row(priced)
        self.assertTrue(row["passed"])
        self.assertTrue(row["warning"])
        self.assertEqual(row["score"], 0.0)
        self.assertIn("window average", row["detail"])
        self.assertNotIn("latest complete month", row["detail"])


class ChangeCategoriesTests(unittest.TestCase):
    """The cover compares what ECH was made of with what serverless is made of, in categories a reader recognises."""

    ECH = {"ECH capacity": 67089.78, "ECH fixed overhead": 5963.63, "ECH data transfer": 989.21, "ECH snapshots, other": 1156.75}
    SVL = {"Search VCU": 68722.2, "Ingest": 2044.0, "Storage": 1352.71, "Support (Enterprise 15%)": 10817.84}

    def by_label(self, rows):
        return {label: value for label, value in rows}

    def test_each_side_maps_into_the_same_five_categories(self):
        from render_pdf import change_categories
        got = self.by_label(change_categories(self.ECH, self.SVL))
        self.assertAlmostEqual(got["Capacity → compute, ingest, storage"], 68722.2 + 2044.0 + 1352.71 - 67089.78, places=2)
        self.assertAlmostEqual(got["Fixed overhead (none on serverless)"], -5963.63, places=2)
        self.assertAlmostEqual(got["Data transfer, snapshots (not priced)"], -(989.21 + 1156.75), places=2)
        self.assertAlmostEqual(got["Support (Enterprise 15%)"], 10817.84, places=2)
        self.assertNotIn("ML nodes → ML / EIS carry-over", got)             # neither side has any

    def test_the_changes_add_up_to_the_difference_between_the_two_totals(self):
        from render_pdf import change_categories
        rows = change_categories(self.ECH, self.SVL)
        self.assertAlmostEqual(sum(v for _l, v in rows), sum(self.SVL.values()) - sum(self.ECH.values()), places=2)

    def test_the_largest_change_comes_first(self):
        from render_pdf import change_categories
        values = [abs(v) for _l, v in change_categories(self.ECH, self.SVL)]
        self.assertEqual(values, sorted(values, reverse=True))

    def test_ml_nodes_meet_the_ml_carry_over(self):
        from render_pdf import change_categories
        got = self.by_label(change_categories({**self.ECH, "ECH ML nodes": 1278.84}, {**self.SVL, "ML / EIS carried over": 2805.81}))
        self.assertAlmostEqual(got["ML nodes → ML / EIS carry-over"], 2805.81 - 1278.84, places=2)

    def test_a_line_it_does_not_know_is_kept_and_not_lost(self):
        from render_pdf import change_categories
        rows = change_categories({"ECH capacity": 100.0, "ECH mystery": 40.0}, {"Search VCU": 90.0, "Mystery line": 10.0})
        got = self.by_label(rows)
        self.assertAlmostEqual(got["Other ECH charges"], -40.0, places=2)
        self.assertAlmostEqual(sum(got.values()), 100.0 - 140.0, places=2)

    def test_the_support_label_is_the_estimates_own(self):
        from render_pdf import change_categories
        got = self.by_label(change_categories(self.ECH, {**self.SVL, "Support (Platinum 10%)": 5.0, "Support (Enterprise 15%)": 0.0}))
        self.assertIn("Support (Platinum 10%)", got)


class ChangeFigureTests(unittest.TestCase):
    MONTHS = [("Sep 2026", 9111.74), ("Oct 2026", 12691.30), ("Nov 2026", 14475.81)]
    CHANGES = [("Fixed overhead (none on serverless)", -4272.94), ("ML nodes → ML / EIS carry-over", 1526.97),
               ("Support (Enterprise 15%)", 1109.04), ("Data transfer, snapshots (not priced)", -732.54), ("Capacity → compute, ingest, storage", -365.78)]

    def figure(self, **kw):
        from render_pdf import change_figure
        return change_figure(self.MONTHS, 11740.15, self.CHANGES, latest_label="Nov 2026", **kw)

    def test_it_shows_each_month_the_estimate_every_change_and_the_net(self):
        svg = self.figure()
        for needle in ("Sep 2026", "Oct 2026", "Nov 2026", "$9,112", "$14,476", "Serverless", "estimate", "$11,740",
                       "Fixed overhead (none on serverless)", "−$4,273", "+$1,527", "+$1,109", "−$733",
                       "Net", "−$2,736", "cheaper on serverless", "costs more on serverless"):
            self.assertIn(needle, svg)

    def test_a_cost_is_red_and_a_saving_is_teal(self):
        from render_pdf import TONE
        svg = self.figure()
        self.assertIn(TONE["danger"], svg)
        self.assertIn(TONE["success"], svg)

    def test_the_net_is_the_serverless_estimate_minus_the_latest_month(self):
        self.assertIn("−$2,736", self.figure())
        from render_pdf import change_figure
        up = change_figure([("Nov 2026", 75199.37)], 82936.76, [("Support (Enterprise 15%)", 10817.84), ("Fixed overhead (none on serverless)", -5963.63),
                           ("Capacity → compute, ingest, storage", 5029.13), ("Data transfer, snapshots (not priced)", -2145.96)], latest_label="Nov 2026")
        self.assertIn("+$7,737", up)

    def test_neutral_wording_names_a_difference_and_not_a_saving(self):
        svg = self.figure(neutral=True)
        self.assertIn("Net difference", svg)
        self.assertNotIn("saving", svg.lower())

    def test_it_stays_short_enough_for_the_cover_to_fit_one_printed_page(self):
        import re
        height = int(re.search(r"viewBox='0 0 940 (\d+)'", self.figure()).group(1))
        self.assertLessEqual(height, 215)          # five categories and the net, with the axis words

    def test_a_column_value_is_not_drawn_where_the_estimate_line_runs(self):
        # The value sits at the foot of the column. The line is at the estimate's height, near the tops.
        import re
        svg = self.figure()
        base = float(re.search(r"<line x1='0' y1='([\d.]+)' x2='340'", svg).group(1))
        ys = [float(y) for y in re.findall(r"<text x='[\d.]+' y='([\d.]+)' font-size='12' font-weight='700' text-anchor='middle'", svg)]
        self.assertTrue(ys)
        self.assertTrue(all(abs(y - (base - 8)) < 0.5 for y in ys))

    def test_it_is_an_svg_that_never_runs_wider_than_the_page(self):
        svg = self.figure()
        self.assertTrue(svg.lstrip().startswith("<svg"))
        self.assertIn("viewBox", svg)
        self.assertIn("width='100%'", svg)


class CoverUsesTheChangeFigureTests(unittest.TestCase):
    """The cover shows the figure when the components close on the headline, and the old stacked bars when they do not."""

    HEADING = "what changes on serverless"

    def account(self, *, close=True, case="ref-a"):
        from fixture_loader import load_case
        acc, infra = load_case(case)
        cons = build_consolidation(acc, infra)
        acc["consolidation"] = cons
        month = (cons["ech_recent_months_priced"]["months"] or [{}])[-1]
        ech, svl = float(month["cost"]), float(cons["savings"]["serverless_mo"])
        cons["ech_composition"] = {"data_tiers_mo": ech * 0.6, "fixed_overhead_mo": ech * 0.3, "ml_nodes_mo": 0.0, "non_capacity_mo": ech * 0.1}
        cons["one_to_one_estimates"] = [{"components": {"search_monthly": svl * 0.7, "ingest_monthly": svl * 0.1, "storage_monthly": svl * 0.05, "support_monthly": svl * 0.15 if close else svl * 0.9}}]
        return acc

    def cover(self, acc):
        html = render_consolidation_html(acc)
        start = html.index("<div class='cover")
        return html[start:html.index("<section class='sec newpage'>", start)]

    def test_the_cover_swaps_the_stacked_bars_for_the_change_figure(self):
        cover = self.cover(self.account())
        self.assertIn(self.HEADING, cover.lower())
        self.assertIn("Net", cover)
        self.assertNotIn("Each bar's label is its stack total", html_of(self.account()))

    def test_a_split_that_does_not_add_up_keeps_the_stacked_bars(self):
        cover = self.cover(self.account(close=False))
        self.assertNotIn(self.HEADING, cover.lower())

    def test_without_the_deployment_scoped_comparison_the_stacked_bars_stay(self):
        # ref-b has no deployment-scoped billing, so the ECH month is not the headline's and the changes cannot close on it.
        cover = self.cover(self.account(case="ref-b"))
        self.assertNotIn(self.HEADING, cover.lower())

    def test_the_net_on_the_cover_is_the_headline(self):
        acc = self.account()
        sv = acc["consolidation"]["savings"]
        cover = self.cover(acc)
        net = round(float(sv["serverless_mo"]) - float(sv["ech_list_mo"]))
        self.assertIn(f"{'+' if net > 0 else '−'}${abs(net):,.0f}", cover)


def html_of(acc) -> str:
    return render_consolidation_html(acc)


class RetiredDecommissionedTests(unittest.TestCase):
    ECU = {
        "monthly": {"months": ["2026-09", "2026-10", "2026-11", "2026-12"], "partial_months": ["2026-12"]},
        "monthly_by_deployment": {"old": [900, 400, 0, 0], "still": [200, 210, 220, 0], "live": [0, 0, 500, 0]},
    }

    def test_only_a_bill_that_stopped_before_the_latest_complete_month_is_retired(self):
        from consolidation_scope import _latest_complete_month, _stopped_before
        month = _latest_complete_month(self.ECU)
        self.assertEqual(month, "2026-11")
        self.assertTrue(_stopped_before(self.ECU, "old", month))
        self.assertFalse(_stopped_before(self.ECU, "still", month))  # billed in the latest month
        self.assertFalse(_stopped_before(self.ECU, "missing", month))  # unknown is not retired
        self.assertFalse(_stopped_before(self.ECU, "old", None))

    def test_the_priced_share_leaves_them_out_and_says_so(self):
        from quote_checks import _priced_row
        base = {"status": "complete", "share_pct": 97.2, "min_pct": 90.0, "priced": 10, "unpriced": 6, "unpriced_mo": 4366.0,
                "names": ["still"]}
        retired = {"latest_complete_month": "2026-11", "names": ["a", "b", "c", "d", "e"], "mo": 4143.0}
        row = _priced_row({**base, "retired": retired})
        self.assertTrue(row["passed"])
        self.assertTrue(row["warning"])
        self.assertIn("5 decommissioned deployments", row["detail"])
        self.assertIn("billed nothing in 2026-11", row["detail"])
        self.assertIn("1 deployment has no price, $223/mo", row["detail"])
        plain = _priced_row(base)
        self.assertNotIn("decommissioned", plain["detail"])
        self.assertFalse(plain.get("warning"))


class CostByDeploymentTests(unittest.TestCase):
    def acc(self):
        return {
            "ecu": {
                "monthly": {"months": ["2026-09", "2026-10", "2026-11"], "partial_months": []},
                "monthly_by_deployment": {"a": [100, 200, 400], "b": [0, 0, 100], "gone": [50, 0, 0], "stay": [10, 20, 30]},
            },
            "cloud": {"by_deployment": [{"name": "a", "region": "us-central1"}, {"name": "b", "region": "us-central1"}]},
            "solutions": {"by_deployment": [
                {"name": "a", "solution": "search", "platform": "ech"},
                {"name": "b", "solution": "observability", "platform": "ech"},
                {"name": "gone", "solution": "search", "platform": "ech"},
                {"name": "stay", "solution": "search", "platform": "ech", "unsupported_region": {"region": "asia-east1"}},
                {"name": "sl", "solution": "search", "platform": "serverless"},
            ]},
        }

    def build(self, serverless_mo=900.0, ech=500.0):
        from cost_table import cost_by_deployment
        scope = {
            "status": "complete",
            "by_deployment_mo": {"a": 233.0, "b": 33.0, "gone": 17.0, "stay": 20.0},
            "unpriced": [
                {"name": "gone", "reason": "decommissioned, not in the admin console", "retired_before": "2026-11"},
                {"name": "stay", "reason": "region not offered on Serverless (asia-east1), stays on ECH", "stays_on_ech": True},
            ],
        }
        plan = {"rows": [
            {"name": "a", "steps": [{"monthly": 600.0}, {"monthly": 400.0}]},
            {"name": "b", "steps": [{"monthly": 250.0}, {"monthly": 250.0}]},
        ]}
        ml = {"by_deployment_mo": {"a": 50.0}}
        savings = {"serverless_mo": serverless_mo, "ech_list_mo": ech, "ech_peak": {"month": "2026-11"}}
        return cost_by_deployment(self.acc(), savings=savings, scope=scope, per_cluster_plan=plan, ml_read=ml)

    def test_every_ech_deployment_has_a_row_and_serverless_projects_are_left_out(self):
        t = self.build()
        self.assertEqual({r["name"] for r in t["rows"]}, {"a", "b", "gone", "stay"})
        by = {r["name"]: r for r in t["rows"]}
        self.assertEqual((by["a"]["status"], by["b"]["status"], by["gone"]["status"], by["stay"]["status"]),
                         ("priced", "priced", "decommissioned", "stays_on_ech"))
        self.assertEqual(by["gone"]["note"], "decommissioned, billed nothing in 2026-11")

    def test_a_priced_row_has_the_peak_month_bill_its_project_its_ml_and_the_gap(self):
        a = {r["name"]: r for r in self.build()["rows"]}["a"]
        self.assertEqual((a["ech_peak_mo"], a["project_mo"], a["ml_mo"], a["serverless_mo"], a["floor_mo"]), (400.0, 600.0, 50.0, 650.0, 400.0))
        self.assertEqual(a["floor_total_mo"], 450.0)  # the floor share plus the same ML capacity
        self.assertEqual(a["delta_mo"], -250.0)

    def test_the_rows_reconcile_to_the_cover_or_say_they_do_not(self):
        self.assertTrue(self.build(serverless_mo=900.0, ech=500.0)["reconciles"])  # 650 + 250 and 400 + 100
        self.assertFalse(self.build(serverless_mo=1000.0, ech=500.0)["reconciles"])
        self.assertFalse(self.build(serverless_mo=900.0, ech=450.0)["reconciles"])

    def test_the_floor_column_adds_to_the_floor_price_with_the_ml_capacity(self):
        from cost_table import cost_by_deployment
        t = self.build()
        self.assertEqual(t["totals"]["priced_floor_total_mo"], 700.0)  # 400 + 250 floor shares plus 50 ML
        base = dict(acc=self.acc())
        for floor_mo, expected in ((700.0, True), (650.0, False)):
            built = cost_by_deployment(
                self.acc(), savings={"serverless_mo": 900.0, "ech_list_mo": 500.0, "ech_peak": {"month": "2026-11"}},
                scope={"status": "complete", "by_deployment_mo": {"a": 1, "b": 1, "gone": 1, "stay": 1}, "unpriced": [
                    {"name": "gone", "reason": "decommissioned, not in the admin console"},
                    {"name": "stay", "reason": "region not offered", "stays_on_ech": True}]},
                per_cluster_plan={"rows": [{"name": "a", "steps": [{"monthly": 600.0}, {"monthly": 400.0}]}, {"name": "b", "steps": [{"monthly": 250.0}, {"monthly": 250.0}]}]},
                ml_read={"by_deployment_mo": {"a": 50.0}}, floor_serverless_mo=floor_mo,
            )
            self.assertEqual(built["reconciles"], expected)

    def test_no_table_without_deployment_scoped_billing(self):
        from cost_table import cost_by_deployment
        self.assertIsNone(cost_by_deployment({}, savings={}, scope={"status": "unavailable"}, per_cluster_plan=None, ml_read=None))

    def test_the_page_says_search_is_allocated_only_when_it_is(self):
        from render_pdf import cost_table_section
        t = self.build()
        sv = {"ech_list_mo": 500.0, "serverless_mo": 900.0}
        plain = cost_table_section({"consolidation": {"cost_by_deployment": t, "savings": sv}})
        self.assertNotIn("divided across them by share of Search store", plain)
        alloc = {"regions": {"r": {"deployments": [{"name": "s-1"}, {"name": "s-2"}]}}}
        html = cost_table_section({"consolidation": {"cost_by_deployment": t, "savings": sv, "search_allocation": alloc}})
        self.assertIn("divided across them by share of Search store", html)
        self.assertIn("s-1, s-2", html)

    def test_the_page_lists_every_deployment_and_its_totals(self):
        from render_pdf import cost_table_section
        t = self.build()
        html = cost_table_section({"consolidation": {"cost_by_deployment": t, "savings": {"ech_list_mo": 500.0, "serverless_mo": 900.0}}})
        self.assertIn("<h2>Cost per deployment</h2>", html)
        for name in ("a", "b", "gone", "stay"):
            self.assertIn(f">{name}<", html)
        for text in ("1:1 project", "Stays on ECH", "Decommissioned", "Compared (1:1 projects)", "All ECH deployments", "ECH $/mo, Nov 2026"):
            self.assertIn(text, html)
        self.assertIn("The compared rows add to the cover", html)
        self.assertIn("−$250", html)  # a's project costs more than it bills in the peak month: the minus sign is kept
        bad = {**t, "reconciles": False}
        self.assertIn("do not add to the cover", cost_table_section({"consolidation": {"cost_by_deployment": bad, "savings": {}}}))
        self.assertEqual(cost_table_section({"consolidation": {}}), "")

    def test_a_table_that_does_not_add_to_the_cover_says_so_above_the_figures(self):
        from render_pdf import cost_table_section
        t = self.build()
        sv = {"ech_list_mo": 500.0, "serverless_mo": 900.0}
        good = cost_table_section({"consolidation": {"cost_by_deployment": t, "savings": sv}})
        bad = cost_table_section({"consolidation": {"cost_by_deployment": {**t, "reconciles": False}, "savings": sv}})
        # A breakdown that does not tie to the cover must not look like one that does.
        self.assertNotIn("class='callout'", good)
        self.assertIn("class='callout'", bad)
        self.assertIn("These rows do not add up to the cover", bad)
        # and the compared row itself is marked, not just the prose around it
        self.assertNotIn("background:#FDECEC", good)
        self.assertIn("background:#FDECEC", bad)

    def test_ml_capacity_on_deployments_not_compared_is_its_own_row(self):
        from cost_table import cost_by_deployment
        from render_pdf import cost_table_section
        # $30/mo of ML rides on a decommissioned deployment. It is in the cover's serverless total, but no
        # ECH bill of that deployment is in the compared column, so it cannot be folded into a priced row.
        t = cost_by_deployment(
            self.acc(),
            savings={"serverless_mo": 930.0, "ech_list_mo": 500.0, "ech_peak": {"month": "2026-11"}},
            scope={
                "status": "complete",
                "by_deployment_mo": {"a": 233.0, "b": 33.0, "gone": 17.0, "stay": 20.0},
                "unpriced": [
                    {"name": "gone", "reason": "decommissioned, not in the admin console", "retired_before": "2026-11"},
                    {"name": "stay", "reason": "region not offered on Serverless (asia-east1), stays on ECH", "stays_on_ech": True},
                ],
            },
            per_cluster_plan={"rows": [
                {"name": "a", "steps": [{"monthly": 600.0}, {"monthly": 400.0}]},
                {"name": "b", "steps": [{"monthly": 250.0}, {"monthly": 250.0}]},
            ]},
            ml_read={"by_deployment_mo": {"a": 50.0, "gone": 30.0}},
        )
        self.assertEqual(t["ml_unallocated_mo"], 30.0)
        self.assertTrue(t["reconciles"])  # 900 compared plus the 30 that is not
        html = cost_table_section({"consolidation": {"cost_by_deployment": t, "savings": {"ech_list_mo": 500.0, "serverless_mo": 930.0}}})
        self.assertIn("ML capacity, deployments not compared", html)
        self.assertIn("carried over and is in the cover", html)

    def test_no_unallocated_ml_row_when_every_deployment_with_ml_is_compared(self):
        from render_pdf import cost_table_section
        t = self.build()
        self.assertEqual(t["ml_unallocated_mo"], 0.0)
        html = cost_table_section({"consolidation": {"cost_by_deployment": t, "savings": {"ech_list_mo": 500.0, "serverless_mo": 900.0}}})
        self.assertNotIn("ML capacity, deployments not compared", html)


class OneToOneEstimatesTests(unittest.TestCase):
    def test_each_priced_project_sheet_is_listed_and_unpriced_ones_are_left_out(self):
        from cost_table import one_to_one_estimates
        plan = {"bars": [
            {"label": "Ceiling", "groups": [
                {"names": ["a"], "solution": "search", "region": "us-central1", "monthly": 800.0, "annual_year1": 9600.0, "annual_steady_state": 9600.0, "url": "https://sheet/a"},
                {"names": ["b"], "solution": "observability", "region": "us-central1", "monthly": 400.0, "url": "https://sheet/b"},
                {"names": ["gone"], "solution": "search", "region": "europe-west1", "monthly": 0.0},
                {"names": ["nosheet"], "solution": "search", "region": "europe-west1", "monthly": 90.0},
            ]},
            {"label": "Floor", "groups": [{"names": ["a", "b"], "solution": "search", "region": "us-central1", "monthly": 1000.0, "url": "https://sheet/floor"}]},
        ]}
        got = one_to_one_estimates(plan)
        self.assertEqual([(e["names"], e["monthly"], e["url"]) for e in got], [(["a"], 800.0, "https://sheet/a"), (["b"], 400.0, "https://sheet/b")])
        self.assertEqual(one_to_one_estimates(None), [])


class ProjectPricingTableTests(unittest.TestCase):
    def acc(self):
        return {
            "workload": {"regions": {"us-central1": {"search": {"peak": {"qps": 100.0}, "nonpeak": {"qps": 50.0}}}}},
            "consolidation": {
                "pricing_model": {"model": "1to1"},
                "estimate_months": 1,
                "one_to_one_estimates": [
                    {"names": ["s1"], "solution": "search", "region": "us-central1", "monthly": 800.0, "url": "https://sheet/s1"},
                    {"names": ["s2"], "solution": "search", "region": "us-central1", "monthly": 400.0, "url": "https://sheet/s2"},
                    {"names": ["o1"], "solution": "observability", "region": "us-central1", "monthly": 300.0, "url": "https://sheet/o1"},
                ],
                "per_cluster_plan": {"rows": [
                    {"name": "s1", "solution": "search", "region": "us-central1", "stored_gb": 75.0, "bulk_gb_day": 0.0},
                    {"name": "s2", "solution": "search", "region": "us-central1", "stored_gb": 25.0, "bulk_gb_day": 0.0},
                    {"name": "o1", "solution": "observability", "region": "us-central1", "stored_gb": 10.0, "bulk_gb_day": 5.0},
                ]},
                "cost_by_deployment": {"rows": [{"name": "s1", "ml_mo": 100.0}, {"name": "s2", "ml_mo": 0.0}, {"name": "o1", "ml_mo": 0.0}]},
            },
        }

    def test_every_project_has_its_own_row_inputs_and_price(self):
        from render_pdf import _project_pricing_table
        html = _project_pricing_table(self.acc())
        for name in ("s1", "s2", "o1"):
            self.assertIn(f">{name}<", html)
        self.assertIn("75%", html)   # s1's share of the region's Search store
        self.assertIn("75.0", html)  # 100 peak QPS x 75%
        self.assertIn("37.5", html)  # 50 non-peak QPS x 75%
        self.assertIn("$900", html)  # s1: $800 estimate plus $100 ML
        self.assertIn("3 projects", html)
        self.assertIn("$1,500", html)  # 800 + 400 + 300 estimates

    def test_no_table_without_a_1to1_price_or_sheets(self):
        from render_pdf import _project_pricing_table
        acc = self.acc()
        acc["consolidation"]["pricing_model"] = {"model": "floor"}
        self.assertIsNone(_project_pricing_table(acc))
        acc = self.acc()
        acc["consolidation"]["one_to_one_estimates"] = []
        self.assertIsNone(_project_pricing_table(acc))


class SupportUpliftCoverTests(unittest.TestCase):
    """The cover says when the support uplift is most of why a deployment costs more on serverless."""

    ROWS = [
        {"name": "analytic-prod", "status": "priced", "ech_peak_mo": 43403, "project_mo": 52341, "ml_mo": 0, "serverless_mo": 52341},
        {"name": "oncoemr-prod", "status": "priced", "ech_peak_mo": 21251, "project_mo": 24297, "ml_mo": 0, "serverless_mo": 24297},
        {"name": "inbox-prod", "status": "priced", "ech_peak_mo": 8322, "project_mo": 2075, "ml_mo": 0, "serverless_mo": 2075},
        {"name": "gone", "status": "decommissioned", "ech_peak_mo": 100, "project_mo": None},
    ]

    def test_enterprise_names_the_two_deployments_the_uplift_explains(self):
        from render_pdf import support_uplift_drivers
        found = support_uplift_drivers(self.ROWS, "Premium")
        self.assertEqual(found["tier"], "Enterprise")
        self.assertEqual([d["name"] for d in found["drivers"]], ["analytic-prod", "oncoemr-prod"])
        self.assertAlmostEqual(found["drivers"][0]["uplift_mo"], 52341 * 0.15 / 1.15, places=2)

    def test_platinum_is_flagged_at_ten_percent(self):
        from render_pdf import support_uplift_drivers
        found = support_uplift_drivers(self.ROWS, "Platinum")
        self.assertEqual(found["pct"], 0.10)
        # 10% of the two prices (4,758 and 2,209) is still over half of each gap (8,938 and 3,046).
        self.assertEqual([d["name"] for d in found["drivers"]], ["analytic-prod", "oncoemr-prod"])
        self.assertIsNone(support_uplift_drivers([dict(self.ROWS[0], ech_peak_mo=30000)], "Platinum"))  # gap 22k, uplift 4.8k

    def test_no_flag_for_standard_or_when_serverless_is_cheaper(self):
        from render_pdf import support_uplift_drivers
        self.assertIsNone(support_uplift_drivers(self.ROWS, "Standard"))
        self.assertIsNone(support_uplift_drivers(self.ROWS[2:3], "Premium"))

    def test_the_cover_carries_the_callout_only_when_it_applies(self):
        from render_pdf import _support_uplift_cover
        acc = {"sizing": {"support_tier": "Platinum"}}
        c = {"cost_by_deployment": {"rows": self.ROWS}}
        self.assertIn("Platinum support adds 10%", _support_uplift_cover(acc, c))
        self.assertEqual(_support_uplift_cover({"sizing": {"support_tier": "Standard"}}, c), "")

    def test_the_callout_names_the_step_up_from_the_accounts_plan(self):
        from render_pdf import _support_uplift_cover, support_uplift_drivers
        c = {"cost_by_deployment": {"rows": self.ROWS}}
        # Serverless offers Enterprise only, so the estimate is Premium (Enterprise) whatever the ECH plan is.
        out = _support_uplift_cover({"sizing": {"support_tier": "Premium", "ech_plan": "Platinum"}}, c)
        self.assertIn("Enterprise support adds 15%", out)
        self.assertIn("on Platinum on ECH (10%)", out)
        self.assertIn("steps up from 10% to 15%", out)
        found = support_uplift_drivers(self.ROWS, "Premium", "Platinum")
        self.assertAlmostEqual(found["drivers"][0]["step_up_mo"], 52341 * 0.05 / 1.15, places=2)
        self.assertAlmostEqual(found["step_up_mo"], sum(d["step_up_mo"] for d in found["drivers"]), places=2)
        same = _support_uplift_cover({"sizing": {"support_tier": "Premium", "ech_plan": "Enterprise"}}, c)
        self.assertIn("the same support as the estimate", same)
        self.assertNotIn("steps up", same)
        self.assertIn("gave no plan", _support_uplift_cover({"sizing": {"support_tier": "Premium"}}, c))

    def test_support_on_the_estimate_is_enterprise_or_none(self):
        from run_account_analysis import parse_args
        self.assertEqual(parse_args(argv=["--org", "X", "--support", "enterprise"]).support, "Enterprise")
        self.assertEqual(parse_args(argv=["--org", "X", "--support", "standard"]).support, "Standard")
        for refused in ("Platinum", "Gold"):
            with self.assertRaises(SystemExit):
                parse_args(argv=["--org", "X", "--support", refused])


class CoverStackTests(unittest.TestCase):
    """The cover stacks each bar by what it is made of."""

    def test_ech_shares_split_the_lookback_mix_and_add_to_one(self):
        from render_pdf import ech_stack_shares
        acc = {"cloud": {"non_capacity": [{"type": "data-transfer-out", "ecu": 100}, {"type": "snapshot-storage", "ecu": 300}]}}
        c = {"ech_composition": {"data_tiers_mo": 800, "fixed_overhead_mo": 100, "ml_nodes_mo": 0, "non_capacity_mo": 100}}
        shares = {n: s for n, s, _c in ech_stack_shares(acc, c)}
        self.assertAlmostEqual(sum(shares.values()), 1.0, places=6)
        self.assertAlmostEqual(shares["ECH data transfer"], 0.025)        # 100 of 1,000 x 100/400
        self.assertAlmostEqual(shares["ECH snapshots, other"], 0.075)
        self.assertNotIn("ECH ML nodes", shares)                          # none billed, none drawn
        self.assertIsNone(ech_stack_shares({}, {}))

    def test_serverless_lines_add_to_the_estimate_and_name_the_rest(self):
        from render_pdf import serverless_stack
        c = {"one_to_one_estimates": [
            {"components": {"search_monthly": 80.0, "ingest_monthly": 1.0, "storage_monthly": 9.0, "support_monthly": 10.0}},
            {"components": {"search_monthly": 40.0, "ingest_monthly": 0.0, "storage_monthly": 5.0, "support_monthly": 5.0}},
        ], "ml_eis_carryover": {"monthly": 20.0}}
        lines = {n: v for n, v, _c in serverless_stack(c, 170.0, "Support (Platinum 10%)")}
        self.assertEqual(lines["Search VCU"], 120.0)
        self.assertEqual(lines["Support (Platinum 10%)"], 15.0)
        self.assertEqual(lines["ML / EIS carried over"], 20.0)
        self.assertNotIn("Other serverless", lines)                        # 120+1+14+15+20 = 170
        self.assertEqual(serverless_stack(c, 200.0, "S")[-1][:2], ("Other serverless", 30.0))
        self.assertIsNone(serverless_stack(c, 100.0, "S"))                 # lines add to more than the estimate
        self.assertIsNone(serverless_stack({"one_to_one_estimates": [{"monthly": 5}]}, 5.0, "S"))

    def test_the_plan_carries_the_sheets_cost_lines_to_the_estimates(self):
        from cost_table import one_to_one_estimates
        plan = {"bars": [{"label": "Ceiling", "groups": [{"names": ["a"], "monthly": 10.0, "url": "u", "components": {"search_monthly": 8.0}}]}]}
        self.assertEqual(one_to_one_estimates(plan)[0]["components"], {"search_monthly": 8.0})
        plan["bars"][0]["groups"][0].pop("components")
        self.assertNotIn("components", one_to_one_estimates(plan)[0])

    def test_the_horizontal_stack_labels_wide_segments_and_totals_each_row(self):
        from render_pdf import hstack_chart
        svg = hstack_chart([("A", "one"), ("B", "")], [("big", [900.0, 0.0]), ("small", [10.0, 500.0])], ["#0B64DD", "#F04E98"])
        self.assertIn("$900", svg)          # wide enough for its dollars
        self.assertNotIn(">$10<", svg)      # too thin to label, still drawn and titled
        self.assertIn("small $10/mo", svg)
        self.assertIn("$910", svg)          # row total
        self.assertIn("$500", svg)


class HeadlineMonthDirectionTests(unittest.TestCase):
    """The headline compares what the account pays now, whichever way the bill moved.

    Taking the highest month is only honest when the bill is still there in the latest complete month.
    A bill that fell back, or one month that carried a backfill, would otherwise be compared against
    spend the account has already stopped paying, and the reduction would be overstated by the drop.
    """

    @staticmethod
    def months(*costs):
        return {"months": [{"month": f"2026-{9 + i:02d}", "cost": float(c), "stays_on_ech": 0} for i, c in enumerate(costs)]}

    @staticmethod
    def savings():
        return {"serverless_mo": 40000.0, "ech_list_mo": 80000.0}

    def test_a_bill_that_grew_is_compared_against_its_peak(self):
        from consolidation_headline import apply_peak_month
        savings = self.savings()
        block = apply_peak_month(savings, {}, {}, self.months(60000, 80000, 100000))
        self.assertEqual((block["month"], block["cost"]), ("2026-11", 100000.0))
        self.assertTrue(block["at_peak"])
        self.assertEqual(block["basis"], "peak_complete_month")
        self.assertEqual(savings["list_mo"], 60000.0)

    def test_a_bill_that_fell_back_is_compared_against_the_latest_month(self):
        from consolidation_headline import apply_peak_month
        savings = self.savings()
        block = apply_peak_month(savings, {}, {}, self.months(100000, 80000, 60000))
        self.assertEqual((block["month"], block["cost"]), ("2026-11", 60000.0))
        self.assertFalse(block["at_peak"])
        self.assertEqual(block["basis"], "latest_complete_month")
        # Not 60000 against the 100000 the account has stopped paying.
        self.assertEqual(savings["list_mo"], 20000.0)
        self.assertEqual((block["highest_month"], block["highest_mo"]), ("2026-09", 100000.0))

    def test_a_one_off_spike_does_not_become_the_comparison(self):
        from consolidation_headline import apply_peak_month
        savings = self.savings()
        block = apply_peak_month(savings, {}, {}, self.months(200000, 62000, 60000))
        self.assertEqual(block["cost"], 60000.0)
        self.assertEqual(savings["list_mo"], 20000.0)  # not the $160,000 the spike would have claimed
        self.assertEqual(savings["list_pct"], 33.3)

    def test_the_month_that_stays_on_ech_counts_toward_which_month_is_the_peak(self):
        from consolidation_headline import apply_peak_month
        savings = self.savings()
        months = {"months": [
            {"month": "2026-10", "cost": 70000.0, "stays_on_ech": 0.0},
            {"month": "2026-11", "cost": 60000.0, "stays_on_ech": 50000.0},
        ]}
        block = apply_peak_month(savings, {}, {}, months)
        # November bills the most in total, so the latest month is the peak even though `cost` alone is lower.
        self.assertTrue(block["at_peak"])
        self.assertEqual(block["cost"], 60000.0)


class BillingWindowSymmetryTests(unittest.TestCase):
    """An average misleads whether the bill ramped up or fell back, so the bound is the same either way."""

    @staticmethod
    def stable_for(costs):
        from consolidation_regional import recent_ech_months_priced
        acc = {
            "ecu": {
                "monthly": {"months": [f"2026-{9 + i:02d}" for i in range(len(costs))], "partial_months": []},
                "monthly_by_deployment": {"a": list(costs)},
            },
            "solutions": {"by_deployment": [{"name": "a", "solution": "observability", "platform": "ech"}]},
        }
        window = recent_ech_months_priced(acc, {"observability": {"pricing": "quotable"}})
        # The fixture has to actually price the deployment, or `stable` is None and every assertion below
        # passes on nothing.
        assert len(window["months"]) == len(costs), window
        assert window["stable"] is not None, window
        return window

    def test_a_month_far_above_the_latest_is_unstable(self):
        # 200k then 60k: the bill fell back by more than half, so the window does not represent today.
        self.assertFalse(self.stable_for([200000.0, 62000.0, 60000.0])["stable"])

    def test_a_month_far_below_the_latest_is_still_unstable(self):
        self.assertFalse(self.stable_for([20000.0, 80000.0, 100000.0])["stable"])

    def test_a_bill_that_moved_within_the_bound_either_way_is_stable(self):
        self.assertTrue(self.stable_for([100000.0, 80000.0, 60000.0])["stable"])
        self.assertTrue(self.stable_for([60000.0, 80000.0, 100000.0])["stable"])

    def test_a_bill_that_fell_back_is_a_warning_and_scores_zero(self):
        from quote_checks import _billing_window_row
        months = [{"month": "2026-09", "cost": 200000.0}, {"month": "2026-10", "cost": 62000.0}, {"month": "2026-11", "cost": 60000.0}]
        # The headline is the latest month, so nothing is overstated. The check still reports the move and
        # still lowers confidence (score 0), but it does not fail the quote.
        row = _billing_window_row({"months": months, "stable": False, "comparison_basis": "latest_complete_month"})
        self.assertTrue(row["passed"])
        self.assertTrue(row["warning"])
        self.assertEqual(row["score"], 0.0)
        self.assertIn("2026-09", row["detail"])

    def test_a_fell_back_bill_does_not_fail_integrity_or_the_chat_line(self):
        from quote_checks import integrity_score
        months = [{"month": "2026-09", "cost": 120000.0}, {"month": "2026-10", "cost": 118000.0}, {"month": "2026-11", "cost": 70000.0}]
        scored = integrity_score({"billing_window": {"months": months, "stable": False, "comparison_basis": "latest_complete_month"}})
        row = next(item for item in scored["checks"] if item["check"] == "Billing window")
        self.assertTrue(row["warning"])
        self.assertNotIn("Billing window", [c["check"] for c in scored["checks"] if c.get("passed") is False])


class SupportCalloutWordingTests(unittest.TestCase):
    def test_the_callout_says_ech_carries_its_plan_in_the_rate(self):
        from render_pdf import _support_uplift_cover
        rows = SupportUpliftCoverTests.ROWS
        out = _support_uplift_cover({"sizing": {"support_tier": "Platinum"}}, {"cost_by_deployment": {"rows": rows}})
        self.assertIn("carries its plan inside the rate", out)
        self.assertIn("is not established from billing", out)
        self.assertNotIn("with no support line. Support is", out)


if __name__ == "__main__":
    unittest.main()
