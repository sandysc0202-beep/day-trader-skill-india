#!/usr/bin/env python3
"""Order tickets and the decision log for trader-broker. Standard library only.

Only one command talks to the broker: place, and only for an order you said
yes to today (cancel removes one open order). The rest works around the one
moment that matters, your yes:

  show      renders each proposed order as a plain-English ticket plus the
            exact body FYERS will get (POST /api/v3/orders/sync). An order is
            READY only if trader-risk passed THIS exact order today (matched by
            fingerprint) and nobody has decided on it yet.
  approve   records your explicit yes for ONE order, with your reply word for
            word. It refuses "yes to all", "sure", "ok", a yes that names a
            different stock or amount, and any order that is not READY.
  decline   records a no.
  place     LIVE only: sends ONE approved order to FYERS (fyers_api.py) and
            records the order id, and the fill when FYERS reports one. It
            refuses any order without your recorded yes from today.
  cancel    LIVE only: cancels one open FYERS order by its id (the stop-loss,
            before a flatten), and logs it.
  result    records what happened by hand: placed (with FYERS' order id),
            denied, failed, or paper (a pretend fill, when "paper" is true).
  fill      records a fill in trader/portfolio.json (cash and shares).
  protect   after an entry fills: a stop-loss ticket (SL-M sell) for the
            shares, at the plan's stop. The entry goes to FYERS alone; the stop
            follows as its own order, and trader-alerts watches the target.
  flatten   builds a sell ticket that closes a symbol's open position by
            flat_by. It still goes through trader-risk and your yes.
  log       prints today's decisions.

    python3 ticket.py show                    # every order, READY or not
    python3 ticket.py show --index 1 --json   # one ticket as JSON
    python3 ticket.py approve --index 1 --reply "yes"
    python3 ticket.py place --index 1          # live: after the yes
    python3 ticket.py cancel --broker-id 26110100012345
    python3 ticket.py result --index 1 --status placed --broker-id 26110100012345
    python3 ticket.py result --index 1 --status paper --filled-qty 8 --filled-price 364.20
    python3 ticket.py protect --symbol RELIANCE
    python3 ticket.py fill --symbol RELIANCE --side buy --qty 8 --price 1412.40
    python3 ticket.py flatten --symbol RELIANCE --qty 8
    python3 ticket.py log

FYERS has no paper-trading account. With "paper": true (the default) nothing
goes to FYERS: your yes records a pretend fill at the latest price instead.

Everything is written to trader/state/broker.json (append only). Dates are
India dates; --now "2026-10-19 10:15" pins the clock.
"""

import argparse
import functools
import threading
import time
import datetime
import hashlib
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fyers_api  # noqa: E402  (next to this file)

# The pack's order format (trader/orders.json): the same list as trader-risk/check.py.
ORDER_FIELDS = ("symbol", "side", "qty", "notional", "type", "time_in_force", "limit_price",
                "stop_price", "trail_price", "trail_percent", "extended_hours", "client_order_id",
                "order_class", "take_profit_limit_price", "stop_loss_stop_price",
                "stop_loss_limit_price", "advanced_instructions", "product", "exchange")
FYERS_CALL = "POST /api/v3/orders/sync"
TIF_WORDS = {"day": "good for today", "ioc": "immediate or cancel"}
PRODUCT_WORDS = {"INTRADAY": "intraday (INTRADAY)", "CNC": "delivery (CNC)"}
YES_WORDS = ("yes", "y")
BATCH_WORDS = {"all", "every", "everything", "rest", "remaining", "them", "both", "batch", "each"}
DOUBT_WORDS = {"no", "not", "dont", "don't", "wait", "cancel", "stop", "but", "maybe", "later",
               "hold", "unless", "if"}


class TicketError(Exception):
    pass


# ---------------------------------------------------------------- time (India, IST, no tz files)

IST_OFFSET = datetime.timedelta(hours=5, minutes=30)  # India Standard Time: UTC+5:30 all year, no daylight saving


def to_ist(utc):
    """UTC (naive or aware) -> naive India wall-clock time."""
    if utc.tzinfo is not None:
        utc = utc.astimezone(datetime.timezone.utc)
    return utc.replace(tzinfo=None) + IST_OFFSET


def ist_to_utc(local):
    """Naive India time -> naive UTC."""
    return local - IST_OFFSET


def parse_now(text):
    """ISO time -> naive UTC. A time without an offset is taken as India time (IST)."""
    if not text:
        return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    t = text.strip().replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        raise TicketError("--now wants a time like \"2026-10-19 10:15\" (IST) or ...Z (UTC)")
    if dt.tzinfo is None:
        return ist_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def ist_iso(now_utc):
    """naive UTC -> "2026-10-19T10:15:00+05:30" (India wall clock with its offset)."""
    return "%s+05:30" % to_ist(now_utc).replace(microsecond=0).isoformat()


# ---------------------------------------------------------------- files

def read_json(path, what, required=True):
    if not path or not os.path.exists(path):
        if required:
            raise TicketError("no %s at %s" % (what, path))
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except json.JSONDecodeError as e:
        raise TicketError("%s is not valid JSON: %s" % (path, e))


def write_json(path, data):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = "%s.%d.tmp" % (path, os.getpid())      # one temp file per program: two writers never share it
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    fyers_api.replace_file(tmp, path)            # waits out Windows when the dashboard is reading the file


def rec_day(rec):
    """The trading day a decision belongs to: its "date" (the day it was made under), else the day of "at"."""
    return str(rec.get("date") or str(rec.get("at", ""))[:10])


# ---------------------------------------------------------------- the order

def fingerprint(order):
    """Same function as trader-risk/check.py: identifies the exact order."""
    core = {k: order[k] for k in ORDER_FIELDS if k in order and order[k] is not None}
    blob = json.dumps(core, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _str_num(v):
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        f = float(v)
        return str(int(f)) if f == int(f) else repr(f)
    return str(v)


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def tool_input(order):
    """The exact body FYERS gets (Single Order API, fyers_api.order_payload).
    For a bracket this is the entry only: the stop follows as its own order.
    "why" and "plan" are ours and are never sent."""
    try:
        return fyers_api.order_payload(order)
    except (fyers_api.FyersError, KeyError, TypeError, ValueError) as e:
        return {"error": "FYERS would refuse this order: %s" % e}


def auto_stop(cfg):
    """"auto_stop_loss" in the config (on by default): a live entry's stop-loss goes to FYERS by
    itself when the entry fills, under the same yes. Off: ticket.py protect, with its own yes."""
    return bool((cfg or {}).get("auto_stop_loss", True))


def stop_leg(order, qty=None):
    """The protective stop for a filled bracket entry: an SL-M order the other way, same product."""
    stop = _f(order.get("stop_loss_stop_price")) or _f((order.get("plan") or {}).get("stop"))
    if not stop:
        return None
    side = "sell" if str(order.get("side", "buy")).lower() == "buy" else "buy"
    return {"symbol": str(order.get("symbol", "")).upper(), "side": side,
            "qty": _str_num(qty if qty is not None else order.get("qty")), "type": "stop",
            "stop_price": _p(stop), "time_in_force": "day", "product": str(order.get("product") or "INTRADAY").upper()}


def _money(v):
    f = float(v)
    s = "{:,.2f}".format(f)
    return "₹" + (s[:-3] if s.endswith(".00") else s)


def _p(v):
    return "%.2f" % float(v)


def is_bracket(order):
    oc = str(order.get("order_class") or "").lower()
    legs = order.get("take_profit_limit_price") is not None or order.get("stop_loss_stop_price") is not None
    return oc == "bracket" or (not oc and legs)


def target_of(order):
    """The target price, or None: the bracket's, else the plan's."""
    return _f(order.get("take_profit_limit_price")) or _f((order.get("plan") or {}).get("target"))


def max_loss(order):
    """(rupees, stop) lost if the stop fills exactly at the stop, or (None, stop)."""
    stop = _f(order.get("stop_loss_stop_price")) or _f((order.get("plan") or {}).get("stop"))
    q = _f(order.get("qty"))
    if not stop or not q:
        return None, stop
    plan = order.get("plan") or {}
    if str(order.get("type", "market")) == "limit" and _f(order.get("limit_price")):
        entry = _f(order["limit_price"])
    elif _f(plan.get("max_loss")) is not None:
        return round(_f(plan["max_loss"]), 2), stop
    else:
        entry = _f(plan.get("entry"))
    if not entry:
        return None, stop
    risk = abs(entry - stop)
    return round(q * int(round(risk * 100)) / 100.0, 2), stop


def plain_parts(order):
    """The ticket in plain words, one part per line."""
    side = str(order.get("side", "")).upper()
    sym = order.get("symbol", "?")
    typ = str(order.get("type", "market"))
    tif = TIF_WORDS.get(str(order.get("time_in_force", "day")), order.get("time_in_force"))
    if is_bracket(order):
        how = "limit %s" % _p(order["limit_price"]) if typ == "limit" and order.get("limit_price") else typ
        parts = ["%s %s %s, %s, %s" % (side, _str_num(order.get("qty")), sym, how, tif)]
        if order.get("stop_loss_stop_price") is not None:
            leg = "stop-loss %s" % _p(order["stop_loss_stop_price"])
            if order.get("stop_loss_limit_price") is not None:
                leg += " (limit %s)" % _p(order["stop_loss_limit_price"])
            parts.append(leg)
        if order.get("take_profit_limit_price") is not None:
            parts.append("target %s (trader-alerts watches it; no target order sits at FYERS)"
                         % _p(order["take_profit_limit_price"]))
        loss, stop = max_loss(order)
        if loss is not None:
            parts.append("max loss about %s if the stop fills at %s (it can fill worse in a fast market)"
                         % (_money(loss), _p(stop)))
        return parts
    if order.get("notional") is not None:
        what = "%s of %s" % (_money(order["notional"]), sym)
    else:
        q = _str_num(order.get("qty"))
        what = "%s share%s of %s" % (q, "" if q == "1" else "s", sym)
    if typ == "limit":
        how = "limit order at %s" % _money(order.get("limit_price"))
    elif typ == "stop":
        how = "stop-loss market (SL-M) order, trigger %s" % _money(order.get("stop_price"))
    elif typ == "stop_limit":
        how = "stop-loss (SL) order, trigger %s, limit %s" % (_money(order.get("stop_price")),
                                                              _money(order.get("limit_price")))
    else:
        how = "%s order" % typ.replace("_", " ")
    prod = str(order.get("product") or "").upper()
    return ["%s %s, %s, %s%s" % (side, what, how, tif, (", " + PRODUCT_WORDS[prod]) if prod in PRODUCT_WORDS else "")]


def plain(order):
    """BUY 3 shares of RELIANCE, market order, good for today, delivery (CNC)
    BUY 8 TSLA, market, good for today / stop-loss 358.32 / target 370.04 (...) / max loss about ₹46.88 ..."""
    return " / ".join(plain_parts(order))


def amount_numbers(order):
    nums = []
    for k in ("notional", "qty", "limit_price", "stop_loss_stop_price", "take_profit_limit_price",
              "stop_loss_limit_price"):
        if order.get(k) is not None:
            v = _f(order[k])
            if v is not None:
                nums.append(v)
    loss, _ = max_loss(order)
    if loss is not None:
        nums.append(loss)
    return nums


def parse_yes(reply, order, batch_symbols=()):
    """Is this reply an explicit yes for THIS one order? Returns (ok, why)."""
    raw = (reply or "").strip()
    if not raw:
        return False, "the reply is empty"
    if "?" in raw:
        return False, "the reply is a question, not a yes"
    words = re.findall(r"[a-z']+", raw.lower())
    if not words or words[0] not in YES_WORDS:
        return False, "only a reply that starts with \"yes\" counts (not ok, sure, go, do it)"
    if BATCH_WORDS & set(words):
        return False, "a yes covers one order at a time, not a batch"
    if DOUBT_WORDS & set(words[1:]):
        return False, "the reply has a condition or a doubt in it; ask again"
    sym = str(order.get("symbol", "")).upper()
    tokens = set(re.findall(r"[A-Z][A-Z.\-]{0,6}", raw.upper()))
    others = {s.upper() for s in batch_symbols} - {sym}
    named = tokens & others
    if named:
        return False, "the reply names %s, but this order is for %s" % (", ".join(sorted(named)), sym)
    nums = [float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", raw)]
    if nums:
        want = amount_numbers(order)
        if not any(abs(n - w) < 0.005 for n in nums for w in want):
            return False, "the reply says %s, but this order is %s" % (
                ", ".join(_str_num(n) for n in nums), plain(order))
    return True, "explicit yes for %s" % plain(order)


# ---------------------------------------------------------------- state

def load_state(path):
    return read_json(path, "broker state", required=False) or {"orders": []}


def latest(state, fp, today):
    """The latest decision recorded today for this fingerprint, or None."""
    found = None
    for rec in state.get("orders", []):
        if rec.get("fingerprint") == fp and rec_day(rec) == today:
            found = rec
    return found


def risk_verdict(risk, fp, today):
    if not risk:
        return None, "trader-risk has not checked these orders (run check.py)"
    if risk.get("date") != today:
        return None, "the risk check is from %s, not today; run check.py again" % risk.get("date")
    for r in risk.get("results", []):
        if r.get("fingerprint") == fp:
            return r, None
    return None, "this exact order was not in the last risk check (it changed or is new); run check.py again"


def status_of(order, risk, state, today):
    """(ready, label, risk_result)"""
    fp = fingerprint(order)
    rv, why = risk_verdict(risk, fp, today)
    if rv is None:
        return False, "NOT READY: " + why, None
    if rv.get("verdict") != "PASS":
        return False, "BLOCKED by trader-risk: " + "; ".join(rv.get("reasons", [])), rv
    rec = latest(state, fp, today)
    if rec:
        st = rec.get("status")
        if st == "approved":
            return False, "APPROVED by you at %s, waiting for ticket.py place" % rec.get("at"), rv
        return False, "DONE: %s at %s" % (st, rec.get("at")), rv
    return True, "READY: trader-risk PASS, waiting for your yes", rv


def kind_of(order, rv):
    """entry or exit, as trader-risk saw it (older checks: a buy is an entry)."""
    if rv and rv.get("kind"):
        return rv["kind"]
    return "entry" if str(order.get("side", "")).lower() == "buy" else "exit"


# ---------------------------------------------------------------- rendering

def render(order, idx, total, cfg, risk, state, today):
    ready, label, rv = status_of(order, risk, state, today)
    paper = cfg.get("paper", True)
    acct = "PAPER (nothing goes to FYERS)" if paper else "LIVE ACCOUNT, REAL MONEY"
    lines = ["ORDER %d of %d, %s, FYERS" % (idx, total, acct)]
    for part in plain_parts(order):
        lines.append("  " + part)
    if order.get("why"):
        lines.append("  why: " + order["why"])
    lines.append("  " + label)
    for w in (rv or {}).get("warnings", []):
        lines.append("  note: " + w)
    if paper:
        lines.append("  Paper: nothing goes to FYERS. After your yes it records a pretend fill at the")
        lines.append("  latest price (ticket.py result --status paper). FYERS would get exactly:")
    else:
        lines.append("  After your yes, ticket.py place sends FYERS (%s) exactly:" % FYERS_CALL)
    for l in json.dumps(tool_input(order), indent=2).splitlines():
        lines.append("    " + l)
    if is_bracket(order) and stop_leg(order) and auto_stop(cfg) and not paper:
        lines.append("  Your yes covers TWO orders: this entry and, as soon as it fills, its stop-loss (an SL-M")
        lines.append("  sell of the filled shares at %s), which ticket.py place sends by itself. The target is"
                     % _p(stop_leg(order)["stop_price"]))
        lines.append("  watched by trader-alerts and closed with ticket.py flatten: two open sells that do not")
        lines.append("  cancel each other could both fill and leave you short.")
    elif is_bracket(order) and paper:
        lines.append("  The dashboard (or paper.py check) then sells it by itself at the stop, the target or")
        lines.append("  flat-by. Live, the stop-loss goes to FYERS when the entry fills; no target order does.")
    elif is_bracket(order):
        lines.append("  FYERS gets the entry only. After the entry fills,")
        lines.append("  ticket.py protect writes the stop-loss (an SL-M sell at %s) as its own ticket, with its"
                     % _p(stop_leg(order)["stop_price"]) if stop_leg(order) else
                     "  ticket.py protect writes the stop-loss as its own ticket, with its")
        lines.append("  own yes. The target is watched by trader-alerts and closed with ticket.py flatten: two")
        lines.append("  open sells that do not cancel each other could both fill and leave you short.")
    if ready:
        lines.append("  Reply \"yes\" to place this one order, or \"no\" to skip it.")
        if not paper:
            lines.append("  Claude's own card then asks again before ticket.py place runs: Allow once sends it.")
    return "\n".join(lines), ready


def ticket_json(order, idx, cfg, risk, state, today):
    ready, label, rv = status_of(order, risk, state, today)
    loss, stop = max_loss(order)
    return {"index": idx, "ready": ready, "status": label, "plain": plain(order),
            "fingerprint": fingerprint(order), "paper": bool(cfg.get("paper", True)),
            "broker": cfg.get("broker", "fyers"), "tool": FYERS_CALL,
            "tool_input": tool_input(order), "why": order.get("why", ""),
            "auto_stop": bool(is_bracket(order) and stop_leg(order) and auto_stop(cfg) and not cfg.get("paper", True)),
            "bracket": is_bracket(order), "stop_leg": tool_input(stop_leg(order)) if is_bracket(order) and
            stop_leg(order) else None, "max_loss": loss, "stop": stop}


# ---------------------------------------------------------------- fills -> portfolio

def apply_fill(portfolio_path, cfg, symbol, side, qty, price, date):
    """Record a filled order in trader/portfolio.json: cash and shares, with a
    cost-basis lot per buy (oldest lots are relieved first on a sell)."""
    pf = read_json(portfolio_path, "portfolio", required=False)
    if pf is None:
        budget = cfg.get("budget")
        if not budget:
            raise TicketError("no %s yet and no budget in the config to start it from" % portfolio_path)
        pf = {"cash": float(budget), "positions": []}
    symbol = symbol.upper()
    qty, price = float(qty), float(price)
    if qty <= 0 or price <= 0:
        raise TicketError("a fill needs a positive qty and price")
    cost = round(qty * price, 2)
    pos = None
    for p in pf.setdefault("positions", []):
        if str(p.get("ticker", "")).upper() == symbol:
            pos = p
    if side == "buy":
        if pos is None:
            pos = {"ticker": symbol, "shares": 0.0, "lots": []}
            pf["positions"].append(pos)
        lots = pos.setdefault("lots", [])
        lots.append({"id": "%s-%d" % (symbol, len(lots) + 1), "date": date, "shares": qty, "cost": cost})
        pos["shares"] = round(float(pos.get("shares", 0)) + qty, 6)
        pf["cash"] = round(float(pf.get("cash", 0)) - cost, 2)
    else:
        if pos is None or float(pos.get("shares", 0)) + 1e-9 < qty:
            raise TicketError("cannot record selling %s %s: the portfolio holds %s"
                              % (_str_num(qty), symbol, pos.get("shares", 0) if pos else 0))
        left = qty
        for lot in sorted(pos.get("lots", []), key=lambda l: l.get("date", "")):
            if left <= 1e-9:
                break
            take = min(left, float(lot["shares"]))
            per = float(lot["cost"]) / float(lot["shares"]) if float(lot["shares"]) else 0
            lot["cost"] = round(float(lot["cost"]) - per * take, 2)
            lot["shares"] = round(float(lot["shares"]) - take, 6)
            left -= take
        pos["lots"] = [l for l in pos.get("lots", []) if float(l["shares"]) > 1e-9]
        pos["shares"] = round(float(pos["shares"]) - qty, 6)
        if pos["shares"] <= 1e-9:
            pf["positions"].remove(pos)
        pf["cash"] = round(float(pf.get("cash", 0)) + cost, 2)
    write_json(portfolio_path, pf)
    return pf


def log_fill(state_path, now, today, symbol, side, qty, price, reason=None, broker_id=None):
    """A fill in the log, so trader-risk can count day trades (a buy and a sell the same day).
    reason: why an automatic exit sold ("flat", "stop", "trail"), as trader-backtest names them."""
    state = load_state(state_path)
    rec = {"at": ist_iso(now), "date": today, "status": "filled", "symbol": symbol.upper(), "side": side,
           "qty": _str_num(float(qty)), "price": float(price),
           "plain": "%s %s %s at %s" % (side.upper(), _str_num(float(qty)), symbol.upper(), _p(price))}
    if reason:
        rec["reason"] = reason
    if broker_id:
        rec["broker_order_id"] = str(broker_id)
    state.setdefault("orders", []).append(rec)
    write_json(state_path, state)


# ---------------------------------------------------------------- commands

def _clock(a):
    now = parse_now(getattr(a, "now", None))
    today = getattr(a, "today", None) or to_ist(now).date().isoformat()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", today):
        raise TicketError("--today wants a date like 2026-10-19")
    return now, today


def _load(a):
    doc = read_json(a.orders, "orders file (run trader-budget, or ticket.py flatten, first)")
    orders = doc.get("orders", doc) if isinstance(doc, dict) else doc
    if not isinstance(orders, list) or not orders:
        raise TicketError("no orders in %s" % a.orders)
    cfg = read_json(a.config, "config", required=False) or {}
    risk = read_json(a.risk, "risk check", required=False)
    state = load_state(a.state)
    now, today = _clock(a)
    return orders, cfg, risk, state, today, now


def _pick(orders, index):
    if index is None:
        raise TicketError("say which order: --index N")
    if not 1 <= index <= len(orders):
        raise TicketError("there is no order %d (there are %d)" % (index, len(orders)))
    return orders[index - 1]


def cmd_show(a):
    orders, cfg, risk, state, today, now = _load(a)
    picks = [(a.index, _pick(orders, a.index))] if a.index else list(enumerate(orders, 1))
    if a.json:
        out = [ticket_json(o, i, cfg, risk, state, today) for i, o in picks]
        print(json.dumps(out[0] if a.index else out, indent=2))
        return 0 if any(t["ready"] for t in out) else 1
    blocks, any_ready = [], False
    for i, o in picks:
        text, ready = render(o, i, len(orders), cfg, risk, state, today)
        blocks.append(text)
        any_ready = any_ready or ready
    print("\n\n".join(blocks))
    print("\nOne order at a time: a yes covers one ticket, never the batch. Education and tooling, "
          "not financial advice.")
    return 0 if any_ready else 1


def cmd_approve(a):
    orders, cfg, risk, state, today, now = _load(a)
    order = _pick(orders, a.index)
    ready, label, rv = status_of(order, risk, state, today)
    if not ready:
        raise TicketError("order %d is not ready: %s" % (a.index, label))
    ok, why = parse_yes(a.reply, order, [o.get("symbol", "") for o in orders])
    if not ok:
        print("Not recorded: %s. Ask the user again with the ticket for order %d." % (why, a.index))
        return 1
    loss, stop = max_loss(order)
    rec = {"at": ist_iso(now), "date": today, "index": a.index, "fingerprint": fingerprint(order),
           "symbol": str(order.get("symbol", "")).upper(), "side": order.get("side"),
           "qty": order.get("qty"), "kind": kind_of(order, rv), "max_loss": loss, "stop": stop, "target": target_of(order),
           "type": str(order.get("type", "market")), "plain": plain(order), "status": "approved", "reply": a.reply,
           "paper": bool(cfg.get("paper", True)), "broker": cfg.get("broker", "fyers")}
    state.setdefault("orders", []).append(rec)
    write_json(a.state, state)
    print("Recorded your yes for order %d: %s." % (a.index, plain(order)))
    if cfg.get("paper", True):
        print("Paper: nothing goes to FYERS. Get the latest price (trader-alerts: alerts.py quote %s) and record"
              % str(order.get("symbol", "")).upper())
        print("a pretend fill: ticket.py result --index %d --status paper --filled-qty %s --filled-price P"
              % (a.index, _str_num(order.get("qty"))))
    else:
        print("Now send it: ticket.py place --index %d. FYERS gets exactly:" % a.index)
        print(json.dumps(tool_input(order), indent=2))
        print("Claude's card shows Allow once / Deny for that command; Deny means: ticket.py result "
              "--index %d --status denied" % a.index)
    return 0


def cmd_decline(a):
    orders, cfg, risk, state, today, now = _load(a)
    order = _pick(orders, a.index)
    rec = {"at": ist_iso(now), "date": today, "index": a.index, "fingerprint": fingerprint(order),
           "symbol": str(order.get("symbol", "")).upper(), "side": order.get("side"),
           "plain": plain(order), "status": "declined", "reply": a.reply or "no"}
    state.setdefault("orders", []).append(rec)
    write_json(a.state, state)
    print("Recorded: you said no to order %d (%s). Nothing was sent." % (a.index, plain(order)))
    return 0


def cmd_result(a):
    orders, cfg, risk, state, today, now = _load(a)
    order = _pick(orders, a.index)
    fp = fingerprint(order)
    rec = latest(state, fp, today)
    if not rec or rec.get("status") != "approved":
        raise TicketError("order %d has no yes recorded today; a result can only follow an approval" % a.index)
    if a.status == "paper" and not (a.filled_qty and a.filled_price):
        raise TicketError("a paper result needs --filled-qty and --filled-price (the latest price)")
    if a.status == "paper" and not cfg.get("paper", True):
        raise TicketError("this is a live account (\"paper\": false): record what FYERS answered, not a paper fill")
    new = {"at": ist_iso(now), "date": today, "index": a.index, "fingerprint": fp, "symbol": rec["symbol"],
           "side": rec["side"], "plain": rec["plain"], "status": a.status}
    for k in ("qty", "kind", "max_loss", "stop", "target", "type"):
        if rec.get(k) is not None:
            new[k] = rec[k]
    new["product"] = str(order.get("product") or "INTRADAY").upper()   # a CNC buy is not closed at flat-by
    if a.broker_id:
        new["broker_order_id"] = a.broker_id
    if a.note:
        new["note"] = a.note
    state["orders"].append(new)
    write_json(a.state, state)
    print("Recorded order %d as %s." % (a.index, a.status))
    if a.status in ("placed", "paper") and a.filled_qty and a.filled_price:
        apply_fill(a.portfolio, cfg, rec["symbol"], rec["side"], a.filled_qty, a.filled_price, today)
        log_fill(a.state, now, today, rec["symbol"], rec["side"], a.filled_qty, a.filled_price)
        print("Added the fill to %s." % a.portfolio)
        if rec.get("kind") == "entry" and is_bracket(order):
            print("Next, the stop-loss: ticket.py protect --symbol %s --qty %s (its own check and yes)."
                  % (rec["symbol"], _str_num(float(a.filled_qty))))
    elif a.status == "placed":
        print("When it fills, record it: ticket.py fill --symbol %s --side %s --qty Q --price P"
              % (rec["symbol"], rec["side"]))
        if rec.get("kind") == "entry" and is_bracket(order):
            print("Once it fills, put the stop-loss in: ticket.py protect --symbol %s." % rec["symbol"])
    return 0


def cmd_fill(a):
    cfg = read_json(a.config, "config", required=False) or {}
    now = parse_now(a.now)
    date = a.date or to_ist(now).date().isoformat()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        raise TicketError("--date wants a date like 2026-10-19")
    pf = apply_fill(a.portfolio, cfg, a.symbol, a.side, a.qty, a.price, date)
    # typed in by hand for an order the app sent: tie it to that order, so the order watch
    # (live.py) does not record the same shares again
    bid = next((r["broker_order_id"] for r in reversed(open_orders(load_state(a.state), date))
                if str(r.get("symbol", "")).upper() == a.symbol.upper() and r.get("side") == a.side), None)
    log_fill(a.state, now, date, a.symbol, a.side, a.qty, a.price, broker_id=bid)
    print("Recorded %s %s %s at %s on %s in %s. Cash now %s." % (a.side, a.qty, a.symbol.upper(),
                                                                _money(a.price), date, a.portfolio,
                                                                _money(pf["cash"])))
    return 0


def cmd_flatten(a):
    cfg = read_json(a.config, "config", required=False) or {}
    sym = a.symbol.strip().upper()
    now, today = _clock(a)
    source = "FYERS positions"
    if a.qty is not None:
        qty = _f(a.qty)
        if qty is None or qty <= 0:
            raise TicketError("--qty wants the number of shares you hold, like --qty 8")
    else:
        pf = read_json(a.portfolio, "portfolio", required=False) or {}
        qty = sum(_f(p.get("shares", p.get("qty"))) or 0 for p in pf.get("positions", [])
                  if str(p.get("ticker") or p.get("symbol") or "").upper() == sym)
        source = a.portfolio
        if qty <= 1e-9:
            raise TicketError("nothing to flatten: no %s shares in %s. Check FYERS (fyers_api.py positions) "
                              "and pass --qty if you do hold some" % (sym, a.portfolio))
    plan = read_json(a.plan, "plan", required=False) or {}
    flat_by = (plan.get("flat_by") if str(plan.get("symbol", "")).upper() == sym else None) \
        or cfg.get("flat_by") or "15:00"
    order = {"symbol": sym, "side": "sell", "qty": _str_num(qty), "type": "market", "time_in_force": "day",
             "product": "INTRADAY",
             "why": "flat by %s IST: closes the %s day trade before the close (qty from %s)"
             % (flat_by, sym, source)}
    old = read_json(a.orders, "orders", required=False)
    replaced = len(old.get("orders", [])) if isinstance(old, dict) else 0
    doc = {"created_by": "trader-broker", "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "status": "proposed",
           "paper": bool(cfg.get("paper", True)),
           "note": "Flatten ticket. Nothing is placed until trader-risk passes it and you say yes in the chat.",
           "source": "ticket.py flatten %s on %s" % (sym, today), "orders": [order]}
    write_json(a.orders, doc)
    print("Flatten %s: %s (flat by %s IST)." % (sym, plain(order), flat_by))
    print("Wrote it to %s%s." % (a.orders, (" (it replaced %d earlier proposal%s)"
                                             % (replaced, "" if replaced == 1 else "s")) if replaced else ""))
    if a.qty is None:
        print("The qty comes from %s. Check it against FYERS (fyers_api.py positions) before you say yes." % source)
    print("Next:")
    print("  1. trader-risk: check.py. A sell that only closes what you hold is never blocked by the daily")
    print("     limits or the entry window.")
    print("  2. ticket.py show, then the user's yes for this one order.")
    stop_id = open_stop_id(read_json(getattr(a, "state", None), "broker state", required=False) or {}, sym, today)
    if stop_id:
        print("  3. The stop-loss for %s is open at FYERS (order %s). ticket.py place cancels it first and"
              % (sym, stop_id))
        print("     sends this sell only once it is gone, so both can never fill and leave you short.")
    else:
        print("  3. If a stop-loss for %s is still open at FYERS (fyers_api.py orders), cancel it FIRST with" % sym)
        print("     ticket.py cancel --broker-id ID. Otherwise both sells can fill and leave you short.")
    print("  4. Then ticket.py place --index 1. (FYERS also squares off INTRADAY positions itself near the")
    print("     close, with a charge.)")
    return 0


PLACE = fyers_api.place_order       # tests swap these
CANCEL = fyers_api.cancel_order
RESIZE = fyers_api.modify_qty
ORDERBOOK = fyers_api.orderbook
SLEEP = __import__("time").sleep


def open_stop_id(state, sym, today):
    """FYERS' id of today's stop-loss for sym that was placed and not cancelled or filled since, or None."""
    open_ids = []
    for r in state.get("orders", []):
        if rec_day(r) != today or str(r.get("symbol", "")).upper() != sym:
            continue
        bid = r.get("broker_order_id")
        if r.get("status") == "placed" and r.get("type") == "stop" and bid:
            open_ids.append(bid)
        elif r.get("status") in ("cancelled", "stop-filled", "rejected", "expired") and bid in open_ids:
            open_ids.remove(bid)
    return open_ids[-1] if open_ids else None


def _record(state_path, rec):
    state = load_state(state_path)
    state.setdefault("orders", []).append(rec)
    write_json(state_path, state)


# ---------------------------------------------------------------- what FYERS did with an order

ENDED = ("cancelled", "rejected", "expired")
NO_ANSWER = "could not reach FYERS"
STOP_TRIES = 3


_LOCK = threading.RLock()
_depth = [0]
LOCK_WAIT, LOCK_STALE = 20.0, 90.0


def one_at_a_time(fn):
    """The dashboard and a ticket.py in a terminal can both see the same fill: only one at a time
    may record it or send its stop-loss, and the other then reads what the first one wrote."""
    @functools.wraps(fn)
    def locked(paths, *args, **kw):
        path = str(paths["state"]) + ".lock"
        with _LOCK:
            if not _depth[0]:
                os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
                until = time.time() + LOCK_WAIT
                while True:
                    try:
                        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                        break
                    except (FileExistsError, PermissionError):
                        try:
                            if time.time() - os.path.getmtime(path) > LOCK_STALE:
                                os.remove(path)                  # left by a program that was killed
                                continue
                        except OSError:
                            pass
                        if time.time() > until:
                            raise TicketError("another program is using the order log (%s): try again" % path)
                        time.sleep(0.05)
            _depth[0] += 1
            try:
                return fn(paths, *args, **kw)
            finally:
                _depth[0] -= 1
                if not _depth[0]:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
    return locked


def filled_so_far(state, bid):
    """(shares, rupees) already recorded for one FYERS order."""
    q = v = 0.0
    for r in state.get("orders", []):
        if r.get("status") == "filled" and str(r.get("broker_order_id") or "") == str(bid):
            q += float(r.get("qty") or 0)
            v += float(r.get("qty") or 0) * float(r.get("price") or 0)
    return q, v


def open_orders(state, today):
    """Today's orders at FYERS whose story is not over: not fully recorded as filled, and FYERS
    has not said they ended. A cancel we sent is not the end: shares may have filled before it."""
    over = {str(r.get("broker_order_id")) for r in state.get("orders", []) if r.get("final")}
    out = []
    for r in state.get("orders", []):
        bid = r.get("broker_order_id")
        if r.get("status") != "placed" or not bid or rec_day(r) != today or str(bid) in over:
            continue
        if filled_so_far(state, bid)[0] + 1e-9 < float(r.get("qty") or 0) or not r.get("qty"):
            out.append(r)
    return out


@one_at_a_time
def settle(paths, cfg, now, today, rec, row):
    """Record what FYERS says about one order: only the shares not recorded yet, at their own
    price (FYERS gives the average), and how it ended. Safe to run any number of times.
    Returns the shares newly recorded."""
    bid = str(rec["broker_order_id"])
    word = row.get("status_word")
    state = load_state(paths["state"])
    done, value = filled_so_far(state, bid)
    total = _f(row.get("filledQty")) or 0.0
    if not total and word == "filled":
        total = _f(rec.get("qty")) or 0.0
    avg = _f(row.get("tradedPrice")) or 0.0
    is_stop = rec.get("type") == "stop"
    new = 0.0
    if total > done + 1e-9 and avg > 0:
        new = round(total - done, 6)
        price = round((avg * total - value) / new, 4) if done else avg
        if price <= 0:
            price = avg
        if rec["side"] == "sell":            # sold by hand and recorded already: never below zero
            pf = read_json(paths["portfolio"], "portfolio", required=False) or {}
            held = sum(float(p.get("shares") or 0) for p in pf.get("positions", [])
                       if str(p.get("ticker", "")).upper() == rec["symbol"])
            new = min(new, held)
        if new > 1e-9:
            apply_fill(paths["portfolio"], cfg, rec["symbol"], rec["side"], new, price, today)
            reason = None
            if is_stop:
                moved = any(r.get("status") == "stop-moved" and str(r.get("broker_order_id")) == bid
                            for r in state.get("orders", []))
                reason = "trail" if moved else "stop"
            log_fill(paths["state"], now, today, rec["symbol"], rec["side"], new, price, reason=reason, broker_id=bid)
    if is_stop and word == "filled":
        _mark(paths["state"], rec, now, today, "stop-filled", "FYERS stop-loss %s filled: SELL %s %s at %s" % (
            bid, _str_num(total), rec["symbol"], _p(avg)), row, price=avg)
    elif word in ENDED:
        _mark(paths["state"], rec, now, today, word, "FYERS reports order %s %s%s" % (
            bid, word, (" after %s of %s filled" % (_str_num(total), _str_num(rec.get("qty")))) if total else ""), row)
    elif word == "filled" and avg > 0 and filled_so_far(load_state(paths["state"]), bid)[0] + 1e-9 < total:
        _mark(paths["state"], rec, now, today, "settled", "FYERS order %s: some of its shares were recorded by hand"
              % bid, row)
    return new


def unanswered(state, today):
    """Orders we sent today that FYERS never answered, and that nobody has looked up since."""
    return [r for r in state.get("orders", []) if r.get("status") == "failed" and rec_day(r) == today
            and NO_ANSWER in str(r.get("note") or "") and not r.get("looked_up")]


@one_at_a_time
def find_unanswered(paths, now, today, book):
    """No answer is not a no: look for those orders in FYERS' order book. Found: it becomes a placed
    order with its id. Not there 10 seconds later: it never arrived."""
    state = load_state(paths["state"])
    known = {str(r.get("broker_order_id")) for r in state.get("orders", []) if r.get("broker_order_id")}
    kinds = {"market": (1, 2), "stop": (3, 4), "limit": (1,), "stop_limit": (4,)}
    changed = []
    for r in unanswered(state, today):
        row = next((o for o in book if str(o.get("id")) not in known
                    and fyers_api.plain_symbol(o.get("symbol", "")) == r["symbol"]
                    and o.get("side") == fyers_api.SIDES[r["side"]]
                    and (_f(o.get("qty")) or 0) == (_f(r.get("qty")) or -1)
                    and o.get("type") in kinds.get(r.get("type"), ())
                    and o.get("status_word") != "rejected"), None)
        if row:
            known.add(str(row["id"]))
            r["looked_up"] = "found"
            changed.append(dict({k: v for k, v in r.items() if k not in ("looked_up", "note")}, at=ist_iso(now),
                                status="placed", broker_order_id=str(row["id"]),
                                note="found in FYERS' order book after no answer"))
        else:
            sent = datetime.datetime.fromisoformat(r["at"]).astimezone(datetime.timezone.utc).replace(tzinfo=None)
            if (now - sent).total_seconds() >= 10:
                r["looked_up"] = "not there"
                changed.append(None)
    if changed:
        state["orders"].extend(c for c in changed if c)
        write_json(paths["state"], state)
    return [c for c in changed if c]


def _mark(state_path, rec, now, today, status, words, row, **more):
    """How an order ended, once: on the line that says so already (our own cancel), else a new one."""
    state = load_state(state_path)
    for r in state.get("orders", []):
        if str(r.get("broker_order_id") or "") == str(rec["broker_order_id"]) and r.get("status") == status:
            if not r.get("final"):
                r["final"] = True
                write_json(state_path, state)
            return
    line = {"at": ist_iso(now), "date": today, "status": status, "symbol": rec["symbol"], "side": rec.get("side"),
            "broker_order_id": rec["broker_order_id"], "plain": words, "final": True}
    if row.get("message"):
        line["note"] = row["message"]
    line.update(more)
    _record(state_path, line)


def levels(sym, state, plan, day):
    """(stop, target) for a position: from its own entry, so two open trades each keep theirs, even
    after another stock is planned; trader/plan.json only for what the entry does not say."""
    stop = target = None
    for r in (state or {}).get("orders", []):
        if str(r.get("symbol", "")).upper() == sym and r.get("kind") == "entry" and \
                r.get("status") in ("placed", "paper") and rec_day(r) == day:
            stop, target = _f(r.get("stop")) or stop, _f(r.get("target")) or target
    if plan and str(plan.get("symbol", "")).upper() == sym and str(plan.get("date") or day) == day:
        stop, target = stop or _f(plan.get("stop")), target or _f(plan.get("target"))
    return stop, target


def held_since(state, sym, day):
    """Unix time of the first buy of the shares held now (not of an earlier trade closed that day)."""
    held, since = 0.0, None
    for r in (state or {}).get("orders", []):
        if r.get("status") != "filled" or str(r.get("symbol", "")).upper() != sym or rec_day(r) != day:
            continue
        q = float(r.get("qty") or 0)
        if r.get("side") == "buy":
            if held <= 1e-9:
                try:
                    since = int(datetime.datetime.fromisoformat(str(r.get("at"))).timestamp())
                except ValueError:
                    since = None
            held += q
        else:
            held = max(0.0, held - q)
    return since


def shares_held(paths, sym):
    pf = read_json(paths["portfolio"], "portfolio", required=False) or {}
    return sum(float(p.get("shares") or 0) for p in pf.get("positions", [])
               if str(p.get("ticker", "")).upper() == sym)


def protected(state, entry_bid):
    """(shares, stop order id, refusals) for one entry's automatic stop-loss."""
    qty, sid, failed = 0.0, None, 0
    for r in state.get("orders", []):
        if str(r.get("for_entry") or "") != str(entry_bid):
            continue
        if r.get("status") == "placed":
            qty, sid = float(r.get("qty") or 0), r.get("broker_order_id")
        elif r.get("status") == "stop-resized":
            qty = float(r.get("qty") or 0)
        elif r.get("status") == "failed":
            failed += 1
    return qty, sid, failed


def send_stop(paths, now, today, sym, qty, stop, product="INTRADAY", for_entry=None, why=""):
    """Put a stop-loss (SL-M sell) at FYERS. Returns (order id or None, what happened)."""
    order = {"symbol": sym, "side": "sell", "qty": _str_num(float(qty)), "type": "stop", "stop_price": _p(stop),
             "time_in_force": "day", "product": product}
    base = {"date": today, "symbol": sym, "side": "sell", "type": "stop", "kind": "exit", "qty": order["qty"],
            "stop": float(stop), "product": product, "plain": plain(order) + why}
    if for_entry:
        base["for_entry"] = str(for_entry)
    try:
        res = PLACE(fyers_api.order_payload(order))
    except fyers_api.FyersError as e:
        _record(paths["state"], dict(base, at=ist_iso(now), status="failed", note=str(e)))
        return None, str(e)
    _record(paths["state"], dict(base, at=ist_iso(now), status="placed", broker_order_id=res.get("id") or "",
                                 note=res.get("message", "")))
    return res.get("id") or "", "sent"


@one_at_a_time
def guard_entry(paths, cfg, now, today, rec):
    """After an entry fills, wholly or partly: its stop-loss covers every filled share.
    Returns a line to show, or None when there is nothing to do. The stop is the one on the
    ticket you said yes to. A stop you cancelled yourself is not put back."""
    if cfg.get("paper", True) or not auto_stop(cfg) or rec.get("kind") != "entry" or rec.get("side") != "buy" \
            or not rec.get("stop") or str(rec.get("product") or "INTRADAY").upper() != "INTRADAY":
        return None
    state = load_state(paths["state"])
    sym, bid = rec["symbol"], rec["broker_order_id"]
    if any(str(r.get("for_entry") or "") == str(bid) for r in unanswered(state, today)):
        return None                              # one may be there already: look first, never send two
    want = min(filled_so_far(state, bid)[0], shares_held(paths, sym))
    have, sid, failed = protected(state, bid)
    if want <= have + 1e-9:
        return None
    if sid is None:
        if failed >= STOP_TRIES:
            return None
        if open_stop_id(state, sym, today):
            return None                          # you protected it by hand meanwhile
        oid, said = send_stop(paths, now, today, sym, want, rec["stop"], for_entry=bid)
        if oid is None:
            return ("STOP-LOSS NOT IN PLACE for %s: %s. You hold %s shares with no stop at FYERS: press STOP-LOSS, "
                    "or FLATTEN." % (sym, said, _str_num(want)))
        return "Stop-loss sent to FYERS: SELL %s %s, trigger %s (order id %s)." % (
            _str_num(want), sym, _p(rec["stop"]), oid or "?")
    if open_stop_id(state, sym, today) != sid:
        return None                              # it filled or was cancelled
    try:
        RESIZE(sid, int(want))
    except fyers_api.FyersError as e:
        return "The stop-loss for %s still covers %s of %s shares: FYERS did not change it (%s)." % (
            sym, _str_num(have), _str_num(want), e)
    _record(paths["state"], {"at": ist_iso(now), "date": today, "status": "stop-resized", "symbol": sym,
                             "for_entry": str(bid), "broker_order_id": sid, "qty": _str_num(want),
                             "plain": "stop-loss %s now covers %s shares" % (sid, _str_num(want))})
    return "The stop-loss for %s now covers all %s filled shares." % (sym, _str_num(want))


def clear_stop(paths, cfg, now, today, sym):
    """Before a market sell that closes a position: take its stop-loss off FYERS, or learn that it
    already sold. Raises TicketError when the sell must not go. Returns the stop price it had."""
    state = load_state(paths["state"])
    sid = open_stop_id(state, sym, today)
    if not sid:
        return None
    rec = next(r for r in reversed(state["orders"]) if r.get("broker_order_id") == sid and r.get("status") == "placed")
    refused = None
    try:
        CANCEL(sid)
    except fyers_api.FyersError as e:
        refused = e
    try:
        row = next((o for o in ORDERBOOK() if str(o.get("id")) == str(sid)), None)
    except fyers_api.FyersError:
        row = None
    if row:
        settle(paths, cfg, now, today, rec, row)
    word = (row or {}).get("status_word")
    if word == "filled":
        raise TicketError("the stop-loss %s already sold %s; nothing more was sent" % (sid, sym))
    if refused and word not in ENDED:
        raise TicketError("FYERS did not cancel the stop-loss %s (%s), so this sell was not sent: both could fill "
                          "and leave you short. Try again" % (sid, refused))
    if not refused and word not in ENDED:
        _record(paths["state"], {"at": ist_iso(now), "date": today, "status": "cancelled", "symbol": sym,
                                 "broker_order_id": sid, "plain": "cancel the stop-loss %s before the sell" % sid})
    moved = [r for r in load_state(paths["state"])["orders"]
             if r.get("status") == "stop-moved" and r.get("broker_order_id") == sid]
    return float(moved[-1]["price"]) if moved else _f(rec.get("stop"))


def cmd_place(a):
    """Send ONE approved order to FYERS. The guard: live config, trader-risk PASS for this exact
    order today, and the user's yes recorded today and not used yet."""
    orders, cfg, risk, state, today, now = _load(a)
    order = _pick(orders, a.index)
    fp = fingerprint(order)
    if cfg.get("paper", True):
        raise TicketError("\"paper\" is true, so nothing goes to FYERS. Record a pretend fill instead: "
                          "ticket.py result --index %d --status paper --filled-qty Q --filled-price P" % a.index)
    rv, why = risk_verdict(risk, fp, today)
    if rv is None or rv.get("verdict") != "PASS":
        raise TicketError("order %d has no trader-risk PASS today%s; nothing was sent"
                          % (a.index, (": " + why) if why else ""))
    rec = latest(state, fp, today)
    if not rec or rec.get("status") != "approved":
        raise TicketError("order %d has no unused yes recorded today (ticket.py approve first); nothing was sent"
                          % a.index)
    try:
        body = fyers_api.order_payload(order)
    except fyers_api.FyersError as e:
        raise TicketError("order %d cannot go to FYERS: %s; nothing was sent" % (a.index, e))
    base = {"date": today, "index": a.index, "fingerprint": fp, "symbol": rec["symbol"], "side": rec["side"],
            "plain": rec["plain"], "product": body["productType"]}
    for k in ("qty", "kind", "max_loss", "stop", "target", "type"):
        if rec.get(k) is not None:
            base[k] = rec[k]
    paths = {"portfolio": a.portfolio, "state": a.state}
    closing = rec["side"] == "sell" and rec.get("type") == "market"
    old_stop = None
    if closing:
        old_stop = clear_stop(paths, cfg, now, today, rec["symbol"])
        held = shares_held(paths, rec["symbol"])
        if old_stop is not None and held + 1e-9 < body["qty"]:
            raise TicketError("the stop-loss sold some of your %s first: %s left, and this order sells %d. Nothing was "
                              "sent; flatten again for the rest" % (rec["symbol"], _str_num(held), body["qty"]))
    try:
        res = PLACE(body)
    except fyers_api.FyersError as e:
        _record(a.state, dict(base, at=ist_iso(now), status="failed", note=str(e)))
        if NO_ANSWER in str(e):
            # no answer is not a no: the order may have arrived before the connection dropped
            print("No answer from FYERS for order %d: %s. Recorded as failed; your yes is used up." % (a.index, e))
            print("It MAY still have reached FYERS: check fyers_api.py orders and fyers_api.py positions "
                  "before anything else. This exact order is not sent again today.")
            if old_stop is not None:
                print("Its stop-loss was already cancelled: until you know, treat %s as unprotected." % rec["symbol"])
        else:
            print("FYERS refused order %d: %s. Recorded as failed." % (a.index, e))
            if old_stop is not None:             # it is certain nothing was sold: put the stop back
                oid, said = send_stop(paths, now, today, rec["symbol"], shares_held(paths, rec["symbol"]), old_stop,
                                      why=" (put back: the sell was refused)")
                print("Put the stop-loss back at %s (order id %s)." % (_p(old_stop), oid) if oid is not None else
                      "The stop-loss could NOT be put back (%s): %s has no stop at FYERS." % (said, rec["symbol"]))
        return 1
    bid = res.get("id") or ""
    placed = dict(base, at=ist_iso(now), status="placed", broker_order_id=bid, note=res.get("message", ""))
    _record(a.state, placed)
    print("Placed order %d at FYERS: %s (order id %s)." % (a.index, plain(order), bid or "?"))
    word, total = None, 0.0
    for attempt in range(a.wait):
        try:
            book = ORDERBOOK()
        except fyers_api.FyersError:
            book = []
        row = next((o for o in book if str(o.get("id")) == bid), None)
        if row:
            word = row.get("status_word")
            settle(paths, cfg, now, today, placed, row)
            total = filled_so_far(load_state(a.state), bid)[0]
            said = guard_entry(paths, cfg, now, today, placed)
            if said:
                print(said)
            if word in ENDED:
                print("FYERS reports the order %s: %s" % (word, row.get("message", "")))
                if not total:
                    return 1
                break
            if word == "filled" or (word == "pending" and rec.get("type") in ("stop", "limit", "stop_limit")):
                break                      # done, or a resting order: it is placed, not filled
        if attempt + 1 < a.wait:
            SLEEP(1)
    want = float(body["qty"])
    if total:
        _, value = filled_so_far(load_state(a.state), bid)
        print("Filled: %s %s%s %s at %s. Added to %s." % (
            rec["side"], _str_num(total), "" if total + 1e-9 >= want else " of %s" % _str_num(want), rec["symbol"],
            _p(value / total), a.portfolio))
    if total + 1e-9 < want and word not in ENDED:
        print("Status at FYERS: %s, %s of %s filled. The dashboard records the rest as it fills (or run "
              "live.py check)." % (word or "not in the order book yet", _str_num(total), _str_num(want)))
        if rec.get("type") == "market":
            print("FYERS turns market orders into price-protected ones: in a fast market part of it can wait.")
    if rec.get("kind") == "entry" and is_bracket(order) and not auto_stop(cfg):
        print("Next, the stop-loss: ticket.py protect --symbol %s --qty %s (its own check and yes)."
              % (rec["symbol"], _str_num(total or want)))
    return 0


def cmd_cancel(a):
    """Cancel one open FYERS order (the stop-loss before a flatten) and log it."""
    cfg = read_json(a.config, "config", required=False) or {}
    now, today = _clock(a)
    if cfg.get("paper", True):
        raise TicketError("\"paper\" is true: there are no FYERS orders to cancel")
    state = load_state(a.state)
    sym = next((str(r.get("symbol", "")).upper() for r in reversed(state.get("orders", []))
                if r.get("broker_order_id") == a.broker_id), "")
    try:
        res = CANCEL(a.broker_id)
    except fyers_api.FyersError as e:
        raise TicketError("FYERS did not cancel %s: %s" % (a.broker_id, e))
    _record(a.state, {"at": ist_iso(now), "date": today, "status": "cancelled", "symbol": sym,
                      "broker_order_id": a.broker_id, "plain": "cancel FYERS order %s%s" % (
                          a.broker_id, (" (" + sym + ")") if sym else ""), "note": res.get("message", "")})
    print("Cancelled FYERS order %s%s." % (a.broker_id, (" for " + sym) if sym else ""))
    return 0


def cmd_protect(a):
    """After the entry fills: the stop-loss as its own ticket (an SL-M sell at the plan's stop)."""
    cfg = read_json(a.config, "config", required=False) or {}
    sym = a.symbol.strip().upper()
    now, today = _clock(a)
    plan = read_json(a.plan, "plan", required=False) or {}
    known = read_json(getattr(a, "state", None), "broker state", required=False) or {}
    stop = _f(a.stop) if a.stop else (levels(sym, known, plan, today)[0] or
                                      (_f(plan.get("stop")) if str(plan.get("symbol", "")).upper() == sym else None))
    if not stop or stop <= 0:
        raise TicketError("no stop for %s: pass --stop P, or make the plan with trader-exit" % sym)
    if a.qty is not None:
        qty = _f(a.qty)
    else:
        pf = read_json(a.portfolio, "portfolio", required=False) or {}
        qty = sum(_f(p.get("shares", p.get("qty"))) or 0 for p in pf.get("positions", [])
                  if str(p.get("ticker") or p.get("symbol") or "").upper() == sym)
    if not qty or qty <= 0 or abs(qty - round(qty)) > 1e-9:
        raise TicketError("protect needs the whole shares you hold: --qty N (fyers_api.py positions)")
    there = open_stop_id(known, sym, today)
    if there and not cfg.get("paper", True):
        raise TicketError("%s already has a stop-loss at FYERS (order %s). Two would both sell: cancel that one first "
                          "(ticket.py cancel --broker-id %s)" % (sym, there, there))
    order = {"symbol": sym, "side": "sell", "qty": _str_num(qty), "type": "stop", "stop_price": _p(stop),
             "time_in_force": "day", "product": "INTRADAY",
             "why": "the stop-loss for the %s day trade: sells %s shares if the price trades at or under %s"
             % (sym, _str_num(qty), _p(stop))}
    doc = {"created_by": "trader-broker", "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "status": "proposed",
           "paper": bool(cfg.get("paper", True)),
           "note": "Stop-loss ticket. Nothing is placed until trader-risk passes it and you say yes in the chat.",
           "source": "ticket.py protect %s on %s" % (sym, today), "orders": [order]}
    write_json(a.orders, doc)
    print("Stop-loss for %s: %s." % (sym, plain(order)))
    print("Wrote it to %s. Next: check.py, ticket.py show, the user's yes, then ticket.py place." % a.orders)
    print("An SL-M order triggers at %s and then sells near the market. FYERS puts a price limit on market orders"
          % _p(stop))
    print("(market price protection), so in a fast drop it can fill lower, or only partly: watch the position.")
    return 0


def cmd_log(a):
    state = load_state(a.state)
    now, today = _clock(a)
    rows = [r for r in state.get("orders", []) if a.all or rec_day(r) == today]
    if not rows:
        print("No decisions recorded%s." % ("" if a.all else " today"))
        return 1
    for r in rows:
        extra = (" id " + r["broker_order_id"]) if r.get("broker_order_id") else ""
        reply = (' reply "%s"' % r["reply"]) if r.get("reply") and r["status"] in ("approved", "declined") else ""
        loss = (" max loss %s" % _money(r["max_loss"])) if r.get("max_loss") is not None and r["status"] in ("placed", "paper") else ""
        idx = ("#%s" % r["index"]) if r.get("index") is not None else "  "
        print("%s  %s %-9s %s%s%s%s" % (r.get("at"), idx, r.get("status"), r.get("plain"), reply, loss, extra))
    placed = sum(1 for r in rows if r.get("status") in ("placed", "paper"))
    print("%d placed%s." % (placed, "" if a.all else " today"))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Order tickets and your yes (trader-broker). Sends an order to FYERS only with place, after your yes.")
    sub = ap.add_subparsers(dest="cmd")

    def clock(p):
        p.add_argument("--now", help="pretend it is this India time (IST), e.g. \"2026-10-19 10:15\"")
        p.add_argument("--today", help="YYYY-MM-DD (default: today in India)")

    def common(p):
        p.add_argument("--orders", default="trader/orders.json")
        p.add_argument("--config", default="trader/config.json")
        p.add_argument("--risk", default="trader/state/risk.json")
        p.add_argument("--state", default="trader/state/broker.json")
        clock(p)

    p = sub.add_parser("show", help="render the tickets")
    common(p)
    p.add_argument("--index", type=int)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("approve", help="record the user's explicit yes for one order")
    common(p)
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--reply", required=True, help="the user's reply, word for word")
    p = sub.add_parser("decline", help="record a no")
    common(p)
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--reply")
    p = sub.add_parser("result", help="record what happened: placed, denied, failed, or a paper fill")
    common(p)
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--status", required=True, choices=["placed", "denied", "failed", "paper"])
    p.add_argument("--broker-id")
    p.add_argument("--note")
    p.add_argument("--filled-qty")
    p.add_argument("--filled-price")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p = sub.add_parser("place", help="LIVE: send one approved order to FYERS")
    common(p)
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p.add_argument("--wait", type=int, default=3, help="seconds to look for the fill (default 3)")
    p = sub.add_parser("cancel", help="LIVE: cancel one open FYERS order by id")
    p.add_argument("--broker-id", required=True)
    p.add_argument("--config", default="trader/config.json")
    p.add_argument("--state", default="trader/state/broker.json")
    clock(p)
    p = sub.add_parser("fill", help="record a fill in trader/portfolio.json")
    p.add_argument("--symbol", required=True)
    p.add_argument("--side", required=True, choices=["buy", "sell"])
    p.add_argument("--qty", required=True)
    p.add_argument("--price", required=True)
    p.add_argument("--date", help="YYYY-MM-DD (default: today in India)")
    p.add_argument("--now")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p.add_argument("--config", default="trader/config.json")
    p.add_argument("--state", default="trader/state/broker.json")
    p = sub.add_parser("flatten", help="a sell ticket that closes a symbol's position by flat_by")
    p.add_argument("--symbol", required=True)
    p.add_argument("--qty", help="shares you hold, from get_positions (default: trader/portfolio.json)")
    p.add_argument("--orders", default="trader/orders.json", help="where the ticket is written")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p.add_argument("--plan", default="trader/plan.json")
    p.add_argument("--config", default="trader/config.json")
    p.add_argument("--state", default="trader/state/broker.json")
    clock(p)
    p = sub.add_parser("protect", help="the stop-loss ticket for a filled entry (an SL-M sell)")
    p.add_argument("--symbol", required=True)
    p.add_argument("--qty", help="shares you hold, from get_positions (default: trader/portfolio.json)")
    p.add_argument("--stop", help="the stop price (default: the entry's own stop, else the plan's)")
    p.add_argument("--orders", default="trader/orders.json", help="where the ticket is written")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p.add_argument("--plan", default="trader/plan.json")
    p.add_argument("--config", default="trader/config.json")
    p.add_argument("--state", default="trader/state/broker.json")
    clock(p)
    p = sub.add_parser("log", help="today's decisions")
    p.add_argument("--state", default="trader/state/broker.json")
    clock(p)
    p.add_argument("--all", action="store_true")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        return {"show": cmd_show, "approve": cmd_approve, "decline": cmd_decline, "result": cmd_result,
                "fill": cmd_fill, "flatten": cmd_flatten, "protect": cmd_protect, "log": cmd_log,
                "place": cmd_place, "cancel": cmd_cancel}[a.cmd](a)
    except TicketError as e:
        print("ticket.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
