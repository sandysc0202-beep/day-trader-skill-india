#!/usr/bin/env python3
"""Paper trades close themselves at the stop and the target (trader-broker). Standard library only.

Live, a stop-loss order waits at FYERS. Paper has no broker, so this does the
same job, with the backtest's rules, and paper results can be compared with it:

  candles   the 5-minute candles that started after the fill, in order. A candle
            that touches both the stop and the target counts as the STOP. A gap
            past the stop fills at the candle's open, as it would have
  price     between candles, the latest price at or past a level
  the stop  the one on the ticket, or the trailing stop when it is on
  record    the sell in trader/portfolio.json and the log, with the backtest's
            reason ("stop", "target" or "trail"), at the time it was hit: also
            when the dashboard was closed then and opens later

Never a live account, never CNC (delivery), never after flat-by (flat.py does
that). The dashboard runs it every few seconds. From a terminal:

  python3 trader-broker/paper.py check
"""

import argparse
import datetime
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ticket       # noqa: E402  (next to this file)
import flat         # noqa: E402
import trail        # noqa: E402

BAR = 300


def walk(bars, entry, stop, target, trailing=False, tick=None):
    """The first exit in these candles, or None: {"price", "reason", "t"}. trader-backtest's
    simulate_day rules, without its slippage."""
    cur, breakeven, r = stop, False, round(entry - stop, 4)
    for b in bars:
        hit = "trail" if cur > stop else "stop"
        if b["o"] <= cur:
            return {"price": b["o"], "reason": hit, "t": b["t"]}
        if b["l"] <= cur:
            return {"price": cur, "reason": hit, "t": b["t"]}
        if target and b["o"] >= target:
            return {"price": b["o"], "reason": "target", "t": b["t"]}
        if target and b["h"] >= target:
            return {"price": target, "reason": "target", "t": b["t"]}
        if trailing and r > 0:
            if not breakeven:
                if b["h"] >= entry + r:
                    breakeven, cur = True, max(cur, entry)
            else:
                cur = max(cur, trail.floor_tick(b["l"], tick or trail.nse_tick(entry)))
    return None


def check(cfg, now_utc, bars_for, price_for, paths=None, log=print):
    """One look at every open paper position. bars_for(sym, day) -> 5-minute candles,
    price_for(sym) -> the last price. Returns the exits it recorded."""
    if not cfg.get("paper", True):
        return []
    paths = dict({"portfolio": os.path.join("trader", "portfolio.json"),
                  "state": os.path.join("trader", "state", "broker.json"),
                  "plan": os.path.join("trader", "plan.json"), "trail": trail.STATE}, **(paths or {}))
    pf = ticket.read_json(paths["portfolio"], "portfolio", required=False) or {}
    if not pf.get("positions"):
        return []
    state = ticket.load_state(paths["state"])
    plan = ticket.read_json(paths["plan"], "plan", required=False) or {}
    trails = trail.load(paths["trail"])
    hhmm = flat.flat_time(cfg)
    today = ticket.to_ist(now_utc).date()
    now_ts = int((now_utc - flat.EPOCH).total_seconds())
    exits = []
    for pos in list(pf.get("positions", [])):
        sym, qty = str(pos.get("ticker", "")).upper(), float(pos.get("shares") or 0)
        if not sym or qty <= 1e-9 or flat.product_of(state, sym) == "CNC":
            continue
        day = flat.opened_day(pos, today)
        d = day.isoformat()
        stop, target = ticket.levels(sym, state, plan, d)
        filled = ticket.held_since(state, sym, d)
        entry = sum(float(l.get("cost", 0)) for l in pos.get("lots", [])) / qty
        if not stop or not filled or stop >= entry:
            continue
        end = flat.utc_ts(day, hhmm)
        since = filled - filled % BAR + BAR
        try:
            bars = sorted((b for b in bars_for(sym, day) or [] if since <= b["t"] and b["t"] + BAR <= min(end, now_ts)
                           and None not in (b.get("o"), b.get("h"), b.get("l"))), key=lambda b: b["t"])
        except Exception as e:
            log("paper: %s: no candles (%s)" % (sym, e))
            bars = []
        out = walk(bars, entry, stop, target)
        rec = trails.get(sym) if trail.enabled(cfg) else None
        if rec and rec.get("day") == d and not rec.get("exited") and rec["since"] == since:
            moved = walk(bars, entry, stop, target, True, cfg.get("tick_size"))
            # only a trailing stop that was switched on by then can have sold
            if moved and moved["reason"] == "trail" and moved["t"] + BAR >= rec.get("on", 0):
                out = moved
        if out:
            at = min(out["t"] + BAR, now_ts)
        elif day == today and now_ts < end:
            try:
                price = price_for(sym)
            except Exception as e:
                log("paper: %s: no price (%s)" % (sym, e))
                continue
            if rec and rec.get("day") == d and not rec.get("exited") and rec["stop"] > stop:
                pass                                         # trail.py sells at the raised stop
            elif price and price <= stop:
                out = {"price": price, "reason": "stop"}
            if not out and price and target and price >= target:
                out = {"price": target, "reason": "target"}
            at = now_ts
        if not out:
            continue
        price = round(float(out["price"]), 2)
        when = flat.EPOCH + datetime.timedelta(seconds=at)
        ticket.apply_fill(paths["portfolio"], cfg, sym, "sell", qty, price, d)
        ticket.log_fill(paths["state"], when, d, sym, "sell", qty, price, reason=out["reason"])
        ticket._record(paths["state"], {
            "at": ticket.ist_iso(when), "date": d, "status": "paper-exit", "symbol": sym, "side": "sell",
            "qty": ticket._str_num(qty), "price": price, "paper": True, "reason": out["reason"],
            "plain": "paper %s: SELL %s %s at %s" % ({"stop": "stop-loss", "target": "target", "trail": "trailing stop"}
                                                    [out["reason"]], ticket._str_num(qty), sym, ticket._p(price))})
        exits.append({"symbol": sym, "qty": qty, "price": price, "date": d, "reason": out["reason"],
                      "at": ticket.ist_iso(when)})
        log("paper: %s sold at %.2f (%s)" % (sym, price, out["reason"]))
    return exits


def main(argv=None):
    ap = argparse.ArgumentParser(description="Close paper trades at their stop or target (trader-broker).")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("check", help="sell every open paper trade whose stop or target was hit")
    p.add_argument("--config", default=os.path.join("trader", "config.json"))
    p.add_argument("--now", help="pretend it is this India time (IST)")
    a = ap.parse_args(argv)
    if a.cmd != "check":
        ap.print_help()
        return 1
    cfg = ticket.read_json(a.config, "config", required=False) or {}
    if not cfg.get("paper", True):
        print("A live account: the stop-loss waits at FYERS; nothing to do here.")
        return 0
    cache = {}

    def get(sym, day):
        if (sym, day) not in cache:
            cache[(sym, day)] = flat._bars_and_price(sym, day)
        return cache[(sym, day)]
    now = ticket.parse_now(a.now)
    if not check(cfg, now, lambda s, d: get(s, d)[0], lambda s: get(s, ticket.to_ist(now).date())[1]):
        print("No open paper trade is at its stop or target.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
