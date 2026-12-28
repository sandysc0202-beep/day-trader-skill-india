"""dashboard/server.py: the demo replay end to end, over real HTTP on 127.0.0.1."""

import http.client
import json
import os
import shutil
import tempfile
import threading
import unittest

from _load import load, FIX

srv = load("dashboard", "server")


class DemoDashboard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cwd = os.getcwd()
        cls.d = tempfile.mkdtemp()
        cls.app = srv.App(os.path.join(cls.d, "demo"), True, 0)
        srv.Handler.app = cls.app
        cls.httpd = srv.Server(("127.0.0.1", 0), srv.Handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        os.chdir(cls.cwd)
        shutil.rmtree(cls.d)

    def call(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=300)
        h = {"Host": "127.0.0.1:%d" % self.port, "Content-Type": "application/json"}
        h.update(headers or {})
        c.request(method, path, json.dumps(body) if body is not None else None, h)
        r = c.getresponse()
        data = r.read()
        c.close()
        try:
            return r.status, json.loads(data)
        except ValueError:
            return r.status, data

    def post(self, path, body=None):
        return self.call("POST", path, body or {})

    def test_1_page_and_status(self):
        code, page = self.call("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn(b"NSE<b>//</b>DAYTRADER", page)
        self.assertIn(b"const ranked = rankedHits();", page)          # scanner hits shown best score first
        self.assertIn(b"SCORE CHECK", page)                             # and the check in the backtest window
        self.assertIn(b"function newsModal()", page)                    # the Pulse-style NEWS view
        self.assertIn(b'id="btnFlatby"', page)                          # the demo can jump past flat-by
        self.assertIn(b"exitLabel(t.reason)", page)                     # "flat 15:00" in the journal
        self.assertIn(b"Net after charges", page)                       # P&L after FYERS' charges
        self.assertIn(b'aria-controls="symSuggest"', page)              # suggestions under the Favourites box
        self.assertIn(b'$("btSyms").value = S.symbol || ""', page)      # BACKTEST starts on the stock on the chart
        self.assertIn(b'id="btWhich"', page)                            # and says which stocks it will test
        code, st = self.call("GET", "/api/status")
        self.assertEqual((st["mode"], st["source"], st["now_ist"]), ("demo", "demo", "2026-10-19 09:50:00"))
        self.assertTrue(st["session"]["open"])
        self.assertEqual(st["config"]["flat_by"], "15:00")

    def test_12_paper_trades_close_themselves_at_flat_by(self):
        self.post("/api/demo/reset")
        self.post("/api/clock", {"time": "10:10"})
        self.post("/api/scan", {"wait": True})
        self.post("/api/entry", {"symbol": "TSLA"})
        self.post("/api/plan")
        self.post("/api/size")
        self.post("/api/risk")
        self.post("/api/approve", {"index": 1, "reply": "yes"})
        code, x = self.post("/api/execute", {"index": 1})
        self.assertTrue(x["ok"], x)
        self.post("/api/clock", {"time": "14:58"})
        self.assertEqual(self.app.flat_once(), [])                  # not yet
        _, book = self.call("GET", "/api/book")
        self.assertEqual(book["positions"][0]["shares"], 85)
        self.post("/api/clock", {"time": "15:05"})
        deadline = srv.time.time() + 5                              # the background loop does it on its own
        while srv.time.time() < deadline:
            _, book = self.call("GET", "/api/book")
            if not book["positions"]:
                break
            srv.time.sleep(0.2)
        self.assertEqual(book["positions"], [])
        t = book["journal"][-1]
        _, c = self.call("GET", "/api/chart?symbol=TSLA")
        self.assertEqual((t["symbol"], t["qty"], t["reason"]), ("TSLA", 85, "flat"))
        self.assertEqual(t["exit"], round(c["price"], 2))            # no 15:00 candle in the demo: the last price
        self.assertTrue(any(r["status"] == "flat-exit" for r in book["log"]))
        self.assertEqual(book["limits"]["at_risk"], 0)
        self.post("/api/clock", {"time": "09:50"})

    def test_13_one_writer_at_a_time_for_the_books(self):
        import threading
        done = []
        with self.app.book_lock:                                    # a ticket tool is writing the fill log
            t = threading.Thread(target=lambda: done.append(self.app.flat_once()))
            t.start()
            t.join(0.4)
            self.assertEqual(done, [])                              # the flat-by check waits its turn
        t.join(5)
        self.assertEqual(len(done), 1)
        before = dict(os.environ)
        self.app.yahoo_quotes([])                                   # the Yahoo backup changes nothing global
        self.assertEqual(dict(os.environ), before)

    def test_14_symbol_search_in_the_demo(self):
        code, r = self.call("GET", "/api/symbols?q=tsl")
        self.assertEqual(code, 200)
        self.assertEqual(r["matches"][0], {"symbol": "TSLA", "name": ""})
        self.assertEqual(r["source"], "the demo's replay symbols")
        self.assertEqual(r["count"], 233)                       # every replay symbol with a chart
        code, r = self.call("GET", "/api/symbols?q=" + srv.urllib.parse.quote("AA"))
        self.assertEqual([m["symbol"] for m in r["matches"]][:2], ["AAL", "AAPL"])
        code, before = self.call("GET", "/api/status")
        code, bad = self.post("/api/favorites", {"symbols": before["favorites"] + ["TSLAA"]})
        self.assertEqual(code, 400)
        self.assertEqual(bad["error"], "TSLAA is not an NSE symbol: did you mean TSLA?")
        code, ok = self.post("/api/favorites", {"symbols": before["favorites"] + ["KO"]})
        self.assertEqual((code, ok["favorites"][-1]), (200, "KO"))
        self.post("/api/favorites", {"symbols": before["favorites"]})

    def test_15_a_favourites_scan_in_the_demo_scans_only_favourites(self):
        self.post("/api/clock", {"time": "10:10"})
        _, before = self.call("GET", "/api/status")
        try:
            self.post("/api/favorites", {"symbols": ["TSLA", "AAPL", "KO"]})
            code, r = self.post("/api/scan", {"scope": "favorites", "wait": True})
            self.assertEqual((code, r["universe"]), (200, 3))
            self.assertEqual(sorted(h["symbol"] for h in r["hits"]), ["AAPL", "TSLA"])     # KO did not break out
            _, r = self.post("/api/scan", {"scope": "market", "wait": True})
            self.assertGreater(r["universe"], 200)                  # the market scan still reads them all
            self.post("/api/favorites", {"symbols": []})
            code, r = self.post("/api/scan", {"scope": "favorites", "wait": True})
            self.assertEqual(code, 400)
            self.assertIn("add symbols to your favourites first", r["error"])
        finally:
            self.post("/api/favorites", {"symbols": before["favorites"]})
            self.post("/api/clock", {"time": "09:50"})

    def test_10_a_browser_hanging_up_prints_nothing(self):
        import io
        import contextlib
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            for e in (ConnectionResetError(54, "Connection reset by peer"), BrokenPipeError(32, "Broken pipe")):
                try:
                    raise e
                except OSError:
                    self.httpd.handle_error(None, ("127.0.0.1", 1))
        self.assertEqual(err.getvalue(), "")                # a refresh or a closed tab: quiet
        with contextlib.redirect_stderr(err):
            try:
                raise ValueError("a real bug")
            except ValueError:
                self.httpd.handle_error(None, ("127.0.0.1", 1))
        self.assertIn("a real bug", err.getvalue())         # anything else still shows

    def test_11_news_grouped_into_stories(self):
        code, n = self.call("GET", "/api/news")
        self.assertEqual(code, 200)
        self.assertEqual(sum(1 + len(s["related"]) + s["more"] for s in n["stories"]), len(n["items"]))
        self.assertLess(len(n["stories"]), len(n["items"]))             # some outlets told the same story
        self.assertTrue(all(c >= 2 for _, c in n["trending"]))
        self.assertEqual(n["now"], srv.DEMO["news_now"])                # "2 hours ago" from the news clock

    def test_2_only_this_computer(self):
        code, _ = self.call("GET", "/api/status", headers={"Host": "evil.example"})
        self.assertEqual(code, 403)
        code, _ = self.call("POST", "/api/favorites", {"symbols": ["X"]}, headers={"Origin": "https://evil.example"})
        self.assertEqual(code, 403)

    def test_3_the_chart_stops_at_the_replay_clock(self):
        self.post("/api/clock", {"time": "09:50"})
        code, c = self.call("GET", "/api/chart?symbol=TSLA")
        self.assertEqual(code, 200)
        self.assertEqual(srv.datetime.datetime.fromtimestamp(c["bars"][-1]["t"], srv.datetime.timezone.utc).strftime("%H:%M"), "04:15")
        self.assertEqual(len(c["bars"]), 7)        # 9:15 to 9:45 closed; the forming bar is not drawn yet
        self.post("/api/clock", {"time": "11:30"})
        _, st = self.call("GET", "/api/status")
        self.assertEqual(st["now_ist"], "2026-10-19 11:30:00")      # past the saved data, to see flat-by
        _, c = self.call("GET", "/api/chart?symbol=TSLA")
        self.assertLessEqual(srv.datetime.datetime.fromtimestamp(c["bars"][-1]["t"], srv.datetime.timezone.utc)
                             .strftime("%H:%M"), "05:15")               # the candles still end at 10:45
        self.post("/api/clock", {"time": "16:10"})
        _, st = self.call("GET", "/api/status")
        self.assertEqual(st["now_ist"], "2026-10-19 15:30:00")      # no later than the close
        self.post("/api/clock", {"time": "10:44", "playing": True, "speed": 600})
        srv.time.sleep(0.3)
        _, st = self.call("GET", "/api/status")
        self.assertEqual(st["now_ist"], "2026-10-19 10:45:00")      # play still stops where the data ends
        self.post("/api/clock", {"time": "09:50", "playing": False, "speed": 10})

    def test_4_a_paper_trade_end_to_end(self):
        self.post("/api/demo/reset")
        self.post("/api/clock", {"time": "10:10"})
        code, scan = self.post("/api/scan", {"wait": True})
        self.assertEqual(code, 200)
        self.assertIn("TSLA", [h["symbol"] for h in scan["hits"]])
        for h in scan["hits"]:                              # every hit is ranked, with its reason
            self.assertTrue(0 <= h["score"] <= 100)
            self.assertIn("past the range", h["reason"])
        code, e = self.post("/api/entry", {"symbol": "TSLA"})
        self.assertEqual(e["status"], "triggered")
        code, p = self.post("/api/plan")
        self.assertEqual((p["entry"], p["stop"], p["flat_by"]), (364.18, 358.3, "15:00"))
        code, tm = self.post("/api/timemachine")
        self.assertEqual(tm["mc"]["replays"], 10000)
        code, sz = self.post("/api/size")
        self.assertEqual((sz["sizing"]["qty"], sz["sizing"]["bound_by"]), (85, "max loss"))
        code, r = self.post("/api/risk")
        self.assertEqual(r["risk"]["results"][0]["verdict"], "PASS")
        self.assertTrue(r["tickets"][0]["ready"])

        code, a = self.post("/api/approve", {"index": 1, "reply": "sure"})
        self.assertFalse(a["ok"])                                   # only an explicit yes counts
        code, x = self.post("/api/execute", {"index": 1})
        self.assertFalse(x["ok"])                                   # no yes, no fill
        code, a = self.post("/api/approve", {"index": 1, "reply": "yes"})
        self.assertTrue(a["ok"], a)
        code, x = self.post("/api/execute", {"index": 1})
        self.assertTrue(x["ok"] and x["paper"], x)
        code, book = self.call("GET", "/api/book")
        self.assertEqual(book["positions"][0]["shares"], 85)
        self.assertEqual(book["limits"]["at_risk"], 499.8)
        pos = book["positions"][0]                                  # open: what closing now would cost
        self.assertGreater(pos["charges_est"], 0)
        self.assertAlmostEqual(book["day_pnl"], pos["pnl"] - pos["charges_est"], places=2)

        self.post("/api/clock", {"time": "10:40"})
        code, f = self.post("/api/flatten", {"symbol": "TSLA"})
        self.assertEqual(f["risk"]["results"][0]["kind"], "exit")
        self.post("/api/approve", {"index": 1, "reply": "yes"})
        code, x = self.post("/api/execute", {"index": 1})
        self.assertTrue(x["ok"], x)
        code, book = self.call("GET", "/api/book")
        self.assertEqual(book["positions"], [])
        self.assertEqual(book["stats"]["trades"], 1)
        self.assertEqual(book["journal"][0]["qty"], 85)
        self.assertEqual(book["limits"]["at_risk"], 0)
        self.assertAlmostEqual(book["day_pnl"], book["journal"][0]["pnl"], places=2)
        t = book["journal"][0]                                      # the day P&L is after charges
        self.assertEqual(t["charges"], srv.bt_mod.charges(85 * t["entry"], 85 * t["exit"])["total"])
        self.assertAlmostEqual(t["pnl"], t["gross"] - t["charges"], places=2)
        self.assertAlmostEqual(book["day_pnl_gross"] - book["charges_today"], book["day_pnl"], places=2)
        self.assertEqual(book["stats"]["charges"], t["charges"])
        self.assertAlmostEqual(book["cash_after_charges"], book["cash"] - t["charges"], places=2)
        self.assertEqual(book["limits"]["loss_today"], round(max(0.0, -t["pnl"]), 2))

    def test_5_news_results_and_favourites(self):
        code, n = self.call("GET", "/api/news")
        self.assertTrue(n["items"])
        code, r = self.call("GET", "/api/analyst?symbol=DEMO")
        self.assertEqual(r["result"]["rows"][0]["fiscal"], "Q2 FY27")
        code, f = self.post("/api/favorites", {"symbols": ["tsla", "AAPL", "TSLA"]})
        self.assertEqual(f["favorites"], ["TSLA", "AAPL"])
        code, q = self.call("GET", "/api/quotes?symbols=TSLA,AAPL")
        self.assertEqual(set(q), {"TSLA", "AAPL"})

    def test_6_a_live_order_needs_the_symbol_typed(self):
        cfg = os.path.join("trader", "config.json")
        with open(cfg) as fh:
            c = json.load(fh)
        try:
            self.post("/api/demo/reset")
            self.post("/api/clock", {"time": "10:10"})
            for p, b in (("/api/entry", {"symbol": "TSLA"}), ("/api/plan", {}), ("/api/size", {}), ("/api/risk", {})):
                self.post(p, b)
            with open(cfg, "w") as fh:
                json.dump(dict(c, paper=False), fh)
            self.post("/api/risk")
            self.post("/api/approve", {"index": 1, "reply": "yes"})
            code, x = self.post("/api/execute", {"index": 1, "confirm": "AAPL"})
            self.assertEqual(code, 400)
            self.assertIn("type the symbol (TSLA)", x["error"])
        finally:
            with open(cfg, "w") as fh:
                json.dump(c, fh)


if __name__ == "__main__":
    unittest.main()

    def test_8_scan_in_the_background_with_progress(self):
        import time
        self.post("/api/clock", {"time": "10:00"})
        code, r = self.post("/api/scan", {"scope": "market"})
        self.assertEqual((code, r["running"]), (200, True))
        for _ in range(300):
            code, st = self.call("GET", "/api/scan/status")
            if not st["running"]:
                break
            time.sleep(0.1)
        self.assertIsNone(st["error"])
        self.assertIn("TSLA", [h["symbol"] for h in st["result"]["hits"]])
        self.assertIsNotNone(st["seconds"])

    def test_9_trailing_stop_switch_and_positions(self):
        self.post("/api/demo/reset")
        code, st = self.post("/api/settings", {"trailing_stop": True})
        self.assertTrue(st["config"]["trailing_stop"])
        self.post("/api/clock", {"time": "10:10"})
        for p, body in (("/api/entry", {"symbol": "TSLA"}), ("/api/plan", {}), ("/api/size", {}), ("/api/risk", {})):
            self.post(p, body)
        self.post("/api/approve", {"index": 1, "reply": "yes"})
        self.post("/api/execute", {"index": 1})
        self.post("/api/clock", {"time": "10:40"})
        doc = self.app.trail_once()
        self.assertIn("TSLA", doc)
        self.assertGreaterEqual(doc["TSLA"]["stop"], doc["TSLA"]["initial_stop"])
        code, book = self.call("GET", "/api/book")
        pos = [p for p in book["positions"] if p["symbol"] == "TSLA"]
        if pos:                                                     # still open: its trailing stop is shown
            self.assertEqual(pos[0]["trail"]["stop"], doc["TSLA"]["stop"])
        code, st = self.post("/api/settings", {"trailing_stop": False})
        self.assertFalse(st["config"]["trailing_stop"])
        self.assertEqual(self.app.trail_once(), {})

    def test_7_backtest(self):
        code, t = self.post("/api/backtest", {"target": "2R", "trail": True})
        self.assertTrue(t["params"]["trail"])
        self.assertIn("trail", t["summary"]["outcomes"])
        code, r = self.post("/api/backtest", {"target": "2R"})
        self.assertEqual(code, 200)
        self.assertEqual((r["summary"]["trades"], r["summary"]["worst_losing_streak"]), (33, 7))
        self.assertIn("verdict", r["summary"]["score_check"])
        self.assertEqual(r["symbols"], ["TSLA"])                         # named in the result header
        code, again = self.call("GET", "/api/backtest")
        self.assertEqual(again["summary"]["net"], r["summary"]["net"])


class SymbolSearch(unittest.TestCase):
    """The Favourites box: suggestions as you type, and only real NSE symbols get in."""

    ROWS = [("DEEPAKNTR", "Deepak Nitrite Limited"), ("DEEPAKFERT", "Deepak Fertilisers And Petrochemicals Corporation Limited"),
            ("TCS", "Tata Consultancy Services Limited"), ("TATAMOTORS", "Tata Motors Limited"),
            ("TATASTEEL", "Tata Steel Limited"), ("TATAPOWER", "The Tata Power Company Limited"),
            ("TATA", "Example Tata Limited"), ("M&M", "Mahindra & Mahindra Limited"),
            ("SBIN", "State Bank of India"), ("SBICARD", "SBI Cards and Payment Services Limited"),
            ("AARTIIND", "Aarti Industries Limited"), ("HDFCBANK", "HDFC Bank Limited")]

    def syms(self, q, limit=10):
        return [s for s, _ in srv.search_symbols(self.ROWS, q, limit)]

    def test_a_company_name_finds_its_symbols(self):
        self.assertEqual(self.syms("deepak"), ["DEEPAKNTR", "DEEPAKFERT"])
        self.assertEqual(self.syms("nitrite"), ["DEEPAKNTR"])              # any word of the name
        self.assertEqual(self.syms("state bank"), ["SBIN"])

    def test_exact_symbol_then_starts_with_then_names(self):
        self.assertEqual(self.syms("tata"), ["TATA", "TATAPOWER", "TATASTEEL", "TATAMOTORS", "TCS"])
        self.assertEqual(self.syms("TCS")[0], "TCS")
        self.assertEqual(self.syms("sbi"), ["SBIN", "SBICARD"])
        self.assertEqual(self.syms("m&m"), ["M&M"])
        self.assertEqual(self.syms("  hdfc   bank "), ["HDFCBANK"])

    def test_at_most_ten_and_nothing_for_nothing(self):
        many = [("SYM%02d" % i, "") for i in range(30)]
        self.assertEqual(len(srv.search_symbols(many, "sym")), 10)
        self.assertEqual(srv.search_symbols(self.ROWS, ""), [])
        self.assertEqual(srv.search_symbols(self.ROWS, "zzzz"), [])

    def test_the_universe_file_is_read_as_the_scanner_writes_it(self):
        d = tempfile.mkdtemp()
        try:
            p = os.path.join(d, "u.txt")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write("DEEPAKNTR|Deepak  Nitrite Limited\n\nm&m|Mahindra & Mahindra Limited\n# a note\n")
            self.assertEqual(srv.read_universe(p), [("DEEPAKNTR", "Deepak Nitrite Limited"),
                                                    ("M&M", "Mahindra & Mahindra Limited")])
        finally:
            shutil.rmtree(d)


class SymbolSearchLive(unittest.TestCase):
    """Live: NSE's list from trader/universe.txt, downloaded once when it is missing."""

    def setUp(self):
        self.cwd = os.getcwd()
        self.d = tempfile.mkdtemp()
        self.app = srv.App(os.path.join(self.d, "live"), False, 8765)
        self.runs = []
        real = self.app.run

        def run(tool, args, **kw):                             # NSE's list from the fixture, not nseindia.com
            self.runs.append(args)
            if tool == "scan" and args[0] == "universe":
                args = args + ["--offline", os.path.join(FIX, "trader-scanner", "nse")]
            return real(tool, args, **kw)
        self.app.run = run

    def tearDown(self):
        os.chdir(self.cwd)
        shutil.rmtree(self.d)

    def test_the_list_is_downloaded_once_and_searched(self):
        r = self.app.symbols("tata")
        self.assertEqual([m["symbol"] for m in r["matches"]], ["TATAMOTORS", "TCS"])
        self.assertEqual(r["matches"][0]["name"], "Tata Motors Limited")
        self.assertTrue(r["complete"])
        self.assertTrue(os.path.exists(os.path.join("trader", "universe.txt")))
        self.app.symbols("infy")
        self.assertEqual(len(self.runs), 1)                    # cached: one download only
        self.assertNotIn("SMESTOCK", [m["symbol"] for m in self.app.symbols("sme")["matches"]])   # EQ only

    def test_a_typo_is_refused_with_a_suggestion(self):
        self.assertEqual(self.app.favorites_set(["RELIANCE"])["favorites"], ["RELIANCE"])
        with self.assertRaises(srv.ToolError) as e:
            self.app.favorites_set(["RELIANCE", "RELIANSE"])
        self.assertIn("RELIANSE is not an NSE symbol", str(e.exception))
        self.assertIn("did you mean RELIANCE", str(e.exception))
        self.assertEqual(self.app.favorites(), ["RELIANCE"])     # nothing saved
        self.assertEqual(self.app.favorites_set(["RELIANCE", "m&m"])["favorites"], ["RELIANCE", "M&M"])

    def test_an_old_favourite_not_on_the_list_can_still_be_removed(self):
        with open(os.path.join("trader", "favorites.txt"), "w") as fh:
            fh.write("OLDNAME\nINFY\n")
        self.assertEqual(self.app.favorites_set(["OLDNAME", "INFY", "TCS"])["favorites"],
                         ["OLDNAME", "INFY", "TCS"])            # adding TCS does not trip over the old one
        self.assertEqual(self.app.favorites_set(["INFY", "TCS"])["favorites"], ["INFY", "TCS"])   # removed

    def test_with_only_the_nifty_500_list_nothing_is_refused(self):
        self.app.run = lambda *a, **k: {"code": 1, "data": None, "text": "", "error": "HTTP 403"}  # NSE says no
        with open(os.path.join("trader", "universe-nifty500.txt"), "w") as fh:
            fh.write("RELIANCE|Reliance Industries Limited\n")
        r = self.app.symbols("rel")
        self.assertEqual((r["complete"], r["source"], r["matches"][0]["symbol"]), (False, "the Nifty 500 list only", "RELIANCE"))
        self.assertEqual(self.app.favorites_set(["DEEPAKNTR"])["favorites"], ["DEEPAKNTR"])   # not on it, still allowed

    def test_no_list_at_all_still_lets_you_add(self):
        self.app.run = lambda *a, **k: {"code": 1, "data": None, "text": "", "error": "offline"}
        r = self.app.symbols("rel")
        self.assertEqual((r["matches"], r["complete"]), ([], False))
        self.assertIn("could not be downloaded", r["source"])
        self.assertEqual(self.app.favorites_set(["RELIANCE"])["favorites"], ["RELIANCE"])


class Charges(unittest.TestCase):
    """Paper and live P&L after FYERS' charges, the way the backtest counts them."""

    def fills(self, *rows, entry_loss=500):
        orders = [{"status": "paper", "kind": "entry", "symbol": "SBIN", "date": "2026-11-10", "side": "buy",
                   "max_loss": entry_loss}]
        for side, qty, price, day in rows:
            orders.append({"status": "filled", "symbol": "SBIN", "side": side, "qty": str(qty), "price": price,
                           "date": day, "at": day + "T10:00:00+05:30"})
        return {"orders": orders}

    def test_one_round_trip_matches_the_backtest_to_the_paisa(self):
        bt = srv.bt_mod
        for prime in (False, True):
            for qty, buy, sell in ((100, 800.0, 806.0), (10, 245.5, 243.0), (400, 1200.0, 1215.0)):
                st = self.fills(("buy", qty, buy, "2026-11-10"), ("sell", qty, sell, "2026-11-10"))
                t = srv.App.journal(None, st, prime)[0]
                want = bt.charges(qty * buy, qty * sell, prime)
                self.assertEqual(t["charge_parts"], want)
                self.assertEqual(t["gross"], round(qty * (sell - buy), 2))
                self.assertEqual(t["pnl"], round(qty * (sell - buy) - want["total"], 2))
                self.assertEqual(t["r"], round(t["pnl"] / 500, 2))            # net R, as the backtest reports
                self.assertEqual(t["r_gross"], round(t["gross"] / 500, 2))

    def test_a_small_win_can_be_a_loss_after_charges(self):
        st = self.fills(("buy", 100, 800.0, "2026-11-10"), ("sell", 100, 800.3, "2026-11-10"))
        t = srv.App.journal(None, st)[0]
        self.assertEqual(t["gross"], 30.0)
        self.assertGreater(t["charges"], 30.0)                               # about 79 rupees on 1.6 lakh turnover
        self.assertLess(t["pnl"], 0)

    def test_a_buy_closed_by_two_sells_pays_its_brokerage_once(self):
        st = self.fills(("buy", 1000, 800.0, "2026-11-10"), ("sell", 400, 805.0, "2026-11-10"),
                        ("sell", 600, 810.0, "2026-11-10"))
        a, b = srv.App.journal(None, st, True)                               # Prime: 15 an order
        self.assertEqual(round(a["charge_parts"]["brokerage"] + b["charge_parts"]["brokerage"], 2), 45.0)
        self.assertEqual(a["charge_parts"]["brokerage"], 21.0)               # 40% of the buy's 15, plus its own 15

    def test_an_order_filled_in_parts_pays_one_brokerage(self):
        st = self.fills(("buy", 600, 800.0, "2026-11-10"), ("buy", 400, 800.0, "2026-11-10"),
                        ("sell", 1000, 805.0, "2026-11-10"))
        for r in st["orders"][1:3]:
            r["broker_order_id"] = "B1"
        t = srv.App.journal(None, st)
        self.assertEqual(sum(x["charge_parts"]["brokerage"] for x in t), 40.0)

    def test_a_trade_held_overnight_is_not_given_intraday_charges(self):
        st = self.fills(("buy", 10, 800.0, "2026-11-10"), ("sell", 10, 820.0, "2026-11-11"))
        t = srv.App.journal(None, st)[0]
        self.assertEqual((t["charges"], t["pnl"], t["gross"]), (None, 200.0, 200.0))


class Pulse(unittest.TestCase):
    """News laid out as stories, like Zerodha Pulse."""

    def item(self, title, t, link=None, sym="RELIANCE", source="Yahoo Finance"):
        return {"title": title, "time": "2026-11-05T%s:00+00:00" % t, "link": link or "https://x/" + title,
                "source": source, "touches": [sym], "ticker": sym}

    def test_same_story_from_other_outlets_goes_under_the_newest(self):
        items = [self.item("Reliance Q2 profit jumps 18% on retail, Jio growth", "08:00"),
                 self.item("Reliance Industries Q2 profit jumps 18% as Jio, retail grow", "09:00", source="NSE"),
                 self.item("Infosys wins large deal from European bank", "08:30", sym="INFY"),
                 self.item("Reliance Q2 profit jumps 18% on retail, Jio growth", "07:00",
                           link="https://x/Reliance Q2 profit jumps 18% on retail, Jio growth")]   # a repeat
        d = srv.pulse(items)
        self.assertEqual(len(d["stories"]), 2)
        lead = d["stories"][0]
        self.assertEqual(lead["lead"]["time"][11:16], "09:00")                   # the newest leads
        self.assertEqual([r["time"][11:16] for r in lead["related"]], ["08:00"])  # the repeat is dropped
        self.assertEqual(lead["symbols"], ["RELIANCE"])
        self.assertNotIn("reliance", lead["words"])                              # a ticker is not a word
        self.assertIn("jio", lead["words"])

    def test_trending_needs_two_stories_and_related_are_capped(self):
        items = [self.item("HDFC Bank rate cut boosts bank stocks %d" % i, "%02d:00" % (6 + i), sym="HDFCBANK")
                 for i in range(6)] + [self.item("Nifty rate cut rally", "05:00", sym="NIFTY")]
        d = srv.pulse(items, related_max=3)
        top = d["stories"][0]
        self.assertEqual((len(top["related"]), top["more"]), (3, 2))
        self.assertIn(["rate", 2], d["trending"])                                # in both stories
        self.assertNotIn("boosts", [w for w, _ in d["trending"]])                # in one story only
        self.assertEqual(srv.pulse([]), {"stories": [], "trending": []})


class LiveFyers(unittest.TestCase):
    """Live mode with FYERS swapped for a fake: FYERS first, Yahoo when FYERS is down."""

    def setUp(self):
        from test_fyers import FakeFyers, CANDLES, Resp

        class AnyDay(FakeFyers):                            # the fake's bars, whatever dates are asked for
            def __call__(self, req, timeout=20):
                if "/data/history" in req.full_url:
                    self.calls.append((req.get_method(), req.full_url, dict(req.header_items())))
                    return Resp(json.dumps({"s": "ok", "code": 200, "candles": CANDLES[2:]}).encode())
                return super().__call__(req, timeout)
        self.cwd = os.getcwd()
        self.d = tempfile.mkdtemp()
        self.app = srv.App(os.path.join(self.d, "live"), False, 8765)
        with open(srv.fyers.CONFIG, "w") as fh:
            json.dump({"app_id": "ABCD1234-100", "redirect_uri": "http://127.0.0.1:8765/fyers/callback"}, fh)
        with open(srv.fyers.TOKEN, "w") as fh:
            json.dump({"access_token": "tok", "day": srv.fyers.token_day(srv.fyers.ist_now())}, fh)
        self.bridge = srv.scan_mod.fyers_bridge()          # the copy the tools import
        self.fake = AnyDay()
        self.mods = [srv.fyers, self.bridge]
        for m in self.mods:
            m._urlopen = self.fake
        self.yahoo = []
        self.real_http = srv.scan_mod.http_get
        srv.scan_mod.http_get = self.fake_yahoo

    def fake_yahoo(self, url, timeout=20):
        self.yahoo.append(url)
        return json.dumps({"spark": {"result": [{"symbol": "RELIANCE.NS", "response": [{
            "meta": {"symbol": "RELIANCE.NS", "regularMarketPrice": 1400.0, "chartPreviousClose": 1390.0},
            "timestamp": [1, 2], "indicators": {"quote": [{"close": [1395.0, 1400.0]}]}}]}]}})

    def tearDown(self):
        for m in self.mods:
            m._urlopen = m.urllib.request.urlopen
        srv.scan_mod.http_get = self.real_http
        os.chdir(self.cwd)
        shutil.rmtree(self.d)

    def test_prices_come_from_fyers(self):
        self.assertEqual(self.app.source(), "fyers")
        q = self.app.quotes(["RELIANCE"])
        self.assertEqual((q["RELIANCE"]["src"], q["RELIANCE"]["price"]), ("fyers", 1418.5))
        self.assertTrue(q["RELIANCE"]["spark"])
        c = self.app.chart("RELIANCE")
        self.assertEqual(c["source"], "fyers")
        st = self.app.status()
        self.assertEqual((st["panels"]["quotes"], st["panels"]["chart"], st["plan"]), ("fyers", "fyers", "standard"))
        self.assertEqual(self.yahoo, [])

    def test_prime_is_one_switch_away(self):
        self.app.fyers_setup({"app_id": "ABCD1234-100", "plan": "prime"})
        st = self.app.status()
        self.assertEqual((st["plan"], st["config"]["fyers_plan"], st["every"]["quotes"]), ("prime", "prime", 1))
        self.app.quotes(["RELIANCE", "INFY"])
        self.assertIn("POST", [m for m, u, _ in self.fake.calls if "/data/quotes" in u])

    def test_fyers_only_shows_an_error_not_yahoo(self):
        self.app.fyers_setup({"app_id": "ABCD1234-100", "fyers_only": True})
        self.assertTrue(self.app.status()["fyers_only"])

        def down(req, timeout=20):
            raise srv.fyers.urllib.error.URLError("connection reset by peer")
        for m in self.mods:
            m._urlopen = down
        q = self.app.quotes(["RELIANCE"])
        self.assertNotIn("RELIANCE", q)
        self.assertIn("connection reset by peer", q["_error"])
        self.assertEqual(self.app.status()["panels"]["quotes"], "error")
        with self.assertRaises(srv.scan_mod.ScanError):
            self.app.chart("INFY")
        self.assertEqual(self.yahoo, [])                                     # Yahoo never asked

    def test_fyers_down_means_yahoo(self):
        def down(req, timeout=20):
            raise srv.fyers.urllib.error.URLError("connection reset by peer")
        for m in self.mods:
            m._urlopen = down
        q = self.app.quotes(["RELIANCE"])
        self.assertEqual((q["RELIANCE"]["src"], q["RELIANCE"]["price"]), ("yahoo", 1400.0))
        st = self.app.status()
        self.assertEqual(st["panels"]["quotes"], "yahoo")
        self.assertIn("connection reset by peer", st["panels"]["quotes_note"])
