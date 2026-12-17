import time
import unittest
from datetime import datetime, timedelta, timezone

import proxy_logs as pl
import search_inputs as si

A = "a" * 32
B = "b" * 32
C = "c" * 32


def acc():
    return {
        "cloud": {"by_deployment": [
            {"name": "s-us-1", "region": "us-central1"}, {"name": "s-us-2", "region": "us-central1"},
            {"name": "s-eu", "region": "europe-west1"}, {"name": "o11y", "region": "us-central1"},
        ]},
        "solutions": {"by_deployment": [
            {"name": "s-us-1", "solution": "search", "deployment_id": A, "daily_raw_gb": 0.6, "store_bytes": 600_000_000, "docs_count": 300_000},
            {"name": "s-us-2", "solution": "search", "deployment_id": B, "daily_raw_gb": 0.4, "store_bytes": 400_000_000, "docs_count": 200_000},
            {"name": "s-eu", "solution": "search", "deployment_id": C, "daily_raw_gb": 0.0, "store_bytes": 100, "docs_count": 10},
            {"name": "o11y", "solution": "observability", "deployment_id": "d" * 32, "daily_raw_gb": 40, "store_bytes": 1, "docs_count": 1},
            {"name": "unmeasured", "solution": "search", "daily_raw_gb": 1},
        ]},
    }


def fake_run(base, key, query):
    day = datetime.fromisoformat(query.split('@timestamp >= "')[1][:10]).replace(tzinfo=timezone.utc)
    if C in query:
        return {"columns": [{"name": "hour"}], "values": []}
    cols = [{"name": n} for n in ("hour", "search_requests", "peak_minute_search_qps", "search_latency_p90_ms", "search_latency_p99_ms")]
    rows = []
    for h in range(24):
        hr = day + timedelta(hours=h)
        peak = pl.window_of(hr) == "peak"
        rows.append([hr.strftime("%Y-%m-%dT%H:00:00.000Z"), 7200 if peak else 3600, 3.0 if peak else 1.5, 40.0, 80.0])
    return {"columns": cols, "values": rows}


class RegionRowTests(unittest.TestCase):
    def test_only_measured_search_deployments_group_by_region(self):
        rows = si.search_region_rows(acc())
        self.assertEqual(set(rows), {"us-central1", "europe-west1"})
        self.assertEqual(rows["us-central1"]["ids"], [A, B])
        self.assertAlmostEqual(rows["us-central1"]["daily_raw_gb"], 1.0)
        self.assertEqual(rows["us-central1"]["docs_count"], 500_000)

    def test_ingest_is_the_measured_bulk_rate_over_730_hours(self):
        ing = si.ingest_from_diagnostics(si.search_region_rows(acc())["us-central1"])
        self.assertAlmostEqual(ing["bytes_per_sec"], 1e9 / 86400, places=1)
        self.assertEqual(ing["avg_doc_bytes"], 2000.0)
        self.assertAlmostEqual(ing["docs_per_sec"] * ing["avg_doc_bytes"], ing["bytes_per_sec"], places=1)
        self.assertEqual(ing["active_hours_mo"], 730)

    def test_no_bulk_rate_uses_the_floor_and_is_flagged(self):
        ing = si.ingest_from_diagnostics(si.search_region_rows(acc())["europe-west1"])
        self.assertEqual(ing["docs_per_sec"], si.NO_BULK_DOCS_PER_SEC)
        self.assertEqual(ing["avg_doc_bytes"], 10.0)  # store bytes over documents, still measured
        self.assertTrue(ing["ingest_unmeasured"])
        self.assertEqual(ing["source"], si.NO_BULK_SOURCE)

    def test_measured_bulk_is_not_flagged(self):
        ing = si.ingest_from_diagnostics(si.search_region_rows(acc())["us-central1"])
        self.assertNotIn("ingest_unmeasured", ing)

    def test_no_documents_is_refused_not_invented(self):
        with self.assertRaises(ValueError):
            si.ingest_from_diagnostics({"daily_raw_gb": 0.0, "store_bytes": 0, "docs_count": 0})


def counter_acc(*deps):
    """One us-central1 Search region from (daily_raw_gb, store_bytes, docs_count, bulk_counter_bytes, indexed_docs) rows."""
    ids = [A, B, C]
    return {
        "cloud": {"by_deployment": [{"name": f"s{i}", "region": "us-central1"} for i in range(len(deps))]},
        "solutions": {"by_deployment": [
            {"name": f"s{i}", "solution": "search", "deployment_id": ids[i], "daily_raw_gb": gb, "store_bytes": store,
             "docs_count": docs, "bulk_counter_bytes": cbytes, "indexed_docs": cdocs}
            for i, (gb, store, docs, cbytes, cdocs) in enumerate(deps)
        ]},
    }


class AverageDocumentUnitTests(unittest.TestCase):
    """docs/s is a rate in the bulk stream, so the average document must come from the same side of compression."""

    def ingest(self, *deps):
        return si.ingest_from_diagnostics(si.search_region_rows(counter_acc(*deps))["us-central1"])

    def test_the_average_document_is_bulk_bytes_per_indexed_document(self):
        # Stored: 2,000 bytes a document after compression. Bulk: 500 bytes an indexed document as it arrived.
        ing = self.ingest((1.0, 600_000_000, 300_000, 1_000_000, 2_000))
        self.assertEqual(ing["avg_doc_bytes"], 500.0)
        self.assertEqual(ing["avg_doc_basis"], "bulk_counter")
        self.assertAlmostEqual(ing["docs_per_sec"] * ing["avg_doc_bytes"], ing["bytes_per_sec"], places=1)
        self.assertAlmostEqual(ing["docs_per_sec"], (1e9 / 86400) / 500.0, places=4)

    def test_the_region_ratio_is_a_ratio_of_sums_not_a_mean_of_ratios(self):
        ing = self.ingest(
            (0.5, 100, 10, 1_000_000, 1_000),     # 1,000 bytes a document
            (0.5, 100, 10, 1_000_000, 4_000),     # 250 bytes a document
        )
        self.assertEqual(ing["avg_doc_bytes"], 400.0)   # 2,000,000 / 5,000

    def test_counters_need_no_stored_documents(self):
        ing = self.ingest((1.0, 0, 0, 1_000_000, 2_000))
        self.assertEqual(ing["avg_doc_basis"], "bulk_counter")

    def test_bundles_parsed_before_the_counters_fall_back_to_stored_size(self):
        ing = self.ingest((1.0, 600_000_000, 300_000, 0, 0))
        self.assertEqual(ing["avg_doc_bytes"], 2000.0)
        self.assertEqual(ing["avg_doc_basis"], "stored_size")

    def test_one_deployment_without_counters_makes_the_region_fall_back(self):
        ing = self.ingest(
            (0.5, 500_000_000, 250_000, 1_000_000, 2_000),
            (0.5, 500_000_000, 250_000, 0, 0),            # took bulk writes and has no counters: an older parse
        )
        self.assertEqual(ing["avg_doc_basis"], "stored_size")

    def test_an_idle_deployment_does_not_count_against_the_counters(self):
        ing = self.ingest(
            (1.0, 600_000_000, 300_000, 1_000_000, 2_000),
            (0.0, 100, 10, 0, 0),                          # no bulk, so no counters to expect
        )
        self.assertEqual(ing["avg_doc_basis"], "bulk_counter")

    def test_the_workload_limit_names_each_region_on_the_stored_size(self):
        acc2 = counter_acc((1.0, 600_000_000, 300_000, 0, 0))
        block = {"regions": {"us-central1": {"ingest": self.ingest((1.0, 600_000_000, 300_000, 0, 0))},
                             "eu": {"ingest": self.ingest((1.0, 600_000_000, 300_000, 1_000_000, 2_000))}}}
        limits = si.ingest_basis_limits(block)
        self.assertEqual([region for region, _detail in limits], ["us-central1"])
        self.assertIn("stored", limits[0][1])
        self.assertIsNotNone(acc2)

    def test_the_org_wide_block_is_counter_based_only_when_every_region_is(self):
        both = si.regional_workloads(counter_acc((1.0, 600_000_000, 300_000, 1_000_000, 2_000)), "http://x", "k", run=fake_run,
                                     now=datetime(2026, 11, 23, 9, tzinfo=timezone.utc))
        self.assertEqual(both["ingest"]["avg_doc_basis"], "bulk_counter")
        old = si.regional_workloads(counter_acc((1.0, 600_000_000, 300_000, 0, 0)), "http://x", "k", run=fake_run,
                                    now=datetime(2026, 11, 23, 9, tzinfo=timezone.utc))
        self.assertEqual(old["ingest"]["avg_doc_basis"], "stored_size")


class NonPeakAbovePeakTests(unittest.TestCase):
    """Peak is a fixed window (weekdays 13:00 to 23:00 UTC). A region busier outside it is labelled the wrong way round."""

    def workload(self, **regions):
        return {"regions": {r: {"search": {"peak": {"qps": pk}, "nonpeak": {"qps": npk}}} for r, (pk, npk) in regions.items()}}

    def test_a_region_busier_outside_the_window_is_flagged_with_both_rates(self):
        limits = si.peak_window_limits(self.workload(**{"us-east-1": (260.0, 501.0)}))
        self.assertEqual([region for region, _detail in limits], ["us-east-1"])
        detail = limits[0][1]
        self.assertIn("260", detail)
        self.assertIn("501", detail)
        self.assertIn("1.9", detail)
        self.assertIn("13:00", detail)

    def test_a_region_that_is_busier_at_peak_or_level_is_not(self):
        self.assertEqual(si.peak_window_limits(self.workload(**{"us-central1": (167.0, 136.0), "europe-west1": (31.0, 32.0)})), [])

    def test_the_bar_is_twenty_percent_above_peak(self):
        self.assertEqual(si.NONPEAK_EXCEEDS_PEAK_SHARE, 0.20)
        self.assertEqual(si.peak_window_limits(self.workload(a=(10.0, 12.0))), [])               # exactly 20%: not over
        self.assertEqual([r for r, _d in si.peak_window_limits(self.workload(a=(10.0, 12.1)))], ["a"])

    def test_a_missing_or_idle_band_is_not_a_finding(self):
        self.assertEqual(si.peak_window_limits(self.workload(a=(None, 5.0), b=(5.0, None), c=(0.0, 3.0), d=(3.0, 0.0))), [])
        self.assertEqual(si.peak_window_limits({"regions": {"a": {"search": {"peak": {"qps": 4.0}}}}}), [])
        self.assertEqual(si.peak_window_limits({"regions": {"a": {"quote_window_telemetry": {"status": "incomplete"}}}}), [])
        self.assertEqual(si.peak_window_limits(None), [])

    def test_each_region_is_judged_on_its_own_rates(self):
        limits = si.peak_window_limits(self.workload(**{"us-east-1": (260.0, 501.0), "us-central1": (167.0, 136.0)}))
        self.assertEqual([region for region, _detail in limits], ["us-east-1"])


class ApproximatePeakTests(unittest.TestCase):
    def test_a_region_with_merged_hours_is_named_with_the_count(self):
        wl = {"regions": {"us-east-1": {"approximate_hours": 5}, "eu": {"approximate_hours": 0}, "ap": {}}}
        out = si.approximate_peak_limits(wl)
        self.assertEqual([region for region, _ in out], ["us-east-1"])
        self.assertIn("5 hour(s)", out[0][1])
        self.assertIn("overstated", out[0][1])

    def test_a_deployment_read_with_merged_hours_is_named_on_its_own(self):
        wl = {"regions": {"us-east-1": {"approximate_hours": 0, "by_deployment": {"s-1": {"approximate_hours": 2}, "s-2": {}}}}}
        out = si.approximate_peak_limits(wl)
        self.assertEqual(len(out), 1)
        self.assertIn("(s-1)", out[0][1])

    def test_nothing_is_reported_for_exact_reads_or_missing_workloads(self):
        self.assertEqual(si.approximate_peak_limits(None), [])
        self.assertEqual(si.approximate_peak_limits({"regions": {"a": {"approximate_hours": 0}}}), [])
        self.assertEqual(si.approximate_peak_limits({"regions": {"a": None}}), [])

    def test_the_count_travels_from_the_proxy_read_into_the_region_block(self):
        from unittest import mock
        real = si.proxy_logs.search_workload

        def merged(*a, **k):
            return {**real(*a, **k), "approximate_hours": 3}

        with mock.patch.object(si.proxy_logs, "search_workload", merged):
            wl = si.regional_workloads(acc(), "https://x", "k", days=7, now=datetime(2026, 11, 23, 9, tzinfo=timezone.utc), run=fake_run, workers=1)
        self.assertTrue(any(b.get("approximate_hours") == 3 for b in wl["regions"].values() if b.get("search")))
        self.assertTrue(si.approximate_peak_limits(wl))


class WorkloadTests(unittest.TestCase):
    now = datetime(2026, 11, 23, 9, tzinfo=timezone.utc)

    def test_each_region_gets_its_own_exact_block_and_a_failed_region_is_named(self):
        wl = si.regional_workloads(acc(), "https://x", "k", days=7, now=self.now, run=fake_run, workers=1)
        us = wl["regions"]["us-central1"]
        self.assertEqual(us["quote_window_telemetry"]["status"], "complete")
        self.assertEqual(us["search"]["peak"]["qps"], 3.0)
        self.assertEqual(us["ingest"]["active_hours_mo"], 730)
        eu = wl["regions"]["europe-west1"]
        self.assertEqual(eu["quote_window_telemetry"]["status"], "incomplete")
        self.assertIn("europe-west1", wl["errors"])
        self.assertEqual(wl["quote_window_telemetry"]["status"], "complete")  # one region is enough for the org sum
        self.assertEqual(wl["search"]["peak"]["qps"], 3.0)

    def test_exact_inputs_make_the_share_one(self):
        wl = si.regional_workloads(acc(), "https://x", "k", days=7, now=self.now, run=fake_run, workers=1)
        block, org = si.exact_inputs(wl, "us-central1", 1.5, 90.0)
        self.assertIs(block, wl["regions"]["us-central1"])
        self.assertEqual(org, 1.5)

    def test_without_a_block_the_org_workload_and_store_pass_through(self):
        legacy = {"search": {"peak": {"qps": 5}}}
        self.assertEqual(si.exact_inputs(legacy, "us-central1", 1.5, 90.0), (legacy, 90.0))

    def test_a_region_idle_in_one_band_still_merges(self):
        def run(base, key, query):
            day = datetime.fromisoformat(query.split('@timestamp >= "')[1][:10]).replace(tzinfo=timezone.utc)
            cols = [{"name": n} for n in ("hour", "search_requests", "peak_minute_search_qps", "search_latency_p90_ms", "search_latency_p99_ms")]
            rows = []
            for h in range(24):
                hr = day + timedelta(hours=h)
                peak = pl.window_of(hr) == "peak"
                if C in query and not peak:
                    continue  # the EU region only has peak-window traffic
                rows.append([hr.strftime("%Y-%m-%dT%H:00:00.000Z"), 7200 if peak else 3600, 3.0 if peak else 1.5, 40.0, 80.0])
            return {"columns": cols, "values": rows}

        a = acc()
        a["solutions"]["by_deployment"][2]["daily_raw_gb"] = 0.5
        wl = si.regional_workloads(a, "https://x", "k", days=7, now=self.now, run=run, workers=1)
        self.assertEqual(wl["regions"]["europe-west1"]["search"]["nonpeak"]["qps"], None)
        self.assertEqual(wl["quote_window_telemetry"]["status"], "complete")
        self.assertEqual(wl["search"]["peak"]["qps"], 6.0)           # both regions add
        self.assertEqual(wl["search"]["nonpeak"]["qps"], 2.0)        # only the US region has it
        self.assertEqual(wl["search"]["nonpeak"]["pct_hours_mo"], 35.0)  # mean of 70 and 0

    def test_every_region_failing_marks_the_org_workload_incomplete(self):
        empty = lambda b, k, q: {"columns": [{"name": "hour"}], "values": []}
        wl = si.regional_workloads(acc(), "https://x", "k", days=1, now=self.now, run=empty, workers=1)
        self.assertEqual(wl["quote_window_telemetry"]["status"], "incomplete")
        self.assertTrue(wl["quote_window_fetch_error"])



class DeadlineTests(unittest.TestCase):
    now = datetime(2026, 11, 23, 9, tzinfo=timezone.utc)

    def test_a_deadline_already_past_leaves_every_region_unread_and_makes_no_call(self):
        calls = []

        def run(base, key, query):
            calls.append(1)
            return fake_run(base, key, query)

        wl = si.regional_workloads(acc(), "https://x", "k", days=7, now=self.now, run=run, workers=1,
                                   deadline=time.monotonic() - 1)
        self.assertEqual(calls, [])
        self.assertEqual(set(wl["errors"]), {"us-central1", "europe-west1"})
        self.assertTrue(all("time budget" in why for why in wl["errors"].values()))
        self.assertEqual(wl["quote_window_telemetry"]["status"], "incomplete")

    def test_a_hung_gateway_ends_inside_the_budget_and_names_the_regions(self):
        def down(base, key, query):
            time.sleep(0.05)
            raise RuntimeError("proxy logs HTTP 504")

        started = time.monotonic()
        wl = si.regional_workloads(acc(), "https://x", "k", days=7, now=self.now, run=down, workers=1,
                                   deadline=time.monotonic() + 0.4)
        # With the default 5 s pause, three attempts and halving this ran for minutes. The deadline bounds it.
        self.assertLess(time.monotonic() - started, 5.0)
        self.assertEqual(set(wl["errors"]), {"us-central1", "europe-west1"})
        self.assertNotIn("search", wl)


class ExactInputsFailClosedTests(unittest.TestCase):
    def _wl(self):
        return {"regions": {"us-central1": {"search": {"peak": {"qps": 5.0}}, "quote_window_telemetry": {"status": "complete"}}},
                "search": {"peak": {"qps": 99.0}}, "quote_window_telemetry": {"status": "complete"}}

    def test_a_region_with_no_block_is_not_priced_on_every_regions_traffic(self):
        # A region-string mismatch used to price this project on the org-wide QPS, summed across all regions.
        workload, org = si.exact_inputs(self._wl(), "europe-west1", 10.0, 500.0)
        self.assertEqual(workload["quote_window_telemetry"]["status"], "incomplete")
        self.assertIn("europe-west1 has no measured proxy-log workload", workload["quote_window_telemetry"]["reason"])
        self.assertNotIn("search", workload)
        self.assertEqual(org, 500.0)

    def test_the_search_estimate_then_refuses_it(self):
        import es3_estimate
        workload, _org = si.exact_inputs(self._wl(), "europe-west1", 10.0, 500.0)
        with self.assertRaises(ValueError) as ctx:
            es3_estimate.ingest_workloads(workload, [])
        self.assertIn("no measured proxy-log workload", str(ctx.exception))

    def test_a_region_with_a_block_is_unchanged(self):
        workload, org = si.exact_inputs(self._wl(), "us-central1", 10.0, 500.0)
        self.assertEqual(workload["search"]["peak"]["qps"], 5.0)
        self.assertEqual(org, 10.0)

    def test_a_workload_with_no_regions_at_all_keeps_the_org_wide_one_for_the_k360_backup(self):
        k360 = {"search": {"peak": {"qps": 7.0}}}
        workload, org = si.exact_inputs(k360, "us-central1", 10.0, 500.0)
        self.assertEqual(workload, k360)
        self.assertEqual(org, 500.0)


class MergedWorkloadShareTests(unittest.TestCase):
    now = datetime(2026, 11, 23, 9, tzinfo=timezone.utc)

    def test_the_org_wide_block_accounts_for_the_whole_month(self):
        wl = si.regional_workloads(acc(), "https://x", "k", days=7, now=self.now, run=fake_run, workers=1)
        search = wl["search"]
        total = search["peak"]["pct_hours_mo"] + search["nonpeak"]["pct_hours_mo"] + search["idle_pct_hours_mo"]
        self.assertAlmostEqual(total, 100.0, places=1)
        # fake_run has traffic every hour, so there is no idle. The point is that idle is computed, not asserted.
        self.assertEqual(search["idle_pct_hours_mo"], 0.0)

    def test_idle_is_whatever_the_two_bands_leave(self):
        def weekday_daytime_only(base, key, query):
            day = datetime.fromisoformat(query.split('@timestamp >= "')[1][:10]).replace(tzinfo=timezone.utc)
            cols = [{"name": n} for n in ("hour", "search_requests", "peak_minute_search_qps", "search_latency_p90_ms", "search_latency_p99_ms")]
            rows = [[(day + timedelta(hours=h)).strftime("%Y-%m-%dT%H:00:00.000Z"), 3600, 1.0, 40.0, 80.0] for h in range(8, 12)]
            return {"columns": cols, "values": rows}

        wl = si.regional_workloads(acc(), "https://x", "k", days=7, now=self.now, run=weekday_daytime_only, workers=1)
        search = wl["search"]
        self.assertGreater(search["idle_pct_hours_mo"], 50.0)          # 4 busy hours of 24 leaves most of the month idle
        total = search["peak"]["pct_hours_mo"] + search["nonpeak"]["pct_hours_mo"] + search["idle_pct_hours_mo"]
        self.assertAlmostEqual(total, 100.0, delta=1.0)
class SearchAllocationTests(unittest.TestCase):
    def test_a_region_with_two_search_deployments_reports_its_store_split(self):
        a = acc()
        a["workload"] = {"regions": {"us-central1": {"search": {"peak": {}}}, "europe-west1": {"search": {"peak": {}}}}}
        out = si.search_allocation(a)
        self.assertEqual(out["basis"], "store_share")
        self.assertEqual(list(out["regions"]), ["us-central1"])  # the one-deployment region is exact
        shares = {d["name"]: d["store_share_pct"] for d in out["regions"]["us-central1"]["deployments"]}
        self.assertEqual(shares, {"s-us-1": 60.0, "s-us-2": 40.0})

    def test_nothing_is_reported_without_a_measured_regional_workload_or_a_split(self):
        a = acc()
        self.assertIsNone(si.search_allocation(a))  # the K360 backup has no regional blocks
        a["workload"] = {"regions": {"europe-west1": {"search": {"peak": {}}}}}
        self.assertIsNone(si.search_allocation(a))




class PerDeploymentTrafficTests(unittest.TestCase):
    """`--search-per-deployment`: a deployment's own traffic instead of its store share of the region's."""
    now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)

    @staticmethod
    def run_by_id(base, key, query):
        # A is busy, B is quiet, and a read of both is the sum, as the regional read is.
        day = datetime.fromisoformat(query.split('@timestamp >= "')[1][:10]).replace(tzinfo=timezone.utc)
        if C in query:
            return {"columns": [{"name": "hour"}], "values": []}
        busy = 30.0 if A in query else 0.0
        quiet = 2.0 if B in query else 0.0
        cols = [{"name": n} for n in ("hour", "search_requests", "peak_minute_search_qps", "search_latency_p90_ms", "search_latency_p99_ms")]
        rows = [[(day + timedelta(hours=h)).strftime("%Y-%m-%dT%H:00:00.000Z"), 3600 * (busy + quiet) / 2, busy + quiet, 40.0, 80.0] for h in range(24)]
        return {"columns": cols, "values": rows}

    def read(self, **kw):
        return si.regional_workloads(acc(), "https://x", "k", days=2, now=self.now, run=self.run_by_id, workers=1, **kw)

    def test_off_by_default_nothing_is_read_per_deployment(self):
        wl = self.read()
        self.assertNotIn("by_deployment", wl["regions"]["us-central1"])
        import inspect
        self.assertIs(inspect.signature(si.regional_workloads).parameters["per_deployment"].default, False)

    def test_each_deployment_of_a_shared_region_is_read_on_its_own_id(self):
        wl = self.read(per_deployment=True)
        own = wl["regions"]["us-central1"]["by_deployment"]
        self.assertEqual(set(own), {"s-us-1", "s-us-2"})
        self.assertGreater(own["s-us-1"]["search"]["nonpeak"]["qps"], own["s-us-2"]["search"]["nonpeak"]["qps"])
        self.assertNotIn("by_deployment", wl["regions"]["europe-west1"])  # one deployment: the region block is already exact
        # The regional block is the combined read, as before.
        self.assertEqual(wl["regions"]["us-central1"]["search"], self.read()["regions"]["us-central1"]["search"])

    def test_a_one_deployment_project_takes_its_own_traffic_with_no_share(self):
        wl = self.read(per_deployment=True)
        block, share_of, err = si.project_inputs(wl, "us-central1", 0.6, 1.0, 1.0, names=["s-us-2"])
        self.assertIsNone(err)
        self.assertEqual(share_of, 0.6)  # its own store, so the sheet scales nothing
        self.assertEqual(block["search"], wl["regions"]["us-central1"]["by_deployment"]["s-us-2"]["search"])
        self.assertNotIn("by_deployment", block)

    def test_a_packed_or_unnamed_project_keeps_the_regional_block_and_store_share(self):
        wl = self.read(per_deployment=True)
        for names in (None, [], ["s-us-1", "s-us-2"]):
            block, share_of, _ = si.project_inputs(wl, "us-central1", 0.6, 1.0, 1.0, names=names)
            self.assertEqual(share_of, 1.0)
            self.assertEqual(block["search"], wl["regions"]["us-central1"]["search"])

    def test_a_deployment_whose_read_fails_is_listed_and_keeps_the_store_share(self):
        def fails_for_b(base, key, query):
            if B in query and A not in query:
                raise RuntimeError("proxy logs HTTP 502")
            return self.run_by_id(base, key, query)
        wl = si.regional_workloads(acc(), "https://x", "k", days=2, now=self.now, run=fails_for_b, workers=1, per_deployment=True)
        region = wl["regions"]["us-central1"]
        self.assertIn("s-us-2", region["by_deployment_errors"])
        self.assertNotIn("s-us-2", region["by_deployment"])
        block, share_of, _ = si.project_inputs(wl, "us-central1", 0.4, 1.0, 1.0, names=["s-us-2"])
        self.assertEqual(share_of, 1.0)
        self.assertEqual(block["search"], region["search"])
        self.assertEqual(si.search_allocation({**acc(), "workload": wl})["basis"], "mixed")

    def test_a_deployment_whose_ingest_cannot_be_read_does_not_take_the_regions_ingest(self):
        orig = si.ingest_from_diagnostics
        calls = {"n": 0}
        def flaky(row):
            calls["n"] += 1
            if len(row.get("names") or []) == 1 and row.get("names") != ["s-us-1", "s-us-2"] and calls["n"] > 1:
                raise ValueError("no docs")
            return orig(row)
        si.ingest_from_diagnostics = flaky
        try:
            wl = si.regional_workloads(acc(), "https://x", "k", days=2, now=self.now, run=self.run_by_id, workers=1, per_deployment=True)
        finally:
            si.ingest_from_diagnostics = orig
        region = wl["regions"]["us-central1"]
        self.assertTrue(set(region.get("by_deployment_errors") or {}) | set(region.get("by_deployment") or {}))
        for name, own in (region.get("by_deployment") or {}).items():
            self.assertNotEqual(own["ingest"], region["ingest"], name)

    def test_allocation_says_per_deployment_when_every_deployment_was_read(self):
        wl = self.read(per_deployment=True)
        out = si.search_allocation({**acc(), "workload": wl})
        self.assertEqual(out["basis"], "per_deployment")
        self.assertEqual({d["traffic"] for d in out["regions"]["us-central1"]["deployments"]}, {"measured"})
        self.assertEqual(si.search_allocation({**acc(), "workload": self.read()})["basis"], "store_share")


class ProxyWorkerDefault(unittest.TestCase):
    """A region's days are read one at a time: four at once pushed a heavy region past the 120 s gateway limit."""

    def test_regional_workloads_reads_one_day_at_a_time_by_default(self):
        import inspect

        self.assertEqual(si.PROXY_WORKERS, 1)
        self.assertEqual(inspect.signature(si.regional_workloads).parameters["workers"].default, 1)


if __name__ == "__main__":
    unittest.main()


class RegionBudgetTests(unittest.TestCase):
    now = datetime(2026, 11, 18, 9, tzinfo=timezone.utc)

    def test_a_slow_region_does_not_leave_the_next_one_unread(self):
        order = []

        def slow_first(base, key, query):
            order.append(1)
            if len(order) == 1:
                time.sleep(0.3)    # the first call spends more than the region's whole budget
                raise RuntimeError("proxy logs HTTP 502")
            return fake_run(base, key, query)

        wl = si.regional_workloads(acc(), "https://x", "k", days=1, now=self.now, run=slow_first, workers=1,
                                   deadline=time.monotonic() + 60, region_budget_s=0.2)
        # The first region spent its own budget. The second was still queried: it fails here only because
        # the fixture has no traffic for it, not because the time ran out.
        self.assertIn("spent on this region", wl["errors"]["us-central1"])
        self.assertNotIn("time budget", wl["errors"]["europe-west1"])
        self.assertIn("no external search", wl["errors"]["europe-west1"])
