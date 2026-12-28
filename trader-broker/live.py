#!/usr/bin/env python3
"""The order watch for a live account (trader-broker). Standard library only.

ticket.py place waits only a few seconds for a fill. This keeps looking, so
nothing FYERS does later goes unrecorded:

  fills     every share FYERS fills, whole orders or parts, minutes later or at
            once, is added to trader/portfolio.json and the log exactly once
  endings   an order FYERS cancelled, rejected or let expire is marked so
  no answer an order whose reply was lost is looked up in FYERS' order book
  stops     an entry that filled late, or in parts, gets its stop-loss (the one
            on the ticket you said yes to) for every filled share. It never
            opens a position, and never puts back a stop you cancelled
  warnings  a position with no stop-loss at FYERS; a stop whose price was passed
            but which has not sold (FYERS puts a price limit on market orders);
            a market order still waiting

The dashboard runs it every few seconds. From a terminal:

  python3 trader-broker/live.py check

Paper: does nothing. Education and tooling, not financial advice.
"""

import argparse
import datetime
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ticket       # noqa: E402  (next to this file)
import fyers_api    # noqa: E402

NOTES = os.path.join("trader", "state", "live.json")
WAITING = 10        # seconds before a market order that is not filled is worth a warning


def _age(rec, now_utc):
    try:
        at = datetime.datetime.fromisoformat(str(rec.get("at")))
        return (now_utc - at.astimezone(datetime.timezone.utc).replace(tzinfo=None)).total_seconds()
    except (ValueError, TypeError):
        return 0


def check(cfg, now_utc, price_for=None, paths=None, log=print):
    """One look. Returns {SYM: [warnings]} and writes it to trader/state/live.json."""
    if cfg.get("paper", True):
        return {}
    paths = dict({"portfolio": os.path.join("trader", "portfolio.json"),
                  "state": os.path.join("trader", "state", "broker.json"), "notes": NOTES}, **(paths or {}))
    today = ticket.to_ist(now_utc).date().isoformat()
    state = ticket.load_state(paths["state"])
    pf = ticket.read_json(paths["portfolio"], "portfolio", required=False) or {}
    if not ticket.open_orders(state, today) and not ticket.unanswered(state, today) and not pf.get("positions"):
        if os.path.exists(paths["notes"]):
            ticket.write_json(paths["notes"], {})
        return {}
    book = ticket.ORDERBOOK()                                # a FyersError goes up: the caller says so and retries
    rows = {str(o.get("id")): o for o in book}
    for r in ticket.find_unanswered(paths, now_utc, today, book):
        log("live: %s" % r["plain"] + " was at FYERS after all (order %s)" % r["broker_order_id"])
    state = ticket.load_state(paths["state"])
    for rec in ticket.open_orders(state, today):
        row = rows.get(str(rec["broker_order_id"]))
        if row:
            got = ticket.settle(paths, cfg, now_utc, today, rec, row)
            if got:
                log("live: recorded %s %s %s" % (rec["side"], ticket._str_num(got), rec["symbol"]))
    state = ticket.load_state(paths["state"])
    for rec in [r for r in state.get("orders", []) if r.get("status") == "placed" and r.get("kind") == "entry"
                and ticket.rec_day(r) == today and r.get("broker_order_id")]:
        said = ticket.guard_entry(paths, cfg, now_utc, today, rec)
        if said:
            log("live: " + said)

    notes = {}
    state = ticket.load_state(paths["state"])
    pf = ticket.read_json(paths["portfolio"], "portfolio", required=False) or {}
    for p in pf.get("positions", []):
        sym = str(p.get("ticker", "")).upper()
        mine = [r for r in state.get("orders", []) if r.get("symbol") == sym and ticket.rec_day(r) == today]
        if not any(r.get("status") == "placed" and r.get("side") == "buy" for r in mine) or \
                any(str(r.get("product")).upper() == "CNC" for r in mine if r.get("side") == "buy"):
            continue                                         # not a day trade from this app
        said = notes.setdefault(sym, [])
        sid = ticket.open_stop_id(state, sym, today)
        if not sid:
            said.append("NO STOP-LOSS at FYERS for %s: press STOP-LOSS, or FLATTEN." % sym)
            continue
        placed = next(r for r in reversed(mine) if r.get("broker_order_id") == sid and r.get("status") == "placed")
        moved = [r["price"] for r in mine if r.get("status") == "stop-moved" and r.get("broker_order_id") == sid]
        trigger = float(moved[-1] if moved else placed.get("stop") or 0)
        price = None
        if price_for and trigger:
            try:
                price = price_for(sym)
            except Exception as e:                           # no price: nothing to compare
                log("live: %s: no price (%s)" % (sym, e))
        if price and price < trigger:
            sold = ticket.filled_so_far(state, sid)[0]
            said.append("%s is at %.2f, under its stop %.2f, and FYERS has sold %s of %s. Its price limit may be "
                        "holding the sell: check FYERS now, or FLATTEN." % (
                            sym, price, trigger, ticket._str_num(sold), ticket._str_num(float(p.get("shares") or 0) + sold)))
    for rec in ticket.open_orders(state, today):
        if rec.get("type") == "market" and _age(rec, now_utc) >= WAITING:
            notes.setdefault(rec["symbol"], []).append("the %s of %s is still waiting at FYERS: %s of %s filled." % (
                rec["side"], rec["symbol"], ticket._str_num(ticket.filled_so_far(state, rec["broker_order_id"])[0]),
                ticket._str_num(rec.get("qty"))))
    notes = {k: v for k, v in notes.items() if v}
    ticket.write_json(paths["notes"], notes)
    return notes


def main(argv=None):
    ap = argparse.ArgumentParser(description="Record what FYERS did with today's live orders (trader-broker).")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("check", help="one look at today's orders")
    p.add_argument("--config", default=os.path.join("trader", "config.json"))
    a = ap.parse_args(argv)
    if a.cmd != "check":
        ap.print_help()
        return 1
    cfg = ticket.read_json(a.config, "config", required=False) or {}
    if cfg.get("paper", True):
        print("Paper: there are no FYERS orders to watch.")
        return 0

    def price(sym):
        return (fyers_api.quotes([sym]).get(sym) or {}).get("price")
    try:
        notes = check(cfg, ticket.parse_now(None), price)
    except fyers_api.FyersError as e:
        print("live.py: %s" % e, file=sys.stderr)
        return 1
    for said in notes.values():
        for line in said:
            print("! " + line)
    if not notes:
        print("Nothing to warn about.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
