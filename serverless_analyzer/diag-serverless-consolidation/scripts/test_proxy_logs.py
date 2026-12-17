import time
import unittest
from datetime import datetime, timedelta, timezone

import proxy_logs as pl

DEP = "4fcf9890263a9abb93a0068c442286d3"


def hour(day: int, h: int) -> datetime:
    # 2026-11-16 is a Monday
    return datetime(2026, 11, 16 + day, h, tzinfo=timezone.utc)


class SummarizeTests(unittest.TestCase):
    def test_peak_window_is_weekdays_13_to_23_utc(self):
        self.assertEqual(pl.window_of(hour(0, 13)), "peak")
        self.assertEqual(pl.window_of(hour(0, 22)), "peak")
        self.assertEqual(pl.window_of(hour(0, 23)), "non_peak")
        self.assertEqual(pl.window_of(hour(0, 12)), "non_peak")
        self.assertEqual(pl.window_of(hour(5, 15)), "non_peak")  # Saturday

    def test_complexity_thresholds(self):
        self.assertEqual(pl.complexity_of(250), "simple")
        self.assertEqual(pl.complexity_of(250.1), "moderate")
        self.assertEqual(pl.complexity_of(500), "moderate")
        self.assertEqual(pl.complexity_of(501), "complex")
        self.assertIsNone(pl.complexity_of(None))

    def test_window_figures(self):
        rows = []
        for day in range(7):
            for h in range(24):
                peak = pl.window_of(hour(day, h)) == "peak"
                rows.append({"hour": hour(day, h), "search_requests": 36000 if peak else 3600,
                             "peak_minute_search_qps": 12.4 if peak else 2.0,
                             "p90": 300.0 if peak else 40.0, "p99": 900.0 if peak else 80.0})
        out = pl.summarize(rows)
        self.assertEqual(out["peak"]["hours"], 50)
        self.assertEqual(out["peak"]["pct_of_hours"], 30)
        self.assertEqual(out["non_peak"]["pct_of_hours"], 70)
        self.assertEqual(out["peak"]["recommended_qps"], 13)       # ceil of p95 peak-minute qps
        self.assertEqual(out["peak"]["avg_qps"], 10.0)
        self.assertEqual(out["peak"]["query_complexity"], "moderate")
        self.assertEqual(out["non_peak"]["query_complexity"], "simple")
        self.assertEqual(out["non_peak"]["recommended_qps"], 2)

    def test_hours_with_no_traffic_are_idle_not_dropped(self):
        # Weekday traffic 08:00-23:00 UTC for a week. Only those 75 hours are rows.
        rows = []
        for day in range(5):
            for h in range(8, 23):
                peak = pl.window_of(hour(day, h)) == "peak"
                rows.append({"hour": hour(day, h), "search_requests": 36000 if peak else 3600,
                             "peak_minute_search_qps": 12.4 if peak else 2.0, "p90": 100.0, "p99": 200.0})
        out = pl.summarize(rows, total_hours=168)
        self.assertEqual(out["peak"]["pct_of_hours"], 30)       # 50 of 168, not 50 of 75
        self.assertEqual(out["non_peak"]["pct_of_hours"], 15)   # 25 of 168
        self.assertEqual(out["non_peak"]["recommended_qps"], 2)  # percentiles are over active hours
        self.assertEqual(out["non_peak"]["hours"], 25)

    def test_percentile_interpolates(self):
        self.assertEqual(pl.percentile([1, 2, 3, 4], 50), 2.5)
        self.assertEqual(pl.percentile([5], 95), 5)
        self.assertIsNone(pl.percentile([], 50))


class QueryTests(unittest.TestCase):
    def test_query_filters_by_deployment_window_and_agents(self):
        q = pl.hourly_query([DEP], datetime(2026, 11, 16, tzinfo=timezone.utc))
        self.assertIn(f'handling_deployment IN ("{DEP}")', q)
        self.assertIn('@timestamp >= "2026-11-16T00:00:00Z" AND @timestamp < "2026-11-17T00:00:00Z"', q)
        self.assertIn('request_source == "external"', q)
        self.assertIn('user_agent LIKE "Elastic-Metricbeat*"', q)
        self.assertNotIn("“", q)

    def test_a_non_id_is_refused_before_it_reaches_the_query(self):
        with self.assertRaises(ValueError):
            pl.hourly_query(['x" OR 1==1 //'], datetime(2026, 11, 16, tzinfo=timezone.utc))


class WorkloadTests(unittest.TestCase):
    def fake(self, base, key, query):
        day = query.split('@timestamp >= "')[1][:10]
        d = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
        cols = [{"name": n} for n in ("hour", "search_requests", "peak_minute_search_qps", "search_latency_p90_ms", "search_latency_p99_ms")]
        vals = []
        for h in range(24):
            hr = d + timedelta(hours=h)
            peak = pl.window_of(hr) == "peak"
            vals.append([hr.strftime("%Y-%m-%dT%H:00:00.000Z"), 7200 if peak else 3600, 3.0 if peak else 1.5, 30.0, 60.0])
        return {"columns": cols, "values": vals}

    def test_workload_shape_feeds_the_estimators(self):
        now = datetime(2026, 11, 23, 9, tzinfo=timezone.utc)  # Monday
        wl = pl.search_workload("https://x", "k", [DEP], days=7, now=now, run=self.fake)
        self.assertEqual(wl["window_start"], "2026-11-16")
        self.assertEqual(wl["window_end"], "2026-11-22")
        self.assertEqual(wl["sampled_hours"], 168)
        peak, nonpeak = wl["search"]["peak"], wl["search"]["nonpeak"]
        self.assertEqual((peak["qps"], nonpeak["qps"]), (3.0, 2.0))
        self.assertEqual(peak["complexity"], "simple")
        self.assertEqual(peak["complexity_ms"], 30.0)
        self.assertEqual(peak["pct_hours_mo"] + nonpeak["pct_hours_mo"], 100.0)
        self.assertEqual(wl["search"]["idle_pct_hours_mo"], 0.0)

    def test_a_band_with_no_active_hour_is_idle_not_an_error(self):
        # Weekday traffic only: every weekend hour is idle, so no non-peak hour carries requests... except
        # weekday hours outside 13-23 UTC, which are non-peak. Keep traffic inside the peak window only.
        def peak_only(base, key, query):
            day = query.split('@timestamp >= "')[1][:10]
            d = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
            cols = [{"name": n} for n in ("hour", "search_requests", "peak_minute_search_qps", "search_latency_p90_ms", "search_latency_p99_ms")]
            vals = [[(d + timedelta(hours=h)).strftime("%Y-%m-%dT%H:00:00.000Z"), 7200, 3.0, 30.0, 60.0]
                    for h in range(24) if pl.window_of(d + timedelta(hours=h)) == "peak"]
            return {"columns": cols, "values": vals}

        now = datetime(2026, 11, 23, 9, tzinfo=timezone.utc)
        wl = pl.search_workload("https://x", "k", [DEP], days=7, now=now, run=peak_only)
        peak, nonpeak = wl["search"]["peak"], wl["search"]["nonpeak"]
        self.assertEqual(peak["qps"], 3.0)
        self.assertIsNone(nonpeak["qps"])
        self.assertEqual(nonpeak["pct_hours_mo"], 0.0)
        self.assertEqual(peak["pct_hours_mo"], 30.0)  # 50 of 168 hours
        self.assertEqual(wl["search"]["idle_pct_hours_mo"], 70.0)
        self.assertEqual(wl["sampled_hours"], 50)
        self.assertEqual(wl["rows_returned"], 50)

    def test_no_traffic_is_an_error_not_a_zero_quote(self):
        empty = lambda b, k, q: {"columns": [{"name": "hour"}], "values": []}
        with self.assertRaises(RuntimeError):
            pl.search_workload("https://x", "k", [DEP], days=1, run=empty)

    def test_settings_need_both_values_and_https(self):
        with self.assertRaises(ValueError):
            pl.proxy_settings({"PROXY_LOGS_URL": "https://x"})
        with self.assertRaises(ValueError):
            pl.proxy_settings({"PROXY_LOGS_URL": "http://x", "PROXY_LOGS_API_KEY": "k"})



class RetryTests(unittest.TestCase):
    def test_a_failing_span_is_split_until_it_reads(self):
        calls = []

        def flaky(base, key, query):
            start = query.split('@timestamp >= "')[1][:13]
            end = query.split('@timestamp < "')[1][:13]
            calls.append((start, end))
            hours = (datetime.fromisoformat(end + ":00") - datetime.fromisoformat(start + ":00")).total_seconds() / 3600
            if hours > 6:
                raise RuntimeError("proxy logs HTTP 502")
            cols = [{"name": n} for n in ("hour", "search_requests", "peak_minute_search_qps", "search_latency_p90_ms", "search_latency_p99_ms")]
            return {"columns": cols, "values": [[f"{start}:00:00.000Z", 3600, 1.0, 20.0, 40.0]]}

        day = datetime(2026, 11, 16, tzinfo=timezone.utc)
        rows = pl._read_span("b", "k", [DEP], day, day + timedelta(days=1), flaky, attempts=1, pause=0)
        self.assertEqual(len(rows), 4)  # 24 h -> 12 h -> 6 h pieces, four of them

    def test_a_single_hour_that_keeps_failing_is_an_error(self):
        def always(base, key, query):
            raise RuntimeError("proxy logs HTTP 502")

        day = datetime(2026, 11, 16, tzinfo=timezone.utc)
        with self.assertRaises(RuntimeError):
            pl._read_span("b", "k", [DEP], day, day + timedelta(hours=1), always, attempts=1, pause=0)


class DeadlineTests(unittest.TestCase):
    day = datetime(2026, 11, 16, tzinfo=timezone.utc)

    def test_a_failing_span_stops_at_its_deadline_and_does_not_wait_out_the_pause(self):
        calls = []

        def always(base, key, query):
            calls.append(1)
            raise RuntimeError("proxy logs HTTP 502")

        started = time.monotonic()
        # Three attempts and a 5 s pause would be 15 s of sleeping and a split on top. The deadline is 0.3 s.
        with self.assertRaises(RuntimeError) as ctx:
            pl._read_span("b", "k", [DEP], self.day, self.day + timedelta(days=1), always,
                          attempts=3, pause=5.0, deadline=time.monotonic() + 0.3)
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertLessEqual(len(calls), 3)
        self.assertTrue("time budget" in str(ctx.exception) or "failed for" in str(ctx.exception))

    def test_a_deadline_already_past_makes_no_call(self):
        calls = []

        def run(base, key, query):
            calls.append(1)
            return {"columns": [], "values": []}

        with self.assertRaises(RuntimeError) as ctx:
            pl._read_span("b", "k", [DEP], self.day, self.day + timedelta(days=1), run, deadline=time.monotonic() - 1)
        self.assertEqual(calls, [])
        self.assertIn("time budget", str(ctx.exception))

    def test_halving_stops_at_the_depth_cap(self):
        calls = []

        def always(base, key, query):
            calls.append(query.split('@timestamp >= "')[1][:13])
            raise RuntimeError("proxy logs HTTP 502")

        with self.assertRaises(RuntimeError):
            pl._read_span("b", "k", [DEP], self.day, self.day + timedelta(days=1), always, attempts=1, pause=0)
        # 24 h, 12 h, 6 h, 3 h. Halving to a single hour (five calls) is what the cap removed.
        self.assertEqual(len(calls), pl.MAX_SPLIT_DEPTH + 1)

    def test_a_span_that_reads_inside_the_deadline_is_unchanged(self):
        def ok(base, key, query):
            start = query.split('@timestamp >= "')[1][:13]
            cols = [{"name": n} for n in ("hour", "search_requests", "peak_minute_search_qps", "search_latency_p90_ms", "search_latency_p99_ms")]
            return {"columns": cols, "values": [[f"{start}:00:00.000Z", 3600, 1.0, 20.0, 40.0]]}

        rows = pl._read_span("b", "k", [DEP], self.day, self.day + timedelta(days=1), ok, deadline=time.monotonic() + 30)
        self.assertEqual(len(rows), 1)


class SpanHintAndGroupSplitTests(unittest.TestCase):
    day = datetime(2026, 11, 16, tzinfo=timezone.utc)
    DEP2 = "b" * 32
    COLS = [{"name": n} for n in ("hour", "search_requests", "peak_minute_search_qps", "search_latency_p90_ms", "search_latency_p99_ms")]

    @staticmethod
    def span_hours(query):
        start, end = query.split('@timestamp >= "')[1][:13], query.split('@timestamp < "')[1][:13]
        return int((datetime.fromisoformat(end + ":00") - datetime.fromisoformat(start + ":00")).total_seconds() // 3600)

    def ok(self, query, requests=3600, peak=1.0, p90=20.0):
        start = query.split('@timestamp >= "')[1][:13]
        return {"columns": self.COLS, "values": [[f"{start}:00:00.000Z", requests, peak, p90, 40.0]]}

    def test_a_day_that_timed_out_teaches_the_next_days_the_size_that_worked(self):
        calls = []

        def gateway(base, key, query):
            hours = self.span_hours(query)
            calls.append(hours)
            if hours > 6:
                raise pl.ProxyTimeout("timed out")
            return self.ok(query)

        hint = pl.SpanHint()
        pl._read_span("b", "k", [DEP], self.day, self.day + timedelta(days=1), gateway, pause=0, hint=hint)
        self.assertEqual(calls, [24, 12, 6, 6, 6, 6])  # 24 and 12 time out, then the 6 h pieces read; the second 12 h is cut at once
        self.assertEqual(hint.hours, 6)
        calls.clear()
        next_day = self.day + timedelta(days=1)
        pl._read_span("b", "k", [DEP], next_day, next_day + timedelta(days=1), gateway, pause=0, hint=hint)
        self.assertEqual(calls, [6, 6, 6, 6])   # no 24 h or 12 h call is made at all

    def test_a_blip_that_a_retry_cleared_does_not_shrink_the_hint(self):
        calls = []

        def blip(base, key, query):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("proxy logs HTTP 502")
            return self.ok(query)

        hint = pl.SpanHint()
        pl._read_span("b", "k", [DEP], self.day, self.day + timedelta(days=1), blip, pause=0, hint=hint)
        self.assertEqual(hint.hours, 24)

    def test_a_span_that_cannot_be_read_teaches_nothing(self):
        def always(base, key, query):
            raise pl.ProxyTimeout("timed out")

        hint = pl.SpanHint()
        with self.assertRaises(RuntimeError):
            pl._read_span("b", "k", [DEP], self.day, self.day + timedelta(days=1), always, pause=0, hint=hint)
        self.assertEqual(hint.hours, 24)

    def test_when_time_halving_runs_out_the_deployments_are_read_in_two_groups(self):
        calls = []

        def heavy(base, key, query):
            both = DEP in query and self.DEP2 in query
            calls.append((self.span_hours(query), both))
            if both:
                raise pl.ProxyTimeout("timed out")   # only the two deployments together are too much, at any span
            return self.ok(query, requests=1000 if DEP in query else 500, peak=2.0 if DEP in query else 3.0,
                           p90=10.0 if DEP in query else 40.0)

        rows = pl._read_span("b", "k", [DEP, self.DEP2], self.day, self.day + timedelta(hours=1), heavy, pause=0)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertTrue(row["approx"])
        self.assertEqual(row["search_requests"], 1500)
        self.assertEqual(row["peak_minute_search_qps"], 5.0)               # the sum of the two peaks: an upper bound
        self.assertAlmostEqual(row["p90"], (10.0 * 1000 + 40.0 * 500) / 1500)   # weighted by requests
        self.assertEqual(sum(1 for _, both in calls if not both), 2)

    def test_one_deployment_is_never_split_and_the_group_split_is_capped(self):
        def always(base, key, query):
            raise RuntimeError("proxy logs HTTP 502")

        calls = []

        def counting(base, key, query):
            calls.append(1)
            raise RuntimeError("proxy logs HTTP 502")

        with self.assertRaises(RuntimeError):
            pl._read_span("b", "k", [DEP], self.day, self.day + timedelta(hours=1), always, attempts=1, pause=0)
        ids = [f"{i:032x}" for i in range(20)]
        with self.assertRaises(RuntimeError):
            pl._read_span("b", "k", ids, self.day, self.day + timedelta(hours=1), counting, attempts=1, pause=0)
        self.assertLessEqual(len(calls), 2 ** (pl.MAX_ID_SPLIT_DEPTH + 1))

    def test_an_exact_read_has_no_approximate_hours(self):
        wl = pl.search_workload("b", "k", [DEP], days=1, now=datetime(2026, 11, 18, tzinfo=timezone.utc),
                                run=lambda b, k, q: self.ok(q))
        self.assertEqual(wl["approximate_hours"], 0)


class AsyncRouteTests(unittest.TestCase):
    DONE = {"id": "job1", "rawResponse": {"is_running": False, "is_partial": False, "columns": [{"name": "hour"}], "values": []}}
    RUNNING = {"id": "job1", "rawResponse": {"is_running": True}}

    def setUp(self):
        from unittest import mock
        pl._async_unavailable.clear()
        self.addCleanup(pl._async_unavailable.clear)
        self.calls = []
        sleep = mock.patch.object(pl.time, "sleep", lambda s: None)
        sleep.start()
        self.addCleanup(sleep.stop)

    def script(self, *steps):
        """Replace the HTTP helper: each step is a body to return or an exception to raise, in call order."""
        from unittest import mock
        queue = list(steps)

        def fake(base, key, path, body, method="POST", timeout=pl.CALL_TIMEOUT_S):
            self.calls.append((method, path))
            step = queue.pop(0) if queue else self.DONE
            if isinstance(step, Exception):
                raise step
            return step

        patch = mock.patch.object(pl, "_kibana_json", fake)
        patch.start()
        self.addCleanup(patch.stop)

    @staticmethod
    def http(code, message="x"):
        err = pl.ProxyTimeout(message) if code in (408, 504) else RuntimeError(f"proxy logs HTTP {code}: {message!r}")
        err.http_status = code
        return err

    def test_a_job_that_is_already_done_returns_without_polling(self):
        self.script(self.DONE)
        self.assertEqual(pl.run_esql_async("b", "k", "FROM a")["columns"], [{"name": "hour"}])
        self.assertEqual(self.calls, [("POST", pl.ASYNC_PATH)])

    def test_a_running_job_is_polled_until_it_is_done(self):
        self.script(self.RUNNING, self.RUNNING, self.RUNNING, self.DONE)
        pl.run_esql_async("b", "k", "FROM a")
        self.assertEqual(self.calls, [("POST", pl.ASYNC_PATH)] + [("POST", pl.ASYNC_PATH + "/job1")] * 3)

    def test_a_job_past_its_budget_is_cancelled_and_raises_a_timeout_so_the_span_halves(self):
        self.script(self.RUNNING, self.RUNNING)
        with self.assertRaises(pl.ProxyTimeout):
            pl.run_esql_async("b", "k", "FROM a", timeout=0)
        self.assertEqual(self.calls[-1], ("DELETE", pl.ASYNC_PATH + "/job1"))

    def test_a_poll_that_fails_once_is_tried_again_but_three_in_a_row_raise(self):
        self.script(self.RUNNING, self.http(502, "bad gateway"), self.DONE)
        pl.run_esql_async("b", "k", "FROM a")
        self.calls.clear()
        self.script(self.RUNNING, self.http(502), self.http(502), self.http(502))
        with self.assertRaises(RuntimeError):
            pl.run_esql_async("b", "k", "FROM a")
        self.assertEqual(self.calls[-1][0], "DELETE")

    def test_a_poll_for_a_job_that_is_gone_raises_at_once(self):
        self.script(self.RUNNING, self.http(404))
        with self.assertRaises(RuntimeError):
            pl.run_esql_async("b", "k", "FROM a")
        self.assertEqual(sum(1 for m, _ in self.calls if m == "POST"), 2)

    def test_a_finished_but_partial_result_is_still_rejected(self):
        partial = {"id": "job1", "rawResponse": {"is_running": False, "is_partial": True}}
        self.script(self.RUNNING, partial)
        with self.assertRaises(RuntimeError) as ctx:
            pl.run_esql_async("b", "k", "FROM a")
        self.assertIn("partial", str(ctx.exception))

    def test_a_missing_route_falls_back_to_the_sync_call_and_is_remembered(self):
        from unittest import mock
        self.script(self.http(404))
        sync = mock.Mock(return_value={"columns": [], "values": []})
        with mock.patch.object(pl, "run_esql_sync", sync):
            pl.run_esql("b", "k", "FROM a")
            pl.run_esql("b", "k", "FROM a")
        self.assertEqual(sync.call_count, 2)
        self.assertEqual(self.calls, [("POST", pl.ASYNC_PATH)])   # the second call never asked the async route

    def test_an_answer_that_is_not_a_job_falls_back_to_the_sync_call(self):
        from unittest import mock
        self.script({"rawResponse": {"columns": []}})
        sync = mock.Mock(return_value={"columns": [], "values": []})
        with mock.patch.object(pl, "run_esql_sync", sync):
            pl.run_esql("b", "k", "FROM a")
        sync.assert_called_once()

    def test_a_failing_job_does_not_fall_back_so_the_span_logic_sees_it(self):
        from unittest import mock
        self.script(self.http(502, "bad gateway"))
        sync = mock.Mock()
        with mock.patch.object(pl, "run_esql_sync", sync):
            with self.assertRaises(RuntimeError):
                pl.run_esql("b", "k", "FROM a")
        sync.assert_not_called()
        self.assertFalse(pl._async_unavailable.is_set())


class ResponseTrustTests(unittest.TestCase):
    OK = {"columns": [{"name": "hour"}], "values": []}

    def test_a_complete_result_is_returned_as_it_is(self):
        self.assertEqual(pl.raw_response({"rawResponse": self.OK}), self.OK)
        self.assertEqual(pl.raw_response({"rawResponse": {**self.OK, "is_partial": False, "_clusters": {"total": 2, "successful": 2, "skipped": 0, "failed": 0, "partial": 0}}}), {**self.OK, "is_partial": False, "_clusters": {"total": 2, "successful": 2, "skipped": 0, "failed": 0, "partial": 0}})

    def test_a_response_with_no_raw_response_is_a_runtime_error_not_a_key_error(self):
        # A KeyError escaped the per-region handler, which catches ValueError and RuntimeError, and lost every region.
        for body in ({}, {"rawResponse": None}, {"rawResponse": "x"}, [], None):
            with self.subTest(body=body):
                with self.assertRaises(RuntimeError) as ctx:
                    pl.raw_response(body)
                self.assertIn("rawResponse", str(ctx.exception))

    def test_a_partial_result_is_refused_because_it_undercounts(self):
        with self.assertRaises(RuntimeError) as ctx:
            pl.raw_response({"rawResponse": {**self.OK, "is_partial": True}})
        self.assertIn("partial", str(ctx.exception))

    def test_a_skipped_or_failed_cluster_is_refused(self):
        for field in ("skipped", "failed", "partial"):
            with self.subTest(field=field):
                body = {"rawResponse": {**self.OK, "_clusters": {"total": 2, "successful": 1, field: 1}}}
                with self.assertRaises(RuntimeError) as ctx:
                    pl.raw_response(body)
                self.assertIn(field, str(ctx.exception))

    def test_a_partial_day_is_retried_then_split_and_finally_an_error_not_a_low_qps(self):
        def partial(base, key, query):
            return pl.raw_response({"rawResponse": {**self.OK, "is_partial": True}})

        day = datetime(2026, 11, 16, tzinfo=timezone.utc)
        with self.assertRaises(RuntimeError):
            pl._read_span("b", "k", [DEP], day, day + timedelta(days=1), partial, attempts=1, pause=0)


class ComplexityRoundingTests(unittest.TestCase):
    def test_the_band_carries_the_unrounded_p90_so_the_two_bucketings_agree(self):
        from datetime import datetime as dt
        # 250.4 ms is moderate by `complexity_of`. The band used to carry round(250.4) = 250, which the sheet called simple.
        hours = [{"hour": dt(2026, 11, 17, 14, tzinfo=timezone.utc), "search_requests": 3600.0,
                  "peak_minute_search_qps": 2.0, "p90": 250.4, "p99": 300.0}]
        result = pl.summarize(hours, total_hours=24)
        self.assertEqual(result["peak"]["query_complexity"], "moderate")
        self.assertEqual(result["peak"]["typical_p90_latency_ms"], 250)          # the display figure is still rounded

        rows = [{"hour": dt(2026, 11, 17, 14, tzinfo=timezone.utc) + timedelta(days=d), "search_requests": 3600.0,
                 "peak_minute_search_qps": 2.0, "p90": 250.4, "p99": 300.0} for d in range(1)]

        def run(base, key, query):
            cols = [{"name": n} for n in ("hour", "search_requests", "peak_minute_search_qps", "search_latency_p90_ms", "search_latency_p99_ms")]
            return {"columns": cols, "values": [[r["hour"].strftime("%Y-%m-%dT%H:00:00.000Z"), 3600, 2.0, 250.4, 300.0] for r in rows]}

        wl = pl.search_workload("b", "k", [DEP], days=1, now=datetime(2026, 11, 18, 9, tzinfo=timezone.utc), run=run)
        peak = wl["search"]["peak"]
        self.assertAlmostEqual(peak["complexity_ms"], 250.4, places=3)
        self.assertEqual(peak["complexity"], "moderate")

    def test_the_sheet_and_the_library_bucket_the_same_figure(self):
        import search_sheet
        notes: list[str] = []
        self.assertEqual(search_sheet.sheet_complexity({"complexity_ms": 250.4, "complexity": "moderate"}, "Peak", notes), "moderate")
        self.assertEqual(search_sheet.sheet_complexity({"complexity_ms": 500.4, "complexity": "complex"}, "Peak", notes), "complex")
        self.assertEqual(search_sheet.sheet_complexity({"complexity_ms": 249.9, "complexity": "simple"}, "Peak", notes), "simple")
if __name__ == "__main__":
    unittest.main()


class TimeoutAndCacheTests(unittest.TestCase):
    day = datetime(2026, 11, 16, tzinfo=timezone.utc)
    COLS = [{"name": n} for n in ("hour", "search_requests", "peak_minute_search_qps", "search_latency_p90_ms", "search_latency_p99_ms")]

    def ok(self, base, key, query):
        start = query.split('@timestamp >= "')[1][:13]
        return {"columns": self.COLS, "values": [[f"{start}:00:00.000Z", 3600, 1.0, 20.0, 40.0]]}

    def test_a_timeout_halves_the_span_at_once_instead_of_retrying_it(self):
        calls = []

        def slow(base, key, query):
            start, end = query.split('@timestamp >= "')[1][:13], query.split('@timestamp < "')[1][:13]
            calls.append((start, end))
            hours = (datetime.fromisoformat(end + ":00") - datetime.fromisoformat(start + ":00")).total_seconds() / 3600
            if hours > 12:
                raise pl.ProxyTimeout("timed out")
            return self.ok(base, key, query)

        rows = pl._read_span("b", "k", [DEP], self.day, self.day + timedelta(days=1), slow, attempts=3, pause=5.0)
        self.assertEqual(len(calls), 3)   # one 24 h call, then two 12 h calls: no retry of the 24 h span
        self.assertEqual(len(rows), 2)

    def test_a_502_backend_closed_connection_is_a_timeout_but_other_502s_are_not(self):
        import io
        import urllib.error
        from unittest import mock

        def raises(code, body):
            err = urllib.error.HTTPError("https://x", code, "err", {}, io.BytesIO(body))
            opener = mock.Mock()
            opener.open.side_effect = err
            with mock.patch.object(pl.urllib.request, "build_opener", return_value=opener):
                pl.run_esql_sync("https://x", "k", "FROM a")

        closed = b'{"ok":false,"message":"backend closed connection"}\n'
        with self.assertRaises(pl.ProxyTimeout):
            raises(502, closed)
        with self.assertRaises(pl.ProxyTimeout):
            raises(504, b"")
        with self.assertRaises(RuntimeError) as ctx:
            raises(502, b'{"ok":false,"message":"bad gateway"}')
        self.assertNotIsInstance(ctx.exception, pl.ProxyTimeout)

    def test_other_failures_are_still_retried_before_halving(self):
        calls = []

        def flaky(base, key, query):
            calls.append(1)
            if len(calls) < 3:
                raise RuntimeError("proxy logs HTTP 502")
            return self.ok(base, key, query)

        pl._read_span("b", "k", [DEP], self.day, self.day + timedelta(days=1), flaky, attempts=3, pause=0)
        self.assertEqual(len(calls), 3)

    def test_a_rerun_reads_only_the_days_a_failed_run_did_not(self):
        import tempfile
        now = datetime(2026, 11, 18, 9, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            seen = []

            def dies_on_nov17(base, key, query):
                day = query.split('@timestamp >= "')[1][:10]
                seen.append(day)
                if day == "2026-11-17":
                    raise RuntimeError("proxy logs HTTP 502")
                return self.ok(base, key, query)

            with self.assertRaises(RuntimeError) as ctx:
                pl.search_workload("b", "k", [DEP], days=2, now=now, run=dies_on_nov17, cache_dir=tmp)
            self.assertIn("1 of 2 days read", str(ctx.exception))
            seen.clear()
            wl = pl.search_workload("b", "k", [DEP], days=2, now=now, run=self.ok, cache_dir=tmp)
            self.assertEqual(wl["cached_days"], 1)
            fresh = []
            pl.search_workload("b", "k", [DEP], days=2, now=now, cache_dir=tmp, use_cache=False,
                               run=lambda b, k, q: fresh.append(1) or self.ok(b, k, q))
            self.assertEqual(len(fresh), 2)

    def test_a_day_too_recent_or_a_changed_query_is_not_served_from_the_cache(self):
        import tempfile
        now = datetime(2026, 11, 17, 3, tzinfo=timezone.utc)   # Nov 16 ended 3 h ago: inside the settle window
        with tempfile.TemporaryDirectory() as tmp:
            pl.search_workload("b", "k", [DEP], days=1, now=now, run=self.ok, cache_dir=tmp)
            self.assertEqual(list(__import__("pathlib").Path(tmp).glob("*.json")), [])
            late = datetime(2026, 11, 17, 9, tzinfo=timezone.utc)
            pl.search_workload("b", "k", [DEP], days=1, now=late, run=self.ok, cache_dir=tmp)
            other = "b" * 32
            calls = []
            pl.search_workload("b", "k", [other], days=1, now=late, cache_dir=tmp,
                               run=lambda b, k, q: calls.append(1) or self.ok(b, k, q))
            self.assertEqual(len(calls), 1)    # different deployment ids, different key
