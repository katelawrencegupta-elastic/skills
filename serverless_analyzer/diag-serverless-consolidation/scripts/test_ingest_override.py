"""--ingest-override: parsing, applying it to bundle rows, and the draft reason. No Google, no sheets."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from skill_paths import find_skill, scripts_dir  # noqa: E402

K360 = scripts_dir(find_skill("k360-account-analysis", HERE))
sys.path.insert(0, str(K360))

from run_account_analysis import parse_ingest_overrides  # noqa: E402
from run_consolidation import apply_ingest_overrides, draft_reasons_of  # noqa: E402


def _row(name: str, gb_day: float, mix: dict | None = None) -> dict:
    return {
        "name": name, "bulk_gb_day": gb_day, "bulk_mix": mix if mix is not None else {"logs": gb_day, "metrics": 0.0},
        "bulk_restart_gb_day": 170.9, "bulk_short_window_gb_day": 1.0, "bulk_fallback_gb_day": 0.5,
    }


class ParseTests(unittest.TestCase):
    def test_pairs_and_comma_lists(self):
        got = parse_ingest_overrides(["a=202.2", "b=75.4,c=1"])
        self.assertEqual(got, {"a": 202.2, "b": 75.4, "c": 1.0})

    def test_nothing_given(self):
        self.assertEqual(parse_ingest_overrides(None), {})

    def test_bad_pairs_stop_the_run(self):
        for bad in ("a", "=5", "a=", "a=x", "a=0", "a=-3", "a=nan", "a=inf"):
            with self.assertRaises(SystemExit, msg=bad):
                parse_ingest_overrides([bad])

    def test_a_name_may_hold_an_equals_sign_before_the_last(self):
        self.assertEqual(parse_ingest_overrides(["x=y=4"]), {"x=y": 4.0})


class ApplyTests(unittest.TestCase):
    def test_rate_mix_and_flags(self):
        rows = [_row("prod", 31.195, {"logs": 30.0, "metrics": 1.195}), _row("other", 5.0)]
        changed = apply_ingest_overrides(rows, {"prod": 202.162})
        self.assertEqual(rows[0]["bulk_gb_day"], 202.162)
        self.assertAlmostEqual(sum(rows[0]["bulk_mix"].values()), 202.162, places=2)
        self.assertGreater(rows[0]["bulk_mix"]["logs"], rows[0]["bulk_mix"]["metrics"])
        for flag in ("bulk_restart_gb_day", "bulk_short_window_gb_day", "bulk_fallback_gb_day"):
            self.assertEqual(rows[0][flag], 0.0)
        self.assertEqual(rows[0]["ingest_override_gb_day"], 202.162)
        self.assertEqual(rows[1]["bulk_gb_day"], 5.0)
        self.assertNotIn("ingest_override_gb_day", rows[1])
        self.assertEqual(changed, [{"name": "prod", "measured_gb_day": 31.195, "override_gb_day": 202.162}])

    def test_no_mix_is_written_as_logs(self):
        rows = [{"name": "prod", "bulk_gb_day": 0.0, "bulk_mix": {}}]
        apply_ingest_overrides(rows, {"prod": 10.0})
        self.assertEqual(rows[0]["bulk_mix"]["logs"], 10.0)

    def test_name_match_ignores_case(self):
        rows = [_row("Prod", 1.0)]
        apply_ingest_overrides(rows, {"prod": 2.0})
        self.assertEqual(rows[0]["bulk_gb_day"], 2.0)

    def test_unknown_name_stops_and_lists_bundles(self):
        with self.assertRaises(SystemExit) as ctx:
            apply_ingest_overrides([_row("prod", 1.0)], {"nope": 2.0})
        self.assertIn("nope", str(ctx.exception))
        self.assertIn("prod", str(ctx.exception))

    def test_no_overrides_changes_nothing(self):
        rows = [_row("prod", 1.0)]
        self.assertEqual(apply_ingest_overrides(rows, {}), [])
        self.assertEqual(rows[0]["bulk_gb_day"], 1.0)


class DraftTests(unittest.TestCase):
    def test_override_makes_a_draft(self):
        reasons = draft_reasons_of({"ingest_overrides": [{"name": "prod"}]}, {"integrity": {"passed": True}})
        self.assertEqual(reasons, ["ingest override"])

    def test_measured_run_is_not_a_draft(self):
        self.assertEqual(draft_reasons_of({}, {"integrity": {"passed": True}}), [])


class CarryTests(unittest.TestCase):
    def test_account_meta_takes_the_override_from_the_diagnostic_account(self):
        import inspect
        import run_consolidation
        source = inspect.getsource(run_consolidation.main)
        self.assertIn('acc["meta"]["ingest_overrides"] = diag_acc["meta"]["ingest_overrides"]', source)

    def test_account_meta_takes_the_partial_run_draft_from_the_diagnostic_account(self):
        import inspect
        import run_consolidation
        source = inspect.getsource(run_consolidation.main)
        self.assertIn('acc["meta"]["draft"] = bool((diag_acc.get("meta") or {}).get("draft")', source)

    def test_a_partial_run_is_a_draft_reason(self):
        self.assertEqual(draft_reasons_of({"draft": True}, {"integrity": {"passed": True}}), ["partial run"])

    def test_every_pdf_of_a_draft_run_takes_the_same_stamp(self):
        import render_pdf
        clean = {"meta": {}, "consolidation": {"integrity": {"passed": True}}}
        self.assertFalse(render_pdf.run_is_draft(clean))
        for meta, cons in (
            ({"ingest_overrides": [{"name": "prod"}]}, {}),
            ({"draft": True}, {}),
            ({"method": {"uncommitted_changes": True}}, {}),
            ({}, {"integrity": {"passed": False}}),
        ):
            acc = {"meta": meta, "consolidation": cons}
            self.assertTrue(render_pdf.run_is_draft(acc), meta or cons)
            self.assertIn("class='consolidation draft'", render_pdf.render_appendix_html(acc))

    def test_an_appendix_is_named_for_its_run(self):
        import render_pdf
        self.assertFalse(hasattr(render_pdf, "APPENDIX_STEM"))
        self.assertEqual(render_pdf.APPENDIX_SUFFIX, "serverless_consolidation_analysis_appendix")
        self.assertIn('f"{key}_{render_pdf.APPENDIX_SUFFIX}"'.replace("render_pdf.", ""), (K360 / "render_pdf.py").read_text())

    def test_a_regional_sizing_failure_is_on_disk_before_the_plan_step_reloads(self):
        import inspect, run_consolidation
        source = inspect.getsource(run_consolidation._diagnostics_document)
        failed = source.index('warn(diag, "regional_sizing_failed"')
        reload_at = source.index('diag = json.loads(diag_path.read_text())', failed)
        self.assertIn("seal_text(diag_path", source[failed:reload_at])

    def test_a_search_group_that_failed_is_a_gap_and_takes_no_eis(self):
        from consolidation_regional import _sync_plan_to_quote
        from consolidation_scope import _apply_eis_to_plan
        def acc():
            return {"sizing": {"deployment_plan": {"bars": [{"label": "Ceiling", "monthly": 10, "groups": [
                {"names": ["a"], "monthly": 10},
                {"names": ["b"], "monthly": 0.0, "search_left_out": "sheet error"},
                {"names": ["c"], "monthly": None, "unpriced_reason": "unpriced"}]}]}},
                "solutions": {"by_deployment": [{"name": n, "solution": "search"} for n in "abc"]},
                "cloud": {"by_deployment": [{"name": n, "region": "r1"} for n in "abc"]}}
        a = acc()
        _apply_eis_to_plan(a, 6.0)
        groups = a["sizing"]["deployment_plan"]["bars"][0]["groups"]
        self.assertEqual(groups[0]["monthly"], 16.0)       # the priced group takes all of it
        self.assertEqual(groups[1]["monthly"], 0.0)
        self.assertIsNone(groups[2]["monthly"])            # still unpriced, not turned into $0
        _sync_plan_to_quote(a, {"search": {"pricing": "quotable", "total_mo": 16, "by_region": [{"region": "r1", "monthly": 16}]}})
        bar = a["sizing"]["deployment_plan"]["bars"][0]
        self.assertIsNone(groups[1]["monthly"])
        self.assertEqual(groups[1]["unpriced_reason"], "sheet error")
        self.assertTrue(bar.get("gap"))


class RemainingFixesTests(unittest.TestCase):
    def test_an_override_naming_a_deployment_twice_or_one_with_two_bundles_stops_the_run(self):
        rows = [_row("a", 10.0), _row("b", 5.0), _row("b", 6.0)]
        with self.assertRaises(SystemExit):
            apply_ingest_overrides(rows, {"b": 100.0})          # two bundles share the name
        with self.assertRaises(SystemExit):
            apply_ingest_overrides([_row("a", 10.0)], {"a": 1.0, "A": 2.0})   # the same name in two cases

    def test_the_nearest_region_switch_rides_on_the_estimator_steps(self):
        import inspect, run_consolidation
        source = inspect.getsource(run_consolidation.main)
        self.assertIn('extra.append("--allow-nearest-region")', source)

    def test_an_unpriced_project_is_not_shown_as_free_per_cluster(self):
        from consolidation_scope import per_cluster_plan
        sols = [{"name": n, "solution": "observability", "daily_raw_gb": 10.0, "gb": 100.0, "ingest_source": "diagnostics"} for n in "ab"]
        sz = {"deployment_plan": {"bars": [{"label": "Ceiling", "projects": 2, "monthly": 50.0, "groups": [
            {"names": ["a"], "monthly": 50.0}, {"names": ["b"], "monthly": None, "unpriced_reason": "sheet error"}]}]}}
        out = per_cluster_plan(sz, {"solutions": {"by_deployment": sols}}, None)
        steps = {r["name"]: r["steps"][0] for r in out["rows"]}
        self.assertEqual(steps["a"]["monthly"], 50.0)
        self.assertIsNone(steps["b"]["monthly"])
        self.assertTrue(steps["b"]["unpriced"])
        self.assertEqual(out["unallocated"], [0.0])

    def test_proxy_days_and_retention_days_are_validated(self):
        import inspect, run_consolidation
        source = inspect.getsource(run_consolidation.main)
        self.assertIn("--proxy-days must be from 1 to 90", source)
        self.assertIn('getattr(args, "retention_days", None) is not None', source)

    def test_the_proxy_query_keeps_requests_with_no_user_agent(self):
        import proxy_logs
        from datetime import datetime, timezone
        query = proxy_logs.hourly_query(["0123456789abcdef0123456789abcdef"], datetime(2026, 12, 1, tzinfo=timezone.utc))
        self.assertIn("user_agent IS NULL OR NOT", query)


class MediumFixesTests(unittest.TestCase):
    def test_a_rate_limit_403_is_retried_and_other_403s_are_not(self):
        from sheets_io import _retryable_status
        self.assertTrue(_retryable_status(429))
        self.assertTrue(_retryable_status(503))
        self.assertTrue(_retryable_status(403, b'{"error": {"errors": [{"reason": "userRateLimitExceeded"}]}}'))
        self.assertFalse(_retryable_status(403, b'{"error": {"errors": [{"reason": "forbidden"}]}}'))
        self.assertFalse(_retryable_status(404))

    def test_two_zips_of_one_deployment_do_not_stop_an_override(self):
        rows = [dict(_row("a", 10.0), id="X"), dict(_row("a", 12.0), id="x")]
        changed = apply_ingest_overrides(rows, {"a": 50.0})
        self.assertEqual(len(changed), 2)
        rows = [dict(_row("a", 10.0), id="X"), dict(_row("a", 12.0), id="y")]
        with self.assertRaises(SystemExit):
            apply_ingest_overrides(rows, {"a": 50.0})

    def test_a_shared_name_suffix_is_not_part_of_the_name_the_admin_console_lists(self):
        from diag_account import _base_name
        self.assertEqual(_base_name("prod [ab12cd34]"), "prod")
        self.assertEqual(_base_name("prod"), "prod")
        self.assertEqual(_base_name("prod [x]"), "prod [x]")

    def test_a_retention_over_36_months_is_a_limit(self):
        import diag_account
        source = open(diag_account.__file__).read()
        self.assertIn('"code": "retention_capped"', source)

    def test_eis_is_not_priced_for_unsized_search_when_the_scope_is_unavailable(self):
        from consolidation_regional import _priced_search_names
        acc = {"solutions": {"by_deployment": [
            {"name": "live", "solution": "search", "gb": 10.0, "ingest_source": "diagnostics"},
            {"name": "gone", "solution": "search", "gb": 0.0, "ingest_source": "decommissioned"},
            {"name": "nobundle", "solution": "search", "gb": 0.0, "ingest_source": "active_no_bundle"}]},
            "cloud": {"by_deployment": []}, "sizing": {"ingest_source": "diagnostics"}}
        by_solution = {"search": {"pricing": "quotable (sheet)", "total_mo": 100}}
        self.assertEqual(_priced_search_names(acc, by_solution, {"status": "unavailable"}), {"live"})

    def test_the_proxy_key_preflight_reads_the_environment_and_only_warns(self):
        import inspect, run_consolidation
        source = inspect.getsource(run_consolidation.preflight)
        self.assertIn("os.environ.get(name)", source)
        self.assertIn('None if absent else True', source)


class QuoteIntegrityTests(unittest.TestCase):
    def test_the_run_key_carries_every_flag_that_changes_the_quote_and_nothing_at_default(self):
        from argparse import Namespace
        from run_account_analysis import price_flag_suffix
        self.assertEqual(price_flag_suffix(Namespace()), "")
        self.assertEqual(price_flag_suffix(Namespace(support="Enterprise", lookback_days=90, ech_scope="priced", proxy_days=7,
                                                     unmeasured="exclude", min_priced_ecu_pct=90.0)), "")
        self.assertEqual(price_flag_suffix(Namespace(support="Standard")), "_supportstandard")
        got = price_flag_suffix(Namespace(proxy_days=30, allow_dirty=True, allow_partial=True, skip_deployment_plan=True,
                                          unmeasured="fail", min_priced_ecu_pct=80.0, keep_serverless_spend=True))
        for part in ("_proxy30", "_dirty", "_partial", "_noplan", "_unmeasuredfail", "_minpriced80", "_keepspend"):
            self.assertIn(part, got)
        a, b = price_flag_suffix(Namespace(diags_dir="/tmp/a")), price_flag_suffix(Namespace(diags_dir="/tmp/b"))
        self.assertTrue(a.startswith("_diags") and a != b)

    def test_a_search_project_that_failed_without_a_reason_is_failed_not_nothing_to_price(self):
        from consolidation_headline import classify_groups
        bar = {"groups": [
            {"names": ["s"], "solution": "search", "monthly": None, "bulk_gb_day": 0},
            {"names": ["o"], "solution": "observability", "monthly": None, "bulk_gb_day": 0},
            {"names": ["p"], "solution": "observability", "monthly": 5.0, "bulk_gb_day": 3}]}
        got = classify_groups(bar)
        self.assertEqual([g["names"] for g in got["failed"]], [["s"]])
        self.assertEqual([g["names"] for g in got["nothing"]], [["o"]])

    def test_eis_lands_only_on_search_groups_the_headline_quoted(self):
        from consolidation_regional import _sync_plan_to_quote
        from consolidation_scope import _apply_eis_to_plan
        acc = {"sizing": {"deployment_plan": {"bars": [{"label": "Ceiling", "monthly": 30.0, "groups": [
            {"names": ["a"], "solution": "search", "region": "r1", "monthly": 10.0},
            {"names": ["b"], "solution": "search", "region": "r2", "monthly": 20.0}]}]}},
            "solutions": {"by_deployment": [{"name": n, "solution": "search"} for n in "ab"]},
            "cloud": {"by_deployment": [{"name": "a", "region": "r1"}, {"name": "b", "region": "r2"}]}}
        by_solution = {"search": {"pricing": "quotable (sheet)", "total_mo": 10.0, "by_region": [{"region": "r1", "monthly": 10.0}]}}
        _sync_plan_to_quote(acc, by_solution)          # r2 is not quoted, so its group leaves the plan
        _apply_eis_to_plan(acc, 6.0)
        bar = acc["sizing"]["deployment_plan"]["bars"][0]
        by = {g["names"][0]: g for g in bar["groups"]}
        self.assertEqual(by["a"]["monthly"], 16.0)     # all of the EIS, not a weighted share of it
        self.assertIsNone(by["b"]["monthly"])
        self.assertEqual(bar["monthly"], 16.0)

    def test_a_k360_observability_region_with_no_daily_field_is_not_skipped_as_zero_bulk(self):
        import inspect, consolidation_regional
        source = inspect.getsource(consolidation_regional)
        self.assertIn('g.get("has_daily")', source)


if __name__ == "__main__":
    unittest.main()
