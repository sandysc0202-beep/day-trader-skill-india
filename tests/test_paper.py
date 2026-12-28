"""trader-broker/paper.py: paper trades close themselves at the stop and the target, as the backtest does."""

import datetime
import random
import unittest

import test_flat as tf
from _load import load

paper = load("trader-broker", "paper")
trail = paper.trail
bt = load("trader-backtest", "backtest")
CFG, DAY, ts, utc = tf.CFG, tf.DAY, tf.ts, tf.utc
FLAT = [("09:45", 100, 101, 99, 100), ("09:50", 100, 101, 99, 100)]


def candles(rows, day=DAY):
    return [{"t": ts(hm, day), "o": o, "h": h, "l": l, "c": c} for hm, o, h, l, c in rows]


class Exits(tf.Book):
    def setUp(self):
        tf.Book.setUp(self)
        self.paths.update(plan=self.dir + "/plan.json", trail=self.dir + "/trail.json")

    def enter(self, stop=95.0, target=110.0, hhmm="09:42", sym="RELIANCE", price=100.0, day=DAY, product="INTRADAY"):
        d = day.isoformat()
        tf.ticket._record(self.paths["state"], {"date": d, "status": "paper", "symbol": sym, "side": "buy",
                          "kind": "entry", "qty": "10", "stop": stop, "target": target, "product": product})
        tf.ticket.apply_fill(self.paths["portfolio"], CFG, sym, "buy", 10, price, d)
        tf.ticket.log_fill(self.paths["state"], utc(hhmm, day), d, sym, "buy", 10, price)

    def look(self, hhmm, rows=(), price=100.0, cfg=CFG, day=DAY):
        return paper.check(cfg, utc(hhmm, day), lambda s, d: candles(rows, d), lambda s: price, self.paths, self.logs.append)

    def test_the_target_sells(self):
        self.enter()
        x = self.look("10:01", FLAT + [("09:55", 105, 111, 104, 110)])[0]
        self.assertEqual((x["price"], x["reason"], x["at"][11:16]), (110, "target", "10:00"))
        self.assertEqual(self.portfolio()["positions"], [])
        self.assertEqual(self.look("10:05", FLAT), [])                       # once

    def test_the_stop_sells_and_a_gap_sells_at_the_open(self):
        self.enter()
        x = self.look("10:01", FLAT + [("09:55", 97, 98, 94, 96)])[0]
        self.assertEqual((x["price"], x["reason"]), (95, "stop"))
        self.enter(hhmm="10:02")
        x = self.look("10:16", FLAT + [("10:05", 93, 98, 92, 96)])[0]
        self.assertEqual((x["price"], x["reason"]), (93, "stop"))

    def test_a_candle_that_touches_both_is_the_stop(self):
        self.enter()
        self.assertEqual(self.look("10:01", FLAT + [("09:55", 100, 112, 94, 100)])[0]["reason"], "stop")

    def test_the_live_price_between_candles(self):
        self.enter()
        self.assertEqual(self.look("09:52", FLAT, 109.9), [])
        x = self.look("09:52", FLAT, 110.6)[0]
        self.assertEqual((x["price"], x["reason"]), (110, "target"))         # a sell limit fills at its price
        self.enter(hhmm="09:53")
        x = self.look("09:54", FLAT, 94.2)[0]
        self.assertEqual((x["price"], x["reason"]), (94.2, "stop"))          # an SL-M at the market

    def test_what_happened_before_the_fill_does_not_count(self):
        self.enter()
        self.assertEqual(self.look("09:51", [("09:40", 100, 120, 80, 100)] + FLAT[:1]), [])

    def test_a_second_trade_in_the_same_stock_does_not_replay_the_first(self):
        self.enter()
        rows = FLAT + [("09:55", 97, 98, 94, 96), ("10:00", 100, 101, 99, 100), ("10:05", 100, 101, 99, 100)]
        self.assertEqual(len(self.look("10:00", rows)), 1)
        self.enter(hhmm="10:02", stop=90.0)
        self.assertEqual(self.look("10:11", rows), [])

    def test_the_dashboard_was_closed_when_it_was_hit(self):
        friday = DAY - datetime.timedelta(days=3)
        self.enter(day=friday)
        x = self.look("09:20", [("09:55", 100, 101, 99, 100), ("13:00", 105, 111, 104, 110)], day=DAY)[0]
        self.assertEqual((x["date"], x["at"][:16], x["reason"]), (friday.isoformat(), friday.isoformat() + "T13:05", "target"))

    def test_after_flat_by_it_is_left_to_flat_py(self):
        self.enter()
        self.assertEqual(self.look("15:10", FLAT + [("15:00", 105, 111, 104, 110)], 111), [])

    def test_two_open_trades_keep_their_own_levels(self):
        self.enter()
        self.enter(sym="TCS", stop=190.0, target=220.0, price=200.0)
        tf.ticket.write_json(self.paths["plan"], {"symbol": "INFY", "stop": 1, "target": 2, "date": DAY.isoformat()})
        st = tf.ticket.load_state(self.paths["state"])
        self.assertEqual(paper.ticket.levels("RELIANCE", st, {}, DAY.isoformat()), (95, 110))
        self.assertEqual(paper.ticket.levels("TCS", st, {}, DAY.isoformat()), (190, 220))

    def test_live_and_delivery_are_left_alone(self):
        self.enter(product="CNC")
        self.assertEqual(self.look("10:00", FLAT, 50), [])
        self.enter(sym="TCS")
        self.assertEqual(self.look("10:00", FLAT, 50, dict(CFG, paper=False)), [])

    def test_with_the_trailing_stop_on(self):
        cfg = dict(CFG, trailing_stop=True)
        self.enter()
        rows = FLAT + [("09:55", 100, 105.5, 99, 105), ("10:00", 105, 108, 104, 107)]

        def both(hhmm, r, price):
            out = self.look(hhmm, r, price, cfg)
            trail.check(cfg, utc(hhmm), lambda s: candles(r), lambda s: price, self.paths, log=self.logs.append)
            return out
        both("09:52", rows[:1], 100)
        both("10:06", rows, 107)
        self.assertEqual(trail.load(self.paths["trail"])["RELIANCE"]["stop"], 104)
        # hit in a candle while the dashboard was shut: sold at the raised stop
        x = both("10:21", rows + [("10:05", 107, 107, 103, 104), ("10:10", 104, 111, 104, 110)], 110)[0]
        self.assertEqual((x["price"], x["reason"]), (104, "trail"))
        self.assertEqual(self.portfolio()["positions"], [])

    def test_the_target_sells_with_the_trailing_stop_on(self):
        self.enter()
        self.assertEqual(self.look("10:01", FLAT, 110.5, dict(CFG, trailing_stop=True))[0]["reason"], "target")


class SameAsTheBacktest(unittest.TestCase):
    """Random days, both ways: paper.walk and backtest.simulate_day must agree on every exit."""

    def test_random_days(self):
        rnd, seen = random.Random(7), set()
        for n in range(400):
            rows, px = [], 100.0
            for i in range(75):
                t = datetime.datetime.combine(DAY, datetime.time(9, 15)) + datetime.timedelta(minutes=5 * i)
                o = px * (1 + rnd.gauss(0, 0.001))
                c = o * (1 + rnd.gauss(0.0004, 0.003))
                rows.append({"t": ts(t.strftime("%H:%M")), "m": t.hour * 60 + t.minute, "o": round(o, 2),
                             "h": round(max(o, c) * 1.001, 2), "l": round(min(o, c) * 0.999, 2), "c": round(c, 2), "v": 1000})
                px = c
            for trailing in (False, True):
                got = self.simulate(rows, trailing)
                if not got:
                    continue
                after = [b for b in rows if b["m"] > got["entry_m"] and b["m"] + 5 <= 900]
                x = paper.walk(after, got["entry"], got["stop"], got["target"], trailing)
                self.assertEqual(x["reason"] if x else "flat", got["outcome"], (n, trailing))
                if x:
                    self.assertAlmostEqual(x["price"], got["exit"], delta=0.011)
                seen.add(got["outcome"])
        self.assertEqual(seen, {"stop", "target", "trail", "flat"})

    @staticmethod
    def simulate(rows, trailing):
        """The backtest's own trade that day, without its slippage; None when it made none."""
        cfg = dict(budget=100000, cash_buffer_pct=10, max_position_pct=75, max_order_inr=50000,
                   max_loss_per_trade_inr=500, no_entries_before="09:30", no_entries_after="14:45",
                   flat_by="15:00", tick_size=None)
        rules = {"or_minutes": 15, "min_volume_x": None, "slippage": 0.0, "stop": "or-mid", "target_r": 2.0,
                 "trail": trailing, "prime": False}
        t = bt.simulate_day("X", DAY, rows, cfg, rules)
        return None if t.get("skip") else dict(t, entry_m=t["_m"])


if __name__ == "__main__":
    unittest.main()
