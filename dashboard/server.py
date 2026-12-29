#!/usr/bin/env python3
"""The day-trader dashboard: a local web app over the pack's own tools. Standard library only.

    python3 dashboard/server.py                      # live: your trader/ folder, FYERS or Yahoo data
    python3 dashboard/server.py --demo               # demo: replays a real session from the test data
    python3 dashboard/server.py --workdir ~/trading --port 8765

Open http://127.0.0.1:8765. It listens on 127.0.0.1 only: nothing on your
network can reach it, and it never needs to.

How it works. Every number on the screen comes from the pack's tools: the
scanner, entry timer, exit planner, time machine, budget, risk check, ticket
and alerts run as they do from the command line, in your working folder, and
the dashboard shows their JSON. Orders keep the pack's gates: trader-risk PASS
for that exact order, your typed "yes" (recorded word for word), then a second
confirm before ticket.py place sends it to FYERS. In paper mode (the default)
nothing goes to FYERS: the "fill" is the latest price, and the app sells at the
stop, the target or flat-by. Live, a filled entry's stop-loss is sent by itself
under the same yes; the ticket says so.

Demo mode replays Monday 2026-10-19 from tests/fixtures (real 5-minute charts
of 234 US stocks, moved onto the NSE clock), with a clock you can play, pause
and scrub. The saved charts cover the opening hour: 9:15 to 10:45. Its state lives in its own folder (default ./trader-demo).

Education and tooling, not financial advice.
"""

import argparse
import collections
import datetime
import gzip
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import socketserver
import traceback
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
FIX = os.path.join(ROOT, "tests", "fixtures")
IST = datetime.timedelta(hours=5, minutes=30)
TOOLS = {
    "scan": os.path.join(ROOT, "trader-scanner", "scan.py"),
    "entry": os.path.join(ROOT, "trader-entry", "entry.py"),
    "exit": os.path.join(ROOT, "trader-exit", "exit.py"),
    "tm": os.path.join(ROOT, "trader-timemachine", "timemachine.py"),
    "size": os.path.join(ROOT, "trader-budget", "size.py"),
    "risk": os.path.join(ROOT, "trader-risk", "check.py"),
    "ticket": os.path.join(ROOT, "trader-broker", "ticket.py"),
    "alerts": os.path.join(ROOT, "trader-alerts", "alerts.py"),
    "news": os.path.join(ROOT, "trader-news", "news.py"),
    "facts": os.path.join(ROOT, "trader-analyst", "facts.py"),
    "backtest": os.path.join(ROOT, "trader-backtest", "backtest.py"),
}
# The tools print ₹: on Windows a pipe's default encoding cannot, so every tool runs in UTF-8 mode.
UTF8 = {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
DEMO_DAY = datetime.date(2026, 10, 19)
DEMO_END = datetime.time(10, 45)           # the saved charts run to 10:05 (TSLA to 10:43)
DEMO_CLOSE = datetime.time(15, 30)         # the clock can be set up to the close, to see flat-by
DEMO_SCAN_END = "10:05"
DEMO = {
    "wall": os.path.join(FIX, "trader-scanner", "wall5m-2026-10-19.json.gz"),
    "tm": {"TSLA": os.path.join(FIX, "trader-timemachine", "TSLA-60d5m.json.gz")},
    "news": os.path.join(FIX, "trader-news"),
    "news_now": "2026-10-19T14:15:00+00:00",
    "analyst": os.path.join(FIX, "trader-analyst"),
    "favorites": ["TSLA", "AAPL", "NVDA", "AMD", "META", "MSFT", "AMZN", "GOOGL", "NFLX", "JPM"],
}


LIVE_FAVORITES = ["RELIANCE", "HDFCBANK", "ICICIBANK", "INFY", "TCS", "SBIN", "BHARTIARTL", "ITC", "LT", "AXISBANK"]


def load_module(folder, name):
    path = os.path.join(ROOT, folder, name + ".py")
    spec = importlib.util.spec_from_file_location("dash_" + name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


alerts_mod = load_module("trader-alerts", "alerts")
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "trader-broker"))
import market as market_mod  # noqa: E402  (dashboard/market.py: the Market Now panel's arithmetic)
import trail as trail_mod  # noqa: E402  (trader-broker/trail.py: the trailing stop)
import flat as flat_mod    # noqa: E402  (trader-broker/flat.py: paper trades closed at flat-by)
import paper as paper_mod  # noqa: E402  (trader-broker/paper.py: paper stops and targets)
import live as live_mod    # noqa: E402  (trader-broker/live.py: what FYERS did with live orders)
import ticket as ticket_mod  # noqa: E402  (trader-broker/ticket.py: the tickets and the fill log)
import fyers_api as fyers  # noqa: E402  (the one copy the scanner, the tickets and the stops also use)
scan_mod = load_module("trader-scanner", "scan")
bt_mod = load_module("trader-backtest", "backtest")     # its FYERS charge rates, for paper and live P&L


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None, microsecond=0)


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def write_json(path, data):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())   # never shared by two writers
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    fyers.replace_file(tmp, path)                # waits out Windows when a tool has the file open


class ToolError(Exception):
    pass


# ---------------------------------------------------------------- charges on a closed trade

def order_brokerage(value, prime):
    """FYERS' intraday brokerage on one order: Rs 20 or 0.03%, whichever is less (on Prime, Rs 15 or 0.03%)."""
    c = bt_mod.CHARGES
    return min(c["brokerage_prime"] if prime else c["brokerage_cap"], c["brokerage_pct"] * value)


def trade_charges(buy_value, sell_value, buy_brokerage, sell_brokerage):
    """Charges on one closed intraday trade, with trader-backtest's rates and its shape.
    For one buy closed by one sell this is exactly backtest.charges(). The brokerage comes
    in separately because it is charged per ORDER: a buy closed by two sells pays its
    brokerage once, shared between the two trades by shares."""
    c = bt_mod.CHARGES
    brokerage = buy_brokerage + sell_brokerage
    turnover = buy_value + sell_value
    stt = c["stt_sell"] * sell_value
    exchange = c["exchange"] * turnover
    sebi = c["sebi"] * turnover
    ipft = c["ipft"] * turnover
    stamp = c["stamp_buy"] * buy_value
    gst = c["gst"] * (brokerage + exchange + sebi + ipft)
    total = brokerage + stt + exchange + sebi + ipft + stamp + gst
    return {"brokerage": round(brokerage, 2), "stt": round(stt, 2), "exchange": round(exchange, 2),
            "sebi": round(sebi + ipft, 2), "stamp": round(stamp, 2), "gst": round(gst, 2), "total": round(total, 2)}


# ---------------------------------------------------------------- the clock

class Clock:
    """Real time, or in demo a replay clock you can play, pause and scrub (IST)."""

    def __init__(self, demo):
        self.demo = demo
        self.sim = datetime.datetime.combine(DEMO_DAY, datetime.time(9, 50))
        self.playing = False
        self.speed = 10.0
        self._last = time.monotonic()
        self.lock = threading.Lock()

    def ist(self):
        if not self.demo:
            return utcnow() + IST
        with self.lock:
            now = time.monotonic()
            if self.playing:
                was = self.sim
                self.sim += datetime.timedelta(seconds=(now - self._last) * self.speed)
                end = datetime.datetime.combine(DEMO_DAY, DEMO_END)
                if was < end <= self.sim:              # the saved charts end here: stop the replay
                    self.sim, self.playing = end, False
                close = datetime.datetime.combine(DEMO_DAY, DEMO_CLOSE)
                if self.sim >= close:
                    self.sim, self.playing = close, False
            self._last = now
            return self.sim.replace(microsecond=0)

    def utc(self):
        return self.ist() - IST

    def set(self, hhmm=None, playing=None, speed=None):
        with self.lock:
            self.ist_unlocked_tick()
            if hhmm:
                h, m = [int(x) for x in hhmm.split(":")[:2]]
                t = datetime.datetime.combine(DEMO_DAY, datetime.time(h, m))
                lo = datetime.datetime.combine(DEMO_DAY, datetime.time(9, 0))
                hi = datetime.datetime.combine(DEMO_DAY, DEMO_CLOSE)   # past 10:45 on purpose: flat-by
                self.sim = min(max(t, lo), hi)
            if playing is not None:
                self.playing = bool(playing)
            if speed:
                self.speed = max(1.0, min(600.0, float(speed)))
            self._last = time.monotonic()

    def ist_unlocked_tick(self):
        now = time.monotonic()
        if self.playing:
            self.sim += datetime.timedelta(seconds=(now - self._last) * self.speed)
        self._last = now

    def now_arg(self):
        return self.ist().strftime("%Y-%m-%d %H:%M")


# ---------------------------------------------------------------- the app

# ---------------------------------------------------------------- symbol search (the Favourites box)

def read_universe(path):
    """trader/universe.txt (one SYMBOL|Company name a line, from scan.py universe) -> [(SYM, name)]."""
    out = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            sym, _, name = line.strip().partition("|")
            sym = sym.strip().upper()
            if sym and not sym.startswith("#"):
                out.append((sym, " ".join(name.split())))
    return out


def search_symbols(rows, q, limit=10):
    """Up to `limit` (SYM, name) for what is typed, best first:
    the exact symbol, then symbols that start with it, then company names with a word that starts
    with it, then symbols and names that merely contain it. Shorter symbols first within each."""
    q = " ".join(str(q or "").split()).upper()
    if not q:
        return []
    ql = q.lower()
    hits = []
    for sym, name in rows:
        nl = name.lower()
        if sym == q:
            rank = 0
        elif sym.startswith(q):
            rank = 1
        elif nl.startswith(ql) or (" " + ql) in (" " + nl.replace("(", " ").replace("-", " ")):
            rank = 2
        elif q in sym:
            rank = 3
        elif ql in nl:
            rank = 4
        else:
            continue
        hits.append((rank, len(sym), sym, name))
    hits.sort()
    return [(sym, name) for _, _, sym, name in hits[:limit]]


# ---------------------------------------------------------------- news as stories (the Pulse layout)

NEWS_STOP = set("""a an and are as at be but by for from has have in into is it its of on or over than that the
their this to up was were will with after amid about new says say said more most what why how who as
vs via per not no can could may just now all out off our your you his her they them which while when
stock stocks share shares market markets inc ltd limited co corp company today week year next one two first
here heres back big top get gets like also amp update updates live""".split())


def _news_words(title):
    w = "".join(ch.lower() if ch.isalnum() else " " for ch in str(title or "")).split()
    return [x for x in w if len(x) > 2 and x not in NEWS_STOP and not x.isdigit()]


def pulse(items, related_max=3, trending_max=8):
    """Group headlines that tell the same story, the way Zerodha Pulse does: the newest item leads,
    other outlets' versions sit under it. Two items are one story when they share the same link or
    at least half the significant words of the shorter title (and three or more of them).
    Returns {"stories": [{lead, related, more, words, symbols}], "trending": [[word, stories]]}."""
    stories = []
    for it in sorted(items or [], key=lambda i: str(i.get("time") or ""), reverse=True):
        ws = set(_news_words(it.get("title")))
        home = None
        for st in stories:
            if it.get("link") and it.get("link") == st["lead"].get("link"):
                home = st
                break
            common = len(ws & st["_words"])
            if ws and common >= 3 and common >= 0.5 * min(len(ws), len(st["_words"])):
                home = st
                break
        if home is None:
            stories.append({"lead": it, "related": [], "_words": ws})
        elif it.get("link") != home["lead"].get("link") and \
                all(it.get("link") != r.get("link") for r in home["related"]):
            home["related"].append(it)
    count = collections.Counter()
    for st in stories:
        words = set(st["_words"])
        for r in st["related"]:
            words |= set(_news_words(r.get("title")))
        syms = set()
        for i in [st["lead"]] + st["related"]:
            syms |= {str(x).upper() for x in (i.get("touches") or ([i["ticker"]] if i.get("ticker") else []))}
        st["symbols"] = sorted(syms)
        words -= {x.lower() for x in syms}                      # a ticker is a symbol chip, not a word
        st["words"] = sorted(words)
        count.update(words)
    out = []
    for st in stories:
        rel = st["related"]
        out.append({"lead": st["lead"], "related": rel[:related_max], "more": max(0, len(rel) - related_max),
                    "words": st["words"], "symbols": st["symbols"]})
    trending = [[w, n] for w, n in sorted(count.items(), key=lambda kv: (-kv[1], kv[0])) if n >= 2][:trending_max]
    return {"stories": out, "trending": trending}


fut_sleep = time.sleep          # tests swap this


class App:
    def __init__(self, workdir, demo, port):
        self.demo = demo
        self.port = port
        self.workdir = os.path.abspath(workdir)
        os.makedirs(os.path.join(self.workdir, "trader", "state"), exist_ok=True)
        os.chdir(self.workdir)                 # the tools and fyers_api read trader/... from here
        self.clock = Clock(demo)
        self.cache = {}
        self.panels = {}                       # which source each panel's data came from last
        self.scan_job = None
        self.market_lock = threading.Lock()            # one market refresh at a time
        self.market_doc = None
        self.market_samples = collections.deque(maxlen=60)
        self.fut = {"contracts": {}, "day": None, "tried": 0, "read": {}, "asked": 0, "thread": None, "round_at": None,
                    "done": 0, "round": 0, "error": None}
        self.oi = {"at": 0, "doc": None, "trend": []}
        self._sectors = {"at": 0, "rows": {}, "note": None}
        self.lock = threading.Lock()
        # One writer at a time for trader/portfolio.json and the fill log: the background checks
        # (flat-by, the trailing stop) and the ticket tools both read, change and rewrite them,
        # and two doing that at once could drop a yes or a fill.
        self.book_lock = threading.RLock()
        self.symbols_lock = threading.Lock()          # one download of NSE's list at a time
        self._symbols = None                          # (file, mtime, rows, complete)
        self._symbols_tried = False                   # tried to download NSE's list this run
        self._wall = None
        self._first_run()
        self.trail_log = []
        threading.Thread(target=self._trail_loop, daemon=True).start()

    # ------------------------------------------------ the trailing stop

    def trail_once(self):
        """One look at every open position (trader-broker/trail.py), when the config turns it on."""
        cfg = self.config()
        if not trail_mod.enabled(cfg):
            return {}
        with self.book_lock:
            return trail_mod.check(
                cfg, self.clock.utc(),
                bars_for=lambda s: [b for b in self.chart(s)["bars"]],
                price_for=lambda s: self.chart(s)["price"],
                log=self._say)

    def _say(self, m):
        self.trail_log.append(m)
        del self.trail_log[:-50]

    def _day_bars(self, sym, day):
        """A stock's 5-minute candles for today, or for an earlier day a trade was left open on."""
        today = self.clock.ist().date()
        if day == today or self.demo:
            return self.chart(sym)["bars"]
        return self.chart(sym, rng="5d" if (today - day).days <= 4 else "1mo")["bars"]

    def paper_once(self):
        """Paper trades at their stop or target are sold (trader-broker/paper.py), by the backtest's rules."""
        cfg = self.config()
        if not cfg.get("paper", True):
            return []
        with self.book_lock:
            return paper_mod.check(cfg, self.clock.utc(), self._day_bars,
                                   price_for=lambda s: self.chart(s)["price"], log=self._say)

    def live_once(self):
        """What FYERS did with today's live orders (trader-broker/live.py): late and part fills are
        recorded, a filled entry gets its stop-loss, and an unprotected position is flagged."""
        cfg = self.config()
        if cfg.get("paper", True) or self.demo or not fyers.load_token():
            return {}
        with self.book_lock:
            return live_mod.check(cfg, self.clock.utc(), price_for=lambda s: self.chart(s)["price"], log=self._say)

    def flat_once(self):
        """Paper trades still open at flat-by (today's, or left open from an earlier day) are sold at
        that day's 15:00 price (trader-broker/flat.py). Runs on its own, trailing stop on or off."""
        cfg = self.config()
        if not cfg.get("paper", True):
            return []
        with self.book_lock:
            return flat_mod.check(cfg, self.clock.utc(), self._day_bars,
                                  price_for=lambda s: self.chart(s)["price"], log=self._say)

    def _trail_loop(self):
        while True:
            for step, name in ((self.live_once, "live"), (self.paper_once, "paper"), (self.flat_once, "flat"),
                               (self.trail_once, "trail")):
                try:
                    step()
                except Exception as e:               # never stop the loop: say it and try again
                    self.trail_log.append("%s: %s" % (name, e))
            time.sleep(1.0 if self.demo else 5.0)

    def settings(self, body):
        """The on/off switches the dashboard can set in trader/config.json."""
        path = os.path.join("trader", "config.json")
        c = read_json(path, {}) or {}
        if "trailing_stop" in body:
            c["trailing_stop"] = bool(body["trailing_stop"])
        write_json(path, c)
        return self.status()

    # ------------------------------------------------ first run

    def _first_run(self):
        """A config from the example (paper, ₹1 lakh, ₹500 max loss) and starter favourites, if missing."""
        cfg = os.path.join("trader", "config.json")
        if not os.path.exists(cfg):
            shutil.copy(os.path.join(ROOT, "trader-budget", "config.example.json"), cfg)
        fav = os.path.join("trader", "favorites.txt")
        if not os.path.exists(fav):
            with open(fav, "w") as fh:
                fh.write("\n".join(DEMO["favorites"] if self.demo else LIVE_FAVORITES) + "\n")

    def wall(self):
        if self._wall is None:
            with gzip.open(DEMO["wall"], "rt", encoding="utf-8") as fh:
                self._wall = json.load(fh)
        return self._wall

    def demo_chart_file(self, sym):
        """The day's chart for one symbol as its own file, cut at the replay clock."""
        doc = self.wall().get(sym)
        if not doc:
            raise ToolError("the demo has no chart for %s" % sym)
        path = os.path.join("trader", "demo-charts", "%s.json" % sym)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_json(path, doc)
        return path

    # ------------------------------------------------ running the tools

    def run(self, tool, args, want_json=True, timeout=180, env=None):
        cmd = [sys.executable, TOOLS[tool]] + [str(a) for a in args]
        e = dict(os.environ, **UTF8)
        if self.demo:
            e["TRADER_DATA_SOURCE"] = "yahoo"      # demo data is offline anyway: never touch FYERS
        if env:
            e.update(env)
        try:
            p = subprocess.run(cmd, cwd=self.workdir, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=timeout, env=e)
        except subprocess.TimeoutExpired:
            raise ToolError("%s took longer than %ds" % (os.path.basename(TOOLS[tool]), timeout))
        out, err = p.stdout.strip(), p.stderr.strip()
        data = None
        if want_json and out:
            try:
                data = json.loads(out)
            except ValueError:
                start = out.find("{") if "{" in out else out.find("[")
                if start >= 0:
                    try:
                        data = json.loads(out[start:])
                    except ValueError:
                        data = None
        return {"code": p.returncode, "data": data, "text": out, "error": err}

    def now_args(self):
        return ["--now", self.clock.now_arg()] if self.demo else []

    # ------------------------------------------------ status

    def config(self):
        return read_json(os.path.join("trader", "config.json"), {}) or {}

    def favorites(self):
        try:
            with open(os.path.join("trader", "favorites.txt"), encoding="utf-8") as fh:
                return [l.strip().upper() for l in fh if l.strip() and not l.startswith("#")]
        except OSError:
            return []

    def source(self):
        if self.demo:
            return "demo"
        return fyers.data_source()

    def status(self):
        now_utc = self.clock.utc()
        st = alerts_mod.market_status(now_utc)
        cfg = self.config()
        fcfg = fyers.load_config()
        tok = fyers.load_token()
        return {
            "mode": "demo" if self.demo else ("paper" if cfg.get("paper", True) else "live"),
            "paper": bool(cfg.get("paper", True)), "demo": self.demo,
            "now_ist": self.clock.ist().strftime("%Y-%m-%d %H:%M:%S"),
            "session": st, "source": self.source(),
            "fyers": {"configured": bool(fcfg.get("app_id")), "logged_in": bool(tok),
                      "app_id": fcfg.get("app_id", ""), "secret": bool(fyers.load_secret()),
                      "redirect": fcfg.get("redirect_uri") or "http://127.0.0.1:%d/fyers/callback" % self.port},
            "clock": {"playing": self.clock.playing, "speed": self.clock.speed,
                      "end": DEMO_END.strftime("%H:%M")} if self.demo else None,
            "config": {k: cfg.get(k) for k in ("budget", "max_loss_per_trade_inr", "max_daily_loss_inr",
                                               "max_trades_per_day", "no_entries_before", "no_entries_after",
                                               "flat_by", "min_reward_risk", "paper", "broker", "fyers_plan",
                                               "trailing_stop")},
            "favorites": self.favorites(), "workdir": self.workdir,
            "plan": fyers.plan_name(), "plan_set": fyers.configured_plan(),
            "not_prime": None if self.demo else fyers.not_prime(), "panels": dict(self.panels),
            "fyers_only": (not self.demo) and fyers.fyers_only(),
            "bulk_quotes": fyers.bulk_quotes_ok(),
            "every": self.every(), "review_days": self.review_days(),
        }

    # ------------------------------------------------ market data

    def chart(self, sym, rng="1d", interval="5m"):
        sym = sym.upper().strip()
        if self.demo:
            doc = self.wall().get(sym)
            if not ((doc or {}).get("chart") or {}).get("result"):
                raise ToolError("the demo has no chart for %s" % sym)
            res = doc["chart"]["result"][0]
            cut = int((self.clock.utc() - datetime.datetime(1970, 1, 1)).total_seconds())
        else:
            key = ("chart", sym, rng, interval)
            hit = self.cache.get(key)
            if hit and time.time() - hit[0] < (self.every()["chart"] if interval == "5m" else 300):
                res = hit[1]
            else:
                text = scan_mod.yahoo_get(scan_mod.chart_path(sym, rng, interval))   # FYERS first, Yahoo backup
                doc = json.loads(text)
                if not (doc.get("chart") or {}).get("result"):
                    raise ToolError("no chart for %s" % sym)
                res = doc["chart"]["result"][0]
                self.cache[key] = (time.time(), res)
            self.panel("chart", "fyers" if (res.get("meta") or {}).get("source") == "fyers" else "yahoo")
            cut = None
        s = scan_mod.series_from_result(res)
        bars = []
        for i, t in enumerate(s["t"]):
            if cut is not None and t > cut - 1:
                break
            c = s["c"][i]
            if c is None:
                continue
            o = (s["o"] or [None])[i] if s["o"] else c
            h = (s["h"] or [None])[i] if s["h"] else c
            l = (s["l"] or [None])[i] if s["l"] else c
            v = (s["v"] or [0])[i] if s["v"] else 0
            if cut is not None and t + 300 > cut:
                frac = max(0.05, min(1.0, (cut - t) / 300.0))  # the forming bar, drawn as far as the replay clock
                c = o + (c - o) * frac
                h = max(o, c, o + (h - o) * frac)
                l = min(o, c, o + (l - o) * frac)
                v = int((v or 0) * frac)
            bars.append({"t": t, "o": o, "h": h, "l": l, "c": c, "v": v or 0})
        meta = s["meta"] or {}
        prev = meta.get("chartPreviousClose") or meta.get("previousClose")
        price = bars[-1]["c"] if bars else meta.get("regularMarketPrice")
        return {"symbol": sym, "bars": bars, "prev_close": prev, "price": price,
                "pct": round(100.0 * (price / prev - 1), 2) if price and prev else None,
                "source": "demo" if self.demo else self.panels.get("chart", self.source()), "interval": interval}

    def quotes(self, symbols):
        syms = []
        for s in symbols:
            s = s.upper().strip()
            if s and s not in syms:
                syms.append(s)
        out = {}
        if not syms:
            return out
        if self.demo:
            for s in syms:
                try:
                    c = self.chart(s)
                except ToolError:
                    continue
                spark = [b["c"] for b in c["bars"]]
                out[s] = {"price": c["price"], "prev_close": c["prev_close"], "pct": c["pct"],
                          "spark": spark[-40:]}
            return out
        key = ("quotes", tuple(syms))
        hit = self.cache.get(key)
        if hit and time.time() - hit[0] < self.every()["quotes"]:
            return hit[1]
        src = "yahoo"
        if self.source() == "fyers":
            try:
                q = fyers.quotes(syms)                # one request per 50 (standard) or 1,000 (Prime) symbols
                sparks = self.sparks(syms)
                for s, v in q.items():
                    sp = list(sparks.get(s) or [])
                    if sp and v.get("price") is not None:
                        sp[-1] = v["price"]
                    out[s] = {"price": v["price"], "prev_close": v["prev_close"], "pct": v["pct"],
                              "spark": sp[-40:] or None, "src": "fyers"}
                src = "fyers"
            except fyers.FyersError as e:
                if fyers.fyers_only():
                    self.panel("quotes", "error")
                    self.note("quotes", "FYERS: %s (FYERS only is on: no Yahoo backup)" % e)
                    out["_error"] = "FYERS: %s" % e
                    return out
                self.note("quotes", "FYERS: %s; Yahoo instead" % e)
        if src == "yahoo":
            for s, v in self.yahoo_quotes(syms).items():
                out[s] = dict(v, src="yahoo")
        self.panel("quotes", src)
        self.cache[key] = (time.time(), out)
        return out

    def yahoo_quotes(self, syms):
        """Yahoo's delayed quotes and sparklines, batches of 20 (the backup for FYERS)."""
        with fyers.forced_source("yahoo"):           # this thread only: nothing global to get stuck
            data, failed = scan_mod.fetch_spark(syms, "1d", "5m", 0.2)
        out = {}
        for s, ser in data.items():
            closes = [c for c in ser["c"] if c is not None]
            meta = ser["meta"]
            prev = meta.get("chartPreviousClose") or meta.get("previousClose")
            price = meta.get("regularMarketPrice") or (closes[-1] if closes else None)
            out[s] = {"price": price, "prev_close": prev,
                      "pct": round(100.0 * (price / prev - 1), 2) if price and prev else None,
                      "spark": closes[-40:]}
        return out

    def sparks(self, syms):
        """Today's 5-minute closes for the sparklines, from FYERS, refreshed every minute on Prime
        and every five on the standard plan (one history request per symbol)."""
        hit = self.cache.get(("sparks", tuple(syms)))
        if hit and time.time() - hit[0] < self.every()["sparks"]:
            return hit[1]
        out = {}
        try:
            data, failed = scan_mod.fetch_spark(syms[:fyers.scan_limit()], "1d", "5m", 0)
            out = {s: [c for c in ser["c"] if c is not None] for s, ser in data.items()}
        except Exception:
            out = (hit or (0, {}))[1]
        self.cache[("sparks", tuple(syms))] = (time.time(), out)
        return out

    def every(self):
        """Refresh intervals (seconds), by data source and FYERS plan."""
        if self.demo:
            return {"stream": 1.0, "quotes": 0, "chart": 1.5, "sparks": 0}
        if self.source() != "fyers":
            return {"stream": 10.0, "quotes": 10, "chart": 20, "sparks": 10}
        if fyers.plan_name() == "prime":
            return {"stream": 1.5, "quotes": 1, "chart": 5, "sparks": 60}
        return {"stream": 10.0, "quotes": 10, "chart": 30, "sparks": 600}    # 5,000 calls a day in all

    def panel(self, name, src):
        self.panels[name] = src

    def note(self, name, text):
        self.panels[name + "_note"] = text

    # ------------------------------------------------ the pipeline

    def run_streaming(self, tool, args, on_line, timeout=1800):
        """Like run(), passing each stderr line (the tool's progress) to on_line as it comes."""
        cmd = [sys.executable, TOOLS[tool]] + [str(a) for a in args]
        e = dict(os.environ)
        if self.demo:
            e["TRADER_DATA_SOURCE"] = "yahoo"
        e.update(UTF8)
        p = subprocess.Popen(cmd, cwd=self.workdir, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             encoding="utf-8", errors="replace", env=e)
        err = []

        def pump():
            for line in p.stderr:
                line = line.rstrip()
                if line:
                    err.append(line)
                    on_line(line)
        t = threading.Thread(target=pump, daemon=True)
        t.start()
        timer = threading.Timer(timeout, p.kill)
        timer.start()
        try:
            out = p.stdout.read().strip()
            p.wait()
        finally:
            timer.cancel()
        t.join(5)
        p.stdout.close()
        p.stderr.close()
        data = None
        if out:
            try:
                data = json.loads(out[out.find("{"):] if "{" in out else out)
            except ValueError:
                data = None
        return {"code": p.returncode, "data": data, "text": out, "error": "\n".join(err)}

    def market_over(self):
        """True when there is no live session to scan: after the close, a weekend or a holiday."""
        now = self.clock.ist()
        s = scan_mod.session(now.date())
        return not self.demo and (not s or now.time() >= s[1])

    def review_days(self):
        if self.demo:
            return [DEMO_DAY.isoformat()]
        return [d.isoformat() for d in scan_mod.last_sessions(self.clock.utc(), 10)]

    def scan_args(self, scope, say, review=None):
        """review: None for a live scan, else the finished day to look back at (YYYY-MM-DD)."""
        extra = []
        if review:
            if review not in self.review_days():
                raise ToolError("%s is not a finished session of the last ten" % review)
            extra = ["--review"] + ([] if self.demo else ["--date", review])
        return self._scan_args(scope, say) + extra

    def _scan_args(self, scope, say):
        fav = os.path.join("trader", "favorites.txt")
        if scope == "favorites" and not self.favorites():
            raise ToolError("add symbols to your favourites first")
        if self.demo:
            now = min(self.clock.now_arg(), "%s %s" % (DEMO_DAY.isoformat(), DEMO_SCAN_END))
            return ["orb", "--offline", DEMO["wall"], "--min-price", "0", "--min-volume", "0", "--json",
                    "--now", now] + (["--watchlist", fav] if scope == "favorites" else [])
        args = ["orb", "--json"]
        if scope == "favorites":
            return args + ["--watchlist", fav]
        lst = "nifty500" if scope == "nifty500" else "all"
        path = os.path.join("trader", "universe-nifty500.txt" if lst == "nifty500" else "universe.txt")
        if not os.path.exists(path):
            say("Downloading NSE's %s list…" % ("Nifty 500" if lst == "nifty500" else "equity"))
            u = self.run("scan", ["universe", "--list", lst, "--out", path], want_json=False, timeout=300)
            if u["code"] != 0:
                raise ToolError("could not download NSE's list: " + (u["error"] or u["text"])[-300:])
        return args + ["--universe", path]

    def scan_start(self, scope, review=None):
        """Start a scan in the background; /api/scan/status follows it."""
        with self.lock:
            job = self.scan_job
            if job and job.get("running"):
                return dict(job, lines=job["lines"][-3:])
            job = self.scan_job = {"running": True, "scope": scope, "started": time.time(), "lines": [],
                                   "result": None, "error": None}

        def say(line):
            job["lines"].append(line)

        def work():
            try:
                job["result"] = self.scan(scope, say, review)
            except Exception as e:
                job["error"] = str(e)
            finally:
                job["running"] = False
                job["seconds"] = round(time.time() - job["started"], 1)
        threading.Thread(target=work, daemon=True).start()
        return {"running": True, "scope": scope}

    def scan_status(self):
        job = self.scan_job or {}
        out = {k: job.get(k) for k in ("running", "scope", "result", "error", "seconds")}
        out["lines"] = (job.get("lines") or [])[-3:]
        out["elapsed"] = round(time.time() - job["started"], 1) if job.get("started") else None
        return out

    def scan(self, scope="market", say=None, review=None):
        """A live scan; with no session to scan, a review of the last finished day instead."""
        say = say or (lambda line: None)
        if not review and self.market_over():
            review = self.review_days()[0]
        args = self.scan_args(scope, say, review)
        r = self.run_streaming("scan", args, say)   # the scanner picks FYERS or Yahoo by your plan
        if r["data"] is None:
            raise ToolError((r["error"] or r["text"] or "the scan failed")[-500:])
        self.panel("scan", "demo" if self.demo else self.tool_source(r, r["data"].get("source")))
        return r["data"]

    def tool_source(self, r, said=None):
        """Where a tool's data came from: what it said, else today's source, Yahoo if it fell back."""
        if "FYERS:" in (r.get("error") or ""):
            line = [l for l in r["error"].splitlines() if l.startswith("FYERS:")][-1]
            self.note("last", line)
            return "yahoo"
        return said or self.source()

    def entry(self, sym):
        args = ["check", sym, "--json", "--write"] + self.now_args()
        if self.demo:
            args += ["--offline", self.demo_chart_file(sym)]
        r = self.run("entry", args)
        if r["data"] is None:
            raise ToolError((r["error"] or r["text"])[-500:])
        self.panel("entry", "demo" if self.demo else self.tool_source(r))
        return r["data"]

    def plan(self, body):
        args = ["plan", "--json", "--write"] + self.now_args()
        if body.get("stop"):
            args += ["--stop", body["stop"]]
        if body.get("target"):
            args += ["--target", body["target"]]
        if body.get("entry"):
            args += ["--entry", str(body["entry"])]
        r = self.run("exit", args)
        if r["data"] is None or r["code"] != 0:
            raise ToolError((r["error"] or r["text"])[-500:])
        return r["data"]

    def timemachine(self):
        plan = read_json(os.path.join("trader", "plan.json"), {}) or {}
        sym = str(plan.get("symbol", "")).upper()
        if not sym:
            raise ToolError("make a plan first (Exit Planner)")
        args = ["run", "--json", "--write"] + self.now_args()
        if self.demo:
            if sym not in DEMO["tm"]:
                raise ToolError("the demo has 60 days of bars for TSLA only: the Time Machine runs on TSLA here")
            args += ["--offline", DEMO["tm"][sym]]
        if plan.get("flat_by"):
            args += ["--until", plan["flat_by"]]
        r = self.run("tm", args, timeout=300)
        if r["data"] is None:
            raise ToolError((r["error"] or r["text"])[-500:])
        self.panel("timemachine", "demo" if self.demo else self.tool_source(r))
        return r["data"]

    def size(self, body):
        args = ["--write", "--json"] + self.now_args()
        if body.get("limit"):
            args += ["--limit"]
        r = self.run("size", args)
        if r["data"] is None:
            raise ToolError((r["error"] or r["text"])[-500:])
        return r["data"]

    def risk(self):
        r = self.run("risk", ["--json"] + self.now_args())
        if r["data"] is None:
            raise ToolError((r["error"] or r["text"])[-500:])
        return r["data"]

    def tickets(self):
        if not os.path.exists(os.path.join("trader", "orders.json")):
            return []
        r = self.run("ticket", ["show", "--json"] + self.now_args())
        d = r["data"]
        return d if isinstance(d, list) else ([d] if d else [])

    def approve(self, index, reply):
        with self.book_lock:
            return self._approve(index, reply)

    def decline(self, index):
        with self.book_lock:
            return self._decline(index)

    def execute(self, index, confirm):
        with self.book_lock:
            return self._execute(index, confirm)

    def protect(self, sym):
        with self.book_lock:
            return self._protect(sym)

    def flatten(self, sym):
        with self.book_lock:
            return self._flatten(sym)

    def cancel(self, broker_id):
        with self.book_lock:
            return self._cancel(broker_id)

    def _approve(self, index, reply):
        r = self.run("ticket", ["approve", "--index", index, "--reply", reply] + self.now_args(), want_json=False)
        return {"ok": r["code"] == 0, "message": r["text"] or r["error"]}

    def _decline(self, index):
        r = self.run("ticket", ["decline", "--index", index, "--reply", "no (dashboard)"] + self.now_args(),
                     want_json=False)
        return {"ok": r["code"] == 0, "message": r["text"] or r["error"]}

    def _execute(self, index, confirm):
        tickets = self.tickets()
        t = next((x for x in tickets if int(x.get("index", 0)) == int(index)), None)
        if not t:
            raise ToolError("no order %s" % index)
        sym = t["tool_input"].get("symbol", "").split(":")[-1].replace("-EQ", "")
        qty = t["tool_input"].get("qty")
        if self.config().get("paper", True):
            q = self.quotes([sym]).get(sym) or {}
            price = q.get("price")
            if not price:
                raise ToolError("no latest price for %s: cannot record a paper fill" % sym)
            r = self.run("ticket", ["result", "--index", index, "--status", "paper", "--filled-qty", qty,
                                    "--filled-price", "%.2f" % price] + self.now_args(), want_json=False)
            return {"ok": r["code"] == 0, "message": r["text"] or r["error"], "paper": True, "price": price}
        if str(confirm or "").strip().upper() != sym:
            raise ToolError("type the symbol (%s) to confirm a live order" % sym)
        r = self.run("ticket", ["place", "--index", index], want_json=False, timeout=60)
        return {"ok": r["code"] == 0, "message": r["text"] or r["error"], "paper": False}

    def _protect(self, sym):
        r = self.run("ticket", ["protect", "--symbol", sym] + self.now_args(), want_json=False)
        if r["code"] != 0:
            raise ToolError(r["error"] or r["text"])
        return {"ok": True, "message": r["text"], "risk": self.risk(), "tickets": self.tickets()}

    def _flatten(self, sym):
        r = self.run("ticket", ["flatten", "--symbol", sym] + self.now_args(), want_json=False)
        if r["code"] != 0:
            raise ToolError(r["error"] or r["text"])
        return {"ok": True, "message": r["text"], "risk": self.risk(), "tickets": self.tickets()}

    def _cancel(self, broker_id):
        r = self.run("ticket", ["cancel", "--broker-id", broker_id], want_json=False)
        return {"ok": r["code"] == 0, "message": r["text"] or r["error"]}

    def news(self, symbols):
        key = ("news", tuple(symbols))
        hit = self.cache.get(key)
        if hit and time.time() - hit[0] < 120:
            return hit[1]
        if self.demo:
            args = ["--offline", DEMO["news"], "--now", DEMO["news_now"], "--hours", "2000",
                    "--universe", os.path.join(DEMO["news"], "universe.txt"), "--tickers", "TSLA", "INFY", "AAPL", "KO"]
        else:
            args = ["--hours", "24"]
            if symbols:
                args += ["--tickers"] + symbols
        r = self.run("news", args + ["--all", "--dry-run", "--json"], timeout=240)
        self.panel("news", "demo" if self.demo else ("yahoo" if "FYERS:" in (r["error"] or "") else self.source()))
        data = r["data"] or {"items": [], "moves": [], "notes": [r["error"][-300:]] if r["error"] else []}
        data.update(pulse(data.get("items")))
        data["now"] = DEMO["news_now"] if self.demo else utcnow().strftime("%Y-%m-%dT%H:%M:%S+00:00")  # for "2 hours ago"
        self.cache[key] = (time.time(), data)
        return data

    # ------------------------------------------------ Market Now: sectors, breadth, movers, Nifty OI

    def sectors(self):
        """{SYM: (company, sector)} for the Nifty 500, from NSE's own list: downloaded once a week."""
        if self.demo:
            return market_mod.demo_sectors()
        path, now = os.path.join("trader", "nifty500-sectors.csv"), time.time()
        old = os.path.getmtime(path) if os.path.exists(path) else 0
        c = self._sectors
        if c["rows"] and now - old < 7 * 86400:
            return c["rows"]
        if now - old >= 7 * 86400 and now - c["at"] >= 600:        # a failed download is tried again in 10 minutes
            c["at"], c["note"] = now, None
            try:
                text = self.fetch_text(scan_mod.NSE_URLS["ind_nifty500list.csv"])
                if market_mod.sectors_from(scan_mod.parse_index_list(text)):
                    with open(path + ".tmp", "w", encoding="utf-8", newline="") as fh:
                        fh.write(text)
                    os.replace(path + ".tmp", path)
            except (OSError, scan_mod.ScanError) as e:
                c["note"] = "NSE's sector list did not download (%s)" % e
        if os.path.exists(path):
            with open(path, encoding="utf-8", errors="replace") as fh:
                c["rows"] = market_mod.sectors_from(scan_mod.parse_index_list(fh.read()))
        return c["rows"]

    @staticmethod
    def fetch_text(url):
        req = urllib.request.Request(url, headers={"User-Agent": scan_mod.NSE_UA, "Accept": "*/*"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read().decode("utf-8", "replace")

    def market_every(self):
        """Seconds between refreshes: one bulk request on Prime, ten requests without it."""
        if self.demo:
            return 1
        if self.source() != "fyers":
            return 300
        if fyers.plan_name() != "prime":
            return 300
        return 15 if fyers.bulk_quotes_ok() else 60

    def market(self):
        """The Market Now panel. Display only: no tool reads it."""
        doc = self.market_doc
        if doc and time.time() - doc["_at"] < self.market_every():
            return doc
        # another tab is already refreshing: give this one what there is
        if not self.market_lock.acquire(blocking=doc is None):
            return doc
        try:
            if self.market_doc and time.time() - self.market_doc["_at"] < self.market_every():
                return self.market_doc
            busy = (self.scan_job or {}).get("running") and not (self.demo or fyers.plan_name() == "prime")
            if doc and busy:                       # the standard plan's few calls belong to the scan
                return doc
            self.market_doc = self._market()
            return self.market_doc
        finally:
            self.market_lock.release()

    def _market(self):
        secs, now = self.sectors(), time.time()
        doc = {"_at": now, "at": self.clock.ist().strftime("%H:%M:%S"), "demo": self.demo, "every": self.market_every(),
               "source": "demo" if self.demo else self.source(), "note": self._sectors["note"], "oi": None}
        if not secs:
            return dict(doc, error=doc["note"] or "NSE's sector list is not here yet")
        quotes, before = {}, {}
        if self.demo:
            for s in secs:
                try:
                    c = self.chart(s)
                except ToolError:
                    continue
                if c["bars"]:
                    quotes[s] = {"price": c["price"], "open": c["bars"][0]["o"], "prev_close": c["prev_close"]}
                    if len(c["bars"]) > 1:
                        before[s] = c["bars"][-2]["c"]
        else:
            try:
                if doc["source"] == "fyers":
                    quotes = fyers.quotes(sorted(secs))
            except fyers.FyersError as e:
                doc["note"] = "FYERS: %s" % e
                if fyers.fyers_only():
                    self.panel("market", "error")
                    return dict(doc, error=doc["note"])
            if not quotes:
                if fyers.fyers_only():
                    return dict(doc, error="Log in to FYERS to see the market.")
                doc["source"] = "yahoo"
                quotes = self.yahoo_quotes(sorted(secs))
            prices = {s: q["price"] for s, q in quotes.items() if q.get("price")}
            before = market_mod.pace_from(self.market_samples, now)
            self.market_samples.append((now, prices))
        self.panel("market", doc["source"])
        doc.update(market_mod.summary(quotes, secs, before))
        if doc["source"] == "fyers":
            doc["oi"] = self.nifty_oi()
        self.market_log(doc, quotes)
        return doc

    # ------------------------------------------------ Futures build-up

    FUT_GAP = 0.5                  # seconds between requests: about 100 a minute of Prime's 500
    FUT_REST = 60                  # between rounds

    def buildup(self):
        """The Futures Build-up panel. Display only. The page asking keeps the collector going."""
        f, doc = self.fut, {"at": None, "rows": [], "error": None, "total": 0, "done": 0}
        if self.demo:
            return dict(doc, error="Not in the demo: the replay has no futures data.")
        if fyers.not_prime():
            return dict(doc, error="Paused: FYERS is giving this login its Standard plan's limits today, and this panel "
                                   "needs Prime's. Check Prime in FYERS, then log in again.")
        if fyers.plan_name() != "prime":
            return dict(doc, error="Needs the FYERS Prime plan: FYERS gives futures open interest one contract at a "
                                   "time, about 400 requests a round.")
        if not fyers.load_token():
            return dict(doc, error="Log in to FYERS to see this. No other source has it.")
        f["asked"] = time.time()
        with self.market_lock:
            if not (f["thread"] and f["thread"].is_alive()):
                f["thread"] = threading.Thread(target=self._fut_loop, daemon=True)
                f["thread"].start()
        nearest = min((c[0][1] for c in f["contracts"].values()), default=None)
        expiry = nearest and (flat_mod.EPOCH + datetime.timedelta(seconds=nearest) + IST).date()
        self.panel("buildup", "error" if f["error"] and not f["read"] else "fyers")
        return dict(doc, rows=market_mod.buildup(f["contracts"], dict(f["read"])), at=f["round_at"], error=None,
                    note=f["error"], total=len(f["contracts"]), done=f["done"], round=f["round"],
                    waiting=bool((self.scan_job or {}).get("running")),
                    expiry_days=(expiry - self.clock.ist().date()).days if expiry else None)

    def _fut_contracts(self):
        """Today's stock futures from FYERS' own symbol list, downloaded once a day."""
        f, today = self.fut, self.clock.ist().date().isoformat()
        if f["day"] == today and f["contracts"]:
            return True
        path = os.path.join("trader", "state", "futures.json")
        saved = read_json(path, {}) or {}
        if saved.get("day") != today:
            got = market_mod.contracts_from(self.fetch_text("https://public.fyers.in/sym_details/NSE_FO.csv"), time.time())
            if not got:
                raise OSError("FYERS' futures list came back empty")
            saved = {"day": today, "contracts": got}
            ticket_mod.write_json(path, saved)
        f.update(contracts=saved["contracts"], day=today, read={}, round=0, round_at=None)
        return True

    def _fut_loop(self):
        """Reads every contract, slowly, again and again while the page is open and the market is.
        It steps aside for a scan. After the close one round is enough."""
        f = self.fut
        while time.time() - f["asked"] < 90:
            try:
                self._fut_contracts()
                mins = self.clock.ist().hour * 60 + self.clock.ist().minute
                if f["round"] and not 555 <= mins < 935:
                    fut_sleep(5)
                    continue
                self._fut_round()
                rest = self.FUT_REST
            except (fyers.FyersError, OSError) as e:
                f["error"] = "FYERS: %s. Trying again in 5 minutes." % str(e).replace("FYERS: ", "")
                self.note("buildup", f["error"])
                rest = 300
            until = time.time() + rest
            while time.time() < until and time.time() - f["asked"] < 90:
                fut_sleep(1)

    def _fut_round(self):
        f, failed = self.fut, 0
        f["done"] = 0
        for sym, cs in f["contracts"].items():
            got = {}
            for t, _ in cs:
                while (self.scan_job or {}).get("running"):
                    fut_sleep(1)
                if fyers.plan_name() != "prime":
                    raise fyers.FyersError("the Standard plan's limits apply now")
                if time.time() - f["asked"] >= 90:
                    return                                   # nobody is looking any more
                try:
                    got[t] = fyers.future_oi(t)
                    failed = 0
                except fyers.FyersError as e:
                    failed += 1
                    if failed >= 5 or "limit" in str(e).lower() or "token" in str(e).lower():
                        raise                                # not one odd contract: stop asking
                fut_sleep(self.FUT_GAP)
            if len(got) == len(cs):                          # a stock's contracts together, never two rounds mixed
                f["read"].update(got)
            f["done"] += 1
        f["round"] += 1
        f["round_at"], f["error"] = self.clock.ist().strftime("%H:%M"), None

    def nifty_oi(self):
        """Nifty options' open interest from FYERS, about once a minute; the last reading if it fails."""
        c, now = self.oi, time.time()
        if now - c["at"] >= max(60, self.market_every()):
            c["at"] = now
            try:
                c["doc"] = dict(fyers.option_oi(), at=self.clock.ist().strftime("%H:%M"))
                if None not in (c["doc"]["put_chg"], c["doc"]["call_chg"]):
                    c["trend"] = (c["trend"] + [c["doc"]["put_chg"] - c["doc"]["call_chg"]])[-400:]
            except fyers.FyersError as e:
                self.note("market", "Nifty OI: %s" % e)
        return dict(c["doc"], trend=c["trend"]) if c["doc"] else None

    def market_log(self, doc, quotes):
        """One line every five minutes of a live session in trader/market-log.jsonl, so whether green
        sectors help can be tested later. On this computer only."""
        ist = self.clock.ist()
        if self.demo or not (555 <= ist.hour * 60 + ist.minute < 930):
            return
        last = max((q.get("time") or 0 for q in quotes.values()), default=0)
        if not last or (datetime.datetime(1970, 1, 1) + datetime.timedelta(seconds=last) + IST).date() != ist.date():
            return                                                   # a holiday: these are old prices
        slot = (ist.date(), (ist.hour * 60 + ist.minute) // 5)
        if getattr(self, "_market_slot", None) == slot:
            return
        self._market_slot = slot
        line = {"at": ist.strftime("%Y-%m-%dT%H:%M"), "breadth": doc["breadth"],
                "sectors": {s["name"]: s["open"]["avg"] for s in doc["sectors"]},
                "oi": {k: v for k, v in (doc["oi"] or {}).items() if k != "trend"} or None}
        try:
            with open(os.path.join("trader", "market-log.jsonl"), "a", encoding="utf-8") as fh:
                fh.write(json.dumps(line) + "\n")
        except OSError as e:
            self.note("market", "log: %s" % e)

    def analyst(self, sym):
        if self.demo:
            if sym not in ("DEMO", "DEMOBANK"):
                sym = "DEMO"
            r = self.run("facts", [sym, "--offline", DEMO["analyst"], "--universe",
                                   os.path.join(DEMO["analyst"], "universe.txt"), "--json"])
        else:
            r = self.run("facts", [sym, "--json"], timeout=120)
        if r["data"] is None:
            raise ToolError((r["error"] or r["text"])[-400:])
        return r["data"][0] if isinstance(r["data"], list) and r["data"] else r["data"]

    def backtest(self, body):
        """The strategy over past sessions (trader-backtest), after FYERS' charges."""
        args = ["run", "--json"]
        for k, flag in (("target", "--target"), ("stop", "--stop")):
            if body.get(k):
                args += [flag, str(body[k])]
        if body.get("trail"):
            args += ["--trail"]
        if self.demo:
            args += ["--symbols", "TSLA", "--offline", DEMO["tm"]["TSLA"], "--to", DEMO_DAY.isoformat(), "--days", "90"]
        else:
            syms = [s for s in str(body.get("symbols") or "").replace(",", " ").upper().split() if s]
            if syms:
                args += ["--symbols", ",".join(syms)]
            else:
                args += ["--watchlist", os.path.join("trader", "favorites.txt")]
            args += ["--days", str(int(body.get("days") or 365))]
        r = self.run("backtest", args, timeout=3600)
        if r["data"] is None:
            raise ToolError((r["error"] or r["text"] or "the backtest failed")[-500:])
        self.panel("backtest", "demo" if self.demo else ",".join(sorted(r["data"].get("sources", {}))) or "none")
        return r["data"]

    # ------------------------------------------------ the book

    def book(self):
        cfg = self.config()
        pf = read_json(os.path.join("trader", "portfolio.json"), None)
        state = read_json(os.path.join("trader", "state", "broker.json"), {"orders": []}) or {"orders": []}
        plan = read_json(os.path.join("trader", "plan.json"), {}) or {}
        today = self.clock.ist().date().isoformat()
        positions = []
        syms = []
        if pf:
            for p in pf.get("positions", []):
                shares = float(p.get("shares", 0))
                cost = sum(float(l.get("cost", 0)) for l in p.get("lots", []))
                positions.append({"symbol": p.get("ticker"), "shares": shares,
                                  "avg": round(cost / shares, 2) if shares else None, "cost": round(cost, 2)})
                syms.append(p.get("ticker"))
        q = self.quotes(syms) if syms else {}
        trails = trail_mod.load()
        live = not cfg.get("paper", True)
        notes = (read_json(live_mod.NOTES, {}) or {}) if live else {}
        prime = fyers.plan_name() == "prime"
        unreal, open_net, open_charges = 0.0, 0.0, 0.0
        for p in positions:
            price = (q.get(p["symbol"]) or {}).get("price")
            p["price"] = price
            if price and p["avg"]:
                p["pnl"] = round((price - p["avg"]) * p["shares"], 2)
                p["pnl_pct"] = round(100 * (price / p["avg"] - 1), 2)
                unreal += p["pnl"]
                # what closing it now would cost: the buy's charges are already spent
                buy_v, sell_v = p["cost"], price * p["shares"]
                p["charges_est"] = trade_charges(buy_v, sell_v, order_brokerage(buy_v, prime),
                                                 order_brokerage(sell_v, prime))["total"]
                p["pnl_net"] = round(p["pnl"] - p["charges_est"], 2)
                open_net += p["pnl_net"]
                open_charges += p["charges_est"]
            pos = next(x for x in pf["positions"] if x.get("ticker") == p["symbol"])
            sym, opened = str(p["symbol"]).upper(), flat_mod.opened_day(pos, self.clock.ist().date()).isoformat()
            if flat_mod.product_of(state, sym) != "CNC":
                p["stop"], p["target"] = ticket_mod.levels(sym, state, plan, opened)
            if live:
                p["stop_order"] = ticket_mod.open_stop_id(state, sym, today)
                p["warnings"] = notes.get(sym, [])
            tr = trails.get(p["symbol"])
            if tr and not tr.get("exited") and trail_mod.enabled(cfg):
                p["trail"] = {"stop": tr["stop"], "initial": tr["initial_stop"], "breakeven": tr["breakeven"],
                              "moves": len(tr.get("moves", [])), "note": tr.get("note"),
                              "last": (tr.get("moves") or [{}])[-1].get("why")}
                p["stop"] = tr["stop"]
        trades = self.journal(state, prime)
        realized_today = round(sum(t["pnl"] for t in trades if t["date"] == today), 2)      # after charges
        charges_today = round(sum(t["charges"] or 0 for t in trades if t["date"] == today) + open_charges, 2)
        entries_today = [r for r in state.get("orders", []) if str(r.get("date")) == today
                         and r.get("status") in ("placed", "paper") and r.get("kind") == "entry"]
        held = {p["symbol"] for p in positions}
        at_risk = round(sum(float(r.get("max_loss") or 0) for r in entries_today if r.get("symbol") in held), 2)
        log = [r for r in state.get("orders", []) if str(r.get("date")) == today]
        wins = [t for t in trades if t["pnl"] > 0]
        stats = {"trades": len(trades), "wins": len(wins),
                 "win_rate": round(100.0 * len(wins) / len(trades), 1) if trades else None,
                 "net": round(sum(t["pnl"] for t in trades), 2),
                 "gross": round(sum(t["gross"] for t in trades), 2),
                 "charges": round(sum(t["charges"] or 0 for t in trades), 2),
                 "avg_r": round(sum(t["r"] for t in trades if t["r"] is not None) /
                                max(1, len([t for t in trades if t["r"] is not None])), 2) if trades else None}
        eq, run_ = [], 0.0
        for t in trades:
            run_ += t["pnl"]
            eq.append(round(run_, 2))
        broker_positions = None
        if not self.demo and not cfg.get("paper", True) and fyers.load_token():
            try:
                broker_positions = fyers.positions()
            except fyers.FyersError as e:
                broker_positions = {"error": str(e)}
        cash = pf.get("cash") if pf else cfg.get("budget")
        # trader/portfolio.json holds fills only. Paper has no broker taking its charges out, so the
        # dashboard takes the closed trades' charges off the cash it shows (a live account's real
        # cash is at FYERS).
        cash_net = round(float(cash) - stats["charges"], 2) if cash is not None and cfg.get("paper", True) else cash
        return {"cash": cash, "cash_after_charges": cash_net, "positions": positions,
                "unrealized": round(unreal, 2), "realized_today": realized_today,
                # after FYERS' charges, like the backtest: closed trades' actual round trips, and
                # for open positions what closing them now would cost
                "day_pnl": round(open_net + realized_today, 2),
                "day_pnl_gross": round(unreal + sum(t["gross"] for t in trades if t["date"] == today), 2),
                "charges_today": charges_today,
                "limits": {"trades": len(entries_today), "max_trades": cfg.get("max_trades_per_day"),
                           "at_risk": at_risk, "max_daily_loss": cfg.get("max_daily_loss_inr"),
                           "loss_today": round(max(0.0, -realized_today), 2)},
                "log": log[-30:], "journal": trades[-50:], "stats": stats, "equity": eq,
                "broker_positions": broker_positions}

    def journal(self, state, prime=False):
        """Round trips from the fill log, oldest lots first: buy, then the sells that close it.
        "pnl" is after FYERS' intraday charges (trader-backtest's rates), "gross" before them,
        and "r" is the net R, as the backtest reports it. A trade closed on a later day than it
        was opened is delivery, which is charged differently: its charges are not estimated."""
        lots = collections.defaultdict(list)
        risk_by = {}
        trades = []
        whole = collections.defaultdict(float)       # an order that filled in parts pays one brokerage
        for r in state.get("orders", []):
            if r.get("status") == "filled" and r.get("broker_order_id"):
                whole[r["broker_order_id"]] += float(r.get("qty") or 0) * float(r.get("price") or 0)

        def brokerage(r, value):
            total = whole.get(r.get("broker_order_id")) or value
            return order_brokerage(total, prime) * value / total if total else 0.0
        for r in state.get("orders", []):
            if r.get("status") in ("placed", "paper") and r.get("kind") == "entry" and r.get("max_loss"):
                risk_by[(r.get("symbol"), str(r.get("date")))] = float(r["max_loss"])
            if r.get("status") != "filled":
                continue
            sym, qty, price = r.get("symbol"), float(r.get("qty") or 0), float(r.get("price") or 0)
            reason = r.get("reason")
            day = str(r.get("date") or str(r.get("at", ""))[:10])
            if r.get("side") == "buy":
                # [shares left, price, day, time, shares bought, the buy order's brokerage]
                lots[sym].append([qty, price, day, r.get("at"), qty, brokerage(r, qty * price)])
                continue
            left, pnl, cost, buy_brok = qty, 0.0, 0.0, 0.0
            opened = None
            while left > 1e-9 and lots[sym]:
                lot = lots[sym][0]
                take = min(left, lot[0])
                pnl += take * (price - lot[1])
                cost += take * lot[1]
                buy_brok += lot[5] * take / lot[4] if lot[4] else 0.0
                opened = opened or lot
                lot[0] -= take
                left -= take
                if lot[0] <= 1e-9:
                    lots[sym].pop(0)
            if opened:
                risk = risk_by.get((sym, opened[2]))
                closed = qty - left
                ch = None
                if opened[2] == day:                       # bought and sold the same day: intraday
                    ch = trade_charges(cost, closed * price, buy_brok,
                                       brokerage(r, qty * price) * closed / qty if qty else 0.0)
                net = pnl - (ch["total"] if ch else 0.0)
                trades.append({"symbol": sym, "date": day, "qty": qty, "entry": round(cost / max(qty, 1e-9), 2),
                               "exit": price, "pnl": round(net, 2), "gross": round(pnl, 2),
                               "charges": ch["total"] if ch else None, "charge_parts": ch,
                               "opened": opened[3], "closed": r.get("at"), "reason": reason,
                               "r": round(net / risk, 2) if risk else None,
                               "r_gross": round(pnl / risk, 2) if risk else None})
        return trades

    # ------------------------------------------------ FYERS setup

    def fyers_setup(self, body):
        app_id = str(body.get("app_id", "")).strip()
        if not app_id:
            raise ToolError("the App ID from myapi.fyers.in, like ABCD1234-100")
        cfg = fyers.load_config()
        cfg.update({"app_id": app_id, "redirect_uri": str(body.get("redirect") or
                                                           "http://127.0.0.1:%d/fyers/callback" % self.port)})
        write_json(fyers.CONFIG, cfg)
        if body.get("plan") in fyers.PLANS or "fyers_only" in body:
            path = os.path.join("trader", "config.json")
            c = read_json(path, {}) or {}
            if body.get("plan") in fyers.PLANS:
                c["fyers_plan"] = body["plan"]
            if "fyers_only" in body:
                c["fyers_only"] = bool(body["fyers_only"])
            write_json(path, c)
            self.cache.clear()
            self.panels.clear()
        secret = str(body.get("secret") or "").strip()
        if secret:
            with open(fyers.SECRET_FILE, "w", encoding="utf-8") as fh:
                fh.write(secret + "\n")
            try:
                os.chmod(fyers.SECRET_FILE, 0o600)
            except OSError:
                pass
        return {"ok": True, "secret_saved": bool(secret)}

    def symbol_list(self):
        """Every symbol the Favourites box can suggest, as (rows, complete, note).
        Demo: the replay's own symbols. Live: NSE's equity list the scanner uses (trader/universe.txt),
        downloaded once with scan.py universe when it is missing, then read from the file.
        complete is False when only the Nifty 500 list is there (or nothing): suggestions still work,
        but a symbol missing from it is not refused."""
        if self.demo:
            if self._symbols is None:
                rows = sorted((k.upper(), "") for k, v in self.wall().items()
                              if ((v or {}).get("chart") or {}).get("result"))
                self._symbols = ("demo", 0, rows, True)
            return self._symbols[2], True, "the demo's replay symbols"
        full = os.path.join("trader", "universe.txt")
        n500 = os.path.join("trader", "universe-nifty500.txt")
        with self.symbols_lock:
            if not os.path.exists(full) and not self._symbols_tried:
                self._symbols_tried = True              # once per run: never hammer nseindia.com
                self.run("scan", ["universe", "--list", "all", "--out", full], want_json=False, timeout=120)
            path = full if os.path.exists(full) else n500 if os.path.exists(n500) else None
            if not path:
                return [], False, "NSE's list could not be downloaded, so symbols are not checked"
            mtime = os.path.getmtime(path)
            if not self._symbols or self._symbols[:2] != (path, mtime):
                self._symbols = (path, mtime, read_universe(path), path == full)
            rows, complete = self._symbols[2], self._symbols[3]
            return rows, complete, ("NSE's equity list" if complete else "the Nifty 500 list only")

    def symbols(self, q, limit=10):
        rows, complete, source = self.symbol_list()
        return {"q": q, "source": source, "complete": complete, "count": len(rows),
                "matches": [{"symbol": s, "name": n} for s, n in search_symbols(rows, q, limit)]}

    def favorites_set(self, symbols):
        syms = []
        for s in symbols:
            s = str(s).upper().strip()
            if s and s not in syms:
                syms.append(s)
        new = [s for s in syms if s not in self.favorites()]
        if new:
            # only real NSE symbols get in: a typo is caught here, not at the next scan
            rows, complete, _ = self.symbol_list()
            if complete:
                known = {r[0] for r in rows}
                for s in new:
                    if s not in known:
                        near = search_symbols(rows, s, 3) or search_symbols(rows, s[:4], 3)
                        raise ToolError("%s is not an NSE symbol%s" % (
                            s, (": did you mean " + ", ".join(x for x, _ in near) + "?") if near else "."))
        with open(os.path.join("trader", "favorites.txt"), "w", encoding="utf-8") as fh:
            fh.write("\n".join(syms) + ("\n" if syms else ""))
        return {"favorites": syms}

    def snapshot(self):
        """What the stream pushes: the clock, the session and quotes for what is on screen."""
        st = self.status()
        wl = read_json(os.path.join("trader", "watchlist.json"), {}) or {}
        plan = read_json(os.path.join("trader", "plan.json"), {}) or {}
        pf = read_json(os.path.join("trader", "portfolio.json"), {}) or {}
        syms = list(st["favorites"])
        syms += [h.get("symbol") for h in (wl.get("hits") or [])[:12]]
        if plan.get("symbol"):
            syms.append(plan["symbol"])
        syms += [p.get("ticker") for p in pf.get("positions", [])]
        try:
            q = self.quotes([s for s in syms if s])
        except Exception as e:                       # the stream keeps going
            q = {"_error": str(e)}
        return {"status": st, "quotes": q}


# ---------------------------------------------------------------- HTTP

class Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        """HTTPServer looks up this computer's full name here, which can hang for a long time on a
        Mac. Nothing uses the name, so bind without it."""
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address):
        """The browser hanging up (a refresh, a closed tab, a cancelled request) is not an error:
        stay quiet about it and print anything else as before."""
        if isinstance(sys.exc_info()[1], (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    app = None
    server_version = "DayTraderDashboard/1"

    def log_message(self, fmt, *args):
        if os.environ.get("DASHBOARD_LOG"):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else (json.dumps(body, default=str) if ctype == "application/json"
                                                        else body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if "json" in ctype or "text" in ctype else ""))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except ValueError:
            return {}

    def _local_only(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def do_GET(self):
        if not self._local_only():
            return self._send(403, {"error": "local only"})
        u = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        app = self.app
        try:
            if u.path in ("/", "/index.html"):
                with open(os.path.join(HERE, "index.html"), "rb") as fh:
                    return self._send(200, fh.read(), "text/html")
            if u.path == "/api/status":
                return self._send(200, app.status())
            if u.path == "/api/chart":
                return self._send(200, app.chart(q.get("symbol", ""), q.get("range", "1d"), q.get("interval", "5m")))
            if u.path == "/api/quotes":
                return self._send(200, app.quotes(q.get("symbols", "").split(",")))
            if u.path == "/api/scan/status":
                return self._send(200, app.scan_status())
            if u.path == "/api/watchlist":
                return self._send(200, read_json(os.path.join("trader", "watchlist.json"), {}) or {})
            if u.path == "/api/state":
                return self._send(200, {
                    "entry": read_json(os.path.join("trader", "entry.json"), None),
                    "plan": read_json(os.path.join("trader", "plan.json"), None),
                    "timemachine": read_json(os.path.join("trader", "timemachine.json"), None),
                    "risk": read_json(os.path.join("trader", "state", "risk.json"), None),
                    "tickets": app.tickets()})
            if u.path == "/api/book":
                return self._send(200, app.book())
            if u.path == "/api/symbols":
                return self._send(200, app.symbols(q.get("q", ""), min(int(q.get("limit") or 10), 50)))
            if u.path == "/api/news":
                syms = [s for s in q.get("symbols", "").split(",") if s]
                return self._send(200, app.news(syms))
            if u.path == "/api/buildup":
                return self._send(200, app.buildup())
            if u.path == "/api/market":
                return self._send(200, app.market())
            if u.path == "/api/backtest":
                return self._send(200, read_json(os.path.join("trader", "backtest.json"), {}) or {})
            if u.path == "/api/analyst":
                return self._send(200, app.analyst(q.get("symbol", "").upper()))
            if u.path == "/api/stream":
                return self.stream()
            if u.path == "/fyers/login":
                self.send_response(302)
                self.send_header("Location", fyers.login_url())
                self.end_headers()
                return
            if u.path == "/fyers/callback":
                try:
                    fyers.exchange_code(fyers.auth_code_from(self.path))
                    to = "/?fyers=ok"
                except fyers.FyersError as e:
                    to = "/?fyers_error=" + urllib.parse.quote(str(e))
                self.send_response(302)
                self.send_header("Location", to)
                self.end_headers()
                return
            return self._send(404, {"error": "not found"})
        except (ToolError, fyers.FyersError, scan_mod.ScanError) as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:
            traceback.print_exc()
            return self._send(500, {"error": "%s: %s" % (type(e).__name__, e)})

    def do_POST(self):
        if not self._local_only():
            return self._send(403, {"error": "local only"})
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlparse(origin).hostname not in ("127.0.0.1", "localhost"):
            return self._send(403, {"error": "local pages only"})
        u = urllib.parse.urlparse(self.path)
        b = self._body()
        app = self.app
        try:
            if u.path == "/api/scan":
                if b.get("wait"):
                    return self._send(200, app.scan(b.get("scope", "nifty500"), review=b.get("review")))
                return self._send(200, app.scan_start(b.get("scope", "nifty500"), b.get("review")))
            if u.path == "/api/entry":
                return self._send(200, app.entry(str(b.get("symbol", "")).upper()))
            if u.path == "/api/plan":
                return self._send(200, app.plan(b))
            if u.path == "/api/timemachine":
                return self._send(200, app.timemachine())
            if u.path == "/api/backtest":
                return self._send(200, app.backtest(b))
            if u.path == "/api/size":
                return self._send(200, app.size(b))
            if u.path == "/api/risk":
                return self._send(200, {"risk": app.risk(), "tickets": app.tickets()})
            if u.path == "/api/approve":
                return self._send(200, app.approve(str(b.get("index", 1)), str(b.get("reply", ""))))
            if u.path == "/api/decline":
                return self._send(200, app.decline(str(b.get("index", 1))))
            if u.path == "/api/execute":
                return self._send(200, app.execute(str(b.get("index", 1)), b.get("confirm")))
            if u.path == "/api/protect":
                return self._send(200, app.protect(str(b.get("symbol", "")).upper()))
            if u.path == "/api/flatten":
                return self._send(200, app.flatten(str(b.get("symbol", "")).upper()))
            if u.path == "/api/cancel":
                return self._send(200, app.cancel(str(b.get("broker_id", ""))))
            if u.path == "/api/favorites":
                return self._send(200, app.favorites_set(b.get("symbols", [])))
            if u.path == "/api/settings":
                return self._send(200, app.settings(b))
            if u.path == "/api/fyers/setup":
                return self._send(200, app.fyers_setup(b))
            if u.path == "/api/clock":
                if not app.demo:
                    return self._send(400, {"error": "the clock only moves in demo mode"})
                app.clock.set(b.get("time"), b.get("playing"), b.get("speed"))
                return self._send(200, app.status())
            if u.path == "/api/demo/reset":
                if not app.demo:
                    return self._send(400, {"error": "demo only"})
                with app.book_lock:                  # not while a background check is writing them
                    for f in ("watchlist.json", "entry.json", "plan.json", "timemachine.json", "orders.json",
                              "portfolio.json", "prices.json"):
                        p = os.path.join("trader", f)
                        if os.path.exists(p):
                            os.remove(p)
                    shutil.rmtree(os.path.join("trader", "state"), ignore_errors=True)
                    os.makedirs(os.path.join("trader", "state"), exist_ok=True)
                    app.clock.set("09:50", playing=False)
                    app.market_doc = None
                return self._send(200, app.status())
            return self._send(404, {"error": "not found"})
        except (ToolError, fyers.FyersError, scan_mod.ScanError) as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:
            traceback.print_exc()
            return self._send(500, {"error": "%s: %s" % (type(e).__name__, e)})

    def stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        app = self.app
        try:
            while True:
                every = app.every()["stream"]
                snap = app.snapshot()
                self.wfile.write(("data: %s\n\n" % json.dumps(snap, default=str)).encode("utf-8"))
                self.wfile.flush()
                time.sleep(every)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return


def main(argv=None):
    ap = argparse.ArgumentParser(description="The day-trader dashboard (local, standard library only).")
    ap.add_argument("--demo", action="store_true", help="replay 2026-10-19 from the test data")
    ap.add_argument("--workdir", help="your trading folder, with trader/ in it (default: here; demo: ./trader-demo)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args(argv)
    workdir = a.workdir or ("trader-demo" if a.demo else ".")
    app = App(workdir, a.demo, a.port)
    Handler.app = app
    try:
        srv = Server(("127.0.0.1", a.port), Handler)
    except OSError as e:
        print("Port %d is already in use: the dashboard is probably still running in another Terminal "
              "window. Press Control+C there, or stop it with:\n    %s\n"
              "then start it again. (Keep port 8765: the FYERS login comes back to that address.)\n(%s)"
              % (a.port, ("Get-NetTCPConnection -LocalPort %d | ForEach-Object { Stop-Process -Id "
                          "$_.OwningProcess -Force }   (in PowerShell)" % a.port) if os.name == "nt"
                 else "lsof -ti :%d | xargs kill" % a.port, e))
        return 1
    srv.daemon_threads = True
    url = "http://127.0.0.1:%d/" % a.port
    print("Day-trader dashboard on %s (%s, working folder %s). Ctrl+C stops it." % (
        url, "DEMO replay of 2026-10-19" if a.demo else "live data", app.workdir))
    if not a.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
