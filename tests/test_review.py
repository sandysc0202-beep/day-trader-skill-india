"""scan.py orb --review and the dashboard's REVIEW DAY: a finished day's breakouts and how each ended."""

import contextlib
import datetime
import io
import json
import os
import shutil
import tempfile
import unittest

import test_dashboard as td
from _load import load

scan = load("trader-scanner", "scan")
bt = load("trader-backtest", "backtest")
srv = td.srv
MON = datetime.date(2026, 10, 19)
FRI = datetime.date(2026, 10, 16)
NIFTY = scan.NIFTY


def chart(paths, drop=()):
    """{day: [close, ...75]} -> a FYERS-like chart result. Each bar opens at the last close."""
    t, o, h, l, c = [], [], [], [], []
    for day, closes in sorted(paths.items()):
        prev = closes[0]
        for k, x in enumerate(closes):
            if (day, k) in drop:
                continue
            start = scan.ist_to_utc(scan.slot(day, k))
            t.append(int((start - datetime.datetime(1970, 1, 1)).total_seconds()))
            o.append(prev), h.append(max(prev, x) + 0.1), l.append(min(prev, x) - 0.1), c.append(x)
            prev = x
    return {"meta": {}, "timestamp": t, "indicators": {"quote": [{"open": o, "high": h, "low": l, "close": c,
                                                                    "volume": [1000] * len(t)}]}}


def day_of(after, at=6):
    """A 100 to 101 range, then a breakout close of 101.5 at bar `at`, then `after` to the end."""
    head = [100, 101, 100.5] + [100.6] * (at - 3) + [101.5]
    return head + [after] * (75 - len(head))


class Fy:
    """fyers_api as the scanner uses it."""
    class FyersError(Exception):
        pass

    def __init__(self, results):
        self.results, self.ranges = results, set()

    fyers_only = staticmethod(lambda: False)
    scan_limit = staticmethod(lambda: 1000)
    plan_name = staticmethod(lambda: "prime")
    plain_symbol = staticmethod(lambda s: s.replace("NSE:", "").replace("-EQ", ""))

    def plan(self):
        return {"per_second": 9, "per_minute": 450}

    def quotes(self, syms):
        return {}

    def charts(self, syms, rng, interval, quote_map=None, workers=None, progress=None):
        self.ranges.add(rng)
        return {s: self.results[s] for s in syms if s in self.results}, {}


class Review(unittest.TestCase):
    def setUp(self):
        self.cwd, self.d = os.getcwd(), tempfile.mkdtemp()
        os.chdir(self.d)
        os.mkdir("trader")
        self.fy = Fy({
            "WIN": chart({FRI: [100.0] * 75, MON: day_of(110)}),
            "LOSE": chart({FRI: [100.0] * 75, MON: day_of(95)}),
            "FLAT": chart({FRI: [100.0] * 75, MON: day_of(101.7)}),
            "NONE": chart({FRI: [100.0] * 75, MON: [100, 101, 100.5] + [100.2] * 72}),
            "LATE": chart({FRI: [100.0] * 75, MON: day_of(103, at=70)}),
            "HALT": chart({FRI: [100.0] * 75, MON: day_of(110)}, drop={(MON, k) for k in range(20, 75)}),
            "GAP": chart({FRI: [100.0] * 75, MON: day_of(101.7)}, drop={(MON, 40)}),
            NIFTY: chart({FRI: [200.0] * 75, MON: [200.0] * 6 + [202.0] + [150.0] * 68})})
        self.real = scan.fyers_bridge
        scan.fyers_bridge = lambda: self.fy

    def tearDown(self):
        scan.fyers_bridge = self.real
        os.chdir(self.cwd)
        shutil.rmtree(self.d)

    def run_it(self, *args, now="2026-10-19 18:00"):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            scan.main(["orb", "--symbols", "WIN,LOSE,FLAT,NONE,LATE,HALT,GAP", "--now", now, "--json", "--quiet"]
                      + list(args))
        return (json.loads(out.getvalue()) if out.getvalue() else None), err.getvalue()

    def test_every_breakout_and_its_end(self):
        doc, err = self.run_it("--review")
        got = {h["symbol"]: h for h in doc["hits"]}
        self.assertEqual(sorted(got), ["FLAT", "GAP", "HALT", "LOSE", "WIN"], err)
        self.assertEqual({s: h["result"]["outcome"] for s, h in got.items()},
                         {"WIN": "target", "LOSE": "stop", "FLAT": "flat", "GAP": "flat", "HALT": "target"})
        self.assertEqual((doc["mode"], doc["day"], doc["late"]), ("orb-review", "2026-10-19", 1))
        self.assertEqual(got["WIN"]["at"], "9:50 AM")
        self.assertGreater(got["WIN"]["result"]["r_net"], 1)
        self.assertLess(got["LOSE"]["result"]["r_net"], -1)
        a = doc["summary"]["all"]
        self.assertEqual((a["trades"], a["target"], a["stop"], a["flat"]), (5, 2, 1, 2))
        self.assertEqual(sum(h["result"]["taken"] for h in doc["hits"]), doc["summary"]["limits"]["trades"])
        self.assertTrue(os.path.exists("trader/review-2026-10-19.json"))
        self.assertFalse(os.path.exists("trader/watchlist.json"))           # never the live list

    def test_the_score_uses_the_nifty_at_the_breakout_not_the_close(self):
        doc, _ = self.run_it("--review")
        self.assertIn("Nifty +1.0%", doc["hits"][0]["reason"])              # it closed 25% down

    def test_the_backtest_gives_the_same_trade(self):
        doc, _ = self.run_it("--review")
        r = self.fy.results["LOSE"]
        q = r["indicators"]["quote"][0]
        bars = bt.sessions(zip(r["timestamp"], q["open"], q["high"], q["low"], q["close"], q["volume"]))[MON]
        t = bt.simulate_day("LOSE", MON, bars, bt.load_config("none.json"), {
            "or_minutes": 15, "stop": "or-mid", "target_r": 2.0, "slippage": 0.0002, "min_volume_x": None,
            "prime": False, "trail": False})
        mine = [h for h in doc["hits"] if h["symbol"] == "LOSE"][0]["result"]
        self.assertEqual({k: mine[k] for k in ("entry", "exit", "net", "r_net")},
                         {k: t[k] for k in ("entry", "exit", "net", "r_net")})

    def test_bars_that_end_early_are_not_called_a_result(self):
        self.fy.results["HALT"] = chart({MON: day_of(101.7)}, drop={(MON, k) for k in range(20, 75)})
        doc, _ = self.run_it("--review")
        r = [h for h in doc["hits"] if h["symbol"] == "HALT"][0]["result"]
        self.assertEqual((r["outcome"], r["why"]), (None, "its bars end at 10:55"))
        self.assertEqual((doc["summary"]["all"]["trades"], doc["summary"]["unfinished"]), (4, 1))

    def test_which_day(self):
        doc, _ = self.run_it("--review", now="2026-10-19 11:00")            # mid-session: Friday is the last finished
        self.assertEqual(doc["day"], "2026-10-16")
        doc, _ = self.run_it("--review", "--date", "2026-10-19", now="2026-10-21 08:00")
        self.assertEqual((doc["day"], len(doc["hits"])), ("2026-10-19", 5))
        self.assertIn("6d", self.fy.ranges)                                 # Tue was a holiday: one session back
        for args, now, why in ((("--review", "--date", "2026-10-19"), "2026-10-19 11:00", "has not closed yet"),
                               (("--review", "--date", "2026-10-18"), "2026-10-19 18:00", "weekend"),
                               (("--review", "--date", "2026-08-03"), "2026-10-19 18:00", "30 days"),
                               (("--date", "2026-10-19"), "2026-10-19 18:00", "goes with --review")):
            doc, err = self.run_it(*args, now=now)
            self.assertIsNone(doc)
            self.assertIn(why, err)

    def test_no_averages_when_most_days_are_cut_short(self):
        for s in ("FLAT", "GAP", "HALT"):
            self.fy.results[s] = chart({MON: day_of(101.7)}, drop={(MON, k) for k in range(20, 75)})
        doc, _ = self.run_it("--review")
        self.assertIn("ends early for 3 of 5", doc["summary"]["note"])
        self.assertNotIn("all", doc["summary"])

    def test_a_live_scan_is_as_before(self):
        real = scan.parse_now
        scan.parse_now = lambda text: real(text or "2026-10-19 10:00")      # the scan also asks for today's date
        try:
            doc, err = self.run_it(now="2026-10-19 10:00")
        finally:
            scan.parse_now = real
        self.assertTrue(doc, err)
        self.assertEqual(sorted(h["symbol"] for h in doc["hits"]), ["FLAT", "GAP", "HALT", "LOSE", "WIN"])
        self.assertNotIn("result", doc["hits"][0])
        self.assertTrue(os.path.exists("trader/watchlist.json"))


class DashboardReview(unittest.TestCase):
    def setUp(self):
        self.cwd, self.d = os.getcwd(), tempfile.mkdtemp()
        self.app = srv.App(os.path.join(self.d, "live"), False, 8765)
        self.ran = []
        self.app._scan_args = lambda scope, say: ["orb", "--json", "--watchlist", "x"]
        self.app.run_streaming = lambda tool, args, say, timeout=0: self.ran.append(args) or {
            "data": {"hits": []}, "code": 0, "text": "", "error": ""}

    def tearDown(self):
        os.chdir(self.cwd)
        shutil.rmtree(self.d)

    def at(self, text):
        t = datetime.datetime.strptime(text, "%Y-%m-%d %H:%M")
        self.app.clock.ist = lambda: t
        self.app.clock.utc = lambda: t - srv.IST

    def test_scan_after_the_close_is_a_review(self):
        for now, day in (("2026-12-28 22:21", "2026-12-28"), ("2026-12-26 11:00", "2026-12-24")):   # Sat after Christmas
            self.at(now)
            self.app.scan("nifty500")
            self.assertEqual(self.ran[-1][-3:], ["--review", "--date", day])
        self.at("2026-12-28 10:00")
        self.app.scan("nifty500")
        self.assertNotIn("--review", self.ran[-1])

    def test_only_a_finished_recent_day(self):
        self.at("2026-12-28 11:00")
        self.assertEqual(self.app.review_days()[0], "2026-12-24")
        self.app.scan("nifty500", review="2026-12-23")
        self.assertEqual(self.ran[-1][-1], "2026-12-23")
        for bad in ("2026-12-28", "2020-01-01", "--out"):
            with self.assertRaises(srv.ToolError):
                self.app.scan("nifty500", review=bad)


if __name__ == "__main__":
    unittest.main()
