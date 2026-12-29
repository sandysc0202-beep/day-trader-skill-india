# The dashboard

A local trading screen over the pack's own tools. Standard-library Python and
one HTML page: nothing to install, no outside scripts, and it listens on
`127.0.0.1` only.

```bash
python3 dashboard/server.py --demo                     # replay a real opening hour, no account needed
python3 dashboard/server.py                            # live: trader/ in the folder you run it from
python3 dashboard/server.py --workdir ~/trading --port 8765 --no-browser
```

Then open http://127.0.0.1:8765 (it opens by itself unless `--no-browser`).

## What is on the screen

| panel | what | from |
| --- | --- | --- |
| Session bar | IST clock, the NSE session from 9:15 to 3:30 with the opening range, 9:30, last entry and flat-by marked | trader-alerts' NSE calendar, your config |
| 01 Scanner | opening-range breakouts, best score first: each with its score out of 100 (volume vs usual, how far past the range, the range's width, the Nifty, room under yesterday's high) and why | `scan.py orb` |
| 02 Favourites | your symbols with live prices and sparklines (`trader/favorites.txt`). Type a few letters of a symbol or company name ("deepak" finds DEEPAKNTR and DEEPAKFERT) and pick from the list with the arrow keys and Enter, or a click; Escape closes it. Only symbols on NSE's equity list can be added, so a typo is refused with a suggestion | FYERS quotes, or Yahoo; NSE's list in `trader/universe.txt` (downloaded once by `scan.py universe` if missing) |
| Chart | 5-minute candles, the opening range, entry, stop and target, and the Time Machine's cone (5 to 95 % and 25 to 75 % of 10,000 replays, and the median) | the chart data, `trader/plan.json`, `trader/timemachine.json` |
| Pipeline | scan, entry, plan, replay, size, risk, yes, fill, exit: what is done for the symbol on screen | the files in `trader/` |
| 03 Entry & Plan | waiting / triggered and why; entry, stop, target, R, flat-by; re-plan with another stop or target | `entry.py check`, `exit.py plan` |
| 04 Time Machine | target first, stop first or neither by flat-by, the past triggers, the verdict in plain words | `timemachine.py run` |
| 05 Size, Risk, Order | shares and what bound them, PASS or BLOCK with every reason, the ticket, your yes, the fill | `size.py`, `check.py`, `ticket.py` |
| 06 Positions & Limits | open positions with live P&L and where the price sits between stop and target, trades used today, open risk plus today's losses against your daily limit, today's log | `trader/portfolio.json`, `trader/state/broker.json`; FYERS positions when live |
| 07 News & NSE filings | the six newest stories for your favourites, today's movers; **OPEN NEWS** shows them all laid out like Zerodha Pulse: one card per story with its summary, other outlets' versions of the same story grouped under it, "2 hours ago, source", and trending words and symbols to filter by. FYERS' API has no news feed, so headlines come from Yahoo Finance and NSE filings | `news.py` |
| 08 Journal | every closed trade with its P&L and R after FYERS' charges (the charges on their own line), win rate, net after charges, the equity curve | the fill log, trader-backtest's charge rates |
| RESULTS | the quarterly numbers for the symbol on screen | `facts.py` |

**BACKTEST** replays the strategy over past sessions. It opens on the stock
on the chart (edit the box to add or change symbols; clear it for all your
favourites; the line under the box says which stocks will be tested; the demo
has data for TSLA only), the last year by default, with your rules and FYERS'
charges: trades, win rate, average R after charges, net P&L, the worst losing
run, max drawdown, profit factor, an equity curve, every month, and the
SCORE CHECK: whether higher-scored trades had a better average R. It runs
`trader-backtest/backtest.py`; a year needs today's FYERS login (Yahoo keeps
60 days), and the bars are cached so the next run is quick.

**ANALYZE ▸** runs the entry check, and if it triggered, the plan, the Time
Machine, the size and the risk check for the symbol on screen. It places
nothing.

Alerts show on screen: the stop, the target, ten minutes before flat-by and
flat-by itself. An alert is information, never an order.

## Orders

The same gates as the skills, every time:

1. trader-risk passed this exact order today.
2. You type **yes** for this one order. It is recorded word for word, and
   "sure", "ok" or "yes to all" are refused.
3. A second click. In paper mode (`"paper": true`, the default) that records
   a pretend fill at the latest price and nothing goes to FYERS. Live, you
   also type the symbol, and then `ticket.py place` sends exactly the body
   shown to FYERS.

The **Trailing stop** tickbox on the Positions panel (off by default) moves
each open position's stop up: to breakeven when the price reaches 1R, then to
each completed 5-minute candle's low. Each position shows its stop now
(`STOP 362.10 ↑ from 358.30 · breakeven ✓`) and the chart draws it as an
amber TRAIL line. Paper: the exit is recorded when the price reaches the
stop. Live: your STOP-LOSS order at FYERS is moved up and FYERS sells. It
runs while the dashboard runs. The BACKTEST window has a "with trailing stop"
box to compare.

**P&L is after charges.** The Day P&L, the Journal and "lost today" in the
Limits panel take off FYERS' intraday charges with the same rates as the
backtest: brokerage (Rs 20 or 0.03% an order, at most Rs 15 on Prime), STT, exchange
and SEBI fees, stamp duty and GST. A closed trade shows its charges under its
net P&L; an open position counts what closing it now would cost. Hover a
figure for the amount before charges. They are estimates: a live account's
real charges are on FYERS' contract note. A trade held overnight (delivery)
is charged differently and is left before charges. The risk check's
daily-loss rule adds up each entry's maximum loss at its stop, or what the
trade really lost after charges if that was more.

**Paper trades close themselves at the stop and the target.** The dashboard
sells a paper position when its stop or target is hit, by the backtest's rules,
and the journal says which. If the dashboard was closed at the time, it
replays the candles when it opens and records the sell at the right time. Each
position keeps the stop and target it was bought with, whatever you plan next.

**Paper trades close themselves at flat-by.** Any paper position still open
at 15:00 (your `flat_by`) is sold at the 15:00 price: the close of the
5-minute candle that ends at 15:00, or the last price if there is none. It
happens even if the dashboard was closed at 15:00: the next time it starts,
anything left open from an earlier day is closed at that day's price and
counted on that day. When the feed is only late (Yahoo runs about 15 minutes
behind), it waits up to 30 minutes for the real 15:00 candle. The journal marks these "flat 15:00". Live positions are
left to FYERS, which squares off INTRADAY from 3:05 PM; CNC is never closed.
In the demo, the **15:05** button on the replay bar jumps past flat-by.

Positions get **FLATTEN** (a market sell ticket, through the risk check and
your yes again). A live flatten cancels the open stop-loss
first and is not sent if that fails, so both sells cannot fill.

**Live orders are followed after they are sent.** Every few seconds the
dashboard reads your FYERS order book: late and part fills are recorded once,
rejections are logged, and a filled entry gets its stop-loss by itself (your
yes to the entry covers it, and the ticket says so). Each live position shows
`stop-loss at FYERS` with a **CANCEL STOP** button, or **NO STOP-LOSS AT
FYERS** with a **STOP-LOSS** button. A warning shows when the price is under
the stop but shares are left, which FYERS' price protection on market orders
can cause. Keep the dashboard open while a live trade is on. This has been
tested against a fake FYERS only: watch the first trade in the FYERS app too.

## Day review

After 3:30 PM, on a weekend or on a holiday there is nothing live to scan, so
**SCAN** looks back at the last finished day instead. **REVIEW DAY** does the
same for any of the last ten sessions, at any time. The list is what you chose
next to SCAN: the Nifty 500, the whole market or your favourites.

It shows every breakout of that day up to your last entry time, its score, and
how the plan would have ended it: target, stop or closed at flat-by, in R after
slippage and charges. The backtest's own rules play each trade. Three averages
sit on top: all breakouts, those scoring 70 or more, and the first ones your day
limits would have allowed (marked **FIRST**). Click a row to chart the stock.

It is for learning. Nothing in it can be traded, and one day is a small sample.
Each review is saved as `trader/review-DATE.json`.

## Market Now

The panel at the bottom of the page is about the whole market, not one stock.
It is for your own judgement: the scanner, the plan and the risk check never
read it.

- **Up and down bar**: how many Nifty 500 stocks are up and down.
- **Nifty options line**: open interest added today in puts and calls near the
  Nifty's price, from FYERS. It cannot say who opened the contracts, so it is
  not a signal. It needs today's FYERS login.
- **Sectors, strongest first**: each is the plain average move of its Nifty 500
  stocks, in NSE's own grouping (the list is downloaded once a week), so it can
  differ from NSE's weighted sector index. Click one to see all its stocks.
- **Moving fastest**: the stocks that moved most in the last five minutes. It
  fills in about five minutes after the dashboard starts.
- **A card for each sector** with its biggest movers. Click a stock to chart it.

**FROM OPEN / FROM YESTERDAY** switches what every move is measured from. Each
scanner hit shows its sector and that sector's move; a stock outside the Nifty
500 shows none. It refreshes every 15 seconds on Prime with bulk quotes, every
minute without them, every 5 minutes on the standard plan and every 5 on Yahoo
(which has no opening prices, so only FROM YESTERDAY works). During a live
session one line every five minutes goes to `trader/market-log.jsonl` on your
computer, so you can test later whether green sectors helped.

## Futures Build-up

The panel under Market Now puts a stock's price and its futures open interest
together. Open interest is how many futures positions are open.

| Group | Price | Open interest | Often read as |
|---|---|---|---|
| Long build-up | up | up | new buying behind the rise |
| Short covering | up | down | sellers getting out; can fade |
| Short build-up | down | up | new selling behind the fall |
| Long unwinding | down | down | buyers getting out |

- Only the roughly 200 stocks that have futures are in it.
- It needs the FYERS Prime plan and today's login. FYERS gives this one contract
  a request, so a round takes about four minutes, then starts again a minute
  later while the page is open. It waits while a scan runs.
- This month's and next month's contracts are added together, so rolling over
  is not mistaken for closing. In the last days before expiry many positions
  close anyway: the panel says so.
- **SCAN** marks today's scanner hits. Nothing else in the app reads the panel.

## FYERS

**CONNECT FYERS** in the top bar:

1. Create an individual app at myapi.fyers.in with the redirect URL the
   dialog shows (`http://127.0.0.1:8765/fyers/callback` by default).
2. Paste the App ID and the secret into the dialog. They are saved on this
   computer only (`trader/fyers.json`, `trader/fyers.secret`). Never paste
   the secret into a chat.
3. **LOG IN WITH FYERS** each trading morning: FYERS' own page, your password
   and TOTP there. FYERS expires tokens at 6:30 AM IST.

With today's token every price on the screen comes from FYERS. Pick your
plan in the dialog (it writes `"fyers_plan"` to `trader/config.json`):

| | Standard (free) | Prime |
| --- | --- | --- |
| quotes refresh | every 3 s, 50 a request | every second, 1,000 a request |
| chart refresh | 20 s | 5 s |
| sparklines | every 5 min | every minute |
| Market scan | Yahoo (FYERS scans up to 40) | FYERS, the whole market |

Tick **FYERS only** in the same dialog to turn the Yahoo backup off: a panel
then shows a red **NO DATA** badge and the FYERS error instead of Yahoo's
delayed prices (log in, or wait for FYERS). News headlines and results stay
on Yahoo.

Every panel shows a badge, **FYERS**, **YAHOO** or **REPLAY**, for where its
data came from last. Hover it for the reason when FYERS failed and Yahoo
stepped in (FYERS down, logged out, or the day's calls used up). Company
results are always Yahoo's: FYERS has no fundamentals. Live API orders also need a static IP registered with FYERS
(SEBI's rule from 1 April 2026).

## The demo

`--demo` replays Monday 2026-10-19 from `tests/fixtures`: real 5-minute
charts of 234 US stocks moved onto the NSE clock (real prices, synthetic
times), the TSLA trade the tests use, sample news and an invented company's
results. The saved charts cover 9:15 to 10:45, so the replay clock runs
there: play, pause, change the speed or drag it. Its files live in
`./trader-demo` (RESET clears them). The Time Machine has 60 days of bars for
TSLA only in the demo.

Education and tooling, not financial advice.
