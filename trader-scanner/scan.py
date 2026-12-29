#!/usr/bin/env python3
"""Chart Scanner for trader-scanner: scan thousands of charts for setups. Standard library only.

    python3 scan.py universe                          # NSE's equity list -> trader/universe.txt
    python3 scan.py universe --list nifty500          # or just the Nifty 500
    python3 scan.py daily                             # before the open: daily setups -> trader/watchlist.json
    python3 scan.py daily --symbols RELIANCE,TCS,M&M  # or --watchlist FILE, or --limit 200
    python3 scan.py orb                               # after 9:35 AM IST: opening-range breakouts so far
    python3 scan.py orb --at 10:15 --or-minutes 15    # cut the clock at 10:15 AM IST
    python3 scan.py orb --review                      # after the close: the whole day's breakouts, and how each ended
    python3 scan.py orb --review --date 2026-12-24    # the same for an earlier day (up to 30 days back)
    python3 scan.py orb --offline wall5m.json.gz --now "2026-10-19 10:15" --min-price 0

universe  Downloads NSE's list of listed equities (EQUITY_L.csv) and keeps
          the shares you can day trade: series EQ only. BE, BZ and the other
          trade-for-trade series settle every trade by delivery, so they
          cannot be bought and sold the same day; SME (SM, ST) and the rest
          are out too. --list nifty500 keeps only the Nifty 500
          (ind_nifty500list.csv). Symbols are NSE's own (RELIANCE, M&M,
          BAJAJ-AUTO); Yahoo gets them with .NS added.

daily     Pre-market scan of daily CLOSES (Yahoo spark: 20 symbols a request,
          3 months of 1-day bars, closes only). Liquidity from the spark meta:
          regularMarketPrice >= --min-price (20) and regularMarketVolume >=
          --min-volume (500,000). Setups, from closes only:
            breakout_20d     the last close is above every close of the 20 before it
            bull_flag        up more than 10 % over the 10 sessions before the
                             last 5, then the last 5 closes inside a 5 % range
            reclaim_ma20     closed under the 20-day average, then closed above it
            oversold         RSI 14 (Wilder) under 30
            oversold_bounce  RSI 14 was under 30 yesterday and today closed up
          Today's daily bar is dropped until the session's close.

orb       Opening-range breakouts, 5-minute bars. The range is the first
          --or-minutes (15) of the session. Stage 1: spark closes for every
          symbol (1 day of 5-minute bars, 20 a request); a chart goes on only
          if a completed bar after the range closed at or above the highest
          close of the range (a necessary condition). Stage 2: each candidate's
          v8 chart (real highs and lows): range high = the highest high of the
          range bars, a hit = the first completed bar to CLOSE above it, at that
          bar's close time. Stage 2 fetches at most --max-confirm (200) charts,
          the most traded candidates first (price x volume so far), and says
          so when it stops short. A chart is usable only when every 5-minute
          bar from 9:15 to the cutoff is there (a missing bar is a halt or no
          trades). Floors: --min-price 20 (last close), --min-volume 0.

          --review looks back at a finished session instead: every breakout
          up to no_entries_after, and what the plan would have done with it
          (stop at the range middle, target 2R, flat-by, slippage, charges), by
          trader-backtest's own rules. It writes trader/review-DATE.json and
          leaves the watchlist alone: a review is for learning, not trading.

Bars: null closes are dropped, a bar off the 5-minute grid (the live tick,
like 10:49:45) is dropped, and a bar counts only once it is complete
(start + 5 minutes <= the clock). Times are India (IST). --now pins the
clock ("2026-10-19 10:15", India time (IST); ...Z for UTC).

Yahoo's endpoints are free, unofficial and can lag. query2 first, query1 on
a 429 or 5xx, one retry after a pause on a 429. A polite pause between
requests (--pause). Partial results are reported as partial.

--offline PATH reads files instead of the network: universe wants a folder
with EQUITY_L.csv (and ind_nifty500list.csv for --list nifty500); daily and orb take a folder of
<T>.json v8 chart files or spark responses, or one file that is a spark
response, a v8 chart, or a bundle {"TSLA": <v8 json>, ...}. .json.gz is fine.

A scan is a list of charts that match a rule, not a list of stocks to buy.
Exit code 0 when the scan found something, 1 when it did not or could not run.
"""

import argparse
import csv
import datetime
import gzip
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0; +https://github.com/Jakeschincariol/day-trader-skill)"
YAHOO_HOSTS = ("https://query2.finance.yahoo.com", "https://query1.finance.yahoo.com")
NSE_LISTS = {"all": "EQUITY_L.csv", "nifty500": "ind_nifty500list.csv"}
NSE_URLS = {"EQUITY_L.csv": "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv",
            "ind_nifty500list.csv": "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv"}
NSE_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/126.0 Safari/537.36")  # NSE's archive turns away requests that do not look like a browser
YAHOO_SUFFIX = ".NS"
SPARK_MAX = 20      # Yahoo's spark answers 400 above 20 symbols
PAUSE = 0.3         # seconds between requests: be polite to free endpoints
BACKOFF = 5.0       # seconds to wait before the one retry after a 429
SLEEP = time.sleep  # tests swap this out
BAR_MIN = 5
MAX_CONFIRM = 200   # stage-2 v8 charts per orb scan, most traded first
MIN_DAILY_BARS = 30
DEFAULT_UNIVERSE = "trader/universe.txt"
NOTE = "A scan is a list of charts that match a rule, not a list of stocks to buy."

NSE_HOLIDAYS = {  # equity segment, weekdays only; from NSE's holiday circulars
    "2026-01-15": "Municipal Corporation elections (Maharashtra)",
    "2026-01-26": "Republic Day",
    "2026-03-03": "Holi",
    "2026-03-26": "Shri Ram Navami",
    "2026-03-31": "Shri Mahavir Jayanti",
    "2026-04-03": "Good Friday",
    "2026-04-14": "Dr. Baba Saheb Ambedkar Jayanti",
    "2026-05-01": "Maharashtra Day",
    "2026-05-28": "Bakri Id",
    "2026-06-26": "Muharram",
    "2026-09-14": "Ganesh Chaturthi",
    "2026-10-02": "Mahatma Gandhi Jayanti",
    "2026-10-20": "Dussehra",
    "2026-11-10": "Diwali Balipratipada",
    "2026-11-24": "Prakash Gurpurb Sri Guru Nanak Dev",
    "2026-12-25": "Christmas",
    # 2027: NSE circular NSE/CMTR/78111, 22 December 2026
    "2027-01-26": "Republic Day",
    "2027-03-10": "Id-Ul-Fitr (Ramadan Eid)",
    "2027-03-22": "Holi",
    "2027-03-26": "Good Friday",
    "2027-04-14": "Dr. Baba Saheb Ambedkar Jayanti",
    "2027-04-15": "Shri Ram Navami",
    "2027-04-19": "Shri Mahavir Jayanti",
    "2027-05-17": "Bakri Id",
    "2027-06-16": "Muharram",
    "2027-10-29": "Diwali Laxmi Pujan",
}
NSE_EARLY_CLOSE = {}  # NSE has no scheduled half days. Muhurat trading (an evening hour on Diwali) is not covered.
CALENDAR_YEARS = (2026, 2027)  # NSE publishes the next year's list in December: add it here then
OPEN = datetime.time(9, 15)
CLOSE = datetime.time(15, 30)
EARLY = datetime.time(13, 0)

SETUPS = [
    ("breakout_20d", "20-day closing-high breakout"),
    ("bull_flag", "bull flag"),
    ("reclaim_ma20", "reclaimed the 20-day average"),
    ("oversold", "oversold (RSI under 30)"),
    ("oversold_bounce", "oversold bounce"),
]
LABEL = dict(SETUPS)


class ScanError(Exception):
    pass


# ---------------------------------------------------------------- time

IST_OFFSET = datetime.timedelta(hours=5, minutes=30)  # India Standard Time: UTC+5:30 all year, no daylight saving


def to_ist(utc):
    """UTC (naive or aware) -> naive India wall-clock time."""
    if utc.tzinfo is not None:
        utc = utc.astimezone(datetime.timezone.utc)
    return utc.replace(tzinfo=None) + IST_OFFSET


def ist_to_utc(local):
    """Naive India time -> naive UTC."""
    return local - IST_OFFSET


def ts_to_ist(ts):
    """Unix seconds -> naive India time (IST). Never uses the machine's time zone."""
    return to_ist(datetime.datetime(1970, 1, 1) + datetime.timedelta(seconds=int(ts)))


def parse_now(text):
    """ISO time -> naive UTC. A time without an offset is taken as India time (IST)."""
    if not text:
        return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    t = text.strip().replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        raise ScanError('--now wants a time like "2026-10-19 10:15" (IST) or ...Z (UTC)')
    if dt.tzinfo is None:
        return ist_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def parse_hhmm(text, flag="--at"):
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", text or "")
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ScanError("%s wants an India time (IST) like 10:15" % flag)
    return datetime.time(int(m.group(1)), int(m.group(2)))


def trading_day(d):
    """(is_trading_day, reason). Weekends and the NSE holiday list."""
    if d.weekday() >= 5:
        return False, "weekend"
    name = NSE_HOLIDAYS.get(d.isoformat())
    if name:
        return False, "NSE holiday: " + name
    return True, ""


def session(d):
    """(open_time, close_time) in India time (IST), or None if closed all day."""
    ok, _ = trading_day(d)
    if not ok:
        return None
    return OPEN, (EARLY if d.isoformat() in NSE_EARLY_CLOSE else CLOSE)


def clock_label(t):
    """datetime or time -> '10:15 AM'."""
    h = t.hour % 12 or 12
    return "%d:%02d %s" % (h, t.minute, "AM" if t.hour < 12 else "PM")


def day_label(d):
    return "%s %s" % (d.strftime("%a"), d.isoformat())


# ---------------------------------------------------------------- network

def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def fyers_bridge():
    """trader-broker/fyers_api.py when FYERS is today's data source (you logged in to FYERS
    this morning, or TRADER_DATA_SOURCE=fyers), else None and Yahoo it is. FYERS' bars come
    back in Yahoo's chart shape, so nothing else changes."""
    folder = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "trader-broker")
    if not os.path.isfile(os.path.join(folder, "fyers_api.py")):
        return None
    if folder not in sys.path:
        sys.path.insert(0, folder)
    try:
        import fyers_api
    except ImportError:
        return None
    return fyers_api if fyers_api.data_source() == "fyers" else None


_fell_back = []


def fyers_fallback(err, error_class=Exception):
    """FYERS failed (down, logged out, a limit): say so once on stderr, and Yahoo answers
    instead. With "fyers_only" on, there is no Yahoo backup: the failure is the answer."""
    fy = sys.modules.get("fyers_api")
    if fy is not None and fy.fyers_only():
        raise error_class("FYERS only is on, so no Yahoo backup: %s" % err)
    if not _fell_back:
        sys.stderr.write("FYERS: %s; using Yahoo for this instead.\n" % err)
    _fell_back.append(str(err))


def yahoo_get(path):
    """GET a Yahoo Finance path. query2 first, query1 on a 429 or 5xx, and one
    more round after BACKOFF seconds if a 429 was seen. 4xx other than 429 is final.
    When FYERS is the data source, the same answer comes from FYERS instead."""
    fy = fyers_bridge()
    if fy:
        try:
            return fy.yahoo_compat(path)
        except fy.FyersError as e:
            fyers_fallback(e, ScanError)
    last = "no answer"
    for attempt in (0, 1):
        saw_429 = False
        for host in YAHOO_HOSTS:
            try:
                return http_get(host + path)
            except urllib.error.HTTPError as e:
                last = "HTTP %d" % e.code
                try:
                    body = e.read().decode("utf-8", "replace") if 400 <= e.code < 500 and e.code != 429 else ""
                except Exception:
                    body = ""
                finally:
                    e.close()
                if e.code == 429:
                    saw_429 = True
                    continue
                if e.code >= 500:
                    continue
                if body.strip().startswith("{"):
                    return body  # Yahoo's JSON error ("No data found"), parsed by the caller
                raise ScanError("Yahoo answered %s for %s" % (last, path.split("?")[0]))
            except (urllib.error.URLError, OSError) as e:
                last = str(getattr(e, "reason", e))
                continue
        if attempt == 0 and saw_429:
            SLEEP(BACKOFF)
            continue
        break
    raise ScanError("Yahoo answered %s for %s" % (last, path.split("?")[0]))


def to_yahoo(sym):
    """NSE symbol -> Yahoo's: RELIANCE -> RELIANCE.NS, M&M -> M&M.NS."""
    sym = sym.upper().strip()
    return sym if sym.endswith(YAHOO_SUFFIX) else sym + YAHOO_SUFFIX


def from_yahoo(ysym):
    ysym = ysym.upper().strip()
    return ysym[:-len(YAHOO_SUFFIX)] if ysym.endswith(YAHOO_SUFFIX) else ysym


def _q(sym):
    return urllib.parse.quote(sym, safe="-.")


def spark_path(symbols, rng, interval):
    return "/v7/finance/spark?symbols=%s&range=%s&interval=%s" % (
        ",".join(_q(to_yahoo(s)) for s in symbols), rng, interval)


def chart_path(sym, rng, interval):
    return "/v8/finance/chart/%s?range=%s&interval=%s" % (_q(to_yahoo(sym)), rng, interval)


# ---------------------------------------------------------------- parsing

def series_from_result(res):
    """A Yahoo chart result (v8 or one spark response) -> plain lists."""
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0] or {}
    t = res.get("timestamp") or []
    n = len(t)

    def col(k):
        v = q.get(k)
        return list(v) + [None] * (n - len(v)) if isinstance(v, list) else None
    return {"t": list(t), "c": col("close") or [None] * n, "o": col("open"), "h": col("high"),
            "l": col("low"), "v": col("volume"), "meta": res.get("meta") or {}}


def parse_spark(text_or_doc, wanted=None):
    """Spark JSON -> {SYM: series}. Symbols Yahoo does not know are simply missing
    from the answer. `wanted` maps Yahoo symbols back to ours (M&M.NS -> M&M)."""
    doc = json.loads(text_or_doc) if isinstance(text_or_doc, str) else text_or_doc
    sp = (doc or {}).get("spark") if isinstance(doc, dict) else None
    if not isinstance(sp, dict):
        raise ScanError("Yahoo's spark answer is not the shape this tool knows")
    err = sp.get("error")
    out = {}
    for item in sp.get("result") or []:
        resp = item.get("response") or []
        if not resp:
            continue
        ysym = item.get("symbol") or (resp[0].get("meta") or {}).get("symbol") or ""
        sym = (wanted or {}).get(ysym.upper(), from_yahoo(ysym))
        out[sym] = series_from_result(resp[0])
    if err and not out:
        raise ScanError("Yahoo spark: %s" % (err.get("description") or err.get("code") or err))
    return out


def parse_chart(text_or_doc, sym=""):
    """v8 chart JSON -> series. Raises ScanError for Yahoo's 'no data' answers."""
    try:
        doc = json.loads(text_or_doc) if isinstance(text_or_doc, str) else text_or_doc
        chart = doc["chart"]
    except (ValueError, KeyError, TypeError):
        raise ScanError("Yahoo returned something unexpected for %s" % sym)
    res = chart.get("result")
    if not res:
        err = chart.get("error") or {}
        raise ScanError("no data for %s: %s" % (sym, err.get("description", "unknown ticker")))
    return series_from_result(res[0])


def _read_maybe_gz(path):
    if path.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return fh.read()
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _stem(name):
    for ext in (".json.gz", ".json"):
        if name.endswith(ext):
            return name[:-len(ext)]
    return name


def _absorb(doc, name_hint, data, errors):
    """One parsed offline JSON doc -> data / errors."""
    if isinstance(doc, dict) and "spark" in doc:
        data.update(parse_spark(doc))
    elif isinstance(doc, dict) and "chart" in doc:
        sym = name_hint
        if not sym:
            try:
                sym = (doc["chart"].get("result") or [{}])[0]["meta"]["symbol"]
            except (AttributeError, KeyError, TypeError, IndexError):
                raise ScanError("an offline v8 chart without a symbol: name the file <TICKER>.json")
        sym = from_yahoo(sym)
        try:
            data[sym] = parse_chart(doc, sym)
        except ScanError as e:
            errors[sym] = str(e)
    elif isinstance(doc, dict):
        for k, v in doc.items():
            _absorb(v, k, data, errors)
    else:
        raise ScanError("offline file %s is not a spark answer, a v8 chart or a bundle" % name_hint)


def load_offline(path):
    """A folder of <T>.json(.gz) files or one file -> ({SYM: series}, {SYM: error})."""
    data, errors = {}, {}
    if os.path.isdir(path):
        names = sorted(f for f in os.listdir(path) if f.endswith((".json", ".json.gz")))
        if not names:
            raise ScanError("no .json files in %s" % path)
        for f in names:
            try:
                doc = json.loads(_read_maybe_gz(os.path.join(path, f)))
            except ValueError as e:
                raise ScanError("%s is not valid JSON: %s" % (f, e))
            if isinstance(doc, dict) and ("chart" in doc or "spark" in doc):
                _absorb(doc, "" if "spark" in doc else _stem(f), data, errors)
            else:
                _absorb(doc, "", data, errors)
    elif os.path.isfile(path):
        try:
            doc = json.loads(_read_maybe_gz(path))
        except ValueError as e:
            raise ScanError("%s is not valid JSON: %s" % (path, e))
        _absorb(doc, "", data, errors)
    else:
        raise ScanError("no offline file or folder at %s" % path)
    return data, errors


# ---------------------------------------------------------------- universe

NSE_SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9&\-]{0,19}$")
SERIES_WHY = {"BE": "trade-for-trade (BE)", "BZ": "trade-for-trade (BZ)", "SM": "SME", "ST": "SME",
              "IV": "InvIT", "RR": "REIT", "E1": "debt", "N1": "debt"}


def _csv_rows(text, need, what):
    rows = list(csv.reader(io.StringIO(text.replace("\r", ""))))
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not rows:
        raise ScanError("%s is empty" % what)
    hdr = [h.strip().upper() for h in rows[0]]
    if not set(need) <= set(hdr):
        raise ScanError("not NSE's %s (header %s)" % (what, ",".join(rows[0])[:80]))
    return [dict(zip(hdr, [c.strip() for c in r])) for r in rows[1:]]


def parse_equity_list(text):
    """EQUITY_L.csv -> rows with SYMBOL, NAME OF COMPANY, SERIES, ..."""
    return _csv_rows(text, ("SYMBOL", "NAME OF COMPANY", "SERIES"), "equity list (EQUITY_L.csv)")


def parse_index_list(text):
    """ind_nifty500list.csv -> rows with SYMBOL, COMPANY NAME, SERIES, ..."""
    return _csv_rows(text, ("SYMBOL", "COMPANY NAME"), "index list")


def classify(row):
    """One EQUITY_L row -> 'keep' or the reason it is out."""
    sym = (row.get("SYMBOL") or "").strip().upper()
    series = (row.get("SERIES") or "").strip().upper()
    if not NSE_SYMBOL.match(sym):
        return "not a plain symbol"
    if series != "EQ":
        return SERIES_WHY.get(series, "series %s" % (series or "blank"))
    return "keep"


def build_universe(texts, which="all"):
    """{filename: text} -> (kept [(SYM, name)], counts, None)."""
    if which not in NSE_LISTS:
        raise ScanError("--list wants one of %s" % ", ".join(sorted(NSE_LISTS)))
    if "EQUITY_L.csv" not in texts:
        raise ScanError("missing EQUITY_L.csv")
    kept, counts = {}, {}
    rows = parse_equity_list(texts["EQUITY_L.csv"])
    counts["rows"] = len(rows)
    for r in rows:
        why = classify(r)
        counts[why] = counts.get(why, 0) + 1
        if why == "keep":
            kept[r["SYMBOL"].upper()] = " ".join(r.get("NAME OF COMPANY", "").split())
    if which == "nifty500":
        fname = NSE_LISTS["nifty500"]
        if fname not in texts:
            raise ScanError("missing %s" % fname)
        index = {r["SYMBOL"].upper() for r in parse_index_list(texts[fname])}
        out = [s for s in kept if s not in index]
        counts["not in the Nifty 500"] = len(out)
        counts["keep"] = counts.get("keep", 0) - len(out)
        kept = {s: n for s, n in kept.items() if s in index}
    return sorted(kept.items()), counts, None


# ---------------------------------------------------------------- daily setups

def rsi(closes, n=14):
    """Wilder's RSI on closes (the same math as the reel's refs/scan.py)."""
    if len(closes) < n + 1:
        return None
    g = [max(0.0, closes[i] - closes[i - 1]) for i in range(1, len(closes))]
    lo = [max(0.0, closes[i - 1] - closes[i]) for i in range(1, len(closes))]
    ag, al = sum(g[:n]) / n, sum(lo[:n]) / n
    for i in range(n, len(g)):
        ag = (ag * (n - 1) + g[i]) / n
        al = (al * (n - 1) + lo[i]) / n
    return 100 - 100 / (1 + ag / al) if al else 100.0


def daily_closes(series, now_utc):
    """[(date, close)] of COMPLETE daily bars: null closes dropped, today's bar dropped
    until the session closes, anything dated after the clock dropped."""
    now = to_ist(now_utc)
    today = now.date()
    s = session(today)
    today_done = s is None or now.time() >= s[1]
    out = {}
    for ts, c in zip(series["t"], series["c"]):
        if c is None:
            continue
        d = ts_to_ist(ts).date()
        if d > today or (d == today and not today_done):
            continue
        out[d] = float(c)  # one bar a day: a late duplicate (the live tick) wins
    return sorted(out.items())


def find_setups(closes):
    """closes (oldest first, >= 30) -> (setup keys, numbers)."""
    c = closes
    last = c[-1]
    hi20 = max(c[-21:-1])
    ma20 = sum(c[-20:]) / 20.0
    ma20_prev = sum(c[-21:-1]) / 20.0
    run = c[-6] / c[-16] - 1
    rng5 = (max(c[-5:]) - min(c[-5:])) / last
    r = rsi(c)
    r_prev = rsi(c[:-1])
    tags = []
    if last > hi20:
        tags.append("breakout_20d")
    if run > 0.10 and rng5 < 0.05:
        tags.append("bull_flag")
    if c[-2] < ma20_prev and last > ma20:
        tags.append("reclaim_ma20")
    if r is not None and r < 30:
        tags.append("oversold")
    if r_prev is not None and r_prev < 30 and last > c[-2]:
        tags.append("oversold_bounce")
    return tags, {"rsi": r, "rsi_prev": r_prev, "high20": hi20, "ma20": ma20,
                  "run_pct": run * 100, "range5_pct": rng5 * 100}


def scan_daily(data, symbols, now_utc, min_price, min_volume):
    """Pure. data = {SYM: series}. Returns (hits, counts, last_date)."""
    hits, dates = [], {}
    counts = {"requested": len(symbols), "fetched": 0, "illiquid": 0, "short": 0, "scanned": 0}
    for sym in symbols:
        s = data.get(sym)
        if not s:
            continue
        counts["fetched"] += 1
        bars = daily_closes(s, now_utc)
        meta = s.get("meta") or {}
        price = meta.get("regularMarketPrice")
        if price is None and bars:
            price = bars[-1][1]
        vol = meta.get("regularMarketVolume")
        if price is None or price < min_price or (min_volume > 0 and (vol is None or vol < min_volume)):
            counts["illiquid"] += 1
            continue
        if len(bars) < MIN_DAILY_BARS:
            counts["short"] += 1
            continue
        counts["scanned"] += 1
        d_last = bars[-1][0]
        dates[d_last] = dates.get(d_last, 0) + 1
        closes = [c for _, c in bars]
        tags, nums = find_setups(closes)
        if tags:
            hits.append({"symbol": sym, "setups": tags, "price": round(closes[-1], 2),
                         "close_date": d_last.isoformat(), "rsi": round(nums["rsi"], 1),
                         "volume": int(vol) if vol is not None else None})
    hits.sort(key=lambda h: (-(h["price"] * (h["volume"] or 0)), h["symbol"]))  # most rupees traded first
    last_date = max(dates, key=lambda d: (dates[d], d)) if dates else None
    counts["hits"] = len(hits)
    return hits, counts, last_date


# ---------------------------------------------------------------- opening-range breakout

def slot(day, k):
    return datetime.datetime.combine(day, OPEN) + datetime.timedelta(minutes=BAR_MIN * k)


def session_bars(series, day, cutoff):
    """5-minute bars of `day` that are complete at `cutoff` (naive India time (IST)),
    on the grid, with a close. Sorted, one per slot."""
    s = session(day)
    close_t = s[1] if s else CLOSE
    out = {}
    hs, ls = series.get("h"), series.get("l")
    for i, ts in enumerate(series["t"]):
        c = series["c"][i]
        if c is None:
            continue
        et = ts_to_ist(ts)
        if et.date() != day or et.second or et.minute % BAR_MIN:
            continue  # another day, or the live tick off the grid
        if et.time() < OPEN or et.time() >= close_t:
            continue  # pre-market, after hours, the 3:30 PM closing print
        if et + datetime.timedelta(minutes=BAR_MIN) > cutoff:
            continue  # still in progress at the cutoff
        v = series.get("v")
        o = series.get("o")
        out[et] = {"start": et, "c": float(c), "o": None if not o or o[i] is None else float(o[i]),
                   "h": None if not hs or hs[i] is None else float(hs[i]),
                   "l": None if not ls or ls[i] is None else float(ls[i]),
                   "v": (v[i] or 0) if v else 0}
    return [out[k] for k in sorted(out)]


def usable(bars, day, cutoff, n_range):
    """Every slot from 9:15 to the cutoff is there, and at least the range."""
    want = int((cutoff - slot(day, 0)).total_seconds() // (BAR_MIN * 60))
    s = session(day)
    if s:
        want = min(want, int((datetime.datetime.combine(day, s[1]) - slot(day, 0)).total_seconds()
                             // (BAR_MIN * 60)))
    if want < n_range or len(bars) != want:
        return False
    return all(b["start"] == slot(day, k) for k, b in enumerate(bars))


def orb_candidate(bars, n_range):
    """Stage 1, closes only: some completed bar after the range closed at or above
    the highest close of the range. Necessary for a breakout (range high >= any range close)."""
    top = max(b["c"] for b in bars[:n_range])
    return any(b["c"] >= top for b in bars[n_range:])


def orb_hit(bars, n_range):
    """Stage 2, real highs and lows: the first completed bar to CLOSE above the range high."""
    rng = bars[:n_range]
    if any(b["h"] is None or b["l"] is None for b in rng):
        return None
    oh = max(b["h"] for b in rng)
    ol = min(b["l"] for b in rng)
    for k in range(n_range, len(bars)):
        b = bars[k]
        if b["c"] > oh:
            closes_at = b["start"] + datetime.timedelta(minutes=BAR_MIN)
            return {"price": round(b["c"], 2), "at": clock_label(closes_at),
                    "bar_start": b["start"].strftime("%H:%M"), "bar_index": k,
                    "or_high": round(oh, 2), "or_low": round(ol, 2),
                    "pct_over": round((b["c"] / oh - 1) * 100, 2), "_t": closes_at}
    return None


# ---------------------------------------------------------------- the score (ranking only)

NIFTY = "NSE:NIFTY50-INDEX"          # FYERS' Nifty 50, read in the scan's own quote request
SCORE_POINTS = {"volume": 30, "strength": 20, "range": 20, "market": 15, "room": 15}


def _ramp(x, lo, hi):
    """0 at lo, 1 at hi, straight in between (works downhill when lo > hi)."""
    if hi == lo:
        return 1.0 if x >= hi else 0.0
    return max(0.0, min(1.0, (x - lo) / float(hi - lo)))


def score_breakout(bars, n_range, k, prior=None, market_pct=None, target_r=2.0):
    """How strong a breakout looks, 0 to 100. Ranking only: it changes no rule.

    bars       today's 5-minute bars from 9:15, in order: dicts with h, l, c, v
    k          the index of the breakout bar (the first close above the range high)
    prior      earlier sessions' bars, oldest first, the same shape (the scan asks FYERS
               for 5 days in its one request per stock); missing -> those parts score half
    market_pct the Nifty 50 against its open, in %; None -> half

    The five parts (points): volume 30 (today's volume to the breakout bar against the same
    bars on earlier days: 2.5x or more is full), strength 20 (the close past the range high,
    in R, with the stop at the range midpoint: 0.15 to 0.5R is full, a chase past 0.85R is 0),
    range 20 (the opening range as % of the price: 0.6 to 2% is full, under 0.2% or over 4% is
    0), market 15 (Nifty up 0.2% or more is full, down 0.2% or more is 0), room 15 (yesterday's
    high: already under the price, or 2R or more above it, is full; within 0.5R is 0).
    -> (score, one-line reason, {part: points})."""
    rng = bars[:n_range]
    oh = max(b["h"] for b in rng)
    ol = min(b["l"] for b in rng)
    entry = bars[k]["c"]
    stop = (oh + ol) / 2.0
    risk = entry - stop
    parts, why, unknown = {}, [], []
    # 1. relative volume, to the breakout bar
    today_vol = sum((b.get("v") or 0) for b in bars[:k + 1])
    past = [sum((b.get("v") or 0) for b in d[:k + 1]) for d in (prior or []) if len(d) > k]
    past = [v for v in past if v > 0]
    if past and today_vol:
        rv = today_vol / (sum(past) / len(past))
        parts["volume"] = SCORE_POINTS["volume"] * _ramp(rv, 0.5, 2.5)
        why.append("volume %.1fx usual" % rv)
    else:
        parts["volume"] = SCORE_POINTS["volume"] / 2.0
        unknown.append("volume")
    # 2. breakout strength, in R
    st = (entry - oh) / risk if risk > 0 else 0.0
    parts["strength"] = SCORE_POINTS["strength"] * (_ramp(st, 0.0, 0.15) if st < 0.5 else _ramp(st, 0.85, 0.5))
    why.append("%.2fR past the range" % st)
    # 3. range quality
    w = 100.0 * (oh - ol) / entry if entry else 0.0
    parts["range"] = SCORE_POINTS["range"] * (_ramp(w, 0.2, 0.6) if w < 2.0 else _ramp(w, 4.0, 2.0))
    why.append("range %.1f%%" % w)
    # 4. the market
    if market_pct is None:
        parts["market"] = SCORE_POINTS["market"] / 2.0
        unknown.append("Nifty")
    else:
        parts["market"] = SCORE_POINTS["market"] * _ramp(market_pct, -0.2, 0.2)
        why.append("Nifty %+.1f%%" % market_pct)
    # 5. room to the target: yesterday's high
    if prior and prior[-1] and risk > 0:
        pdh = max(b["h"] for b in prior[-1])
        if pdh <= entry:
            parts["room"] = float(SCORE_POINTS["room"])
            why.append("above yesterday's high")
        else:
            gap = (pdh - entry) / risk
            parts["room"] = SCORE_POINTS["room"] * _ramp(gap, 0.5, target_r)
            why.append("yesterday's high %.1fR above" % gap)
    else:
        parts["room"] = SCORE_POINTS["room"] / 2.0
        unknown.append("yesterday's high")
    if unknown:
        why.append("no data for %s (counted half)" % ", ".join(unknown))
    parts = {k_: round(v, 1) for k_, v in parts.items()}
    return int(round(sum(parts.values()))), " · ".join(why), parts


def earlier_sessions(series, day, n=4):
    """Up to n complete sessions before `day` in a series, oldest first (the bars score_breakout reads)."""
    days = sorted({ts_to_ist(t).date() for t in series.get("t") or [] if ts_to_ist(t).date() < day})[-n:]
    out = []
    for d in days:
        s = session(d)
        if not s:
            continue
        bars = session_bars(series, d, datetime.datetime.combine(d, s[1]))
        if bars and all(b["h"] is not None and b["l"] is not None for b in bars):
            out.append(bars)
    return out


def orb_window(now_utc, at, or_minutes, until, explicit_day=None):
    """-> (day, cutoff naive IST) or raise ScanError with the plain message."""
    now = to_ist(now_utc)
    day = explicit_day or now.date()
    if or_minutes < BAR_MIN or or_minutes % BAR_MIN or or_minutes > 120:
        raise ScanError("--or-minutes wants a multiple of 5 from 5 to 120 (15 is the classic)")
    ok, why = trading_day(day)
    if not ok:
        raise ScanError("No session on %s (%s): the market is closed. Run orb on a trading day "
                        "after the opening range, or replay a past day with --offline." % (day_label(day), why))
    s = session(day)
    range_end = slot(day, or_minutes // BAR_MIN)
    first_close = range_end + datetime.timedelta(minutes=BAR_MIN)
    close_dt = datetime.datetime.combine(day, s[1])
    if at is not None:
        cutoff = datetime.datetime.combine(day, at)
        if explicit_day is None and cutoff > now + datetime.timedelta(seconds=59):
            raise ScanError("--at %s is later than now (%s IST)." % (at.strftime("%H:%M"), clock_label(now)))
        if cutoff > close_dt:
            raise ScanError("--at %s is after the %s close on %s." % (at.strftime("%H:%M"), clock_label(close_dt),
                                                                       day_label(day)))
    else:
        cutoff = now.replace(second=0, microsecond=0)
        if cutoff >= close_dt:
            raise ScanError("The market closed at %s IST on %s. See the whole day with --review, or replay a moment with --at 10:15."
                            % (clock_label(close_dt), day_label(day)))
    if cutoff < first_close:
        raise ScanError("It is %s IST: the %d-minute opening range runs 9:15 to %s and the first bar after it "
                        "closes at %s. Run orb again after %s."
                        % (clock_label(cutoff), or_minutes, clock_label(range_end), clock_label(first_close),
                           clock_label(first_close)))
    if until is not None and cutoff.time() > until:
        raise ScanError("It is %s IST, after %s, your last time for new entries (no_entries_after): an "
                        "opening-range breakout found now is expired. Run orb tomorrow after %s, or replay "
                        "today with --at 10:15." % (clock_label(cutoff), until.strftime("%H:%M"),
                                                      clock_label(first_close)))
    return day, cutoff


def scan_orb(stage1, symbols, day, cutoff, or_minutes, min_price=0.0, min_volume=0, confirm=None,
             max_confirm=None, market_pct=None, review=None):
    """stage1 = {SYM: series} with closes (spark or v8). confirm(sym) -> series with highs/lows
    (None = use the stage-1 series). With confirm and max_confirm, only the max_confirm most
    traded candidates (price x volume so far) are confirmed; the rest are counted as unconfirmed.
    market_pct is the Nifty's move, or a function of the breakout's bar number giving it.
    review (a dict) is for a finished day: a chart counts up to its first missing bar, as the
    scan would have seen it that morning, and each hit's whole-day bars are put in the dict.
    Returns (hits, counts, failed {sym: why})."""
    n_range = or_minutes // BAR_MIN

    def ready(s):
        bars = session_bars(s, day, cutoff)
        if review is None:
            return bars, usable(bars, day, cutoff, n_range)
        k = 0
        while k < len(bars) and bars[k]["start"] == slot(day, k):
            k += 1
        return bars[:k], k > n_range
    counts = {"requested": len(symbols), "fetched": 0, "unusable": 0, "illiquid": 0, "scanned": 0,
              "candidates": 0, "confirmed": 0, "unconfirmed": 0}
    hits, failed, cands = [], {}, []
    for sym in symbols:
        s = stage1.get(sym)
        if not s:
            continue
        counts["fetched"] += 1
        bars, ok = ready(s)
        if not ok:
            counts["unusable"] += 1
            continue
        vol = sum(b["v"] for b in bars) if s.get("v") else (s.get("meta") or {}).get("regularMarketVolume") or 0
        if bars[-1]["c"] < min_price or vol < min_volume:
            counts["illiquid"] += 1
            continue
        counts["scanned"] += 1
        if orb_candidate(bars, n_range):
            cands.append((sym, bars, bars[-1]["c"] * vol))
    counts["candidates"] = len(cands)
    if confirm is not None and max_confirm and len(cands) > max_confirm:
        cands.sort(key=lambda x: -x[2])
        counts["unconfirmed"] = len(cands) - max_confirm
        cands = cands[:max_confirm]
    for sym, bars, _ in cands:
        full, s2 = bars, stage1[sym]
        if confirm is not None:
            try:
                s2 = confirm(sym)
            except ScanError as e:
                failed[sym] = str(e)
                continue
            full, ok = ready(s2)
            if not ok:
                failed[sym] = "the v8 chart has a missing bar"
                continue
        counts["confirmed"] += 1
        h = orb_hit(full, n_range)
        if h:
            prior = earlier_sessions(stage1.get(sym) or {}, day)
            mp = market_pct(h["bar_index"]) if callable(market_pct) else market_pct
            sc, why, parts = score_breakout(full, n_range, h["bar_index"], prior, mp)
            if review is not None:
                review[sym] = session_bars(s2, day, cutoff)
            h.update(score=sc, reason=why, score_parts=parts)
            hits.append(dict({"symbol": sym, "setups": ["orb"]}, **h))
    hits.sort(key=lambda x: (x["_t"], x["symbol"]))
    for h in hits:
        del h["_t"]
    counts["hits"] = len(hits)
    return hits, counts, failed


# ---------------------------------------------------------------- fetching

def progress(a, msg):
    if not getattr(a, "json", False) and not getattr(a, "quiet", False):
        print(msg, file=sys.stderr)


def fetch_spark(symbols, rng, interval, pause, a=None):
    """Batches of 20. -> ({SYM: series}, {SYM: error})."""
    data, failed = {}, {}
    batches = [symbols[i:i + SPARK_MAX] for i in range(0, len(symbols), SPARK_MAX)]
    for k, batch in enumerate(batches):
        if k and pause:
            SLEEP(pause)
        wanted = {to_yahoo(s): s for s in batch}
        try:
            got = parse_spark(yahoo_get(spark_path(batch, rng, interval)), wanted)
        except (ScanError, ValueError) as e:
            for s in batch:
                failed[s] = str(e)
            continue
        for s in batch:
            if s in got:
                data[s] = got[s]
            else:
                failed[s] = "no data from Yahoo"
        if a is not None and len(batches) > 25 and (k + 1) % 50 == 0:
            progress(a, "  spark %d of %d requests" % (k + 1, len(batches)))
    return data, failed


def read_symbols(a, offline_syms=None):
    if a.symbols:
        syms = [s for s in re.split(r"[,\s]+", a.symbols.upper()) if s]
    elif a.watchlist:
        syms = symbols_from_file(a.watchlist)
    elif offline_syms is not None and not a.universe:
        syms = sorted(offline_syms)  # offline: every chart in the file, unless a list was given
    else:
        path = a.universe or DEFAULT_UNIVERSE
        if not os.path.exists(path):
            raise ScanError("no %s yet: run `scan.py universe` first, or pass --symbols" % path)
        syms = symbols_from_file(path)
    out = []
    for s in syms:
        if s not in out:
            out.append(s)
    if a.limit:
        out = out[:a.limit]
    if not out:
        raise ScanError("no symbols to scan")
    return out


def symbols_from_file(path):
    if not os.path.exists(path):
        raise ScanError("no file at %s" % path)
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    if text.lstrip().startswith(("{", "[")):
        try:
            doc = json.loads(text)
        except ValueError as e:
            raise ScanError("%s is not valid JSON: %s" % (path, e))
        items = doc.get("hits", []) if isinstance(doc, dict) else doc
        return [str(x.get("symbol") if isinstance(x, dict) else x).upper() for x in items if x]
    out = []
    for ln in text.splitlines():
        ln = ln.strip()
        if ln and not ln.startswith("#"):
            out.append(ln.split("|")[0].strip().upper())
    return out


def read_config(path):
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except ValueError as e:
        raise ScanError("%s is not valid JSON: %s" % (path, e))
    return cfg if isinstance(cfg, dict) else {}


def write_json(path, doc):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")


def money(x):
    return "\u20b9{:,.2f}".format(x)


# ---------------------------------------------------------------- commands

def cmd_universe(a):
    t0 = time.time()
    texts = {}
    names = ["EQUITY_L.csv"] + ([NSE_LISTS[a.list]] if a.list != "all" else [])
    for k, fname in enumerate(names):
        if a.offline:
            p = os.path.join(a.offline, fname)
            if not os.path.exists(p):
                raise ScanError("no %s in %s" % (fname, a.offline))
            with open(p, encoding="utf-8", errors="replace") as fh:
                texts[fname] = fh.read()
        else:
            if k and a.pause:
                SLEEP(a.pause)
            try:
                req = urllib.request.Request(NSE_URLS[fname], headers={"User-Agent": NSE_UA, "Accept": "*/*"})
                with urllib.request.urlopen(req, timeout=60) as r:
                    texts[fname] = r.read().decode("utf-8", "replace")
            except urllib.error.HTTPError as e:
                raise ScanError("nseindia.com answered HTTP %d for %s" % (e.code, fname))
            except (urllib.error.URLError, OSError) as e:
                raise ScanError("could not reach nseindia.com: %s" % getattr(e, "reason", e))
    kept, counts, _ = build_universe(texts, a.list)
    if not a.no_write:
        d = os.path.dirname(a.out)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(a.out, "w", encoding="utf-8") as fh:
            for sym, name in kept:
                fh.write("%s|%s\n" % (sym, name))
    dropped = {k: v for k, v in counts.items() if k not in ("keep", "rows")}
    if a.json:
        print(json.dumps({"count": len(kept), "rows": counts.get("rows", 0), "list": a.list,
                          "dropped": dropped, "out": None if a.no_write else a.out,
                          "seconds": round(time.time() - t0, 1)}, indent=2))
    else:
        print("NSE equity list: %s rows." % "{:,}".format(counts.get("rows", 0)))
        print("Kept %s NSE shares in series EQ%s." % ("{:,}".format(len(kept)),
                                                      " that are in the Nifty 500" if a.list == "nifty500" else ""))
        if dropped:
            print("Dropped: " + ", ".join("%s %s" % ("{:,}".format(v), k)
                                          for k, v in sorted(dropped.items(), key=lambda kv: -kv[1])) + ".")
        if not a.no_write:
            print("Wrote %s (one SYMBOL|Name a line)." % a.out)
    return 0 if kept else 1


def fyers_orb_bars(fy, symbols, rng, live, a):
    """Stage 1 on FYERS, fast: first one quote request per 50 symbols, keeping only those whose
    high today is above today's open (a close above the opening range is impossible otherwise)
    and at or above the price floor; then those charts, several requests at a time. FYERS' bars
    carry real highs and lows, so there is no second, confirming stage.
    -> ({SYM: series}, {SYM: why it failed})."""
    keep, skipped = list(symbols), 0
    a._market_pct = None
    if live:
        progress(a, "Stage 1: today's prices for %s symbols (%d quote requests)..."
                 % ("{:,}".format(len(symbols)), (len(symbols) + 49) // 50))
        try:
            q = fy.quotes(list(symbols) + [NIFTY])
        except fy.FyersError as e:
            raise ScanError("FYERS quotes: %s" % e)
        nq = q.pop(fy.plain_symbol(NIFTY), None) if hasattr(fy, "plain_symbol") else None
        if nq and nq.get("open") and nq.get("price"):
            a._market_pct = round(100.0 * (nq["price"] / nq["open"] - 1), 2)
        keep = []
        for s in symbols:
            v = q.get(s.upper())
            if not v or v.get("high") is None or v.get("open") is None:
                keep.append(s)                  # no quote: let the chart decide
            elif v["high"] > v["open"] and (v.get("price") or 0) >= a.min_price:
                keep.append(s)
        skipped = len(symbols) - len(keep)
        progress(a, "  %s could not have broken out (high not above the open, or under the price floor); "
                    "%s charts to read" % ("{:,}".format(skipped), "{:,}".format(len(keep))))
    else:
        q = {}
    workers = max(1, min(8, fy.plan()["per_second"]))
    progress(a, "Stage 2: %s 5-minute charts from FYERS, %d at a time (up to %d a minute)..."
             % ("{:,}".format(len(keep)), workers, fy.plan()["per_minute"]))
    try:
        # "5d": the same one request per stock also brings the earlier days the score reads
        got, failed = fy.charts(keep, getattr(a, "_chart_range", "5d"), "%dm" % BAR_MIN, quote_map=q, workers=workers,
                                progress=lambda n, t: progress(a, "  stage 2: %d of %d charts" % (n, t)))
    except fy.FyersError as e:
        raise ScanError("FYERS: %s" % e)
    return {s: series_from_result(r) for s, r in got.items()}, failed


def pick_source(symbols, a):
    """'fyers' or 'yahoo' for this run. FYERS gives one symbol per history call and its free
    plan allows 50 calls a minute and 5,000 a day, so a list longer than a watchlist goes to
    Yahoo's batches of 20 for this run, with a note, instead of using up the day's FYERS calls."""
    if a.offline:
        return "yahoo"                      # saved Yahoo answers
    fy = fyers_bridge()
    if not fy:
        return "yahoo"
    if len(symbols) > fy.scan_limit():
        demoted = getattr(fy, "not_prime", lambda: None)()
        if demoted and fy.fyers_only():
            raise ScanError("FYERS is giving this login its Standard plan's limits today, not Prime's, so a scan this "
                            "big cannot run on FYERS. Check Prime at https://fyers.in/web/profile/prime, then log in to "
                            "FYERS again. Until then scan up to %d symbols (your favourites), or allow Yahoo as the "
                            "backup." % fy.scan_limit())
        if fy.fyers_only():
            raise ScanError("FYERS only is on, and FYERS' standard plan allows 50 data calls a minute: scan up to "
                            "%d symbols (your favourites, --symbols or --watchlist), or switch the plan to Prime "
                            "for the whole market" % fy.scan_limit())
        os.environ["TRADER_DATA_SOURCE"] = "yahoo"
        progress(a, "FYERS' standard plan allows 50 data calls a minute, so these %s symbols come from Yahoo "
                    "this run. Scan a watchlist of up to %d (--symbols or --watchlist) for FYERS data, or set "
                    "\"fyers_plan\": \"prime\" in trader/config.json if you have FYERS Prime."
                 % ("{:,}".format(len(symbols)), fy.scan_limit()))
        return "yahoo"
    if len(symbols) > 200:
        progress(a, "FYERS %s: %s symbols, one history request each at up to %d a minute (about %d min)."
                 % (fy.plan_name(), "{:,}".format(len(symbols)), fy.plan()["per_minute"],
                    max(1, len(symbols) // fy.plan()["per_minute"] + 1)))
    return "fyers"


def cmd_daily(a):
    t0 = time.time()
    now = parse_now(a.now)
    offline_syms = None
    if a.offline:
        data, failed = load_offline(a.offline)
        offline_syms = sorted(set(data) | set(failed))
    symbols = read_symbols(a, offline_syms)
    source = pick_source(symbols, a)
    if not a.offline:
        progress(a, "Fetching daily closes for %s symbols (%d spark requests)..."
                 % ("{:,}".format(len(symbols)), (len(symbols) + SPARK_MAX - 1) // SPARK_MAX))
        data, failed = fetch_spark(symbols, "3mo", "1d", a.pause, a)
    hits, counts, last_date = scan_daily(data, symbols, now, a.min_price, a.min_volume)
    nfailed = len(symbols) - counts["fetched"]
    as_of = ("%s close" % last_date.isoformat()) if last_date else None
    doc = {"created_by": "trader-scanner", "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "mode": "daily",
           "as_of": as_of, "universe": len(symbols), "scanned": counts["scanned"], "failed": nfailed,
           "source": source, "filters": {"min_price": a.min_price, "min_volume": a.min_volume},
           "note": NOTE, "hits": hits}
    if a.offline:
        doc["offline"] = os.path.basename(a.offline.rstrip("/"))
    if not a.no_write:
        write_json(a.out, doc)
    if a.json:
        print(json.dumps(dict(doc, counts=counts, seconds=round(time.time() - t0, 1)), indent=2))
        return 0 if hits else 1
    local = to_ist(now)
    print("Daily scan, %s IST, closes through %s (Yahoo spark, daily closes only)." % (
        local.strftime("%a %Y-%m-%d %H:%M"), last_date.isoformat() if last_date else "nothing"))
    print("Fetched %s of %s charts%s. %s passed the liquidity filter ($%s+ and %s+ shares)%s; "
          "%s scanned." % ("{:,}".format(counts["fetched"]), "{:,}".format(len(symbols)),
                           (" (%s failed or had no data)" % "{:,}".format(nfailed)) if nfailed else "",
                           "{:,}".format(counts["fetched"] - counts["illiquid"]), _n(a.min_price),
                           "{:,}".format(a.min_volume),
                           (", %d had under %d days" % (counts["short"], MIN_DAILY_BARS)) if counts["short"] else "",
                           "{:,}".format(counts["scanned"])))
    if hits:
        per = [(k, sum(1 for h in hits if k in h["setups"])) for k, _ in SETUPS]
        print("%d chart%s matched a setup: %s." % (len(hits), "" if len(hits) == 1 else "s",
                                                  ", ".join("%d %s" % (n, LABEL[k]) for k, n in per if n)))
        print("Most traded first (price x volume):")
    else:
        print("No setups.")
    for h in hits[:a.show]:
        print("  %-6s %10s  RSI %5.1f  %s" % (h["symbol"], money(h["price"]), h["rsi"],
                                              ", ".join(LABEL[t] for t in h["setups"])))
    if len(hits) > a.show:
        print("  ... and %d more in the watchlist (--show N for more)." % (len(hits) - a.show))
    if not a.no_write:
        print("Wrote %s (mode daily, %d hit%s)." % (a.out, len(hits), "" if len(hits) == 1 else "s"))
    print(NOTE + " Next: pick one chart, then /trader-news TICKER.")
    return 0 if hits else 1


def _n(x):
    x = float(x)
    return str(int(x)) if x == int(x) else "%.2f" % x


def last_sessions(now_utc, n=1):
    """The last n finished sessions, newest first: today counts once it has closed."""
    now = to_ist(now_utc)
    out, d = [], now.date()
    while len(out) < n:
        s = session(d)
        if s and now >= datetime.datetime.combine(d, s[1]):
            out.append(d)
        d -= datetime.timedelta(days=1)
    return out


def backtest_module():
    """trader-backtest/backtest.py next door, whose simulate_day plays a trade out. None without it."""
    import importlib.util
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "trader-backtest", "backtest.py")
    if not os.path.isfile(path):
        return None
    spec = importlib.util.spec_from_file_location("scan_backtest", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def tally(rows):
    """How a set of finished trades did, after charges."""
    if not rows:
        return {"trades": 0}
    ends = {k: sum(r["outcome"] == k for r in rows) for k in ("target", "stop", "trail", "flat")}
    wins = sum(r["net"] > 0 for r in rows)
    return dict(ends, trades=len(rows), wins=wins, win_rate=round(100.0 * wins / len(rows), 1),
                avg_r=round(sum(r["r_net"] for r in rows) / len(rows), 2), net=round(sum(r["net"] for r in rows), 2))


def play_out(hits, bars_of, day, a, raw_cfg):
    """Adds to each hit what the plan would have done with it, and returns the day's summary.
    The rules are trader-backtest's: buy at the breakout's close, stop at the range middle,
    target 2R, flat-by, slippage and FYERS' charges."""
    bt = backtest_module()
    if bt is None:
        return {"note": "install trader-backtest next to trader-scanner to see how each breakout ended"}
    cfg = bt.load_config(a.config)
    rules = {"or_minutes": a.or_minutes, "stop": "or-mid", "target_r": 2.0, "slippage": 0.0002, "min_volume_x": None,
             "prime": str(raw_cfg.get("fyers_plan") or "").lower() == "prime", "trail": bool(raw_cfg.get("trailing_stop"))}
    flat = bt.minutes(bt.hhmm(cfg["flat_by"], "flat_by"))
    done = []
    for h in hits:
        bars = [dict(b, m=b["start"].hour * 60 + b["start"].minute) for b in bars_of[h["symbol"]]
                if None not in (b["o"], b["h"], b["l"])]
        t = bt.simulate_day(h["symbol"], day, bars, cfg, rules)
        if "skip" in t:
            h["result"] = {"outcome": None, "why": t["skip"]}
            continue
        keys = ("entry", "stop", "target", "qty", "exit", "exit_time", "outcome", "net", "r_net", "minutes")
        h["result"] = {k: t[k] for k in keys}
        if t["outcome"] == "flat" and bt.minutes(bt.hhmm(t["exit_time"], "exit")) < flat - 30:
            h["result"].update(outcome=None, why="its bars end at %s" % t["exit_time"])
            continue
        done.append(t)
    cut = sum("bars end" in (h["result"].get("why") or "") for h in hits)
    if cut > 0.2 * len(hits):
        # only the quick stops and targets are finished: an average of those would mislead
        for h in hits:
            h["result"]["taken"] = False
        return {"note": "The data ends early for %d of %d breakouts, so there are no averages for this day."
                        % (cut, len(hits)), "target_r": 2.0, "flat_by": cfg["flat_by"], "trail": rules["trail"]}
    taken, _ = bt.pick_trades({day: done}, cfg)
    names = {t["symbol"] for t in taken}
    for h in hits:
        h["result"]["taken"] = h["symbol"] in names
    scores = {h["symbol"]: h["score"] for h in hits}
    return {"all": tally(done), "high_score": tally([t for t in done if (scores[t["symbol"]] or 0) >= 70]),
            "limits": tally(taken), "max_trades_per_day": int(cfg["max_trades_per_day"]), "trail": rules["trail"],
            "target_r": 2.0, "flat_by": cfg["flat_by"], "unfinished": len(hits) - len(done)}


def cmd_review(a):
    """The breakouts of a finished session, and how each would have ended."""
    t0 = time.time()
    now = parse_now(a.now)
    cfg = read_config(a.config)
    until = parse_hhmm(a.until or cfg.get("no_entries_after") or "14:45", "--until")
    data = failed = offline_syms = None
    if a.offline:
        data, failed = load_offline(a.offline)
        offline_syms = sorted(set(data) | set(failed))
        day = max(ts_to_ist(s["t"][-1]).date() for s in data.values() if s["t"])
    else:
        day = last_sessions(now)[0]
    if a.date:
        try:
            day = datetime.date.fromisoformat(a.date)
        except ValueError:
            raise ScanError("--date wants YYYY-MM-DD, not %r" % a.date)
    s = session(day)
    if not s:
        raise ScanError("No session on %s (%s)." % (day_label(day), trading_day(day)[1]))
    cutoff = datetime.datetime.combine(day, s[1])
    today = to_ist(now).date()
    if not a.offline:
        if to_ist(now) < cutoff:
            raise ScanError("%s has not closed yet: a review needs the whole day. Run it after %s."
                            % (day_label(day), clock_label(cutoff)))
        if (today - day).days > 30:
            raise ScanError("--review goes back 30 days; use trader-backtest for older ones.")
    symbols = read_symbols(a, offline_syms)
    source = pick_source(symbols, a)
    confirm, market = None, None
    if not a.offline:
        back = sum(1 for i in range((today - day).days) if session(today - datetime.timedelta(days=i)))
        if source == "fyers":
            fy = fyers_bridge()
            a._chart_range = "%dd" % (back + 5)              # that day and the four before it
            data, failed = fyers_orb_bars(fy, symbols, a._chart_range, day == today, a)
            try:                                             # the Nifty as it stood at each breakout, not at the close
                got, _ = fy.charts([NIFTY], a._chart_range, "%dm" % BAR_MIN, quote_map={"NIFTY50-INDEX": {}})
                nb = session_bars(series_from_result(got[NIFTY]), day, cutoff) if NIFTY in got else []
                if nb and nb[0]["o"]:
                    by_slot = {b["start"]: round(100.0 * (b["c"] / nb[0]["o"] - 1), 2) for b in nb}

                    def market(k):
                        return by_slot.get(slot(day, k))
            except fy.FyersError as e:
                progress(a, "Nifty 50: %s (the score counts it half)" % e)
        else:
            rng = "5d" if back < 5 else "1mo"
            progress(a, "Stage 1: 5-minute closes for %s symbols..." % "{:,}".format(len(symbols)))
            data, failed = fetch_spark(symbols, rng, "%dm" % BAR_MIN, a.pause, a)

            def confirm(sym):
                if a.pause:
                    SLEEP(a.pause)
                return parse_chart(yahoo_get(chart_path(sym, rng, "%dm" % BAR_MIN)), sym)
    bars_of = {}
    hits, counts, failed2 = scan_orb(data, symbols, day, cutoff, a.or_minutes, a.min_price, a.min_volume, confirm,
                                     a.max_confirm, market_pct=market, review=bars_of)
    late = [h for h in hits if (slot(day, h["bar_index"] + 1)).time() > until]
    hits = [h for h in hits if h not in late]
    summary = play_out(hits, bars_of, day, a, cfg)
    failed = dict(failed or {}, **failed2)
    doc = {"created_by": "trader-scanner", "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "mode": "orb-review",
           "day": day.isoformat(), "as_of": "%s, the whole day" % day.isoformat(), "universe": len(symbols),
           "scanned": counts["scanned"], "failed": len([x for x in symbols if x in failed]),
           "unconfirmed": counts["unconfirmed"], "source": source, "late": len(late), "summary": summary, "hits": hits,
           "note": "A finished day, for learning. Not a list to buy, and not a forecast."}
    if not a.no_write:
        write_json(a.out or os.path.join("trader", "review-%s.json" % day.isoformat()), doc)
    if a.json:
        print(json.dumps(dict(doc, counts=counts, seconds=round(time.time() - t0, 1)), indent=2))
        return 0 if hits else 1
    print("Review of %s: %d breakouts by %s in %s charts (%s)." % (
        day_label(day), len(hits), until.strftime("%H:%M"), "{:,}".format(counts["scanned"]), source))
    for name, k in (("All breakouts", "all"), ("Score 70 or more", "high_score"), ("The first ones your day limits allow", "limits")):
        t = summary.get(k)
        if t and t["trades"]:
            print("  %s: %d trades, %d won (%.0f%%), %+.2fR each after charges; %d target, %d stop, %d trailed, %d flat"
                  % (name, t["trades"], t["wins"], t["win_rate"], t["avg_r"], t["target"], t["stop"], t["trail"], t["flat"]))
    if summary.get("note"):
        print("  " + summary["note"])
    for h in sorted(hits, key=lambda x: -(x["score"] or 0))[:a.show]:
        r = h.get("result") or {}
        print("  %8s  %-12s score %3s  %s" % (h["at"], h["symbol"], h["score"], (
            "%s at %s, %+.2fR" % (r["outcome"], r["exit_time"], r["r_net"])) if r.get("outcome") else r.get("why", "")))
    print(doc["note"])
    return 0 if hits else 1


def cmd_orb(a):
    if a.review:
        return cmd_review(a)
    if a.date:
        raise ScanError("--date goes with --review.")
    a.out = a.out or "trader/watchlist.json"
    t0 = time.time()
    now = parse_now(a.now)
    at = parse_hhmm(a.at) if a.at else None
    cfg = read_config(a.config)
    until = parse_hhmm(a.until or cfg.get("no_entries_after") or "14:45", "--until")
    data = failed = None
    explicit_day = None
    offline_syms = None
    if a.offline:
        data, failed = load_offline(a.offline)
        offline_syms = sorted(set(data) | set(failed))
        if not a.now:
            days = [ts_to_ist(s["t"][-1]).date() for s in data.values() if s["t"]]
            if days:
                explicit_day = max(days)
                if at is None:
                    raise ScanError("offline replay: give --at HH:MM or --now \"YYYY-MM-DD HH:MM\"")
    day, cutoff = orb_window(now, at, a.or_minutes, until, explicit_day)
    symbols = read_symbols(a, offline_syms)
    source = pick_source(symbols, a)
    confirm = None
    if not a.offline:
        today = to_ist(parse_now(None)).date()
        if (today - day).days > 6:
            raise ScanError("Yahoo's free 5-minute history is short: replay %s with --offline" % day.isoformat())
        rng = "1d" if day == today else "5d"
    if not a.offline and source == "fyers":
        data, failed = fyers_orb_bars(fyers_bridge(), symbols, rng, day == today, a)
    elif not a.offline:
        progress(a, "Stage 1: 5-minute closes for %s symbols (%d spark requests)..."
                 % ("{:,}".format(len(symbols)), (len(symbols) + SPARK_MAX - 1) // SPARK_MAX))
        data, failed = fetch_spark(symbols, rng, "%dm" % BAR_MIN, a.pause, a)
        done = []

        def confirm(sym):
            if a.pause:
                SLEEP(a.pause)
            done.append(sym)
            if len(done) % 50 == 0:
                progress(a, "  stage 2: %d v8 charts so far" % len(done))
            return parse_chart(yahoo_get(chart_path(sym, rng, "%dm" % BAR_MIN)), sym)
    hits, counts, failed2 = scan_orb(data, symbols, day, cutoff, a.or_minutes, a.min_price, a.min_volume, confirm,
                                     a.max_confirm, market_pct=getattr(a, "_market_pct", None))
    failed = dict(failed or {})
    failed.update(failed2)
    nfailed = len([s for s in symbols if s in failed])
    as_of = "%s %s IST" % (day.isoformat(), cutoff.strftime("%H:%M"))
    doc = {"created_by": "trader-scanner", "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "mode": "orb",
           "as_of": as_of, "universe": len(symbols), "scanned": counts["scanned"], "failed": nfailed,
           "unconfirmed": counts["unconfirmed"], "source": source, "or_minutes": a.or_minutes,
           "interval": "%dm" % BAR_MIN,
           "filters": {"min_price": a.min_price, "min_volume": a.min_volume}, "note": NOTE, "hits": hits}
    if a.offline:
        doc["offline"] = os.path.basename(a.offline.rstrip("/"))
    if not a.no_write:
        write_json(a.out, doc)
    if a.json:
        print(json.dumps(dict(doc, counts=counts, seconds=round(time.time() - t0, 1)), indent=2))
        return 0 if hits else 1
    print("Opening-range breakout scan, %s %s IST: %d-minute range (9:15 to %s), 5-minute bars, %s."
          % (day_label(day), clock_label(cutoff), a.or_minutes, clock_label(slot(day, a.or_minutes // BAR_MIN)),
             "FYERS" if source == "fyers" else "Yahoo"))
    print("Fetched %s of %s charts%s; %s usable%s; %s candidates, %s confirmed with real highs and lows."
          % ("{:,}".format(counts["fetched"]), "{:,}".format(len(symbols)),
             (" (%s failed or had no data)" % "{:,}".format(nfailed)) if nfailed else "",
             "{:,}".format(counts["scanned"]),
             (" (%s under the price / volume floor)" % "{:,}".format(counts["illiquid"])) if counts["illiquid"] else "",
             "{:,}".format(counts["candidates"]), "{:,}".format(counts["confirmed"])))
    if counts["unconfirmed"]:
        print("PARTIAL: %s more candidates were not checked (only the %s most traded are; --max-confirm 0 "
              "checks all)." % ("{:,}".format(counts["unconfirmed"]), "{:,}".format(a.max_confirm)))
    if hits:
        print("%d of %s charts closed above their opening-range high by %s:"
              % (len(hits), ("the %s checked" % "{:,}".format(counts["confirmed"])) if counts["unconfirmed"]
                 else "{:,}".format(counts["scanned"]), clock_label(cutoff)))
        for h in hits[:a.show]:
            print("  %8s  %-6s %10s  range %s to %s  %+.2f%% over" % (
                h["at"], h["symbol"], money(h["price"]), _p(h["or_low"]), _p(h["or_high"]), h["pct_over"]))
        if len(hits) > a.show:
            print("  ... and %d more in the watchlist (--show N for more)." % (len(hits) - a.show))
    else:
        print("No chart closed above its opening-range high by %s." % clock_label(cutoff))
    if not a.no_write:
        print("Wrote %s (mode orb, %d hit%s)." % (a.out, len(hits), "" if len(hits) == 1 else "s"))
    print(NOTE + " Next: pick one chart, then /trader-news TICKER and /trader-entry TICKER.")
    return 0 if hits else 1


def _p(x):
    return "{:,.2f}".format(x)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Chart Scanner (trader-scanner): daily setups and opening-range breakouts.")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("universe", help="download NSE's equity list -> trader/universe.txt")
    p.add_argument("--out", default=DEFAULT_UNIVERSE)
    p.add_argument("--list", choices=sorted(NSE_LISTS), default="all",
                   help="all EQ-series shares (default) or only the Nifty 500")
    p.add_argument("--offline", metavar="DIR", help="a folder with EQUITY_L.csv (and ind_nifty500list.csv)")
    p.add_argument("--no-write", action="store_true")
    p.add_argument("--pause", type=float, default=PAUSE)
    p.add_argument("--json", action="store_true")

    def common(p, min_price, min_volume):
        g = p.add_mutually_exclusive_group()
        g.add_argument("--symbols", help="comma-separated tickers instead of the universe")
        g.add_argument("--watchlist", metavar="FILE", help="a watchlist.json (hits) or a text file of tickers")
        p.add_argument("--universe", help="symbol list, one SYMBOL|Name a line (default %s)" % DEFAULT_UNIVERSE)
        p.add_argument("--limit", type=int, help="scan only the first N symbols")
        p.add_argument("--min-price", type=float, default=min_price)
        p.add_argument("--min-volume", type=int, default=min_volume)
        p.add_argument("--offline", metavar="PATH", help="fixture folder or file instead of the network")
        p.add_argument("--now", help='pretend it is this time ("2026-10-19 10:15" IST, or ...Z)')
        p.add_argument("--out", default="trader/watchlist.json")
        p.add_argument("--no-write", action="store_true")
        p.add_argument("--pause", type=float, default=PAUSE, help="seconds between requests (%.1f)" % PAUSE)
        p.add_argument("--show", type=int, default=50, help="hits to print (all are written)")
        p.add_argument("--quiet", action="store_true")
        p.add_argument("--json", action="store_true")

    p = sub.add_parser("daily", help="pre-market setups from daily closes")
    common(p, 20.0, 500000)
    p = sub.add_parser("orb", help="opening-range breakouts so far today")
    common(p, 20.0, 0)
    p.set_defaults(out=None)             # the watchlist, or review-DATE.json with --review
    p.add_argument("--review", action="store_true",
                   help="a finished day: every breakout and how the plan would have ended it")
    p.add_argument("--date", help="with --review: YYYY-MM-DD, up to 30 days back (default: the last finished session)")
    p.add_argument("--or-minutes", type=int, default=15)
    p.add_argument("--max-confirm", type=int, default=MAX_CONFIRM,
                   help="v8 charts to fetch in stage 2, most traded first (%d; 0 = all)" % MAX_CONFIRM)
    p.add_argument("--at", help="cut the clock at this India time (IST), HH:MM")
    p.add_argument("--until", help="no new entries after HH:MM (default: config no_entries_after, 14:45)")
    p.add_argument("--config", default="trader/config.json")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        return {"universe": cmd_universe, "daily": cmd_daily, "orb": cmd_orb}[a.cmd](a)
    except ScanError as e:
        print("scan.py: %s" % e, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("scan.py: stopped", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
