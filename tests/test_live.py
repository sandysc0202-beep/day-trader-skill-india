"""Live orders after they are sent: late and part fills, the automatic stop-loss, flatten. FYERS is a fake."""

import datetime
import json
import os
import subprocess
import sys
import unittest

import test_broker as tb
from _load import load

live = load("trader-broker", "live")
ticket = live.ticket
FyersError = ticket.fyers_api.FyersError
NOW = "2026-10-19 10:05"


class Broker:
    """An order book that behaves: market orders fill as told, SL-M orders wait."""

    def __init__(self):
        self.rows, self.fill, self.fail, self.calls = {}, None, {}, []

    def _maybe(self, what):
        err = self.fail.pop(what, None)
        if err:
            raise FyersError(err)

    def place(self, body):
        self.calls.append(("place", body["type"], body["side"], body["qty"]))
        self._maybe("place%d" % body["type"])
        oid = "F%d" % (len(self.rows) + 1)
        row = {"id": oid, "symbol": body["symbol"], "side": body["side"], "type": body["type"], "qty": body["qty"],
               "stopPrice": body["stopPrice"], "filledQty": 0, "tradedPrice": 0, "status_word": "pending"}
        self.rows[oid] = row
        if body["type"] == 2 and self.fill:
            self.trade(oid, *self.fill)
        return {"id": oid, "message": "ok"}

    def trade(self, oid, qty, price):
        r = self.rows[oid]
        total = r["filledQty"] + qty
        r["tradedPrice"] = (r["filledQty"] * r["tradedPrice"] + qty * price) / total
        r["filledQty"] = total
        if total >= r["qty"]:
            r["status_word"] = "filled"

    def cancel(self, oid):
        self.calls.append(("cancel", oid))
        self._maybe("cancel")
        if self.rows[oid]["status_word"] != "pending":
            raise FyersError("FYERS: order is not open [code -99]")
        self.rows[oid]["status_word"] = "cancelled"
        return {"id": oid, "message": "cancelled"}

    def resize(self, oid, qty):
        self.calls.append(("resize", oid, qty))
        self._maybe("resize")
        self.rows[oid]["qty"] = qty
        return {"id": oid}

    def book(self):
        self._maybe("book")
        return [dict(r) for r in self.rows.values()]


class Base(unittest.TestCase):
    args, run_risk, state_doc = tb.Flow.args, tb.Flow.run_risk, tb.Flow.state_doc

    def setUp(self):
        tb.Flow.setUp(self)
        tb.Flow.live(self)
        self.b = Broker()
        self.old = {}
        for mod in {tb.ticket, ticket}:
            self.old[mod] = (mod.PLACE, mod.CANCEL, mod.RESIZE, mod.ORDERBOOK, mod.SLEEP)
            mod.PLACE, mod.CANCEL, mod.RESIZE, mod.ORDERBOOK = self.b.place, self.b.cancel, self.b.resize, self.b.book
            mod.SLEEP = lambda s: None
        self.paths = {"portfolio": self.pf, "state": self.state, "notes": os.path.join(self.d, "live.json")}
        self.logs = []

    def tearDown(self):
        for mod, ops in self.old.items():
            mod.PLACE, mod.CANCEL, mod.RESIZE, mod.ORDERBOOK, mod.SLEEP = ops
        tb.shutil.rmtree(self.d)

    def place(self, now=None):
        """The dashboard's steps: risk check, a typed yes, place."""
        kw = {"now": now} if now else {}
        self.assertEqual(self.run_risk(**kw), 0)
        code, text, err = tb.run(self.args("approve", "--index", "1", "--reply", "yes", **kw))
        self.assertEqual(code, 0, text + err)
        return tb.run(self.args("place", "--index", "1", "--portfolio", self.pf, **kw))

    def flatten(self, now="2026-10-19 11:00"):
        code, text, err = tb.run(["flatten", "--symbol", "TSLA", "--orders", self.orders, "--portfolio", self.pf,
                                  "--plan", tb.PLAN_PATH, "--config", self.cfg, "--state", self.state, "--now", now])
        self.assertEqual(code, 0, err)
        return self.place(now)

    def look(self, hhmm="10:06", price=364.0):
        with open(self.cfg) as fh:
            cfg = json.load(fh)
        now = datetime.datetime(2026, 10, 19, *map(int, hhmm.split(":"))) - datetime.timedelta(hours=5, minutes=30)
        return live.check(cfg, now, lambda s: price, self.paths, self.logs.append)

    def held(self):
        return ticket.shares_held(self.paths, "TSLA")

    def sells(self):
        return [r for r in self.b.rows.values() if r["side"] == -1]

    def fills(self):
        return [(r["side"], r["qty"], r["price"], r.get("reason")) for r in self.state_doc()["orders"]
                if r["status"] == "filled"]


class AutoStop(Base):
    def test_a_filled_entry_gets_its_stop_under_the_same_yes(self):
        self.b.fill = (8, 364.2)
        code, text, _ = self.place()
        self.assertEqual(code, 0, text)
        self.assertEqual(self.b.calls, [("place", 2, 1, 8), ("place", 3, -1, 8)])
        self.assertEqual(self.sells()[0]["stopPrice"], 358.32)              # the stop on the ticket
        self.assertIn("Stop-loss sent to FYERS", text)
        self.assertEqual(self.look(), {})                                   # nothing to warn about
        self.look("10:07")
        self.assertEqual(len(self.b.calls), 2)                              # and never a second stop
        self.assertEqual(self.held(), 8)

    def test_a_late_fill_in_two_parts(self):
        code, text, _ = self.place()                                        # nothing filled yet
        self.assertIn("0 of 8 filled", text)
        self.assertEqual((self.held(), self.sells()), (0, []))
        self.b.trade("F1", 3, 364.0)
        self.look()
        self.assertEqual((self.held(), self.sells()[0]["qty"]), (3, 3))     # the 3 shares are protected at once
        self.b.trade("F1", 5, 365.0)
        for _ in range(3):
            self.look("10:08")
        self.assertEqual((self.held(), self.sells()[0]["qty"], len(self.sells())), (8, 8, 1))
        self.assertEqual(self.fills(), [("buy", "3", 364.0, None), ("buy", "5", 365.0, None)])

    def test_a_refused_stop_is_loud_and_tried_again(self):
        self.b.fill, self.b.fail = (8, 364.2), {"place3": "FYERS: RMS rejected [code -50]"}
        code, text, _ = self.place()
        self.assertIn("STOP-LOSS NOT IN PLACE", text)
        notes = self.look()
        self.assertEqual(notes, {})                                         # the next look got it in
        self.assertEqual(len(self.sells()), 1)

    def test_after_three_refusals_it_stops_trying_and_keeps_warning(self):
        self.b.fill = (8, 364.2)
        self.b.fail = {"place3": "FYERS: no [code -50]"}
        self.place()
        for i in range(5):
            self.b.fail = {"place3": "FYERS: no [code -50]"}
            notes = self.look("10:1%d" % i)
            self.assertIn("NO STOP-LOSS", notes["TSLA"][0])
        self.assertEqual(len([c for c in self.b.calls if c[:2] == ("place", 3)]), 3)

    def test_a_stop_whose_answer_was_lost_is_looked_up_not_sent_twice(self):
        self.b.fill = (8, 364.2)
        real = self.b.place

        def dropped(body):
            out = real(body)
            if body["type"] == 3:
                raise FyersError("could not reach FYERS (timed out)")
            return out
        tb.ticket.PLACE = ticket.PLACE = dropped
        self.place()
        self.assertEqual(len(self.sells()), 1)
        self.assertEqual(self.look(), {})
        self.look("10:07")
        self.assertEqual(len(self.sells()), 1)
        self.assertEqual(ticket.open_stop_id(self.state_doc(), "TSLA", tb.TODAY), self.sells()[0]["id"])

    def test_a_stop_you_cancel_is_not_put_back(self):
        self.b.fill = (8, 364.2)
        self.place()
        code, _, _ = tb.run(["cancel", "--broker-id", "F2", "--config", self.cfg, "--state", self.state, "--now", NOW])
        self.assertEqual(code, 0)
        notes = self.look()
        self.assertIn("NO STOP-LOSS", notes["TSLA"][0])
        self.assertEqual(len(self.sells()), 1)

    def test_the_stop_filling_closes_the_trade_once(self):
        self.b.fill = (8, 364.2)
        self.place()
        self.b.trade("F2", 5, 358.0)
        notes = self.look(price=357.5)                                      # part sold, price under the stop
        self.assertIn("has sold 5 of 8", notes["TSLA"][0])
        self.b.trade("F2", 3, 357.0)
        self.look("10:08")
        self.look("10:09")
        self.assertEqual(self.held(), 0)
        self.assertEqual(self.fills()[1:], [("sell", "5", 358.0, "stop"), ("sell", "3", 357.0, "stop")])
        self.assertIsNone(ticket.open_stop_id(self.state_doc(), "TSLA", tb.TODAY))

    def test_a_rejected_entry_is_recorded_and_gets_no_stop(self):
        self.place()
        self.b.rows["F1"].update(status_word="rejected", message="RMS: margin")
        self.look()
        last = self.state_doc()["orders"][-1]
        self.assertEqual((last["status"], last["note"], self.held(), self.sells()), ("rejected", "RMS: margin", 0, []))
        self.look("10:08")
        self.assertEqual(len([r for r in self.state_doc()["orders"] if r["status"] == "rejected"]), 1)

    def test_an_entry_whose_answer_was_lost_but_arrived(self):
        real = self.b.place

        def dropped(body):
            real(body)
            raise FyersError("could not reach FYERS (timed out)")
        tb.ticket.PLACE = ticket.PLACE = dropped
        code, text, _ = self.place()
        self.assertIn("MAY still have reached FYERS", text)
        tb.ticket.PLACE = ticket.PLACE = real
        self.b.trade("F1", 8, 364.2)
        self.look()
        self.assertEqual((self.held(), self.sells()[0]["qty"]), (8, 8))

    def test_a_fill_typed_by_hand_is_not_counted_again(self):
        self.place()
        self.b.trade("F1", 8, 364.2)
        code, _, err = tb.run(["fill", "--symbol", "TSLA", "--side", "buy", "--qty", "8", "--price", "364.2",
                               "--now", NOW, "--portfolio", self.pf, "--config", self.cfg, "--state", self.state])
        self.assertEqual(code, 0, err)
        self.look()
        self.assertEqual(self.held(), 8)

    def test_two_programs_see_the_same_fill_and_it_counts_once(self):
        self.place()                                                        # placed, nothing filled yet
        code = ("import sys, json, time, datetime; sys.path.insert(0, %r); import ticket\n"
                "def place(body):\n"
                "    open(%r, 'a').write('stop\\n'); time.sleep(0.2); return {'id': 'S1'}\n"
                "ticket.PLACE = place\n"
                "paths = {'portfolio': %r, 'state': %r}; cfg = json.load(open(%r))\n"
                "now = datetime.datetime(2026, 10, 19, 4, 36)\n"
                "rec = [r for r in ticket.load_state(paths['state'])['orders'] if r['status'] == 'placed'][0]\n"
                "ticket.settle(paths, cfg, now, %r, rec, {'status_word': 'filled', 'filledQty': 8, 'tradedPrice': 364.0})\n"
                "ticket.guard_entry(paths, cfg, now, %r, rec)\n") % (
            os.path.dirname(os.path.abspath(ticket.__file__)), os.path.join(self.d, "sent"), self.pf, self.state,
            self.cfg, tb.TODAY, tb.TODAY)
        procs = [subprocess.Popen([sys.executable, "-c", code]) for _ in range(5)]
        self.assertEqual([p.wait(60) for p in procs], [0] * 5)
        self.assertEqual(self.held(), 8)
        with open(os.path.join(self.d, "sent")) as fh:
            self.assertEqual(fh.read(), "stop\n")
        self.assertFalse(os.path.exists(self.state + ".lock"))

    def test_fyers_down_changes_nothing(self):
        self.place()
        self.b.fail = {"book": "could not reach FYERS (timed out)"}
        with self.assertRaises(FyersError):
            self.look()
        self.assertEqual(self.held(), 0)

    def test_paper_is_left_alone(self):
        self.assertEqual(live.check({"paper": True}, datetime.datetime(2026, 10, 19, 5), None, self.paths), {})


class Flatten(Base):
    def setUp(self):
        Base.setUp(self)
        self.b.fill = (8, 364.2)
        self.place()

    def test_the_stop_goes_first_then_the_sell(self):
        code, text, err = self.flatten()
        self.assertEqual(code, 0, text + err)
        self.assertEqual(self.b.calls[2:], [("cancel", "F2"), ("place", 2, -1, 8)])
        self.assertEqual(self.held(), 0)
        self.look("11:01")
        self.assertEqual(self.held(), 0)

    def test_no_sell_when_the_stop_would_not_cancel(self):
        self.b.fail = {"cancel": "could not reach FYERS (timed out)"}
        code, _, err = self.flatten()
        self.assertEqual(code, 1)
        self.assertIn("this sell was not sent", err)
        self.assertEqual(self.b.calls[2:], [("cancel", "F2")])
        self.assertEqual(self.held(), 8)

    def test_no_sell_when_the_stop_had_just_sold(self):
        self.b.trade("F2", 8, 358.0)
        code, _, err = self.flatten()
        self.assertEqual(code, 1)
        self.assertIn("already sold", err)
        self.assertEqual((self.held(), [c[0] for c in self.b.calls[2:]]), (0, ["cancel"]))

    def test_no_sell_when_the_stop_sold_part(self):
        self.b.trade("F2", 3, 358.0)
        code, _, err = self.flatten()
        self.assertEqual(code, 1)
        self.assertIn("flatten again for the rest", err)
        self.assertEqual(self.held(), 5)

    def test_a_refused_sell_puts_the_stop_back(self):
        self.b.fail = {"place2": "FYERS: rejected [code -50]"}
        code, text, _ = self.flatten()
        self.assertEqual(code, 1)
        self.assertIn("Put the stop-loss back at 358.32", text)
        self.assertEqual([c[0] for c in self.b.calls[2:]], ["cancel", "place", "place"])
        self.assertEqual([r["status_word"] for r in self.sells()], ["cancelled", "pending"])
        self.assertEqual(self.look("11:01"), {})

    def test_no_answer_to_the_sell_does_not_send_another(self):
        self.b.fail = {"place2": "could not reach FYERS (timed out)"}
        code, text, _ = self.flatten()
        self.assertIn("treat TSLA as unprotected", text)
        self.assertEqual([c[0] for c in self.b.calls[2:]], ["cancel", "place"])

    def test_a_sell_left_waiting_is_flagged(self):
        self.b.fill = (2, 360.0)                                            # price protection held the rest
        code, text, _ = self.flatten()
        self.assertIn("2 of 8 filled", text)
        notes = self.look("11:02")
        self.assertTrue(any("still waiting at FYERS: 2 of 8" in n for n in notes["TSLA"]), notes)
        self.assertEqual(self.held(), 6)

    def test_protect_will_not_add_a_second_stop(self):
        code, _, err = tb.run(["protect", "--symbol", "TSLA", "--orders", self.orders, "--portfolio", self.pf,
                               "--plan", tb.PLAN_PATH, "--config", self.cfg, "--state", self.state, "--now", NOW])
        self.assertEqual(code, 1)
        self.assertIn("already has a stop-loss at FYERS", err)


if __name__ == "__main__":
    unittest.main()
