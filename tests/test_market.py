"""The dashboard's Market Now panel: sectors, breadth, pace and the Nifty options line."""

import datetime
import json
import os
import time
import unittest

import test_dashboard as td
from _load import FIX

srv = td.srv
market = srv.market_mod
SECT = {"AAA": ("A Ltd", "Banks"), "BBB": ("B Ltd", "Banks"), "CCC": ("C Ltd", "Metals"), "DDD": ("D Ltd", "Metals")}


def q(price, opened=100.0, prev=100.0):
    return {"price": price, "open": opened, "prev_close": prev}


class Arithmetic(unittest.TestCase):
    def test_sectors_breadth_and_both_measures(self):
        d = market.summary({"AAA": q(102), "BBB": q(99, prev=98), "CCC": q(100), "ZZZ": q(50)}, SECT)
        banks, metals = d["sectors"]
        self.assertEqual((banks["name"], banks["open"]), ("Banks", {"up": 1, "down": 1, "flat": 0, "avg": 0.5}))
        self.assertEqual(banks["day"]["up"], 2)                              # up from yesterday, down from the open
        self.assertEqual(metals["open"], {"up": 0, "down": 0, "flat": 1, "avg": 0.0})
        self.assertEqual((d["breadth"]["total"], d["breadth"]["of"]), (3, 4))      # no quote for DDD: not counted

    def test_no_opening_price_is_said_not_guessed(self):
        d = market.summary({"AAA": q(102, opened=None)}, SECT)
        self.assertFalse(d["has_open"])
        self.assertIsNone(d["sectors"][0]["open"]["avg"])
        self.assertEqual(d["sectors"][0]["day"]["avg"], 2.0)

    def test_pace_is_about_five_minutes(self):
        samples = [(0, {"AAA": 1}), (400, {"AAA": 2}), (690, {"AAA": 3}), (990, {"AAA": 4})]
        self.assertEqual(market.pace_from(samples, 1000), {"AAA": 3})
        self.assertEqual(market.pace_from(samples[-1:], 1000), {})
        d = market.summary({"AAA": q(101), "BBB": q(99), "CCC": q(103)}, SECT, {"AAA": 100, "BBB": 100, "CCC": 100})
        self.assertEqual((d["rising"], d["falling"]), (["CCC", "AAA"], ["BBB"]))

    def test_nses_list_gives_the_sectors(self):
        with open(os.path.join(FIX, "trader-scanner", "nse", "ind_nifty500list.csv")) as fh:
            secs = market.sectors_from(srv.scan_mod.parse_index_list(fh.read()))
        self.assertEqual(secs["INFY"], ("Infosys Ltd.", "Information Technology"))

    def test_the_demo_groups_are_real_demo_stocks_once_each(self):
        syms = [s for v in market.DEMO_SECTORS.values() for s in v.split()]
        self.assertEqual(len(syms), len(set(syms)))


class Demo(td.DemoDashboard):
    def test_the_panel_fills_in_the_demo(self):
        self.app.clock.set("10:05", playing=False)
        self.app.market_doc = None
        code, d = self.call("GET", "/api/market")
        self.assertEqual((code, d["source"], d["oi"]), (200, "demo", None))
        self.assertGreater(d["breadth"]["total"], 200)
        self.assertEqual(len(d["sectors"]), len(market.DEMO_SECTORS))
        self.assertTrue(d["has_open"] and d["rising"] and d["falling"])


class Live(td.LiveFyers):
    """The panel over the fake FYERS. (The parent's own tests run in test_dashboard.)"""

    def setUp(self):
        td.LiveFyers.setUp(self)
        with open(os.path.join(FIX, "trader-scanner", "nse", "ind_nifty500list.csv")) as fh:
            text = fh.read()
        self.downloads = []
        self.app.fetch_text = lambda url: self.downloads.append(url) or text
        self.oi = {"call_oi": 200, "put_oi": 150, "pcr": 0.75, "call_chg": 10, "put_chg": 30, "strikes": 10}
        self.real = (srv.fyers.quotes, srv.fyers.option_oi)
        self.asked = []
        srv.fyers.quotes = lambda syms: self.asked.append(syms) or {
            s: dict(q(101), time=int(time.time())) for s in syms}
        srv.fyers.option_oi = lambda: self.oi

    def tearDown(self):
        srv.fyers.quotes, srv.fyers.option_oi = self.real
        td.LiveFyers.tearDown(self)

    def at(self, hhmm, day=datetime.date(2026, 12, 28)):
        self.app.clock.ist = lambda: datetime.datetime.combine(day, datetime.time(*map(int, hhmm.split(":"))))

    def test_one_refresh_serves_every_reader(self):
        d = self.app.market()
        self.assertEqual((d["source"], d["breadth"]["open"]["up"], d["oi"]["pcr"]), ("fyers", d["breadth"]["of"], 0.75))
        self.app.market()
        self.assertEqual((len(self.asked), len(self.downloads)), (1, 1))
        self.assertIn("INFY", self.asked[0])

    def test_standard_plan_leaves_the_calls_to_a_running_scan(self):
        self.app.market()
        self.app.market_doc["_at"] = 0
        self.app.scan_job = {"running": True}
        self.app.market()
        self.assertEqual(len(self.asked), 1)

    def test_nse_down_uses_last_weeks_list_and_says_so(self):
        self.app.market()
        path = os.path.join("trader", "nifty500-sectors.csv")
        os.utime(path, (1, 1))

        def down(url):
            raise OSError("reset")
        self.app.fetch_text = down
        self.app._sectors["at"] = 0
        self.app.market_doc = None
        d = self.app.market()
        self.assertTrue(d["sectors"])
        self.assertIn("did not download", d["note"])
        os.remove(path)
        self.app._sectors = {"at": 0, "rows": {}, "note": None}
        self.app.market_doc = None
        self.assertIn("did not download", self.app.market()["error"])

    def test_options_down_keeps_the_rest(self):
        def down():
            raise srv.fyers.FyersError("FYERS: no")
        srv.fyers.option_oi = down
        d = self.app.market()
        self.assertIsNone(d["oi"])
        self.assertTrue(d["sectors"])

    def test_log_is_one_line_in_five_minutes_of_a_live_session(self):
        path = os.path.join("trader", "market-log.jsonl")
        today = (srv.utcnow() + srv.IST).date()
        for hhmm, day in (("08:00", today), ("10:01", today), ("10:03", today), ("10:06", today),
                          ("11:00", today + datetime.timedelta(days=3))):      # old prices: a holiday
            self.at(hhmm, day)
            self.app.market_doc = None
            self.app.market()
        with open(path) as fh:
            self.assertEqual([json.loads(x)["at"][11:] for x in fh], ["10:01", "10:06"])

    def test_the_option_chain_is_added_up(self):
        doc = {"s": "ok", "data": {"callOi": 1000, "putOi": 800, "optionsChain": [
            {"option_type": "", "strike_price": -1}, {"option_type": "CE", "oich": 50}, {"option_type": "PE", "oich": -20},
            {"option_type": "PE", "oich": 90}, {"option_type": "CE"}]}}
        real, urls = srv.fyers.request, []
        srv.fyers.request = lambda m, url, **kw: urls.append((m, url)) or doc
        try:
            r = self.real[1]()
        finally:
            srv.fyers.request = real
        self.assertEqual((r["call_chg"], r["put_chg"], r["pcr"]), (50, 70, 0.8))
        self.assertIn("/options-chain-v3?symbol=NSE%3ANIFTY50-INDEX&strikecount=10", urls[0][1])


for _cls, _parent in ((Live, td.LiveFyers), (Demo, td.DemoDashboard)):
    for _name in [n for n in dir(_parent) if n.startswith("test_")]:
        setattr(_cls, _name, None)                       # the parents' own tests run in test_dashboard
del _cls, _parent                                        # or unittest would run those classes too


if __name__ == "__main__":
    unittest.main()
