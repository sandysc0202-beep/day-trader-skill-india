"""The Market Now panel's arithmetic: which sectors are up, how many stocks rise or fall, and
which stocks move fastest right now. Standard library only; server.py fetches, this counts.

Display only: nothing here feeds the scanner, the plan or the risk check.

  sector    the plain average move of its Nifty 500 stocks (NSE's own Industry column), every
            stock counting the same. It is not NSE's weighted sector index, so it can differ
  breadth   how many of all those stocks are up, down or unchanged
  pace      how far a stock moved in about the last five minutes, in per cent
"""

import csv
import io

PACE = 300                  # seconds back that "now" is compared with
PACE_MIN, PACE_MAX = 170, 480
FLAT = 0.005                # under this many per cent either way counts as unchanged

# The demo replays US stocks, so it needs its own groups
DEMO_SECTORS = {
    "Semiconductors": "ADI AMAT AMD ARM ASML AVGO INTC KLAC LRCX MCHP MRVL MU NVDA NXPI ON QCOM SMCI SWKS TER TSM TXN",
    "Software": "ADBE AI CRM CRWD DDOG DOCU MDB MSFT NET NOW OKTA ORCL PANW PATH PLTR SHOP SNOW SNPS TEAM TWLO U ZM ZS CDNS",
    "Internet & Media": "ABNB AMZN BABA BIDU BKNG CHTR CMCSA CPNG DASH DIS EBAY ETSY EXPE GOOGL JD META NFLX PDD PINS "
                        "PARA RBLX RDDT ROKU SNAP SPOT TTD UBER LYFT WBD",
    "Hardware": "AAPL ANET CSCO DELL HPQ IBM SONY STX WDC",
    "Autos & EV": "CHPT CVNA F GM HMC LCID LI NIO RIVN TM TSLA XPEV",
    "Healthcare": "ABBV ABT AMGN BIIB BMY BSX CI CVS DHR DXCM ELV GILD HUM IDXX ISRG JNJ LLY MDT MRK MRNA PFE REGN SYK "
                  "TMO UNH VRTX ZTS",
    "Banks & Finance": "AFRM APO AXP BAC BLK BX C COF COIN GS HOOD JPM KKR MA MS NU PNC PYPL SCHW SOFI SQ UPST USB V WFC",
    "Energy": "COP CVX DVN EOG FANG FSLR HAL ENPH MPC OXY PLUG PSX RUN SEDG SLB VLO XOM",
    "Consumer": "BBY CHWY CMG COST DG DLTR DPZ HD KO LOW LULU MCD NKE PEP PG ROST SBUX TGT TJX WMT YUM",
    "Industrials & Travel": "AAL BA CAT CCL DAL DE GD GE HON LMT LUV MAR HLT MMM NCLH NOC RCL RTX UAL UPS",
    "Utilities & Telecom": "AEP D DUK NEE SO T TMUS VZ",
}


def demo_sectors():
    return {s: (s, sec) for sec, syms in DEMO_SECTORS.items() for s in syms.split()}


def sectors_from(rows):
    """NSE's ind_nifty500list.csv rows (upper-case headers) -> {SYM: (company, sector)}."""
    out = {}
    for r in rows:
        sym, sec = (r.get("SYMBOL") or "").strip().upper(), " ".join((r.get("INDUSTRY") or "").split())
        if sym and sec and (r.get("SERIES") or "EQ").strip().upper() == "EQ":
            out[sym] = (" ".join((r.get("COMPANY NAME") or sym).split()), sec)
    return out


def _pct(now, then):
    return round(100.0 * (now / then - 1), 2) if now and then else None


def pace_from(samples, now):
    """{SYM: price} about five minutes ago from [(time, {SYM: price})], or {} when none is near enough."""
    near = [(abs((now - t) - PACE), px) for t, px in samples if PACE_MIN <= now - t <= PACE_MAX]
    return min(near, key=lambda x: x[0])[1] if near else {}


def _count(vals):
    up, down = sum(v > FLAT for v in vals), sum(v < -FLAT for v in vals)
    return {"up": up, "down": down, "flat": len(vals) - up - down,
            "avg": round(sum(vals) / len(vals), 2) if vals else None}


def summary(quotes, sectors, before=None):
    """quotes {SYM: {price, open, prev_close}} -> the panel's document.
    Each number is given twice: "open" is the move since 9:15, "day" since yesterday's close."""
    before = before or {}
    stocks = []
    for sym, (name, sec) in sectors.items():
        q = quotes.get(sym) or {}
        price = q.get("price")
        day = _pct(price, q.get("prev_close"))
        if not price or day is None:
            continue
        stocks.append({"s": sym, "n": name, "sec": sec, "p": price, "open": _pct(price, q.get("open")), "day": day,
                       "pace": _pct(price, before.get(sym))})
    has_open = any(x["open"] is not None for x in stocks)

    def both(rows):
        return {b: _count([x[b] for x in rows if x[b] is not None]) for b in ("open", "day")}
    groups = {}
    for x in stocks:
        groups.setdefault(x["sec"], []).append(x)
    moving = sorted((x for x in stocks if x["pace"]), key=lambda x: -x["pace"])
    return {"breadth": dict(both(stocks), total=len(stocks), of=len(sectors)), "has_open": has_open,
            "sectors": [dict(both(rows), name=sec, total=len(rows)) for sec, rows in sorted(groups.items())],
            "stocks": stocks, "has_pace": any(x["pace"] is not None for x in stocks),
            "rising": [x["s"] for x in moving if x["pace"] > 0][:8],
            "falling": [x["s"] for x in reversed(moving) if x["pace"] < 0][:8]}


# ---------------------------------------------------------------- futures build-up

INDEX_FUTURES = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50"}
SMALL_PRICE, SMALL_OI = 0.25, 1.0       # per cent: a smaller move than either is "little change"
BUILDUP = ("long", "covering", "short", "unwinding", "little")


def contracts_from(text, now):
    """FYERS' NSE_FO.csv -> {SYM: [(ticker, expiry), ...]}: each stock's two nearest futures. Two, so
    that traders moving from this month's contract to the next do not look like closed positions."""
    out = {}
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 14 or not row[9].endswith("FUT") or not row[9].startswith("NSE:"):
            continue
        sym = row[13].strip().upper()
        try:
            expiry = int(float(row[8]))
        except ValueError:
            continue
        if sym and sym not in INDEX_FUTURES and expiry > now:
            out.setdefault(sym, []).append((row[9], expiry))
    return {s: sorted(c, key=lambda x: x[1])[:2] for s, c in out.items()}


def buildup_of(price_pct, oi_pct):
    if abs(price_pct) < SMALL_PRICE or abs(oi_pct) < SMALL_OI:
        return "little"
    if price_pct > 0:
        return "long" if oi_pct > 0 else "covering"
    return "short" if oi_pct > 0 else "unwinding"


def buildup(contracts, readings):
    """readings {ticker: future_oi()} -> rows, only for stocks with every contract read: half a sum
    would look like a big fall. The price move is the nearest contract's, since yesterday's close."""
    rows = []
    for sym, cs in sorted(contracts.items()):
        got = [readings.get(t) or {} for t, _ in cs]
        if not got or got[0].get("pct") is None or any(g.get("oi") is None or g.get("prev_oi") is None for g in got):
            continue
        oi, prev = sum(g["oi"] for g in got), sum(g["prev_oi"] for g in got)
        if oi <= 0 or prev <= 0:
            continue
        pct = round(100.0 * (oi / prev - 1), 2)
        rows.append({"s": sym, "price": round(got[0]["pct"], 2), "oi": pct, "kind": buildup_of(got[0]["pct"], pct)})
    return rows
