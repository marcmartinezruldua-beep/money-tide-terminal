# Money Tide Terminal

A live monitor for the five liquidity signals in the Money Tide Playbook.
It checks the data every 15 minutes, scores each signal, works out the
regime (risk-on, neutral, risk-off) and tells you what to do when
something changes.

## Start it

You need Python 3.9 or newer.

- **Mac:** double-click `start-mac-linux.command`. The first time, macOS may ask you to allow it: right-click, then Open.
- **Windows:** double-click `start-windows.bat`.
- **Any terminal:** `pip install -r requirements.txt`, then `python tide_terminal.py`

Try it without internet first: `python tide_terminal.py --demo`
(simulated data, changes every few seconds, so you can see alerts fire).

Other options:

- `--every 5` check every 5 minutes instead of 15
- `--once` print one snapshot and exit

## What it watches

| Signal | Source | Updates | Scores +1 when |
|---|---|---|---|
| US net liquidity | FRED: WALCL − WTREGEN − RRPONTSYD | weekly | rising |
| US dollar | FRED: DTWEXBGS (broad dollar index) | daily | falling |
| Money supply | FRED: M2SL, read 10 weeks back | monthly | rising |
| Stablecoin supply | DefiLlama | daily | rising |
| BTC dominance | CoinGecko | live | falling (good for altcoins) |

Each signal is compared with four weeks earlier. Score of +2 or more is
risk-on, −2 or less is risk-off, anything between is neutral.

## How alerts work

1. A signal has to hold its new direction for **24 hours** before it
   counts. This stops one noisy day from flipping your plan.
2. When a signal or the regime changes, the terminal flashes, beeps,
   shows a desktop notification and lists the exact steps to take.
3. Every change is written to `~/.money_tide/events.log`.

### Phone alerts (optional, free)

1. Install the **ntfy** app (iOS or Android).
2. Subscribe to a topic with a long, private name, for example
   `tide-8f3k2q9x`.
3. Start the terminal with that topic:
   - Mac/Linux: `NTFY_TOPIC=tide-8f3k2q9x python3 tide_terminal.py`
   - Windows: `set NTFY_TOPIC=tide-8f3k2q9x` then `py tide_terminal.py`

## Limits you should know

- **These are slow signals.** Most of the data updates daily, weekly
  or monthly. Checking every minute won't make them faster. Expect a
  regime change every few weeks to few months, not every day.
- **BTC dominance needs a week of history.** CoinGecko's free API gives
  only the current value, so the terminal builds its own history. Leave it
  running (or run `--once` daily) and the signal turns on after 7 days.
- **US M2 stands in for global M2.** There is no free global M2 feed.
- **The terminal must be running to alert you.** If your computer
  sleeps, it catches up on the next check.
- The rules (100% / 50% / 25% of the speculation bucket, risk per trade)
  are starting points. Edit `REGIMES` and the action text at the top of
  `tide_terminal.py` to match your own rules.

General information, not financial advice.
