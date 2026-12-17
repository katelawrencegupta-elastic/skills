"""Integrity tests for the diagnostic quote. No Google and no sheets."""
from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
import sys

sys.path.insert(0, str(HERE))
from skill_paths import find_skill, scripts_dir  # noqa: E402

K360 = scripts_dir(find_skill("k360-account-analysis", HERE))
sys.path.insert(0, str(K360))

from analyze import active_deployment_set  # noqa: E402
from consolidation import apply_quote_lookback, build_consolidation  # noqa: E402
from diag_account import apply_diagnostics  # noqa: E402
from run_consolidation import _apply_diagnostic_report_view, method_stamp  # noqa: E402
from render_pdf import consolidation_pdf_stem, render_consolidation_html  # noqa: E402
from size_serverless import estimate_title  # noqa: E402

from _test_support import (  # noqa: E402
    HERE,
    K360,
    _quote_account,
    _stamp_reconciled_billing,
    _stamp_search_eis,
    scope_account,
)



def _cover_pages(html: str) -> str:
    """The warnings page, the cover, and the cost-per-deployment page that carries what backs the cover's bars.

    The warnings open the report and the cover follows in the same stretch of HTML. The cover keeps the figures and the
    chart. The component table and the notes under it sit on the cost-per-deployment page.
    """
    parts = html.split("<section class='sec newpage'>")
    wanted = [part for part in parts[1:] if part.lstrip().startswith(("<h2>Cost per deployment", "<h2>Quote warnings and notes"))]
    return "<section class='sec newpage'>".join([parts[0], *wanted])


class SearchRegionsQuotedWeightTests(unittest.TestCase):
    """A Search region with no read-back is part of the fleet the quote does not represent."""

    BASE = [
        {"check": "Retention month", "score": 1.0, "passed": True},
        {"check": "Retention basis", "score": 1.0, "passed": True},
        {"check": "Bundle coverage", "score": 1.0, "passed": True},
        {"check": "Priced share", "score": 1.0, "passed": True},
        {"check": "Search EIS data", "score": 1.0, "passed": True},
    ]

    def regions(self, quoted_gb, left_out_gb):
        from quote_checks import _search_regions_row
        return _search_regions_row([
            {"region": "aws-us-east-1", "kind": "quoted", "stored_gb": quoted_gb},
            {"region": "aws-eu-west-1", "kind": "unquoted", "stored_gb": left_out_gb},
        ])

    def test_the_check_is_weighted_with_the_other_coverage_checks(self):
        from constants import CONFIDENCE_WEIGHTS
        self.assertEqual(CONFIDENCE_WEIGHTS["Search regions quoted"], CONFIDENCE_WEIGHTS["Bundle coverage"])

    def test_an_unquoted_region_lowers_the_score_and_is_named_as_a_driver(self):
        from quote_checks import confidence
        before = confidence(self.BASE)
        row = self.regions(quoted_gb=200.0, left_out_gb=400.0)   # a third of the Search store was quoted
        self.assertAlmostEqual(row["score"], 1 / 3, places=3)
        after = confidence(self.BASE + [row])
        self.assertLess(after["score"], before["score"])
        driver = next(d for d in after["drivers"] if d["check"] == "Search regions quoted")
        self.assertEqual(driver["weight"], 3)
        self.assertGreater(driver["cost"], 0)
        self.assertEqual(after["checks_counted"], before["checks_counted"] + 1)

    def test_one_region_or_every_region_quoted_changes_nothing(self):
        from quote_checks import _search_regions_row, confidence
        row = _search_regions_row([{"region": "aws-us-east-1", "kind": "quoted", "stored_gb": 100.0}])
        self.assertIsNone(row["score"])
        self.assertEqual(confidence(self.BASE + [row]), confidence(self.BASE))

    def test_it_still_warns_and_never_fails_the_quote(self):
        row = self.regions(quoted_gb=200.0, left_out_gb=400.0)
        self.assertTrue(row["passed"])
        self.assertTrue(row["warning"])


class ExcludedChargesTests(unittest.TestCase):
    """The serverless estimate leaves some charges out, and the ECH bill carries them. Say so beside the headline."""

    NAMES = ("data transfer out", "cross-project search", "Private Link")

    def built(self):
        acc = scope_account(ech_scope="priced", keep_serverless_spend=False)
        acc["consolidation"] = build_consolidation(acc, None)
        return acc

    def test_one_list_names_what_the_estimate_leaves_out(self):
        from constants import EXCLUDED_FROM_ESTIMATE
        self.assertEqual(tuple(EXCLUDED_FROM_ESTIMATE), self.NAMES)
        from run_consolidation import consolidation_brief
        self.assertEqual(tuple(consolidation_brief(self.built())["excluded_from_estimate"]), self.NAMES)

    def test_a_priced_quote_carries_the_limit_once_with_every_name(self):
        acc = self.built()
        limits = [row for row in acc["sizing"]["diagnostics"]["estimation_limits"] if row.get("code") == "charges_not_in_estimate"]
        self.assertEqual(len(limits), 1)
        self.assertEqual(limits[0]["severity"], "medium")
        for name in self.NAMES:
            self.assertIn(name, limits[0]["detail"])
        self.assertIn("ECH", limits[0]["detail"])
        from consolidation import note_excluded_charges
        sz = acc["sizing"]
        self.assertFalse(note_excluded_charges(sz, priced=True))         # already there: not added twice
        self.assertEqual(len([r for r in sz["diagnostics"]["estimation_limits"] if r.get("code") == "charges_not_in_estimate"]), 1)

    def test_a_quote_with_no_price_has_nothing_to_qualify(self):
        from consolidation import note_excluded_charges
        sz = {}
        self.assertFalse(note_excluded_charges(sz, priced=False))
        self.assertEqual((sz.get("diagnostics") or {}).get("estimation_limits") or [], [])

    def test_the_consolidation_records_the_list_for_the_renderer(self):
        self.assertEqual(tuple(self.built()["consolidation"]["excluded_from_estimate"]), self.NAMES)

    def test_the_cover_says_so_between_the_headline_and_the_next_page(self):
        html = render_consolidation_html(self.built())
        start = html.index("<div class='cover")
        end = html.index("<section class='sec newpage'>", start)
        cover = html[start:end]
        self.assertIn("Not in the serverless estimate", cover)
        for name in self.NAMES:
            self.assertIn(name, cover)

    def test_a_report_with_no_list_shows_no_callout(self):
        acc = self.built()
        acc["consolidation"].pop("excluded_from_estimate")
        self.assertNotIn("Not in the serverless estimate", render_consolidation_html(acc))


class FailedIntegrityIsDraftTests(unittest.TestCase):
    """A quote that fails its own checks is not verified. It carries the DRAFT stamp the way a dirty tree does."""

    def account(self, passed=True, dirty=False, draft=False):
        acc = scope_account(ech_scope="priced", keep_serverless_spend=False)
        acc["consolidation"] = build_consolidation(acc, None)
        acc["consolidation"]["integrity"]["passed"] = passed
        meta = acc.setdefault("meta", {})
        meta["draft"] = draft
        meta["method"] = {"commit": "abc1234", "uncommitted_changes": dirty}
        return acc

    def brief(self, acc):
        from run_consolidation import consolidation_brief
        return consolidation_brief(acc)

    def test_a_failed_integrity_check_makes_the_brief_a_draft_and_says_why(self):
        brief = self.brief(self.account(passed=False))
        self.assertTrue(brief["draft"])
        self.assertEqual(brief["draft_reasons"], ["integrity failed"])

    def test_a_passing_quote_on_a_clean_tree_is_not_a_draft(self):
        brief = self.brief(self.account(passed=True))
        self.assertFalse(brief["draft"])
        self.assertEqual(brief["draft_reasons"], [])

    def test_every_reason_a_quote_is_a_draft_is_named(self):
        brief = self.brief(self.account(passed=False, dirty=True, draft=True))
        self.assertEqual(brief["draft_reasons"], ["uncommitted changes", "partial run", "integrity failed"])
        self.assertTrue(self.brief(self.account(passed=True, draft=True))["draft"])         # the partial-run path is unchanged
        only_dirty = self.brief(self.account(passed=True, dirty=True))
        self.assertEqual(only_dirty["draft_reasons"], ["uncommitted changes"])

    def test_the_report_is_stamped_draft_when_integrity_failed_and_only_then(self):
        import re
        stamped = lambda acc: bool(re.search(r"<body class='[^']*\bdraft\b", render_consolidation_html(acc)))
        self.assertTrue(stamped(self.account(passed=False)))
        self.assertFalse(stamped(self.account(passed=True)))
        self.assertTrue(stamped(self.account(passed=True, dirty=True)))

    def test_the_chat_says_not_verified_for_a_failed_integrity_check(self):
        from run_consolidation import chat_lines
        lines = chat_lines(self.brief(self.account(passed=False)))
        self.assertIn("not verified", " ".join(lines).lower())


class RetentionAppliesTests(unittest.TestCase):
    """Retention sets the Observability and Security estimators' ladder. Search disk is not scaled by it."""

    def rows(self, *specs):
        return [{"name": f"d{i}", "solution": sol, "platform": plat, "daily_raw_gb": gb} for i, (sol, plat, gb) in enumerate(specs)]

    def test_only_observability_or_security_bulk_makes_retention_apply(self):
        from diag_inputs import retention_applies
        self.assertTrue(retention_applies(self.rows(("observability", "ech", 5.0))))
        self.assertTrue(retention_applies(self.rows(("security", "ech", 0.5), ("search", "ech", 9.0))))
        self.assertFalse(retention_applies(self.rows(("search", "ech", 18.3))))
        self.assertFalse(retention_applies(self.rows(("observability", "serverless", 5.0))))
        self.assertFalse(retention_applies(self.rows(("observability", "ech", 0.0))))
        self.assertFalse(retention_applies([]))
        self.assertFalse(retention_applies(None))

    def test_the_basis_check_is_not_applicable_when_retention_does_not_apply(self):
        from quote_checks import _retention_row
        coverage = {"bulk_gb_day": 18.32, "retention_policy_bulk_gb_day": 0.0}
        self.assertFalse(_retention_row(coverage)["passed"] is None)             # applies by default: scored, as before
        row = _retention_row(coverage, applies=False)
        self.assertIsNone(row["score"])
        self.assertIsNone(row["passed"])
        self.assertNotIn("warning", row)
        self.assertIn("Search", row["detail"])

    def test_the_month_check_is_not_applicable_when_retention_does_not_apply(self):
        from quote_checks import _retention_month_row
        scored = _retention_month_row({"has_bulk": True, "months": None})
        self.assertEqual(scored["score"], 0.0)                                   # unchanged when it applies
        self.assertTrue(scored["warning"])
        row = _retention_month_row({"has_bulk": True, "months": None, "applies": False})
        self.assertIsNone(row["score"])
        self.assertNotIn("warning", row)

    def test_a_search_only_fleet_loses_the_retention_drivers_and_gains_confidence(self):
        from quote_checks import confidence, integrity_score
        facts = {
            "coverage": {"bulk_gb_day": 18.32, "retention_policy_bulk_gb_day": 0.0},
            "retention_month": {"has_bulk": True, "months": None, "applies": True},
        }
        applies = integrity_score(facts)
        facts["retention_month"] = {**facts["retention_month"], "applies": False}
        not_applies = integrity_score(facts)
        names = lambda block: [d["check"] for d in block["confidence"].get("drivers") or []]
        self.assertIn("Retention basis", names(applies))
        self.assertNotIn("Retention basis", names(not_applies))
        self.assertNotIn("Retention month", names(not_applies))
        self.assertNotIn("Retention basis", [c["check"] for c in not_applies["checks"] if c.get("warning")])

    def test_the_fixtures_follow_what_they_have(self):
        from fixture_loader import load_case
        results = {}
        for name in ("ref-a", "ref-b"):
            account, infra = load_case(name)
            cons = build_consolidation(account, infra)
            results[name] = {c["check"]: c["score"] for c in cons["integrity"]["checks"] if c["check"].startswith("Retention")}
        self.assertEqual(results["ref-a"], {"Retention basis": None, "Retention month": None})   # Search only
        self.assertIsNotNone(results["ref-b"]["Retention basis"])                              # Observability and Search


class WrittenMonthTests(unittest.TestCase):
    """The written month is `meta.estimate_months` or nothing. No default month stands in for it."""

    def test_a_recorded_month_is_the_month(self):
        from diag_inputs import written_month
        self.assertEqual(written_month({"estimate_months": 6, "retention_month_basis": "index_average"}), 6)
        self.assertEqual(written_month({"estimate_months": 12.0}), 12)

    def test_no_month_recorded_is_none_and_not_twelve(self):
        from diag_inputs import written_month
        for meta in (None, {}, {"estimate_months": None}, {"estimate_months": 0}, {"estimate_months": True}, {"estimate_months": "6"}):
            self.assertIsNone(written_month(meta), meta)

    def test_an_unascertained_basis_is_none_whatever_else_is_recorded(self):
        from diag_inputs import written_month
        self.assertIsNone(written_month({"estimate_months": 12, "retention_month_basis": "unascertained"}))

    def test_the_run_does_not_borrow_the_k360_backup_month(self):
        import argparse
        from run_consolidation import _written_months
        args = argparse.Namespace(estimate_months=12)       # the K360 backup's own default
        self.assertIsNone(_written_months({"meta": {"retention_month_basis": "index_average"}}, args))
        self.assertEqual(_written_months({"meta": {"estimate_months": 5}}, args), 5)

    def test_the_brief_and_the_plan_carry_no_month_when_none_was_recorded(self):
        acc = scope_account(ech_scope="priced", keep_serverless_spend=False)
        acc["meta"].pop("estimate_months", None)
        acc["meta"]["retention_month_basis"] = "index_average"
        cons = build_consolidation(acc, None)
        self.assertIsNone(cons["estimate_months"])
        self.assertNotIn(12, [g.get("retention_months") for g in (cons.get("per_cluster_plan") or {}).get("rows") or []])


class SensitivityBaselineTests(unittest.TestCase):
    """The fleet sensitivity starts from the dollar the cover prints, not from the floor."""

    def build(self, whole=True):
        acc = _quote_account(g28=10, e73=0)
        _stamp_reconciled_billing(acc)
        acc["sizing"]["quote_options"] = {"ech_scope": "all", "keep_serverless_spend": True, "min_priced_ecu_pct": 90, "unmeasured": "exclude"}
        second = {"names": ["b"], "solution": "security", "region": "", "monthly": 40 if whole else None, "annual_year1": 480, "annual_steady_state": 480, "bulk_gb_day": 4}
        acc["sizing"]["deployment_plan"] = {"bars": [
            {"label": "Ceiling", "projects": 4, "monthly": 100, "groups": [
                {"names": ["a"], "solution": "observability", "region": "", "monthly": 60, "annual_year1": 720, "annual_steady_state": 720, "bulk_gb_day": 10},
                second,
            ]},
            {"label": "Floor", "projects": 1, "monthly": 400},
        ]}
        return build_consolidation(acc, None)

    def baseline(self, cons):
        return next(r for r in cons["sensitivity"]["fleet"] if "estimator basis" in r["scenario"])

    def test_the_baseline_row_is_the_one_to_one_headline(self):
        cons = self.build()
        self.assertEqual(cons["pricing_model"]["model"], "1to1")
        floor = cons["pricing_model"]["floor"]["serverless_mo"]
        self.assertNotEqual(cons["savings"]["serverless_mo"], floor)          # the two differ, so the test means something
        row = self.baseline(cons)
        self.assertEqual(row["scale"], 1.0)
        self.assertEqual(row["serverless_mo"], cons["savings"]["serverless_mo"])

    def test_every_row_says_which_headline_it_scales(self):
        cons = self.build()
        self.assertTrue(all(r["basis"] == "1to1" for r in cons["sensitivity"]["fleet"]))

    def test_the_floor_headline_is_unchanged(self):
        cons = self.build(whole=False)      # a ceiling project with bulk and no price: the headline stays the floor
        self.assertEqual(cons["pricing_model"]["model"], "floor")
        row = self.baseline(cons)
        self.assertEqual(row["serverless_mo"], cons["savings"]["serverless_mo"])
        self.assertTrue(all(r["basis"] == "floor" for r in cons["sensitivity"]["fleet"]))


class EstimatorMonotoneUnderOneToOneTests(unittest.TestCase):
    """A floor that prices above the 1:1 ceiling is a warning when the headline is the ceiling."""

    RISING = [{"label": "Ceiling", "projects": 8, "monthly": 1000}, {"label": "Floor", "projects": 2, "monthly": 1200}]
    ONE_TO_ONE = {"applies": True, "model": "1to1"}
    FLOOR = {"applies": False, "model": "floor", "reason": "a project had no price"}

    def test_a_rise_is_a_warning_when_the_headline_is_the_ceiling(self):
        from quote_checks import _plan_row
        row = _plan_row(self.RISING, self.ONE_TO_ONE)
        self.assertTrue(row["passed"])
        self.assertTrue(row["warning"])
        self.assertLess(row["score"], 1.0)
        self.assertIn("Floor (2 projects) $1,200 is above Ceiling (8 projects) $1,000", row["detail"])
        self.assertIn("does not use", row["detail"])

    def test_a_rise_still_blocks_when_the_headline_is_the_floor_or_unknown(self):
        from quote_checks import _plan_row
        self.assertFalse(_plan_row(self.RISING, self.FLOOR)["passed"])
        self.assertFalse(_plan_row(self.RISING, None)["passed"])
        self.assertFalse(_plan_row(self.RISING)["passed"])
        self.assertNotIn("warning", _plan_row(self.RISING, self.FLOOR))

    def test_a_flat_plan_is_unchanged_under_either_headline(self):
        from quote_checks import _plan_row
        flat = [{"label": "Ceiling", "projects": 8, "monthly": 1000}, {"label": "Floor", "projects": 2, "monthly": 900}]
        for facts in (self.ONE_TO_ONE, self.FLOOR, None):
            row = _plan_row(flat, facts)
            self.assertEqual((row["score"], row["passed"]), (1.0, True))
            self.assertNotIn("warning", row)

    def test_the_score_passes_the_quote_and_lists_the_warning(self):
        from quote_checks import integrity_score
        scored = integrity_score({"plan": self.RISING, "headline_basis": self.ONE_TO_ONE})
        row = next(c for c in scored["checks"] if c["check"] == "Estimator monotone")
        self.assertTrue(row["passed"] and row["warning"])
        self.assertNotIn("Estimator monotone", [c["check"] for c in scored["checks"] if c.get("passed") is False])


class EstimatorMonotoneTests(unittest.TestCase):
    def test_a_rising_step_fails_the_quote_and_leaves_the_readback(self):
        from quote_checks import _plan_row
        flat = [{"label": "Ceiling", "projects": 8, "monthly": 1000}, {"label": "-25%", "projects": 6, "monthly": 900}, {"label": "Floor", "projects": 1, "monthly": 700}]
        row = _plan_row(flat)
        self.assertEqual((row["score"], row["passed"]), (1.0, True))
        rising = [{"label": "Ceiling", "projects": 8, "monthly": 1000}, {"label": "-25%", "projects": 3, "monthly": 700}, {"label": "Floor", "projects": 2, "monthly": 900}]
        row = _plan_row(rising)
        self.assertFalse(row["passed"])
        self.assertEqual(row["score"], 0.5)
        self.assertIn("Floor (2 projects) $900 is above -25% (3 projects) $700", row["detail"])
        # Small rises inside 2% plus $5 are rounding.
        self.assertTrue(_plan_row([{"label": "a", "projects": 2, "monthly": 100}, {"label": "b", "projects": 1, "monthly": 106}])["passed"])
        self.assertIsNone(_plan_row([{"label": "a", "projects": 1, "monthly": 100}])["score"])

    def test_a_floor_above_the_one_to_one_ceiling_is_a_warning_in_the_score(self):
        acc = _quote_account(g28=10, e73=0)
        _stamp_reconciled_billing(acc)
        acc["sizing"]["quote_options"] = {"ech_scope": "all", "keep_serverless_spend": True, "min_priced_ecu_pct": 90, "unmeasured": "exclude"}
        acc["sizing"]["deployment_plan"] = {"bars": [
            {"label": "Ceiling", "projects": 4, "monthly": 100, "groups": [
                {"names": ["a"], "solution": "observability", "region": "", "monthly": 60, "annual_year1": 720, "annual_steady_state": 720, "bulk_gb_day": 10},
                {"names": ["b"], "solution": "security", "region": "", "monthly": 40, "annual_year1": 480, "annual_steady_state": 480, "bulk_gb_day": 4},
            ]},
            {"label": "Floor", "projects": 1, "monthly": 400},
        ]}
        cons = build_consolidation(acc, None)
        row = next(r for r in cons["integrity"]["checks"] if r["check"] == "Estimator monotone")
        # The headline is the 1:1 ceiling, which the floor does not use, so a floor above it is a warning.
        self.assertTrue(row["passed"])
        self.assertTrue(row["warning"])
        failed = [r["check"] for r in cons["integrity"]["checks"] if r.get("passed") is False]
        self.assertNotIn("Estimator monotone", failed)
        self.assertEqual(cons["pricing_model"]["floor"]["serverless_mo"], 180)     # the read-back is still the dollar
        self.assertEqual(cons["pricing_model"]["model"], "1to1")
        self.assertEqual(cons["savings"]["serverless_mo"], 100)     # the headline is the one-project-per-deployment ceiling


def _group(name, solution, monthly, *, bulk=10, annual=None, **extra):
    """One plan group, as `assemble_plan_bars` writes it."""
    row = {"names": [name], "solution": solution, "region": "", "monthly": monthly, "bulk_gb_day": bulk}
    if monthly is not None and annual is not False:
        row.update({"monthly_unrounded": monthly, "annual_year1": monthly * 12 if annual is None else annual, "annual_steady_state": monthly * 12 if annual is None else annual})
    row.update(extra)
    return row


def _account_with_ceiling(groups, *, bar_monthly=None, gap=False, projects=4):
    acc = _quote_account(g28=10, e73=0)       # the floor is Observability 100 + Security 80
    _stamp_reconciled_billing(acc)
    total = sum(float(g["monthly"]) for g in groups if g.get("monthly") is not None)
    bar = {"label": "Ceiling", "projects": projects, "monthly": total if bar_monthly is None else bar_monthly, "groups": groups}
    if gap:
        bar["gap"] = True
    acc["sizing"]["deployment_plan"] = {"bars": [bar, {"label": "Floor", "projects": 1, "monthly": 180}], "floor": 1}
    return acc


class HeadlineBasisTests(unittest.TestCase):
    """The printed one-project-per-deployment price is the ceiling, whole, and the checks read it."""

    def _check(self, cons, name):
        return next(row for row in cons["integrity"]["checks"] if row["check"] == name)

    def test_a_ceiling_missing_a_project_is_not_the_headline(self):
        # F3. One project with bulk came back with no price. The bar's monthly is the other projects' sum.
        acc = _account_with_ceiling(
            [_group("a", "observability", 220), _group("b", "observability", None, unpriced_reason="Observability sheet did not fill"), _group("d", "security", 80)],
            gap=True,
        )
        cons = build_consolidation(acc, None)
        pm = cons["pricing_model"]
        self.assertEqual(pm["model"], "floor")
        self.assertIn("1 of 3 projects", pm["reason"])
        self.assertIn("b", pm["unpriced"])
        self.assertEqual(cons["savings"]["serverless_mo"], pm["floor"]["serverless_mo"])     # not the 300 partial sum
        self.assertIn("one_to_one_unpriced", [row["code"] for row in acc["sizing"]["diagnostics"]["estimation_limits"]])
        self.assertTrue(any("not one project per deployment" in note for note in cons["notes"]))
        self.assertIsNone(self._check(cons, "Headline basis")["passed"])       # the floor is the headline: n/a

    def test_a_project_with_no_bulk_or_left_out_by_the_headline_is_not_a_missing_price(self):
        # A deployment whose bundle measured no bulk has nothing to price. The headline leaves it out too.
        acc = _account_with_ceiling(
            [_group("a", "observability", 220), _group("idle", "observability", None, bulk=0, unpriced_reason="unpriced"), _group("d", "security", 80)],
            gap=True,
        )
        cons = build_consolidation(acc, None)
        self.assertEqual(cons["pricing_model"]["model"], "1to1")
        self.assertEqual(cons["savings"]["serverless_mo"], 300 + (cons["savings"].get("ml_eis_mo") or 0))
        self.assertNotIn("one_to_one_unpriced", [row["code"] for row in (acc["sizing"].get("diagnostics") or {}).get("estimation_limits", [])])

    def test_the_lines_and_the_headline_the_checks_read_are_the_ceiling(self):
        # F2. Line agreement reconciles the printed total, not the floor.
        acc = _account_with_ceiling([_group("a", "observability", 220), _group("d", "security", 80)])
        cons = build_consolidation(acc, None)
        pm = cons["pricing_model"]
        self.assertEqual([(l["solution"], l["monthly"]) for l in pm["lines"]], [("observability", 220), ("security", 80)])
        self.assertEqual(cons["reconciliation"]["total_mo"], 180)                     # the floor stays on reconciliation
        self.assertEqual([q["monthly"] for q in cons["reconciliation"]["quotes"]], [100, 80])
        line = self._check(cons, "Line agreement")
        self.assertTrue(line["passed"])
        self.assertIn("$300.00", line["detail"])
        basis = self._check(cons, "Headline basis")
        self.assertTrue(basis["passed"])
        self.assertEqual(basis["score"], 1.0)
        # Plan consistency is the floor bar against the floor total, so a $300 headline does not fail it.
        self.assertTrue(self._check(cons, "Plan consistency")["passed"] in (True, None))

    def test_a_ceiling_that_prices_a_solution_the_headline_did_not_quote_fails_the_quote(self):
        # Only Observability priced at the ceiling. The headline quoted Security as well.
        acc = _account_with_ceiling([_group("a", "observability", 300)])
        cons = build_consolidation(acc, None)
        self.assertEqual(cons["pricing_model"]["model"], "1to1")
        basis = self._check(cons, "Headline basis")
        self.assertFalse(basis["passed"])
        self.assertIn("security", basis["detail"])
        self.assertFalse(cons["integrity"]["passed"])

    def test_the_check_names_each_way_the_printed_total_can_be_wrong(self):
        from quote_checks import _headline_basis_row
        ok = {"applies": True, "printed_mo": 300.0, "expected_mo": 300.0, "unpriced": [], "missing": [], "extra": [], "projects": 4}
        self.assertEqual((_headline_basis_row(ok)["score"], _headline_basis_row(ok)["passed"]), (1.0, True))
        off = _headline_basis_row({**ok, "printed_mo": 300.0, "expected_mo": 250.0})
        self.assertFalse(off["passed"])
        self.assertIn("$300.00", off["detail"])
        self.assertIn("$250.00", off["detail"])
        self.assertAlmostEqual(off["score"], 0.667, places=3)
        self.assertIn("ceiling prices search", _headline_basis_row({**ok, "extra": ["search"]})["detail"])
        self.assertIn("1 project(s) at the ceiling have no price", _headline_basis_row({**ok, "unpriced": ["x"]})["detail"])
        self.assertIsNone(_headline_basis_row({"applies": False, "reason": "why"})["passed"])
        self.assertIsNone(_headline_basis_row(None)["passed"])

    def test_headline_facts_sum_the_groups_again_and_do_not_trust_the_bar_total(self):
        from consolidation_headline import ceiling_basis, headline_facts
        sz = {"deployment_plan": {"bars": [{"label": "Ceiling", "projects": 2, "monthly": 999, "groups": [_group("a", "observability", 60), _group("d", "security", 40)]}]}}
        by_solution = {"observability": {"pricing": "quotable", "total_mo": 60}, "security": {"pricing": "quotable", "total_mo": 40}}
        basis = ceiling_basis(sz, by_solution, [], 100)
        self.assertEqual(basis["monthly"], 100)                     # from the groups, not the bar's 999
        facts = headline_facts(basis, sz, by_solution, 110.0, 10.0)
        self.assertEqual(facts["expected_mo"], 110.0)               # groups 100 plus the ML line 10
        self.assertEqual((facts["missing"], facts["extra"], facts["unpriced"]), ([], [], []))

    def test_a_region_the_headline_quoted_and_the_ceiling_did_not_price_is_named(self):
        from consolidation_headline import ceiling_basis, headline_facts
        groups = [_group("a", "observability", 60, region="us-east-1")]
        sz = {"deployment_plan": {"bars": [{"label": "Ceiling", "projects": 1, "monthly": 60, "groups": groups}]}}
        by_solution = {"observability": {"pricing": "quotable", "total_mo": 100, "by_region": [
            {"region": "us-east-1", "monthly": 60, "pricing": "quotable"}, {"region": "eu-west-1", "monthly": 40, "pricing": "quotable"}]}}
        facts = headline_facts(ceiling_basis(sz, by_solution, [], 100), sz, by_solution, 60.0, 0)
        self.assertEqual(facts["missing"], ["observability in eu-west-1"])

    def test_a_ceiling_line_is_one_line_per_solution_and_region_with_its_annual(self):
        from consolidation_headline import ceiling_lines
        floor = [{"solution": "observability", "retention_months": 12}, {"solution": "search", "retention_months": None}]
        lines = ceiling_lines([
            _group("a", "observability", 10.004, region="r1"), _group("b", "observability", 20.004, region="r1"),
            _group("s", "search", 50.5, region="r1", eis_with_support_mo=5.5, annual=606),
        ], floor)
        obs = next(l for l in lines if l["solution"] == "observability")
        self.assertEqual((obs["monthly"], obs["projects"], obs["retention_months"]), (30.01, 2, 12))
        self.assertEqual(obs["annual_steady_state"], round(12 * (10.004 + 20.004), 2))
        search = next(l for l in lines if l["solution"] == "search")
        self.assertEqual(search["annual_steady_state"], round(search["monthly"] * 12, 2))   # carries EIS: derived from the monthly
        self.assertFalse(obs["annual_derived"])
        derived = ceiling_lines([_group("a", "observability", 10, annual=False)], floor)[0]
        self.assertTrue(derived["annual_derived"])
        self.assertEqual(derived["annual_steady_state"], 120)

    def test_year_agreement_allows_a_cent_of_rounding_per_sheet_and_not_per_line(self):
        from quote_checks import _year_row
        # 10 sheets, each annual rounded to the cent: the sum can sit 0.03 from 12 x the monthly.
        many = {"monthly": 100.0, "monthly_unrounded": 100.0, "annual_year1": 1200.03, "annual_steady_state": 1200.03, "retention_months": 12, "projects": 10}
        self.assertTrue(_year_row([many])["passed"])
        single = {**many, "projects": 1}
        self.assertFalse(_year_row([single])["passed"])
        self.assertFalse(_year_row([{**many, "annual_steady_state": 1200.5, "annual_year1": 1200.5}])["passed"])


class PlanGroupsCarrySolutionTests(unittest.TestCase):
    def test_priced_groups_carry_solution_region_and_the_unrounded_monthly(self):
        from plan_sizing import assemble_plan_bars
        specs = [{"cut_pct": 0, "label": "Ceiling", "projects": 2, "groups": [
            {"names": ["a"], "sheet": 0, "solution": "observability", "region": "r1"},
            {"names": ["b"], "sheet": 1, "solution": "security", "region": "r2"},
            {"names": ["c"], "sheet": None, "solution": "observability", "region": "r1", "bulk_gb_day": 0},
        ]}]
        bar = assemble_plan_bars(specs, [{"monthly": 10, "monthly_unrounded": 10.004, "annual_year1": 120, "annual_steady_state": 120}, {"monthly": 5, "monthly_unrounded": 5.0}])["bars"][0]
        self.assertEqual([(g["solution"], g["region"]) for g in bar["groups"]], [("observability", "r1"), ("security", "r2"), ("observability", "r1")])
        self.assertEqual(bar["groups"][0]["monthly_unrounded"], 10.004)
        self.assertTrue(bar["gap"])     # the project with no bulk has no price, which the headline reads as nothing to price

    def test_a_bar_that_priced_only_some_of_its_projects_keeps_its_gap_on_the_page_rows(self):
        from consolidation_scope import _deployment_bars
        sz = {"deployment_plan": {"bars": [{"label": "Ceiling", "projects": 3, "monthly": 70, "gap": True, "unpriced_reason": "b did not fill"}]}}
        bars = _deployment_bars(sz, {}, [])
        self.assertEqual((bars[0]["gap"], bars[0]["unpriced_reason"]), (True, "b did not fill"))

    def test_a_plan_written_before_groups_carried_a_solution_is_read_from_the_names(self):
        # Stored accounts are rebuilt from disk. An old plan has no solution on its groups.
        acc = _account_with_ceiling([_group("o11y", "observability", 220), _group("sec", "security", 80)])
        for group in acc["sizing"]["deployment_plan"]["bars"][0]["groups"]:
            group.pop("solution"); group.pop("region")
        acc["solutions"]["by_deployment"] = [
            {"name": "o11y", "solution": "observability", "platform": "ech", "daily_raw_gb": 10, "ingest_source": "diagnostics"},
            {"name": "sec", "solution": "security", "platform": "ech", "daily_raw_gb": 4, "ingest_source": "diagnostics"},
        ]
        cons = build_consolidation(acc, None)
        self.assertEqual(cons["pricing_model"]["model"], "1to1")
        self.assertEqual({l["solution"] for l in cons["pricing_model"]["lines"]}, {"observability", "security"})
        self.assertTrue(next(r for r in cons["integrity"]["checks"] if r["check"] == "Headline basis")["passed"])

    def test_a_project_that_cannot_be_tied_to_a_solution_is_never_read_as_observability(self):
        from consolidation_headline import classify_groups
        # The classifier does not default an unstamped price to a solution: it cannot be verified, so it is a failure.
        ghost = {**_group("ghost", "observability", 220), "solution": None}
        parts = classify_groups({"groups": [ghost, _group("d", "security", 80)]})
        self.assertEqual([g["names"] for g in parts["failed"]], [["ghost"]])
        self.assertEqual([g["names"] for g in parts["priced"]], [["d"]])

    def test_an_unidentifiable_project_cannot_ship_a_verified_headline(self):
        # The names are not on the account and the group names no solution. The sync reads that as Search, which the
        # headline did not quote, so the project drops out of the ceiling and Headline basis fails the quote.
        acc = _account_with_ceiling([_group("ghost", "observability", 220), _group("d", "security", 80)])
        acc["sizing"]["deployment_plan"]["bars"][0]["groups"][0].pop("solution")
        cons = build_consolidation(acc, None)
        basis = next(r for r in cons["integrity"]["checks"] if r["check"] == "Headline basis")
        self.assertFalse(basis["passed"])
        self.assertIn("observability", basis["detail"])
        self.assertFalse(cons["integrity"]["passed"])

    def test_the_sync_reads_a_groups_own_solution_when_the_name_is_not_on_the_account(self):
        from consolidation_regional import _sync_plan_to_quote
        acc = {"sizing": {"deployment_plan": {"bars": [{"label": "Ceiling", "monthly": 90, "groups": [
            {"names": ["x"], "solution": "observability", "region": "", "monthly": 60},
            {"names": ["y"], "solution": "security", "region": "", "monthly": 30}]}]}}, "solutions": {"by_deployment": []}}
        _sync_plan_to_quote(acc, {"observability": {"pricing": "quotable", "total_mo": 60}})
        groups = acc["sizing"]["deployment_plan"]["bars"][0]["groups"]
        self.assertEqual(groups[0]["monthly"], 60)
        self.assertIsNone(groups[1]["monthly"])
        self.assertTrue(groups[1]["left_out_of_quote"])      # the headline left Security out, so this is not a failed sheet


class RegionAliasTests(unittest.TestCase):
    """An alias may respell a region name. It may not move the place or the cloud."""

    def test_a_respelled_name_is_the_same_region(self):
        from quote_checks import _alias_same_number
        for region, recorded in (
            ("us-east-1", "AWS: us-east-1 (N. Virginia) "),
            ("us-east1", "GCP: us-east-1 (S. Carolina) "),
            ("useast1", "AZURE: us-east-1 (Virginia) "),
        ):
            self.assertTrue(_alias_same_number(region, recorded), f"{region} vs {recorded}")

    def test_a_different_place_with_the_same_number_is_not_an_alias(self):
        from quote_checks import _alias_same_number
        self.assertFalse(_alias_same_number("ap-southeast-1", "AWS: ap-northeast-1 (Tokyo) "))
        self.assertFalse(_alias_same_number("eu-west-1", "AWS: us-west-1 "))

    def test_a_different_number_is_not_an_alias(self):
        from quote_checks import _alias_same_number
        self.assertFalse(_alias_same_number("ap-southeast-2", "AWS: ap-southeast-1 (Singapore) "))

    def test_a_sheet_on_another_cloud_is_flagged_first(self):
        from quote_checks import _region_fidelity_row
        row = _region_fidelity_row([{
            "solution": "security", "region": "us-east-2", "provider": "aws",
            "region_match": "AZURE: us-east-2 (Virginia) (alias)",
        }])
        self.assertTrue(row["passed"])       # a mismatch flags, it does not withhold the quote
        self.assertTrue(row["warning"])
        self.assertIn("another cloud", row["detail"])

    def test_the_same_cloud_passes(self):
        from quote_checks import _region_fidelity_row
        row = _region_fidelity_row([{
            "solution": "security", "region": "us-east-2", "provider": "aws",
            "region_match": "AWS: us-east-2 (Ohio) (alias)",
        }])
        self.assertTrue(row["passed"])


class FixtureCrossCheckTests(unittest.TestCase):
    def _run(self, name):
        from fixture_loader import load_case
        account, infra = load_case(name)
        cons = build_consolidation(account, infra)
        account["consolidation"] = cons
        html = render_consolidation_html(account)
        return cons, html

    def test_fixtures_render_offline(self):
        from fixture_loader import CASES, load_case
        for name in CASES:
            account, infra = load_case(name)
            cons = build_consolidation(account, infra)
            account["consolidation"] = cons
            html = render_consolidation_html(account)
            self.assertIn("<html", html.lower())
            self.assertNotIn("flatiron", html.lower())
            self.assertNotIn("millipore", html.lower())
            self.assertNotIn("pepsi", html.lower())

    def test_floor_matches_the_headline_when_the_floor_is_one_project_per_region(self):
        from fixture_loader import load_case
        for name in ("ref-a", "ref-b", "ref-c"):
            account, infra = load_case(name)
            cons = build_consolidation(account, infra)
            plan = (account.get("sizing") or {}).get("deployment_plan") or {}
            if not isinstance(plan, dict):
                continue
            bars = plan.get("bars") or []
            floor = next((bar for bar in bars if isinstance(bar, dict) and bar.get("label") == "Floor"), None)
            if floor is None or floor.get("monthly") is None or floor.get("projects") is None:
                continue
            headline = ((cons.get("pricing_model") or {}).get("floor") or {}).get("serverless_mo")
            if headline is None:
                continue
            regional = plan.get("floor")
            if regional is not None and int(floor["projects"]) != int(regional):
                continue
            gap = abs(float(floor["monthly"]) - float(headline))
            self.assertLessEqual(gap, abs(float(headline)) * 0.01 + 5, name)

    def test_quoted_regions_are_exact_or_alias_on_the_same_provider(self):
        for name in ("ref-a", "ref-b", "ref-c"):
            cons, _html = self._run(name)
            for row in cons["integrity"]["checks"]:
                if row["check"] != "Region fidelity":
                    continue
                # Never a failure. A substitute region is named instead.
                self.assertIn(row["passed"], (True, None))
                if "provider_default" in (row.get("detail") or ""):
                    self.assertTrue(row.get("warning"), name)

    def test_page_one_ech_and_serverless_cover_the_same_deployments(self):
        from consolidation import unpriced_reason
        from fixture_loader import load_case
        for name in ("ref-a", "ref-b", "ref-c"):
            account, _infra = load_case(name)
            cons, _html = self._run(name)
            priced = cons.get("ech_recent_months_priced") or {}
            self.assertEqual(priced.get("basis"), "monthly_by_deployment")
            by_solution = (cons.get("serverless") or {}).get("by_solution") or {}
            regions = {}
            for dep in ((account.get("cloud") or {}).get("by_deployment") or []):
                if isinstance(dep, dict) and dep.get("name"):
                    regions[str(dep["name"])] = dep.get("region")
            diagnostic = (account.get("sizing") or {}).get("ingest_source") == "diagnostics"
            for dep in (account.get("solutions") or {}).get("by_deployment") or []:
                if not isinstance(dep, dict) or not dep.get("name") or dep.get("platform") == "serverless":
                    continue
                if unpriced_reason(dep, by_solution, diagnostic) is not None:
                    continue
                blk = by_solution.get(dep.get("solution") or "search") or {}
                self.assertIn("quotable", str(blk.get("pricing") or ""), dep["name"])
                rows = blk.get("by_region") or []
                if not rows:
                    continue
                quoted_regions = {row.get("region") for row in rows if row.get("monthly") is not None}
                self.assertIn(regions.get(str(dep["name"])), quoted_regions, dep["name"])
            for sol, blk in by_solution.items():
                rows = blk.get("by_region") or []
                if any(str(row.get("pricing") or "").startswith("rejected") or row.get("monthly") is None and "not quoted" in str(row.get("pricing") or "") for row in rows):
                    self.assertNotIn("quotable", str(blk.get("pricing") or ""), sol)

    def test_an_unverified_comparison_is_not_called_a_saving(self):
        for name in ("ref-a", "ref-b", "ref-c"):
            cons, html = self._run(name)
            scope = cons.get("ech_scope") or {}
            if cons.get("integrity", {}).get("passed") is False and scope.get("status") == "unavailable":
                self.assertNotIn("estimated savings from", html.lower())
                self.assertNotIn("estimated monthly reduction", html.lower())
                self.assertIn("serverless estimate for", html)

    def test_fixtures_have_no_live_identifiers(self):
        from pathlib import Path
        import re
        root = Path(__file__).resolve().parent / "tests" / "fixtures"
        banned = re.compile(r"docs\.google\.com|drive\.google\.com|/Users/|acct-[abc](?:_[A-Za-z0-9]|[A-Za-z]|[, ])|\"ARR\"")
        hex_id = re.compile(r"\b[0-9a-f]{32}\b")
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix not in {".json", ".html", ".md"}:
                continue
            text = path.read_text()
            self.assertIsNone(banned.search(text), path.name)
            self.assertIsNone(hex_id.search(text), path.name)


class ReviewRegressionTests(unittest.TestCase):
    def test_diagnostic_fields_override_conflicting_tracker_measurements_and_record_sources(self):
        acc = {
            "solutions": {"by_deployment": [{
                "name": "measured", "id": "c" * 32, "platform": "ech", "solution": "observability",
                "gb": 999, "daily_raw_gb": 888, "retention_days": 777,
                "logs_gb_day": 300, "metrics_gb_day": 400, "ecu": 120,
            }], "totals": {"observability": {}, "security": {}, "search": {}}},
            "sizing": {"consolidated": {"observability": {"stored_gb": 999, "daily_raw_gb": 888}}},
            "storage": {"data_stored_gb": 999, "by_deployment": [{"name": "measured", "data_stored_gb": 999, "docs_count": 123}]},
            "ecu": {"total_lookback": 456},
            "workload": {"ingest": {"docs_per_sec": 7}},
        }
        row = {"name": "measured", "id": "c" * 32, "store_gb": 12, "bulk_gb_day": 2, "retention_days": 30,
               "retention_days_metrics": 10, "retention_index_count": 40, "retention_index_days_sum": 1200.0,
               "retention_index_age_bytes": 30 * 12e9, "retention_index_bytes": 12e9,
               "bulk_mix": {"logs": 1.0, "k8s_logs": 0.2, "metrics": 0.5, "traces": 0.5}}
        out = apply_diagnostics(acc, [row])
        dep = out["solutions"]["by_deployment"][0]
        self.assertEqual((dep["gb"], dep["daily_raw_gb"], dep["retention_days"]), (12, 2, 30))
        self.assertEqual((dep["logs_gb_day"], dep["metrics_gb_day"], dep["retention_days_metrics"]), (1.0, 0.5, 10))
        self.assertEqual(dep["field_sources"]["gb"], "diagnostics")
        self.assertEqual(dep["field_sources"]["ecu"], "cloud_tracker_billing")
        self.assertEqual(out["storage"]["data_stored_gb"], 12)
        self.assertEqual(out["storage"]["by_deployment"][0]["data_stored_gb"], 12)
        self.assertEqual(out["storage"]["by_deployment"][0]["docs_count"], 123)
        self.assertEqual(out["ecu"]["total_lookback"], 456)
        self.assertEqual(out["workload"]["ingest"]["docs_per_sec"], 7)
        self.assertIn("diagnostic_authoritative", out["sizing"]["source_precedence"])
        self.assertEqual(out["sizing"]["diagnostics"]["estimation_limits"], [])

    def test_diagnostic_report_view_overrides_measurements_but_keeps_tracker_billing_and_workload(self):
        account = {
            "storage": {"data_stored_gb": 900},
            "solutions": {"totals": {"search": {"gb": 900}}},
            "ecu": {"total_lookback": 123},
            "workload": {"search": {"peak": {"qps": 42}}},
            "sizing": {},
        }
        diagnostic = {
            "storage": {"data_stored_gb": 12},
            "solutions": {"totals": {"search": {"gb": 12}}},
            "sizing": {"source_precedence": {"diagnostic_authoritative": ["store"]}},
            "ecu": {"total_lookback": 999},
            "workload": {"search": {"peak": {"qps": 999}}},
        }
        _apply_diagnostic_report_view(account, diagnostic)
        self.assertEqual(account["storage"]["data_stored_gb"], 12)
        self.assertEqual(account["solutions"]["totals"]["search"]["gb"], 12)
        self.assertEqual(account["ecu"]["total_lookback"], 123)
        self.assertEqual(account["workload"]["search"]["peak"]["qps"], 42)
        self.assertEqual(account["sizing"]["source_precedence"]["diagnostic_authoritative"], ["store"])

    """Defects a review found in the window, scope, and unmeasured-deployment changes."""

    def test_search_ingest_share_excludes_k360_sizes_from_the_denominator(self):
        from size_serverless import org_store_gb
        acc = {
            "deployments": {"active": {"month": "2026-10", "names": ["search", "o11y", "nobundle"]}},
            "solutions": {"by_deployment": [
                {"name": "search", "solution": "search", "platform": "ech", "gb": 100, "ecu": 1},
                {"name": "o11y", "solution": "observability", "platform": "ech", "gb": 900, "ecu": 1},
                {"name": "nobundle", "solution": "observability", "platform": "ech", "gb": 9000, "ecu": 1},
            ], "totals": {}},
            "sizing": {"consolidated": {}}, "storage": {},
        }
        rows = [{"name": "search", "bulk_gb_day": 0, "store_gb": 100.0, "retention_days": 30},
                {"name": "o11y", "bulk_gb_day": 5.0, "store_gb": 900.0, "retention_days": 30}]
        out = apply_diagnostics(acc, rows, {"search", "o11y", "nobundle"})
        # The unsized K360-only 9,000 GB is context, not an estimator input.
        self.assertEqual(out["storage"]["data_stored_gb"], 1000.0)
        self.assertEqual(out["storage"]["ingest_share_store_gb"], 1000.0)
        self.assertEqual(out["storage"]["field_sources"]["ingest_share_store_gb"], "diagnostic_local_primary_store_sum")
        self.assertEqual(org_store_gb(out), 1000.0)
        self.assertEqual(org_store_gb({"storage": {"data_stored_gb": 42}}), 42.0)

    def test_a_young_org_is_priced_on_the_days_it_has_billed(self):
        acc = _quote_account(g28=10, e73=0)
        acc["ecu"]["daily_totals"] = [0.0] * 319 + [1500.0] * 45 + [0.0]
        apply_quote_lookback(acc, 90)
        self.assertEqual(acc["ecu"]["quote_lookback_requested"], 90)
        self.assertEqual(acc["ecu"]["quote_lookback_days"], 45)
        self.assertAlmostEqual(acc["ecu"]["quote_monthly_ecu"], round(1500 * 30.416, 2))
        notes = " ".join(build_consolidation(acc, None)["notes"])
        self.assertIn("The org has 45 billed days in the fetch", notes)

    def test_no_daily_series_is_no_window(self):
        acc = _quote_account(g28=10, e73=0)
        apply_quote_lookback(acc, 90)
        self.assertEqual(acc["ecu"]["quote_lookback_requested"], 90)
        self.assertIsNone(acc["ecu"]["quote_lookback_days"])
        cons = build_consolidation(acc, None)
        self.assertIsNone(cons["basis"]["quote_lookback_days"])
        self.assertIn("has no daily billing series", " ".join(cons["notes"]))
        self.assertNotIn("last 90 billed days", render_consolidation_html({**acc, "consolidation": cons}))
        # Asking again for the same window does not scale anything a second time.
        self.assertEqual(apply_quote_lookback(acc, 90), 1.0)

    def test_the_roster_follows_a_short_billing_life(self):
        from datetime import date, timedelta
        first = date(2026, 6, 1)
        days = [(first + timedelta(days=i)).isoformat() for i in range(121)]
        total = [0.0] * 75 + [1.0] * 45 + [0.0]
        org = {"range": {"start": "2025-11-11"},
               "chart": {"grain": "day", "days": days, "total": total, "series_names": ["a"], "ecu_series": [total]},
               "monthly": {"months": ["2026-08", "2026-09"], "by_deployment": {"a": {"ecu": [17, 28]}}}}
        active = active_deployment_set(org)
        self.assertEqual(active["window_days"], 45)
        self.assertEqual((active["window_start"], active["window_end"]), (days[75], days[119]))
        self.assertEqual(active["names"], ["a"])

    def test_a_solution_with_only_unsized_deployments_has_no_workload(self):
        from consolidation import _has_workload
        self.assertFalse(_has_workload({"stored_gb": 0, "daily_raw_gb": 0, "deployments": 2, "sized_deployments": 0}))
        self.assertTrue(_has_workload({"stored_gb": 0, "daily_raw_gb": 0, "deployments": 2, "sized_deployments": 1}))
        self.assertTrue(_has_workload({"stored_gb": 0, "daily_raw_gb": 0, "deployments": 2}))     # an older account

    def test_eis_from_an_unsized_search_deployment_is_not_added(self):
        from consolidation import _search_eis
        acc = {
            "ecu": {"quote_lookback_days": 1, "daily_days": ["2026-10-01"], "daily_totals": [1.0]},
            "ai_ml": {
                "billing_by_deployment_complete": True,
                "billing_by_deployment": {"sized": {"eis_ecu": 10, "million_tokens": 0, "ml_node_ecu": 0}},
                "daily_usage_complete": True,
                "daily_usage_by_deployment": {"sized": {
                    "days": ["2026-10-01"], "eis_ecu": [10], "million_tokens": [0],
                    "ml_node_ecu": [0], "models": [["jina-embeddings-v3"]],
                }},
                "by_deployment": [
                    {"name": "sized", "models": ["jina-embeddings-v3"], "model_labels": ["Jina"]},
                    {"name": "retired", "models": ["jina-embeddings-v3"]},
                ],
            },
        }
        eis = _search_eis(acc, 12.0, eligible_names={"sized"})
        self.assertEqual(eis["status"], "complete")
        self.assertEqual(eis["deployments"], 1)
        self.assertAlmostEqual(eis["monthly"], 10 * 30.416)

    def test_search_eis_scales_to_quote_window_and_only_includes_eligible_deployments(self):
        from consolidation import _search_eis
        acc = {
            "ecu": {"quote_lookback_days": 2, "daily_days": ["2026-10-01", "2026-10-02"], "daily_totals": [1.0, 1.0]},
            "cloud": {"by_deployment": [
                {"name": "quoted", "region": "us-east-1"},
                {"name": "existing", "region": "us-west-2"},
            ]},
            "ai_ml": {
                "billing_by_deployment_complete": True,
                "billing_by_deployment": {"quoted": {"eis_ecu": 20, "million_tokens": 2, "ml_node_ecu": 0}},
                "daily_usage_complete": True,
                "daily_usage_by_deployment": {"quoted": {
                    "days": ["2026-10-01", "2026-10-02"], "eis_ecu": [10, 10],
                    "million_tokens": [1, 1], "ml_node_ecu": [0, 0], "models": [[], []],
                }},
                "by_deployment": [
                    {"name": "quoted", "models": ["jina-embeddings-v3"], "model_labels": ["Jina"]},
                    {"name": "existing", "models": ["jina-embeddings-v3"], "model_labels": ["Jina"]},
                ],
            },
        }
        eis = _search_eis(acc, 12.0, eligible_names={"quoted"})
        monthly = 20 * 30.416 / 2
        self.assertEqual(eis["deployments"], 1)
        self.assertAlmostEqual(eis["monthly"], monthly)
        self.assertAlmostEqual(eis["by_region"]["us-east-1"], monthly)
        self.assertAlmostEqual(sum(row["monthly"] for row in eis["workloads"]), monthly)
        self.assertNotIn("us-west-2", eis["by_region"])

    def test_search_eis_uses_exact_quote_window_daily_usage_when_complete(self):
        from consolidation import _search_eis
        acc = {
            "ecu": {
                "quote_lookback_days": 2,
                "daily_days": ["2026-10-01", "2026-10-02", "2026-10-03"],
                "daily_totals": [10, 10, 10],
            },
            "ai_ml": {
                "billing_by_deployment_complete": True,
                "billing_by_deployment": {"quoted": {"eis_ecu": 160, "million_tokens": 16, "ml_node_ecu": 100}},
                "daily_usage_complete": True,
                "daily_usage_by_deployment": {"quoted": {
                    "days": ["2026-10-01", "2026-10-02", "2026-10-03"],
                    "eis_ecu": [100, 20, 40],
                    "million_tokens": [10, 2, 4],
                    "ml_node_ecu": [50, 20, 30],
                    "jina_ml_node_ecu": [0, 20, 0],
                    "models": [[], ["jina-embeddings-v3"], []],
                }},
                # Fetched-period totals reconcile with all three daily buckets;
                # the quote window uses only the last two days.
                "by_deployment": [{"name": "quoted", "eis_inference_ecu": 160,
                                   "ml_node_ecu": 100, "million_tokens": 16,
                                   "models": ["jina-embeddings-v3"], "model_labels": ["Jina"]}],
            },
            "cloud": {"by_deployment": [{"name": "quoted", "region": "us-east-1"}]},
        }
        eis = _search_eis(acc, 12, usage_factor=0.25, eligible_names={"quoted"})
        self.assertEqual(eis["usage_basis"], "quote_window_daily")
        self.assertEqual(eis["usage_days"], 2)
        self.assertAlmostEqual(eis["monthly"], (20 + 40) * 30.416 / 2)
        self.assertAlmostEqual(sum(row["monthly"] for row in eis["workloads"]), eis["monthly"])

    def test_eis_eligible_names_follow_quoteable_active_ech_search_scope(self):
        from consolidation import _priced_search_names
        acc = {
            "deployments": {"active": {"names": ["sized", "no-bundle", "existing"]}},
            "sizing": {"ingest_source": "diagnostics"},
            "solutions": {"by_deployment": [
                {"name": "sized", "solution": "search", "platform": "ech", "gb": 10, "ingest_source": "diagnostics"},
                {"name": "no-bundle", "solution": "search", "platform": "ech", "gb": 0, "k360_gb": 20, "ingest_source": "active_no_bundle"},
                {"name": "existing", "solution": "search", "platform": "serverless", "gb": 0},
                {"name": "inactive", "solution": "search", "platform": "ech", "gb": 10, "ingest_source": "diagnostics"},
            ]},
        }
        by_solution = {"search": {"pricing": "es3-estimator performant (quotable)"}}
        scope = {"unpriced": [{"name": "no-bundle", "reason": "no diagnostic bundle"}]}
        self.assertEqual(_priced_search_names(acc, by_solution, scope), {"sized"})

    def test_eis_eligibility_excludes_search_regions_omitted_from_regional_quote(self):
        from consolidation import _priced_search_names
        acc = {
            "deployments": {"active": {"names": ["quoted-east", "omitted-west"]}},
            "cloud": {"by_deployment": [
                {"name": "quoted-east", "region": "us-east-1"},
                {"name": "omitted-west", "region": "us-west-2"},
            ]},
            "solutions": {"by_deployment": [
                {"name": "quoted-east", "solution": "search", "platform": "ech", "gb": 50},
                {"name": "omitted-west", "solution": "search", "platform": "ech", "gb": 1},
            ]},
        }
        by_solution = {"search": {
            "pricing": "es3-estimator performant (quotable)",
            "regional_mode": "per_region",
            "by_region": [{"region": "us-east-1", "monthly": 50.0}],
        }}
        self.assertEqual(_priced_search_names(acc, by_solution, {"unpriced": []}), {"quoted-east"})

    def test_search_quote_prices_window_eis_and_excludes_existing_serverless_project(self):
        acc = _quote_account(g28=10, e73=0)
        acc["ecu"]["quote_usage_factor"] = 0.5
        acc["sizing"]["consolidated"]["search"] = {"stored_gb": 50, "daily_raw_gb": 0, "deployments": 1}
        acc["sizing"]["estimators"]["search"] = {"readback": {
            "monthly_steady_state": 50.0, "annual_year1": 600.0, "annual_steady_state": 600.0,
            "search_monthly": 30.0, "ingest_monthly": 10.0, "storage_monthly": 3.48, "support_monthly": 6.52,
        }}
        acc["solutions"]["by_deployment"] = [
            {"name": "ech-search", "solution": "search", "platform": "ech", "ecu": 10, "gb": 50, "ingest_source": "diagnostics"},
            {"name": "existing-search", "solution": "search", "platform": "serverless", "ecu": 10, "gb": 0},
        ]
        _stamp_search_eis(acc, "ech-search", eis=10, tokens=1, ml=40)
        acc["ai_ml"]["by_deployment"].append(
            {"name": "existing-search", "ml_node_ecu": 12000, "models": ["jina-embeddings-v3"]}
        )

        cons = build_consolidation(acc, None)
        line = next(q for q in cons["reconciliation"]["quotes"] if q["solution"] == "search")
        search = cons["serverless"]["by_solution"]["search"]
        # Window EIS is 10 ECU on one day, written as a month. The 0.5 billing
        # pace does not scale it. Support follows the read-back's own ratio.
        # The existing project's ML nodes stay out of both figures.
        window_eis = round(10 * 30.416, 2)
        rate = 6.52 / (30 + 10 + 3.48)
        self.assertAlmostEqual(line["monthly"], round(50 + window_eis * (1 + rate), 2))
        self.assertAlmostEqual(search["ml_node_ecu"], 40)
        self.assertNotAlmostEqual(search["ml_node_ecu"], 12040)
        self.assertAlmostEqual(line["annual_steady_state"], round(line["monthly"] * 12, 2))

    def test_incomplete_eis_keeps_the_notebook_readback(self):
        acc = _quote_account(g28=10, e73=0)
        acc["workload"] = {"quote_window_telemetry": {"status": "complete"}}
        acc["sizing"]["consolidated"]["search"] = {"stored_gb": 50, "daily_raw_gb": 0, "deployments": 1}
        acc["sizing"]["estimators"]["search"] = {"readback": {
            "monthly_steady_state": 76.0, "annual_year1": 912.0, "annual_steady_state": 912.0,
            "search_monthly": 60.0, "ingest_monthly": 5.0, "storage_monthly": 4.0, "support_monthly": 7.0,
        }}
        acc["solutions"]["by_deployment"] = [
            {"name": "ech-search", "solution": "search", "platform": "ech", "ecu": 10, "gb": 50, "ingest_source": "diagnostics"},
        ]
        acc["ai_ml"] = {
            "billing_by_deployment_complete": False,
            "billing_by_deployment_status": {"reason": "totals missing"},
        }
        _stamp_reconciled_billing(acc)
        cons = build_consolidation(acc, None)
        search = cons["serverless"]["by_solution"]["search"]
        self.assertIn("quotable", search["pricing"])
        self.assertAlmostEqual(search["total_mo"], 76.0)
        line = next(q for q in cons["reconciliation"]["quotes"] if q["solution"] == "search")
        self.assertAlmostEqual(line["monthly"], 76.0)
        self.assertAlmostEqual(cons["pricing_model"]["floor"]["serverless_mo"], 100 + 80 + 76)
        self.assertTrue(any("Search EIS was not added" in note for note in cons["notes"]))
        failed = [row["check"] for row in cons["integrity"]["checks"] if row.get("passed") is False]
        self.assertIn("Search EIS data", failed)
        self.assertFalse(cons["integrity"]["passed"])

    def test_unavailable_scope_without_priced_months_has_no_difference(self):
        acc = _quote_account(g28=10, e73=0)
        acc["ecu"]["quote_lookback_days"] = 30
        acc["ecu"]["daily_days"] = ["2026-11-01"]
        acc["ecu"]["daily_totals"] = [10.0]
        acc["ecu"]["monthly"] = {"months": ["2026-08", "2026-09", "2026-10"], "totals": [100, 200, 300]}
        cons = build_consolidation(acc, None)
        self.assertEqual(cons["ech_scope"]["status"], "unavailable")
        self.assertIsNone(cons["savings"]["list_mo"])
        self.assertIsNone(cons["savings"]["ech_list_mo"])
        self.assertEqual(cons["pricing_model"]["floor"]["serverless_mo"], 180)
        self.assertIsNone((cons.get("ech_recent_months_priced") or {}).get("average"))
        html = render_consolidation_html({**acc, "consolidation": cons, "cloud": {"summary": {}}})
        self.assertIn("$180", html)
        self.assertIn("serverless estimate for", html)
        self.assertNotIn("3-month average", html)
        self.assertIsNone(cons["savings"]["list_pct"])

    def test_bundle_coverage_counts_ech_deployments_only(self):
        acc = {
            "deployments": {"active": {"month": "2026-10", "names": ["ech", "named-project"]}},
            "solutions": {"by_deployment": [
                {"name": "ech", "solution": "observability", "platform": "ech", "gb": 10, "ecu": 1},
                {"name": "named-project", "solution": "search", "platform": "serverless", "ecu": 1},
            ], "totals": {}},
            "sizing": {"consolidated": {}}, "storage": {},
        }
        out = apply_diagnostics(acc, [{"name": "ech", "bulk_gb_day": 5.0, "store_gb": 10.0, "retention_days": 30}], {"ech"})
        cov = out["sizing"]["diagnostics"]
        self.assertEqual((cov["matched"], cov["active_deployments"]), (1, 1))

    def test_a_serverless_project_in_both_series_is_counted_once(self):
        acc = scope_account(ech_scope="all", keep_serverless_spend=False)
        # The infra series already holds every serverless SKU. Give the project its own row as well.
        acc["ecu"]["monthly_by_deployment"]["proj"] = [31, 31, 30, 31]
        scope = build_consolidation(acc, None)["ech_scope"]
        self.assertAlmostEqual(scope["serverless_mo"], 30.416, places=1)
        self.assertAlmostEqual(scope["priced_mo"], 6 * 30.416, places=1)

    def test_a_search_line_carries_eis_in_its_annual_figures(self):
        acc = _quote_account(g28=10, e73=0)
        acc["sizing"]["consolidated"]["search"] = {"stored_gb": 50, "daily_raw_gb": 0, "deployments": 1}
        acc["sizing"]["estimators"]["search"] = {"readback": {
            "monthly_steady_state": 50.0, "annual_year1": 600.0, "annual_steady_state": 600.0,
            "search_monthly": 30.0, "ingest_monthly": 10.0, "storage_monthly": 3.48, "support_monthly": 6.52,
        }}
        acc["solutions"]["by_deployment"] = [{"name": "s", "solution": "search", "platform": "ech", "ecu": 10, "gb": 50, "ingest_source": "diagnostics"}]
        _stamp_search_eis(acc, "s", eis=10, tokens=1, ml=40)
        cons = build_consolidation(acc, None)
        line = next(q for q in cons["reconciliation"]["quotes"] if q["solution"] == "search")
        self.assertGreater(line["monthly"], 50.0)
        self.assertAlmostEqual(line["annual_steady_state"], round(line["monthly"] * 12, 2), places=2)
        self.assertAlmostEqual(line["annual_year1"], round(line["monthly"] * 12, 2), places=2)

    def test_an_increase_is_not_ranked_as_a_cost_saving(self):
        acc = _quote_account(g28=10, e73=0)
        _stamp_reconciled_billing(acc)
        acc["sizing"]["consolidated"]["search"] = {"stored_gb": 10, "daily_raw_gb": 0, "deployments": 1}
        acc["sizing"]["estimators"]["search"]["readback"] = {
            "monthly_steady_state": 500, "annual_year1": 6000, "annual_steady_state": 6000,
        }
        acc["workload"] = {"quote_window_telemetry": {"status": "complete"}}
        acc["analysis"] = {"cost": [{"title": "Move workloads to Serverless (ES3)", "severity": "high", "evidence": "ballpark", "action": "x", "impact": "y"}]}
        build_consolidation(acc, None)
        rec = acc["analysis"]["cost"][0]
        self.assertEqual(rec["severity"], "low")
        self.assertIn("cost more", rec["title"])
        self.assertIn("above the ECH billed cost", rec["impact"])

    def test_documented_flags_parse_and_bad_windows_stop(self):
        import run_account_analysis as ra
        self.assertTrue(ra.parse_args(["--org", "X", "--allow-missing-diags"]).allow_missing_diags)
        for bad in (["--lookback-days", "0"], ["--lookback-days", "366"], ["--min-priced-ecu-pct", "101"]):
            with self.assertRaises(SystemExit):
                ra.parse_args(["--org", "X", *bad])

    def test_the_stamp_says_which_ingest_was_priced(self):
        self.assertEqual(method_stamp(90)["ingest_basis"], "metered diagnostic bulk")
        backup = method_stamp(90, diagnostic=False)
        self.assertEqual(backup["ingest_basis"], "K360 stored GB ÷ assumed retention")
        self.assertEqual(backup["retention"], "assumed month")

    def test_the_cover_bars_plot_the_priced_scope_the_headline_compares(self):
        acc = scope_account(ech_scope="priced", keep_serverless_spend=False)
        cons = build_consolidation(acc, None)
        self.assertEqual(cons["ech_scope"]["status"], "complete")
        months = cons["ech_recent_months_priced"]["months"]
        priced = [row["cost"] for row in months]
        # The label above each bar is the validated plus the unvalidated cost.
        labelled = [round(row["cost"] + row.get("unvalidated", 0.0), 2) for row in months]
        whole = [row["cost"] for row in cons["ech_recent_months"]["months"]]
        self.assertTrue(priced and priced != whole)
        cover = _cover_pages(render_consolidation_html({**acc, "consolidation": cons}))
        for value in labelled:
            self.assertIn(f">${value:,.0f}<", cover)
        for value in set(whole) - set(labelled):
            self.assertNotIn(f">${value:,.0f}<", cover)
        self.assertIn("not the whole account", cover)

    def test_the_plan_page_carries_the_ml_line_and_the_unvalidated_ech(self):
        from render_pdf import deployment_plan_body
        c = {
            "deployment_plan": [
                {"label": "Ceiling", "projects": 2, "monthly": 100.0},
                {"label": "Floor", "projects": 1, "monthly": 80.0},
            ],
            "ml_eis_carryover": {"monthly": 20.0},
            "ech_scope": {"status": "complete", "unpriced": [
                {"name": "nobundle", "reason": "no diagnostic bundle", "ecu_mo": 30.0},
                {"name": "idle", "reason": "no stored GB to price", "ecu_mo": 5.0},
            ]},
            "estimate_months": 1,
        }
        html = deployment_plan_body(c, {"ech_list_mo": 90.0})
        # Every serverless bar carries the ML line, so the floor matches the cover total.
        self.assertIn("$120", html)
        self.assertIn("$100", html)
        self.assertNotIn(">$80<", html)
        # Only the no-bundle deployment is greyed, on the ECH bar.
        self.assertIn("+$30 unvalidated", html)
        self.assertIn("unvalidated and is not in the comparison", html)
        self.assertIn("ML capacity carried over", html)

    def test_the_regions_page_is_the_source_of_truth(self):
        from serverless_regions import SERVERLESS_REGIONS, serverless_supports
        self.assertEqual({k: len(v) for k, v in SERVERLESS_REGIONS.items()}, {"aws": 10, "azure": 13, "gcp": 12})
        self.assertIs(serverless_supports("AWS", "us-east-1"), True)
        self.assertIs(serverless_supports("GCP", "us-central1"), True)
        self.assertIs(serverless_supports("AZURE", "eastus"), True)
        self.assertIs(serverless_supports("GCP", "asia-east1"), False)
        self.assertIs(serverless_supports("AZURE", "southcentralus"), False)
        # The right name on the wrong cloud is not supported, and an unknown region is not evidence.
        self.assertIs(serverless_supports("AWS", "eastus"), False)
        self.assertIsNone(serverless_supports("AWS", None))
        self.assertIsNone(serverless_supports(None, "us-east-1"))

    def test_a_deployment_in_an_unsupported_region_stays_on_ech(self):
        acc = scope_account(ech_scope="priced", keep_serverless_spend=False)
        for dep in acc["solutions"]["by_deployment"]:
            if dep["name"] == "sec":
                dep["ingest_source"] = "unsupported_region"
                dep["daily_raw_gb"] = 0.0
                dep["unsupported_region"] = {"provider": "GCP", "region": "asia-east1"}
        cons = build_consolidation(acc, None)
        scope = cons["ech_scope"]
        row = next(r for r in scope["unpriced"] if r["name"] == "sec")
        self.assertTrue(row["stays_on_ech"])
        self.assertIn("not offered on Serverless", row["reason"])
        # It is not a deployment the quote failed to price: counts and share leave it out.
        self.assertEqual(scope["stays_on_ech_deployments"], 1)
        self.assertEqual(scope["unpriced_deployments"], 1)
        self.assertGreater(scope["stays_on_ech_mo"], 0)
        share = next(c for c in cons["integrity"]["checks"] if c.get("check") == "Priced share")
        self.assertNotIn("sec", share.get("detail", ""))
        support = cons["region_support"]
        self.assertEqual(support["stays_on_ech"][0]["name"], "sec")
        self.assertEqual(support["stays_on_ech"][0]["region"], "asia-east1")
        self.assertIn("elastic.co/docs/deploy-manage/deploy/elastic-cloud/regions", support["source"])
        notes = " ".join(cons["notes"])
        self.assertIn("continues on ECH", notes)
        self.assertIn("not offered", notes)
        # The pricing never sees it.
        self.assertNotIn("sec", {n for g in cons["architecture"]["groups"] for n in g.get("deployments", [])})
        # And the cover says so.
        cover = _cover_pages(render_consolidation_html({**acc, "consolidation": cons}))
        self.assertIn("Cannot be moved:", cover)
        self.assertIn("stays on ECH, region not offered on Serverless", cover)
        self.assertIn("asia-east1", cover)
        # How it carries over: serverless plus the part that stays, against ECH today including that part.
        ws = support["with_stays"]
        # Both sides are the peak month's ECH that stays, the month the headline compares.
        self.assertAlmostEqual(ws["serverless_plus_stays_mo"], cons["savings"]["serverless_mo"] + ws["stays_mo"], places=1)
        self.assertAlmostEqual(ws["ech_today_mo"], cons["savings"]["ech_list_mo"] + ws["stays_mo"], places=1)
        self.assertIn("How it carries over", cover)
        # The carried-over ECH is part of the total monthly spend: the after bar and its table row on the cover.
        self.assertIn("After consolidation", cover)
        self.assertIn(f"${round(ws['serverless_plus_stays_mo']):,}", cover)

    def test_one_project_per_deployment_is_the_headline_and_the_floor_is_the_option(self):
        acc = _quote_account(g28=10, e73=0)
        _stamp_reconciled_billing(acc)
        acc["sizing"]["deployment_plan"] = {"bars": [
            {"label": "Ceiling", "projects": 4, "monthly": 300, "groups": [
                {"names": ["a", "b", "c"], "solution": "observability", "region": "", "monthly": 220, "monthly_unrounded": 220, "annual_year1": 2640, "annual_steady_state": 2640, "bulk_gb_day": 10},
                {"names": ["d"], "solution": "security", "region": "", "monthly": 80, "monthly_unrounded": 80, "annual_year1": 960, "annual_steady_state": 960, "bulk_gb_day": 4},
            ]},
            {"label": "Floor", "projects": 1, "monthly": 180},
        ], "floor": 1}
        cons = build_consolidation(acc, None)
        pm = cons["pricing_model"]
        self.assertEqual(pm["model"], "1to1")
        self.assertEqual(pm["projects"], 4)
        self.assertEqual((pm["annual_year1"], pm["annual_steady_state"]), (3600, 3600))     # the sheets' own annuals, summed by line
        self.assertEqual(pm["floor"]["serverless_mo"], 180)
        self.assertEqual(pm["floor"]["projects"], 1)
        ml = cons["savings"].get("ml_eis_mo") or 0
        self.assertAlmostEqual(cons["savings"]["serverless_mo"], 300 + ml)
        if cons["savings"].get("ech_list_mo"):
            self.assertAlmostEqual(cons["savings"]["list_mo"], cons["savings"]["ech_list_mo"] - cons["savings"]["serverless_mo"], places=1)
        # The estimator read-backs the checks ran on are the floor, and stay untouched.
        self.assertAlmostEqual(cons["reconciliation"]["total_mo"], 180)

    def test_a_plan_with_no_priced_ceiling_keeps_the_floor_headline(self):
        acc = _quote_account(g28=10, e73=0)
        _stamp_reconciled_billing(acc)
        acc["sizing"]["deployment_plan"] = {"bars": [{"label": "Ceiling", "projects": 4, "monthly": None, "gap": True}]}
        cons = build_consolidation(acc, None)
        self.assertEqual(cons["pricing_model"]["model"], "floor")
        self.assertEqual(cons["savings"]["serverless_mo"], cons["pricing_model"]["floor"]["serverless_mo"])

    def test_plan_bars_sum_the_sheets_own_annual_cells(self):
        from plan_sizing import assemble_plan_bars
        specs = [{"cut_pct": 0, "label": "Ceiling", "projects": 2, "groups": [{"names": ["a"], "sheet": 0}, {"names": ["b"], "sheet": 1}]}]
        full = assemble_plan_bars(specs, [{"monthly": 10, "annual_year1": 120, "annual_steady_state": 121}, {"monthly": 5, "annual_year1": 60, "annual_steady_state": 60}])
        self.assertEqual((full["bars"][0]["annual_year1"], full["bars"][0]["annual_steady_state"]), (180, 181))
        # A sheet with no annual cell leaves the bar with none: nothing is estimated from monthly × 12.
        part = assemble_plan_bars(specs, [{"monthly": 10, "annual_year1": 120, "annual_steady_state": 121}, {"monthly": 5}])
        self.assertNotIn("annual_year1", part["bars"][0])
        self.assertEqual(part["bars"][0]["monthly"], 15)

    def test_the_report_runs_in_the_agreed_page_order(self):
        import re
        acc = scope_account(ech_scope="priced", keep_serverless_spend=False)
        cons = build_consolidation(acc, None)
        html = render_consolidation_html({**acc, "consolidation": cons})
        titles = re.findall(r"<h2>(.*?)</h2>", html)
        # The warnings open the report, the cover follows, then the sizing inputs and the cost of each deployment.
        self.assertEqual(titles[:3], ["Quote warnings and notes", "Sizing inputs used in the estimates", "Cost per deployment"])
        # The cover is the reduction and the confidence score. The ECH, serverless and carried-over boxes are gone.
        cover = html.split("<div class='cover page-break'>", 1)[1].split("<section class='sec newpage'>", 1)[0]
        self.assertNotIn("Monthly ECH billed cost", cover)
        self.assertNotIn("Total monthly after consolidation", cover)
        self.assertIn("Confidence", cover)
        # Pages that were folded into the ceiling and floor pages, or dropped.
        for gone in ("Serverless cost per cluster, from one project each down to the floor",
                     "Monthly estimate as deployments become projects",
                     "What if data is kept longer, or the fleet is busier",
                     "One project per solution in each region",
                     "One project per solution, not one per deployment"):
            self.assertNotIn(gone, titles)
        self.assertFalse([t for t in titles if "cluster overhead" in t])
        if cons.get("deployment_plan"):
            self.assertIn("Estimated cost: one serverless project per ECH deployment (1:1)", titles)
            self.assertIn("Consolidation option: the floor number of projects", titles)

    def test_every_us_swap_lands_on_an_offered_region_of_the_same_provider(self):
        from serverless_regions import SERVERLESS_REGIONS, US_SWAPS, serverless_supports, us_alternative
        for (provider, source), target in US_SWAPS.items():
            self.assertIs(serverless_supports(provider, source), False, f"{provider} {source} is already offered")
            self.assertIn(target, SERVERLESS_REGIONS[provider])
        self.assertEqual(us_alternative("AZURE", "southcentralus"), "centralus")
        # Outside the US nothing is swapped: the country may matter.
        for provider, region in (("AZURE", "francecentral"), ("AZURE", "uksouth"), ("GCP", "asia-east1")):
            self.assertIsNone(us_alternative(provider, region))

    def test_a_us_region_is_quoted_in_the_nearest_offered_region_and_called_out(self):
        acc = {
            "deployments": {"active": {"month": "2026-10", "names": ["tx", "fr"]}},
            "cloud": {"by_deployment": [
                {"name": "tx", "provider": "AZURE", "region": "southcentralus"},
                {"name": "fr", "provider": "AZURE", "region": "francecentral"},
            ]},
            "solutions": {"by_deployment": [
                {"name": "tx", "solution": "observability", "platform": "ech", "gb": 10, "ecu": 1},
                {"name": "fr", "solution": "observability", "platform": "ech", "gb": 10, "ecu": 1},
            ], "totals": {}},
            "sizing": {"consolidated": {}}, "storage": {},
        }
        rows = [{"name": "tx", "bulk_gb_day": 5.0, "store_gb": 10.0, "retention_days": 30},
                {"name": "fr", "bulk_gb_day": 7.0, "store_gb": 12.0, "retention_days": 30}]
        out = apply_diagnostics(acc, rows, {"tx", "fr"})
        by = {d["name"]: d for d in out["solutions"]["by_deployment"]}
        # The US deployment is sized as normal, in the offered region.
        self.assertEqual(by["tx"]["ingest_source"], "diagnostics")
        self.assertEqual(by["tx"]["daily_raw_gb"], 5.0)
        self.assertEqual(by["tx"]["region_swap"], {"provider": "AZURE", "from": "southcentralus", "to": "centralus"})
        region = {d["name"]: d for d in out["cloud"]["by_deployment"]}
        self.assertEqual((region["tx"]["region"], region["tx"]["ech_region"]), ("centralus", "southcentralus"))
        # The French one has no swap and stays on ECH.
        self.assertEqual(by["fr"]["ingest_source"], "unsupported_region")
        cov = out["sizing"]["diagnostics"]
        self.assertEqual([r["name"] for r in cov["region_swaps"]], ["tx"])
        self.assertEqual([r["name"] for r in cov["unsupported_region"]], ["fr"])

    def test_the_cover_calls_out_a_region_change(self):
        acc = scope_account(ech_scope="priced", keep_serverless_spend=False)
        for dep in acc["solutions"]["by_deployment"]:
            if dep["name"] == "sec":
                dep["region_swap"] = {"provider": "AZURE", "from": "southcentralus", "to": "centralus"}
        cons = build_consolidation(acc, None)
        support = cons["region_support"]
        self.assertEqual(support["swapped"][0]["name"], "sec")
        self.assertEqual((support["swapped"][0]["from"], support["swapped"][0]["to"]), ("southcentralus", "centralus"))
        self.assertGreater(support["swapped_ech_mo"], 0)
        self.assertIn("REGION CHANGE ASSUMED", " ".join(cons["notes"]))
        codes = [row.get("code") for row in acc["sizing"]["diagnostics"]["estimation_limits"]]
        self.assertIn("region_swapped", codes)
        # It stays in the comparison: it is priced, in the other region.
        from consolidation_scope import comparison_deployment_names
        self.assertIn("sec", comparison_deployment_names(cons["ech_scope"]))
        cover = _cover_pages(render_consolidation_html({**acc, "consolidation": cons}))
        self.assertIn("Region change assumed", cover)
        self.assertIn("southcentralus to centralus", cover)
        self.assertIn("cannot change region after it is created", cover)

    def test_a_tiny_search_project_keeps_a_positive_share_of_the_ingest_rate(self):
        from es3_estimate import ingest_workloads, scale_search_workload, workload_share
        org = {"ingest": {"docs_per_sec": 120.0, "avg_doc_bytes": 900.0}, "quote_window_telemetry": {"status": "complete"}}
        # 0.01 GB of a 53,623 GB org: the share is about 2e-7. It rounded to 0.0 at four decimals and the
        # estimator then reported no measured ingest, which dropped the whole deployment plan.
        scaled = scale_search_workload(org, workload_share(0.01, 53622.9))
        self.assertGreater(scaled["ingest"]["docs_per_sec"], 0)
        rows = ingest_workloads(scaled, [])
        self.assertGreater(rows[0]["docs_per_sec"], 0)

    def test_each_project_is_priced_on_its_own_deployments_provider(self):
        from serverless_regions import deployment_providers, group_provider
        acc = {"cloud": {"summary": {"provider": "AZURE"}, "by_deployment": [
            {"name": "a", "provider": "AWS", "region": "us-east-1"},
            {"name": "b", "provider": "AWS", "region": "us-east-1"},
            {"name": "c", "provider": "GCP", "region": "us-central1"},
            {"name": "d", "provider": "AZURE", "region": "eastus"},
        ]}}
        self.assertEqual(deployment_providers(acc), {"a": "AWS", "b": "AWS", "c": "GCP", "d": "AZURE"})
        self.assertEqual(group_provider(acc, ["a", "b"], "AZURE"), "AWS")
        self.assertEqual(group_provider(acc, ["c"], "AZURE"), "GCP")
        # No cloud record for the group: the account default, as before.
        self.assertEqual(group_provider(acc, ["zzz"], "AZURE"), "AZURE")
        self.assertEqual(group_provider(acc, [], None), None)

    def test_the_deployment_plan_rows_carry_each_deployments_own_provider(self):
        from unittest import mock
        import plan_sizing
        acc = {
            "meta": {"run_key": "k"},
            "cloud": {"summary": {"provider": "AZURE"}, "by_deployment": [
                {"name": "aws-search", "provider": "AWS", "region": "us-east-1"},
                {"name": "gcp-search", "provider": "GCP", "region": "us-central1"},
            ]},
            "solutions": {"by_deployment": [
                {"name": "aws-search", "solution": "search", "platform": "ech", "gb": 10, "daily_raw_gb": 0, "ingest_source": "diagnostics", "region": "us-east-1"},
                {"name": "gcp-search", "solution": "search", "platform": "ech", "gb": 20, "daily_raw_gb": 0, "ingest_source": "diagnostics", "region": "us-central1"},
            ]},
            "deployments": {"active": {"names": ["aws-search", "gcp-search"], "month": "2026-10"}},
            "sizing": {"consolidated": {}}, "storage": {},
        }
        seen = {}

        def capture(rows, **kwargs):
            seen["rows"] = rows
            return [], [], "stop here", 1

        with mock.patch.object(plan_sizing, "plan_sheet_jobs", side_effect=capture):
            plan_sizing.size_deployment_plan(acc, None, None, {"id": "x"}, o11y_id="o", security_id="s", support="Premium",
                                             provider="AZURE", force_months=None, name_suffix="", fresh=False)
        by = {r["name"]: r["provider"] for r in seen["rows"]}
        self.assertEqual(by, {"aws-search": "AWS", "gcp-search": "GCP"})

    def test_apply_diagnostics_leaves_an_unsupported_region_out_of_the_sizing(self):
        acc = {
            "deployments": {"active": {"month": "2026-10", "names": ["ok", "far"]}},
            "cloud": {"by_deployment": [
                {"name": "ok", "provider": "GCP", "region": "us-central1"},
                {"name": "far", "provider": "GCP", "region": "asia-east1"},
            ]},
            "solutions": {"by_deployment": [
                {"name": "ok", "solution": "observability", "platform": "ech", "gb": 10, "ecu": 1},
                {"name": "far", "solution": "observability", "platform": "ech", "gb": 10, "ecu": 1},
            ], "totals": {}},
            "sizing": {"consolidated": {}}, "storage": {},
        }
        rows = [{"name": "ok", "bulk_gb_day": 5.0, "store_gb": 10.0, "retention_days": 30},
                {"name": "far", "bulk_gb_day": 9.0, "store_gb": 20.0, "retention_days": 30}]
        out = apply_diagnostics(acc, rows, {"ok", "far"})
        far = next(d for d in out["solutions"]["by_deployment"] if d["name"] == "far")
        self.assertEqual(far["ingest_source"], "unsupported_region")
        self.assertEqual((far["gb"], far["daily_raw_gb"]), (0.0, 0.0))
        cov = out["sizing"]["diagnostics"]
        self.assertEqual(cov["unsupported_region"], [{"name": "far", "provider": "GCP", "region": "asia-east1", "us_no_swap": False}])
        # Only the supported deployment is measured, and the bundle that was not used is not "unmatched".
        self.assertEqual(cov["matched"], 1)
        self.assertEqual(cov["bulk_gb_day"], 5.0)
        self.assertEqual(cov["unmatched_diagnostics"], [])

    def test_the_cover_chart_stacks_before_and_after_totals_with_the_ech_that_stays(self):
        acc = scope_account(ech_scope="priced", keep_serverless_spend=False)
        for dep in acc["solutions"]["by_deployment"]:
            if dep["name"] == "sec":
                dep["ingest_source"] = "unsupported_region"
                dep["daily_raw_gb"] = 0.0
                dep["unsupported_region"] = {"provider": "GCP", "region": "asia-east1"}
        cons = build_consolidation(acc, None)
        months = cons["ech_recent_months_priced"]["months"]
        self.assertTrue(all(m["stays_on_ech"] > 0 for m in months))
        cover = _cover_pages(render_consolidation_html({**acc, "consolidation": cons}))
        self.assertIn("Monthly spend: last 3 months on ECH, and after consolidation", cover)
        self.assertIn("ECH carried over, region not offered on Serverless", cover)
        self.assertIn("that cannot move because Serverless is not offered in the region", cover)
        self.assertIn("stays on ECH", cover)
        # Each bar is labelled with its stack: the ECH months are compared + stays + unvalidated, and the
        # after bar is serverless + the ECH that stays + the unvalidated part.
        for m in months:
            total = m["cost"] + m["stays_on_ech"] + m["unvalidated"]
            self.assertIn(f">${total:,.0f}<", cover)
        support = cons["region_support"]
        grey = sum(u["ecu_mo"] for u in cons["ech_scope"]["unpriced"] if u["reason"] == "no diagnostic bundle")
        after = cons["savings"]["serverless_mo"] + support["with_stays"]["stays_mo"] + grey
        self.assertIn(f">${after:,.0f}<", cover)

    def test_chat_links_the_consolidation_pdf_not_the_account_pdf(self):
        from run_consolidation import chat_lines
        brief = {"savings": {"serverless_mo": 100}, "method": {},
                 "integrity": {"passed": True, "confidence": {"band": "High", "score": 0.9}},
                 "links": {"drive": "https://drive/folder", "pdfs": {
                     "account": {"drive_url": "https://drive/account"},
                     "consolidation": {"drive_url": "https://drive/consolidation"},
                     "appendix": {"drive_url": "https://drive/appendix"}}}}
        links = [line for line in chat_lines(brief) if line.startswith("Links:")][0]
        self.assertIn("https://drive/consolidation", links)
        self.assertNotIn("https://drive/account", links)

    def test_the_cover_shows_the_share_of_the_bill_that_is_compared(self):
        acc = scope_account(ech_scope="priced", keep_serverless_spend=False)
        cons = build_consolidation(acc, None)
        scope = cons["ech_scope"]
        self.assertAlmostEqual(scope["compared_share_pct"], round(100 * scope["in_comparison_mo"] / scope["window_mo"], 1))
        cover = _cover_pages(render_consolidation_html({**acc, "consolidation": cons}))
        self.assertIn(f"Compared on {scope['compared_share_pct']:.0f}% of the ECH bill", cover)
        self.assertIn("No serverless price", cover)
        # The chat headline carries it too.
        from run_consolidation import chat_lines
        line = chat_lines({"savings": {"serverless_mo": 100}, "ech_scope": scope, "integrity": {"passed": True, "confidence": {"band": "High", "score": 0.9}}, "method": {}})[0]
        self.assertIn(f"compared on {scope['compared_share_pct']:.0f}% of the ECH bill", line)

    def test_the_cover_names_the_whole_bill_and_the_compared_part(self):
        acc = scope_account(ech_scope="priced", keep_serverless_spend=False)
        cons = build_consolidation(acc, None)
        html = render_consolidation_html({**acc, "consolidation": cons})
        header = html.split("</header>", 1)[0]
        self.assertIn("304 ECU/mo", header)                        # the whole window, 10 a day
        self.assertNotIn("182 ECU/mo", header)                     # not the 6 a day that is compared
        cover = _cover_pages(html)
        self.assertIn(">2 deployments", cover)                     # the ECH bar bills for the two priced ones
        # The one deployment with no bundle is shown greyed out and called unvalidated, not compared.
        self.assertIn("#C9CED6", cover)
        self.assertIn("No diagnostic bundle, unvalidated", cover)
        self.assertIn("unvalidated: no serverless price was computed", cover)
        self.assertIn("The ECH bar bills for the priced ones only.", cover)
        # Each deployment's row is its own part of the window, the same figure the scope note uses.
        rows = {r["name"]: r["ech_ecu_mo"] for r in cons["by_deployment"]}
        self.assertAlmostEqual(rows["o11y"], 5 * 30.416, places=1)
        self.assertAlmostEqual(rows["nobundle"], cons["ech_scope"]["unpriced"][0]["ecu_mo"], places=2)
        self.assertEqual(cons["by_deployment_basis"], "daily_deployment_billing")


class ReviewV4Tests(unittest.TestCase):
    def test_a_failed_quote_is_not_announced_as_a_price(self):
        from run_consolidation import chat_lines

        brief = {
            "savings": {"serverless_mo": 76608},
            "integrity": {"passed": False, "failed": [{"check": "Rated ingest", "detail": "33%"}]},
            "limits": [{"code": "unrated_ingest", "detail": "unrated store is 33% of local store", "severity": "high"}],
            "draft": False,
        }
        lines = chat_lines(brief)
        self.assertEqual(lines[0], "not verified")
        self.assertIn("Rated ingest", lines[1])
        self.assertIn("unrated store is 33%", lines[2])
        warned = chat_lines({
            "savings": {"serverless_mo": 250},
            "integrity": {
                "passed": True,
                "failed": [],
                "warnings": [
                    {"check": "Rate window", "detail": "60% rated over a short window"},
                    {"check": "Counter age", "detail": "40% from a restarted bulk counter"},
                ],
            },
            "draft": False,
        })
        self.assertEqual(warned[0], "Serverless $250/mo")
        self.assertIn("Rate window", warned[1])
        self.assertIn("Counter age", warned[1])
        self.assertNotIn("not verified", warned[0])

    def test_skill_paths_are_the_same_file_in_each_skill(self):
        root = HERE.parents[1]
        paths = [
            root / "diag-serverless-consolidation" / "scripts" / "skill_paths.py",
            root / "k360-account-analysis" / "scripts" / "skill_paths.py",
            root / "k360-org-report" / "scripts" / "skill_paths.py",
        ]
        text = paths[0].read_bytes()
        for path in paths[1:]:
            self.assertEqual(path.read_bytes(), text)

    def test_the_documented_title_is_the_one_the_code_writes(self):
        from estimate_paths import estimate_title

        from render_pdf import consolidation_pdf_stem

        title = estimate_title("Acme_2026-11-16", "observability", "", "us-east-1")
        pdf = consolidation_pdf_stem("Acme_2026-11-16", "consolidation")
        doc = (HERE.parent / "references" / "sizing-cells.md").read_text()
        skill = (HERE.parent / "SKILL.md").read_text()
        self.assertTrue(title.endswith("_observability_full retention_bulk_us-east-1_serverless_estimate"))
        self.assertIn("_full retention_<bulk>_<region>_serverless_estimate", doc)
        self.assertTrue(pdf.endswith("_full retention_bulk_serverless_consolidation_plan"))
        self.assertIn("_full retention_bulk_serverless_consolidation_plan", doc)
        self.assertIn("~/serverless_analyzer_artifacts/", skill)
        self.assertIn("~/serverless_analyzer_artifacts/", doc)

    def test_a_name_suffix_after_the_account_token_is_scrubbed(self):
        from strip_fixture import scrub_fixture

        cleaned = scrub_fixture({"customer": "acct-c, Inc.", "cluster": "acct-c Non-Prod"}, "ref-c")
        self.assertNotIn("acct-c", json.dumps(cleaned))

    def test_an_admin_redirect_is_refused(self):
        import admin_diags

        with self.assertRaises(RuntimeError):
            admin_diags._RefuseRedirect().redirect_request(None, None, 302, "found", {}, "https://other.example/")

    def test_manifests_from_three_orgs_merge_by_deployment_id(self):
        import admin_diags

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            admin_diags._merge_manifest(folder, [{"id": "a", "name": "one"}, {"id": "b", "name": "two"}])
            merged = admin_diags._merge_manifest(folder, [{"id": "b", "name": "two-b"}, {"id": "c", "name": "three"}])
        self.assertEqual(sorted(row["id"] for row in merged), ["a", "b", "c"])
        self.assertEqual(next(row for row in merged if row["id"] == "b")["name"], "two-b")

    def test_a_row_without_a_solution_stops_the_pack(self):
        import diag_inputs

        with self.assertRaises(SystemExit):
            diag_inputs._join_solution_region([{"name": "cluster", "bulk_gb_day": 1}], None)

    def test_a_measured_age_does_not_add_a_second_sheet(self):
        """The measured-retention copy is retired: nothing writes one, and nothing prices it."""
        import pathlib
        import plan_sizing
        self.assertFalse(hasattr(plan_sizing, "fleet_measured_copy"))
        here = pathlib.Path(plan_sizing.__file__).parent
        writers = [
            path.name for path in here.glob("*.py")
            if not path.name.startswith("test_") and '"role": "measured_retention"' in path.read_text()
        ]
        self.assertEqual(writers, [])
        # A legacy account carrying one is not given an "At measured retention" row either.
        acc = _quote_account(g28=10, e73=0)
        acc["sizing"]["estimators"]["projects"] = [{
            "solution": "observability", "region": "us-east-1", "role": "measured_retention",
            "readback": {"monthly_steady_state": 123.0},
        }]
        rows = build_consolidation(acc, None)["sensitivity"]["retention"]
        self.assertEqual([r for r in rows if r.get("label") == "At measured retention"], [])

    def test_zero_days_and_effective_retention_are_measured(self):
        import admin_diags

        self.assertEqual(admin_diags._parse_age("0d"), 0.0)
        self.assertEqual(admin_diags._parse_age("10d"), 10.0)



class ConfidenceTests(unittest.TestCase):
    """How much of the price was measured, as a question of its own."""

    @staticmethod
    def _conf(**scores):
        from quote_checks import confidence
        return confidence([
            {"check": name, "score": value, "passed": True} for name, value in scores.items()
        ])

    def test_everything_measured_is_high(self):
        row = self._conf(**{"Retention month": 1.0, "Bundle coverage": 1.0, "Rated ingest": 1.0})
        self.assertEqual((row["score"], row["band"]), (1.0, "High"))
        self.assertEqual(row["drivers"], [])

    def test_weight_follows_price_leverage(self):
        """Retention drives the ladder; a counter-age flag sits beside a measured rate."""
        heavy = self._conf(**{"Retention month": 0.0, "Counter age": 1.0})
        light = self._conf(**{"Retention month": 1.0, "Counter age": 0.0})
        self.assertLess(heavy["score"], light["score"])
        self.assertEqual(heavy["score"], 0.25)   # weights 3 and 1
        self.assertEqual(light["score"], 0.75)

    def test_an_unmeasured_retention_month_drops_the_band(self):
        """The case the unweighted mean hid: correct arithmetic on an assumed month."""
        row = self._conf(**{
            "Retention month": 0.0, "Retention basis": 1.0, "Bundle coverage": 1.0,
            "Priced share": 1.0, "Rated ingest": 1.0, "Counter age": 1.0,
        })
        self.assertEqual(row["band"], "Moderate")
        self.assertEqual(row["drivers"][0]["check"], "Retention month")

    def test_drivers_are_ordered_by_what_they_cost(self):
        row = self._conf(**{"Counter age": 0.0, "Priced share": 0.5, "Rated ingest": 0.9})
        self.assertEqual([d["check"] for d in row["drivers"]], ["Priced share", "Counter age", "Rated ingest"])
        self.assertGreater(row["drivers"][0]["cost"], row["drivers"][-1]["cost"])

    def test_a_check_that_does_not_apply_is_left_out(self):
        """A fleet with no Search is not marked down for having no EIS."""
        from quote_checks import confidence
        row = confidence([
            {"check": "Retention month", "score": 1.0, "passed": True},
            {"check": "Search EIS data", "score": None, "passed": None},
        ])
        self.assertEqual(row["checks_counted"], 1)
        self.assertEqual(row["band"], "High")

    def test_correctness_checks_are_not_in_the_confidence(self):
        from quote_checks import confidence
        row = confidence([{"check": "Line agreement", "score": 0.0, "passed": False}])
        self.assertIsNone(row["score"])
        self.assertIsNone(row["band"])

    def test_a_quote_can_pass_every_check_and_still_not_be_high(self):
        """Nothing failed, and none of the retention was measured. Both are true at once."""
        from quote_checks import integrity_score
        recorded = integrity_score({
            "solutions": [{"solution": "observability", "has_workload": True, "direct": True, "serverless_mo": 100.0}],
            "coverage": {
                "bulk_gb_day": 10, "retention_policy_bulk_gb_day": 0,
                "unrated": {"indices": 0, "store_gb": 0, "share_of_store": 0.0, "deployments": []},
            },
        })
        self.assertNotIn(False, [r["passed"] for r in recorded["checks"]])
        self.assertEqual(recorded["confidence"]["band"], "Low")
        self.assertEqual(recorded["confidence"]["drivers"][0]["check"], "Retention basis")


class ChatContractTests(unittest.TestCase):
    """SKILL.md: at most six bullets, the top three limits, and 'not verified' unless it was shown to pass."""

    LIMITS = [{"code": f"l{i}", "detail": f"limit {i}", "severity": "high"} for i in range(6)]
    LINKS = {"drive": "https://drive/x", "pdfs": {"consolidation": {"drive_url": "https://drive/c.pdf"}}}

    def _lines(self, **brief):
        from run_consolidation import chat_lines
        return chat_lines({"savings": {"serverless_mo": 250}, "integrity": {"passed": True}, "draft": False,
                           "links": self.LINKS, **brief})

    def test_no_more_than_three_limits_even_when_the_head_is_one_line(self):
        lines = self._lines(limits=self.LIMITS)
        self.assertEqual(lines[0], "Serverless $250/mo")
        named = [line for line in lines if line.startswith("limit ")]
        self.assertEqual(len(named), 3)
        self.assertLessEqual(len(lines), 6)
        self.assertTrue(lines[-1].startswith("Links:"))

    def test_the_links_survive_when_the_head_is_long(self):
        failed = [{"check": f"C{i}", "detail": "x"} for i in range(3)]
        lines = self._lines(integrity={"passed": False, "failed": failed}, limits=self.LIMITS)
        self.assertLessEqual(len(lines), 6)
        self.assertEqual(lines[0], "not verified")
        self.assertTrue(lines[-1].startswith("Links:"))

    def test_a_missing_or_empty_integrity_block_is_not_verified(self):
        from run_consolidation import chat_lines
        for integrity in (None, {}, {"passed": None}, {"passed": None, "checks": []}):
            with self.subTest(integrity=integrity):
                brief = {"savings": {"serverless_mo": 250}, "draft": False}
                if integrity is not None:
                    brief["integrity"] = integrity
                self.assertEqual(chat_lines(brief)[0], "not verified")

    def test_a_zero_or_missing_monthly_is_not_verified(self):
        from run_consolidation import chat_lines
        for savings in ({"serverless_mo": 0}, {"serverless_mo": 0.0}, {"serverless_mo": None}, {}):
            with self.subTest(savings=savings):
                self.assertEqual(chat_lines({"savings": savings, "integrity": {"passed": True}, "draft": False})[0], "not verified")

    def test_a_passing_quote_still_gives_the_price(self):
        self.assertEqual(self._lines()[0], "Serverless $250/mo")


class SupportBriefTests(unittest.TestCase):
    DRIVERS = {"tier": "Platinum", "pct": 0.10, "gap_mo": 22000.0, "uplift_mo": 4800.0, "drivers": [{"name": "x"}]}

    def test_the_chat_names_the_support_share_when_it_drives_a_gap(self):
        from run_consolidation import chat_lines
        brief = {"savings": {"serverless_mo": 100}, "integrity": {"passed": True}, "method": {},
                 "support_uplift": self.DRIVERS, "support_tier_source": "K360 plan"}
        lines = chat_lines(brief)
        self.assertTrue(any(line.startswith("Support: Platinum at 10% is $4,800/mo of the $22,000/mo") and "K360 plan" in line for line in lines))
        self.assertLessEqual(len(lines), 6)
        self.assertFalse(any(line.startswith("Support:") for line in chat_lines(dict(brief, support_uplift=None))))

    def test_the_brief_carries_the_tier_the_allocation_and_the_exclusions(self):
        from run_consolidation import consolidation_brief
        acc = {"sizing": {"support_tier": "Platinum", "support_tier_source": "K360 plan"},
               "consolidation": {"search_allocation": {"basis": "store_share", "regions": {}}}}
        brief = consolidation_brief(acc)
        self.assertEqual(brief["support_tier"], "Platinum")
        self.assertEqual(brief["support_tier_source"], "K360 plan")
        self.assertEqual(brief["search_allocation"]["basis"], "store_share")
        self.assertIn("Private Link", brief["excluded_from_estimate"])
        acc["sizing"]["support_tier_set"] = True
        self.assertEqual(consolidation_brief(acc)["support_tier_source"], "--support")


class CloudRowProviderTest(unittest.TestCase):
    def test_row_without_billed_provider_takes_its_own_deployment_provider(self):
        from analyze import cloud_section
        org = {"deployments": {"items": [
            {"name": "ta-gcp-eu", "provider": "GCP"}, {"name": "aws-one", "provider": "AWS"}]}}
        infra = {"summary": {"provider": "AWS"}, "by_deployment": [
            {"name": "ta-gcp-eu", "provider": None, "region": None},
            {"name": "aws-one", "provider": "AWS", "region": "us-east-1"}]}
        rows = {r["name"]: r for r in cloud_section(org, infra)["by_deployment"]}
        self.assertEqual(rows["ta-gcp-eu"]["provider"], "GCP")
        self.assertEqual(rows["aws-one"]["provider"], "AWS")


class SkuParseTest(unittest.TestCase):
    def test_gcp_sku_without_plan_prefix_parses(self):
        from k360_infra import parse_sku
        p = parse_sku("gcp.es.datawarm.n2.68x10x190_gcp-europe-west3_16384_2")
        self.assertEqual((p["provider"], p["tier"], p["region"], p["zones"], p["ram_mb"]), ("GCP", "datawarm", "europe-west3", 2, 16384))
        self.assertIsNone(p["plan"])

    def test_prefixed_sku_keeps_its_plan_and_transfer_sku_is_not_capacity(self):
        from k360_infra import parse_sku
        self.assertEqual(parse_sku("Cloud-Enterprise_aws.es.datahot.c6gd_us-east-1_3502080_3")["plan"], "Enterprise")
        self.assertIsNone(parse_sku("gcp.data-transfer-inter-node"))


class SearchPerDeploymentMethodTest(unittest.TestCase):
    def test_method_stamp_says_how_search_traffic_was_read(self):
        from run_consolidation import method_stamp
        self.assertEqual(method_stamp(90)["search_traffic"], "region, split by store share")
        self.assertEqual(method_stamp(90, search_per_deployment=True)["search_traffic"], "measured per deployment")

    def test_search_payload_hands_a_one_deployment_group_its_own_traffic(self):
        from plan_sizing import _search_payload
        workload = {"regions": {"r1": {"search": {"peak": {"qps": 9.0}}, "by_deployment": {"a": {"search": {"peak": {"qps": 1.0}}}}}}}
        group = [{"name": "a", "region": "r1", "provider": "AWS", "store_gb": 2.0}]
        payload, err = _search_payload(group, workload=workload, region_search_gb={"r1": 10.0}, org_gb=10.0, support="Enterprise")
        self.assertIsNone(err)
        self.assertEqual(payload["workload"]["search"]["peak"]["qps"], 1.0)
        self.assertEqual(payload["org_stored_gb"], 2.0)
        packed = group + [{"name": "b", "region": "r1", "provider": "AWS", "store_gb": 8.0}]
        payload, _ = _search_payload(packed, workload=workload, region_search_gb={"r1": 10.0}, org_gb=10.0, support="Enterprise")
        self.assertEqual(payload["workload"]["search"]["peak"]["qps"], 9.0)
        self.assertEqual(payload["org_stored_gb"], 10.0)


if __name__ == "__main__":
    unittest.main()
