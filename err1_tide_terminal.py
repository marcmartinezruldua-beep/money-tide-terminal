#!/usr/bin/env python3
"""
Money Tide Terminal
Live liquidity-regime monitor based on the Money Tide Playbook.

Watches five signals, scores them, and tells you what to do when a signal
or the overall regime changes. Runs continuously in your terminal.

Data (all free, no API keys):
  US net liquidity  FRED  WALCL - WTREGEN - RRPONTSYD
  US dollar         FRED  DTWEXBGS (broad trade-weighted dollar, daily)
  Money supply      FRED  M2SL (US M2, monthly, read with a 10-week lag)
  Stablecoins       DefiLlama total stablecoin supply
  BTC dominance     CoinGecko global market data

Usage:
  python tide_terminal.py              live terminal, refreshes every 15 min
  python tide_terminal.py --every 5    refresh every 5 minutes
  python tide_terminal.py --once       print one snapshot and exit
  python tide_terminal.py --demo       run on simulated data (no internet)

Optional phone alerts: set NTFY_TOPIC to a private topic name and install the
free ntfy app (ntfy.sh). Every confirmed change is pushed to your phone.

General information, not financial advice.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import random
import subprocess
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

try:
    import requests
    from rich.align import Align
    from rich.console import Console, Group
    from rich.layout import Layout
    from rich.live import Live
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text
except ImportError:
    print("Missing packages. Run:  pip install requests rich")
    sys.exit(1)

# --------------------------------------------------------------------------
# Settings you may want to tune
# --------------------------------------------------------------------------

LOOKBACK_DAYS = 28          # compare each signal with four weeks earlier
M2_LAG_DAYS = 70            # crypto tends to follow money supply ~10 weeks later
CONFIRM_HOURS = 24          # a change must hold this long before it counts
CONFIRM_SECONDS = CONFIRM_HOURS * 3600
HOME = Path(os.environ.get("TIDE_HOME", Path.home() / ".money_tide"))
UA = {"User-Agent": "money-tide-terminal/1.0"}

# What counts as "flat" for each signal (move smaller than this)
FLAT = {
    "net": 1.0,     # percent
    "usd": 1.0,     # percent
    "m2": 0.2,      # percent (M2 moves slowly)
    "stb": 1.0,     # percent
    "dom": 0.5,     # percentage points
    "oil": 5.0,     # percent (oil is volatile; smaller moves are noise)
}

REGIMES = {
    "on": {
        "name": "RISK-ON", "style": "bold black on green3", "color": "green3",
        "deploy": "100% of speculation bucket", "risk": "1.0% per trade",
        "trades": "Normal strategy", "core": "Keep the fixed schedule",
    },
    "neu": {
        "name": "NEUTRAL", "style": "bold black on steel_blue1", "color": "steel_blue1",
        "deploy": "50% of speculation bucket", "risk": "0.5% per trade",
        "trades": "Best setups only", "core": "Keep the fixed schedule",
    },
    "off": {
        "name": "RISK-OFF", "style": "bold white on red3", "color": "red3",
        "deploy": "25% of speculation bucket", "risk": "0.25% per trade",
        "trades": "Few or none", "core": "Schedule, plus add on deep dips",
    },
}

# Every alert has a level:
#   ACT     the regime changed. Do these steps now.
#   ADJUST  one signal changed. A small change to open positions.
#   INFO    one signal changed. Nothing to do, just context.

REGIME_ACTIONS = {
    ("neu", "on"): {
        "headline": "INCREASE EXPOSURE",
        "do": ["Raise speculation from 50% to 100% of the bucket",
               "Buy in 3 equal parts over the next 5-7 days, not all today",
               "Set risk per trade to 1%",
               "Keep buying the core on its normal schedule"],
        "why": "Liquidity turned supportive: most signals now point up.",
    },
    ("off", "on"): {
        "headline": "RE-ENTER IN STAGES",
        "do": ["Raise speculation from 25% to 100% of the bucket",
               "Buy in 3 equal parts over the next 2 weeks",
               "Start with the coins that held up best in the downturn",
               "Set risk per trade to 1%"],
        "why": "Liquidity swung from draining to supportive.",
    },
    ("on", "neu"): {
        "headline": "REDUCE EXPOSURE",
        "do": ["Cut speculation from 100% to 50% of the bucket",
               "Sell your weakest positions first, keep the strongest",
               "Move stops to break-even on winning trades",
               "Set risk per trade to 0.5%"],
        "why": "Tailwind faded: signals are now mixed.",
    },
    ("off", "neu"): {
        "headline": "ADD CAUTIOUSLY",
        "do": ["Allow speculation up to 50% of the bucket (from 25%)",
               "Take only your highest-conviction setups",
               "Set risk per trade to 0.5%"],
        "why": "Pressure is easing but the backdrop isn't supportive yet.",
    },
    ("on", "off"): {
        "headline": "CUT RISK NOW",
        "do": ["Cut speculation to 25% of the bucket today",
               "Sell the weakest and least liquid coins first",
               "No new altcoin buys until the regime improves",
               "Keep buying the core on its normal schedule"],
        "why": "Sharp turn: liquidity went from supportive to draining.",
    },
    ("neu", "off"): {
        "headline": "CUT RISK",
        "do": ["Cut speculation from 50% to 25% of the bucket",
               "Close your weakest positions",
               "Pause new altcoin buys",
               "Keep the core schedule; buy extra only on deep dips"],
        "why": "Liquidity is draining: most signals now point down.",
    },
}

# (signal, new state) -> (level, headline, what to do, why)
SIGNAL_ACTIONS = {
    ("net", "up"):   ("INFO", "NO ACTION",   "No action. Supports adding if the regime turns risk-on.", "More dollars are available to chase assets."),
    ("net", "down"): ("ADJUST", "TIGHTEN STOPS", "Tighten stops on open trades. Don't add to losing positions.", "Dollars are being drained from markets."),
    ("net", "flat"): ("INFO", "NO ACTION",   "No action.", "Liquidity has stalled."),
    ("usd", "up"):   ("ADJUST", "TIGHTEN STOPS, SIZE DOWN", "Tighten stops on open trades. Size new trades smaller.", "A stronger dollar is a headwind for crypto and stocks."),
    ("usd", "down"): ("INFO", "NO ACTION",   "No action. Tailwind for open positions.", "A weaker dollar helps risk assets and gold."),
    ("usd", "flat"): ("INFO", "NO ACTION",   "No action.", "The dollar is neutral."),
    ("m2", "up"):    ("INFO", "NO ACTION",   "No action. Supportive backdrop for the next weeks.", "Money supply grew ~10 weeks ago; crypto tends to follow."),
    ("m2", "down"):  ("ADJUST", "DON'T CHASE", "Don't chase breakouts. Wait for pullbacks to enter.", "Money supply shrank ~10 weeks ago; crypto tends to follow."),
    ("m2", "flat"):  ("INFO", "NO ACTION",   "No action.", "Money supply is flat."),
    ("stb", "up"):   ("INFO", "NO ACTION",   "No action. Supports open positions.", "New stablecoins mean fresh money inside crypto."),
    ("stb", "down"): ("ADJUST", "BE SELECTIVE", "Skip weaker setups this week. Only take your best ones.", "Stablecoins shrinking: money is leaving crypto."),
    ("stb", "flat"): ("INFO", "NO ACTION",   "No action.", "No new money arriving in crypto."),
    ("dom", "up"):   ("ADJUST", "ROTATE TOWARD BTC", "Trim your weakest altcoin. Favour BTC for new trades.", "Money is choosing BTC over altcoins."),
    ("dom", "down"): ("ADJUST", "FAVOUR ALTCOINS", "Altcoin setups get room. Favour strong altcoins for new trades.", "Money is rotating from BTC into altcoins."),
    ("oil", "up"):   ("ADJUST", "OIL RISING", "Size down growth stocks and altcoins; inflation risk is rising. Energy and gold tend to hold up.", "Higher oil feeds inflation and squeezes growth, and hurts oil importers like Thailand."),
    ("oil", "down"): ("INFO", "NO ACTION", "No action. Easing oil is a tailwind for growth assets.", "Lower oil eases inflation pressure."),
    ("oil", "flat"): ("INFO", "NO ACTION", "No action.", "Oil is stable."),
    ("dom", "flat"): ("INFO", "NO ACTION",   "No action.", "No clear rotation between BTC and altcoins."),
}

SIGNALS = [
    # key, label, inverted (rising is bad), unit, cadence note
    ("net", "US net liquidity", False, "$bn", "weekly"),
    ("usd", "US dollar (broad)", True, "index", "daily"),
    ("m2", "Money supply (lag)", False, "$bn", "monthly"),
    ("stb", "Stablecoin supply", False, "$bn", "daily"),
    ("dom", "BTC dominance", True, "%", "live"),
    ("oil", "Oil (Brent)", True, "$/bbl", "daily"),
]
NOT_SCORED = {"oil"}   # shown and alerted, but kept out of the liquidity regime score
ARROW = {"up": "▲", "down": "▼", "flat": "▬", "wait": "…"}

# --------------------------------------------------------------------------
# Data
# --------------------------------------------------------------------------

Series = list[tuple[date, float]]


BROWSER = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "text/csv,text/plain,*/*",
}


def _parse_rows(lines) -> Series:
    out: Series = []
    for line in lines:
        parts = line.replace(",", " ").split()
        if len(parts) < 2:
            continue
        try:
            d = date.fromisoformat(parts[0][:10])
            v = float(parts[1])
        except ValueError:
            continue
        out.append((d, v))
    return out


def fred(series_id: str) -> Series:
    """FRED public data, no key. Tries the CSV endpoint, then the text endpoint."""
    start = (date.today() - timedelta(days=400)).isoformat()
    errors = []
    key = os.environ.get("FRED_KEY", "").strip()
    keyfile = HOME / "fred_key.txt"
    if not key and keyfile.exists():
        key = keyfile.read_text().strip()
    if key:
        for attempt in range(2):          # FRED's API is occasionally slow; one retry
            try:
                r = requests.get("https://api.stlouisfed.org/fred/series/observations",
                                 params={"series_id": series_id, "api_key": key, "file_type": "json",
                                         "observation_start": start}, timeout=(10, 45))
                r.raise_for_status()
                out = [(date.fromisoformat(o["date"]), float(o["value"]))
                       for o in r.json()["observations"] if o["value"] not in (".", "")]
                if out:
                    return out
                errors.append("api: empty")
                break
            except Exception as e:
                errors.append(f"api: {type(e).__name__}")
                time.sleep(5)
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}&cosd={start}"
    try:
        r = requests.get(url, headers=BROWSER, timeout=(10, 60))
        r.raise_for_status()
        out = _parse_rows(r.text.splitlines())
        if out:
            return out
        errors.append("requests: empty")
    except Exception as e:
        errors.append(f"requests: {type(e).__name__}")
    # Some networks stall Python's TLS handshake with FRED but let curl through
    try:
        cp = subprocess.run(["curl", "-sS", "-L", "--max-time", "60", "-A", BROWSER["User-Agent"], url],
                            capture_output=True, text=True, timeout=70)
        out = _parse_rows(cp.stdout.splitlines())
        if out:
            return out
        errors.append(f"curl: {cp.stderr.strip()[:60] or 'empty'}")
    except Exception as e:
        errors.append(f"curl: {type(e).__name__}")
    raise ValueError(f"FRED {series_id} unreachable ({'; '.join(errors)})")


def yahoo(symbol: str) -> Series:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=6mo&interval=1d"
    r = requests.get(url, headers=BROWSER, timeout=20)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    closes = res["indicators"]["quote"][0]["close"]
    out = [(datetime.fromtimestamp(t, tz=timezone.utc).date(), float(c))
           for t, c in zip(res["timestamp"], closes) if c is not None]
    if not out:
        raise ValueError(f"Yahoo {symbol}: no data")
    return out


def dollar() -> Series:
    try:
        return fred("DTWEXBGS")
    except Exception as e:
        try:
            return yahoo("DX-Y.NYB")      # ICE dollar index (DXY) as backup
        except Exception as e2:
            raise ValueError(f"{e}; Yahoo backup: {type(e2).__name__}")


def stablecoins() -> Series:
    r = requests.get("https://stablecoins.llama.fi/stablecoincharts/all", headers=BROWSER, timeout=20)
    r.raise_for_status()
    out: Series = []
    for p in r.json():
        tot = (p.get("totalCirculatingUSD") or p.get("totalCirculating") or {}).get("peggedUSD")
        if tot is None:
            continue
        d = datetime.fromtimestamp(int(p["date"]), tz=timezone.utc).date()
        out.append((d, float(tot) / 1e9))
    if not out:
        raise ValueError("DefiLlama: no data")
    return out


def btc_dominance_now() -> float:
    r = requests.get("https://api.coingecko.com/api/v3/global", headers=BROWSER, timeout=20)
    r.raise_for_status()
    return float(r.json()["data"]["market_cap_percentage"]["btc"])


def to_billions(s: Series) -> Series:
    """FRED series come in millions or billions. Values above 50,000 are millions."""
    big = s[-1][1] > 50_000
    return [(d, v / 1000 if big else v) for d, v in s]


def asof(s: Series, day: date) -> tuple[date, float] | None:
    best = None
    for d, v in s:
        if d <= day:
            best = (d, v)
        else:
            break
    return best


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------


@dataclass
class Reading:
    key: str
    now: float | None = None
    then: float | None = None
    change: float | None = None       # percent, or points for dominance
    raw: str = "wait"                 # up / down / flat / wait (this reading)
    confirmed: str = "wait"           # state after the confirmation window
    pending: str | None = None
    pending_since: str | None = None
    data_date: str | None = None
    note: str = ""


@dataclass
class State:
    readings: dict = field(default_factory=dict)
    regime: str | None = None
    regime_since: str | None = None
    events: list = field(default_factory=list)
    dom_history: list = field(default_factory=list)   # [iso_datetime, value]
    charts: dict = field(default_factory=dict)        # key -> [[iso_date, value], ...]
    rotation_stages: dict = field(default_factory=dict)
    last_ok: str | None = None
    last_error: str | None = None

    @classmethod
    def load(cls, path: Path) -> "State":
        try:
            d = json.loads(path.read_text())
            st = cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})
            st.readings = {k: Reading(**v) for k, v in st.readings.items()}
            return st
        except Exception:
            return cls()

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        d = asdict(self)
        d["readings"] = {k: asdict(v) for k, v in self.readings.items()}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=1))
        tmp.replace(path)


def classify(change: float | None, flat: float) -> str:
    if change is None:
        return "wait"
    if change > flat:
        return "up"
    if change < -flat:
        return "down"
    return "flat"


def pct(a: float, b: float) -> float:
    return (a - b) / b * 100 if b else 0.0


# --------------------------------------------------------------------------
# Measuring
# --------------------------------------------------------------------------


PREFETCH: dict = {}


def prefetch_all() -> None:
    """Fetch every source in parallel; each entry returns data or raises its error."""
    from concurrent.futures import ThreadPoolExecutor
    jobs = {k: (fred, k) for k in ("WALCL", "WTREGEN", "RRPONTSYD", "M2SL")}
    jobs["DTWEXBGS"] = (dollar, None)
    jobs["stb"] = (stablecoins, None)
    jobs["dom"] = (btc_dominance_now, None)
    jobs["DCOILBRENTEU"] = (fred, "DCOILBRENTEU")
    with ThreadPoolExecutor(max_workers=7) as ex:
        futs = {k: ex.submit(f, a) if a else ex.submit(f) for k, (f, a) in jobs.items()}
    PREFETCH.clear()
    for k, fu in futs.items():
        try:
            val = fu.result()
            PREFETCH[k] = (lambda v=val: v)
        except Exception as e:
            PREFETCH[k] = (lambda e=e: (_ for _ in ()).throw(e))


def _chart(series: Series, since: date) -> list:
    return [[d.isoformat(), round(v, 4)] for d, v in series if d >= since]


def measure_live(st: State, now: datetime) -> dict[str, Reading]:
    prefetch_all()
    since = now.date() - timedelta(days=180)
    today = now.date()
    back = today - timedelta(days=LOOKBACK_DAYS)
    out: dict[str, Reading] = {}
    errors = []

    # Net liquidity
    try:
        fed, tga, rrp = (to_billions(PREFETCH[x]()) for x in ("WALCL", "WTREGEN", "RRPONTSYD"))

        def net(day):
            a, b, c = asof(fed, day), asof(tga, day), asof(rrp, day)
            if not (a and b and c):
                return None, None
            return a[1] - b[1] - c[1], min(a[0], b[0], c[0])

        days = sorted({d for d, _ in fed if d >= since})
        pts = [(d, net(d)[0]) for d in days]
        st.charts["net"] = [[d.isoformat(), round(v, 1)] for d, v in pts if v is not None]
        n_now, d_now = net(today)
        n_then, _ = net(back)
        r = Reading("net", n_now, n_then, data_date=d_now.isoformat() if d_now else None)
        if n_now is not None and n_then is not None:
            r.change = pct(n_now, n_then)
        out["net"] = r
    except Exception as e:
        errors.append(f"net liquidity: {e}")

    # Dollar
    try:
        usd = PREFETCH["DTWEXBGS"]()
        st.charts["usd"] = _chart(usd, since)
        a, b = asof(usd, today), asof(usd, back)
        r = Reading("usd", a[1], b[1], pct(a[1], b[1]), data_date=a[0].isoformat())
        out["usd"] = r
    except Exception as e:
        errors.append(f"dollar: {e}")

    # M2, lagged
    try:
        m2 = PREFETCH["M2SL"]()
        st.charts["m2"] = _chart(m2, since - timedelta(days=200))
        lag_now = today - timedelta(days=M2_LAG_DAYS)
        a = asof(m2, lag_now)
        b = asof(m2, lag_now - timedelta(days=LOOKBACK_DAYS + 3))
        r = Reading("m2", a[1], b[1], pct(a[1], b[1]), data_date=a[0].isoformat(),
                    note=f"reading for {a[0]:%b %Y}")
        out["m2"] = r
    except Exception as e:
        errors.append(f"M2: {e}")

    # Stablecoins
    try:
        s = PREFETCH["stb"]()
        st.charts["stb"] = _chart(s, since)
        a, b = asof(s, today), asof(s, back)
        out["stb"] = Reading("stb", a[1], b[1], pct(a[1], b[1]), data_date=a[0].isoformat())
    except Exception as e:
        errors.append(f"stablecoins: {e}")

    # Oil (Brent, daily)
    try:
        oil = PREFETCH["DCOILBRENTEU"]()
        st.charts["oil"] = _chart(oil, since)
        a, b = asof(oil, today), asof(oil, back)
        out["oil"] = Reading("oil", a[1], b[1], pct(a[1], b[1]), data_date=a[0].isoformat(),
                             note="oil shock" if pct(a[1], b[1]) >= 15 else "")
    except Exception as e:
        errors.append(f"oil: {e}")

    # BTC dominance (history is built locally, CoinGecko's free API has no history)
    try:
        dom = PREFETCH["dom"]()
        st.dom_history.append([now.isoformat(), dom])
        cutoff = now - timedelta(days=LOOKBACK_DAYS + 7)
        st.dom_history = [h for h in st.dom_history if datetime.fromisoformat(h[0]) >= cutoff]
        out["dom"] = dominance_reading(st.dom_history, now, dom)
        st.charts["dom"] = [[h[0][:16], round(h[1], 3)] for h in st.dom_history]
    except Exception as e:
        errors.append(f"BTC dominance: {e}")

    st.last_error = "; ".join(errors) if errors else None
    try:
        HOME.mkdir(parents=True, exist_ok=True)
        with (HOME / "fetch.log").open("a") as f:
            f.write(f"{now.isoformat()}  ok={sorted(out)}  errors={st.last_error}\n")
    except Exception:
        pass
    return out


def dominance_reading(hist: list, now: datetime, dom: float) -> Reading:
    target = now - timedelta(days=LOOKBACK_DAYS)
    older = [h for h in hist if datetime.fromisoformat(h[0]) <= target]
    if older:
        base = older[-1]
        note = ""
    else:
        base = hist[0]
        age = now - datetime.fromisoformat(base[0])
        if age < timedelta(days=7):
            days = age.total_seconds() / 86400
            return Reading("dom", dom, None, None, data_date=now.date().isoformat(),
                           note=f"building history ({days:.1f} of 7 days)")
        note = f"{age.days}-day change until 28 days of history"
    return Reading("dom", dom, base[1], dom - base[1], data_date=now.date().isoformat(), note=note)


class Demo:
    """Simulated data that drifts and occasionally swings, to show the terminal working."""

    def __init__(self):
        self.t = 0
        self.vals = {"net": 1.5, "usd": -0.3, "m2": 0.5, "stb": 2.0, "dom": 0.8, "oil": 3.0}

    def measure(self, st: State, now: datetime) -> dict[str, Reading]:
        self.t += 1
        base = {"net": 5800, "usd": 121, "m2": 21900, "stb": 260, "dom": 58, "oil": 90}
        out = {}
        for k, v in self.vals.items():
            v += random.uniform(-0.6, 0.6)
            if self.t % 6 == 0 and random.random() < 0.5:
                v = -v * 1.5
            self.vals[k] = max(min(v, 4), -4)
            change = self.vals[k]
            then = base[k]
            nowv = then + change if k == "dom" else then * (1 + change / 100)
            out[k] = Reading(k, nowv, then, change, data_date=now.date().isoformat(), note="simulated")
            ch = st.charts.get(k) or []
            if not ch:
                v0 = then
                for i in range(90, 0, -1):
                    v0 *= 1 + random.uniform(-0.004, 0.004)
                    ch.append([(now.date() - timedelta(days=i)).isoformat(), round(v0, 3)])
            ch.append([now.isoformat()[:19], round(nowv, 3)])
            st.charts[k] = ch[-120:]
        st.last_error = None
        return out


# --------------------------------------------------------------------------
# Logic: confirmation, scoring, events
# --------------------------------------------------------------------------


def apply_readings(st: State, fresh: dict[str, Reading], now: datetime, confirm: timedelta) -> list[dict]:
    new_events = []
    for key, label, inv, _, _ in SIGNALS:
        r = fresh.get(key)
        prev = st.readings.get(key)
        if r is None:
            continue  # keep last good reading on fetch error
        r.raw = classify(r.change, FLAT[key])
        r.confirmed = prev.confirmed if prev else "wait"
        r.pending = prev.pending if prev else None
        r.pending_since = prev.pending_since if prev else None

        if r.raw == "wait":
            pass
        elif r.confirmed in ("wait",):
            r.confirmed, r.pending, r.pending_since = r.raw, None, None
        elif r.raw == r.confirmed:
            r.pending, r.pending_since = None, None
        else:
            if r.pending != r.raw:
                r.pending, r.pending_since = r.raw, now.isoformat()
            if now - datetime.fromisoformat(r.pending_since) >= confirm:
                old = r.confirmed
                r.confirmed, r.pending, r.pending_since = r.raw, None, None
                lvl, hl, do, why = SIGNAL_ACTIONS[(key, r.confirmed)]
                word = {"up": "rising", "down": "falling", "flat": "flat"}
                new_events.append({
                    "time": now.isoformat(), "kind": "signal", "level": lvl, "key": key,
                    "title": f"{label} now {word[r.confirmed]}",
                    "headline": hl, "actions": [do], "why": why,
                })
        st.readings[key] = r

    score = regime_score(st)
    if score is not None:
        reg = "on" if score >= 2 else "off" if score <= -2 else "neu"
        if st.regime is None:
            st.regime, st.regime_since = reg, now.isoformat()
            R = REGIMES[reg]
            new_events.append({"time": now.isoformat(), "kind": "start", "level": "SET",
                               "title": f"Starting regime: {R['name']} (score {score:+d})",
                               "headline": "SET YOUR POSITIONS TO MATCH",
                               "actions": [f"Use {R['deploy']}", f"Max risk {R['risk']}",
                                           f"Trades: {R['trades']}", f"Core: {R['core']}"],
                               "why": "First reading. Bring your positions in line with this regime once."})
        elif reg != st.regime:
            old = st.regime
            st.regime, st.regime_since = reg, now.isoformat()
            A = REGIME_ACTIONS[(old, reg)]
            new_events.append({"time": now.isoformat(), "kind": "regime", "level": "ACT",
                               "title": f"Regime {REGIMES[old]['name']} → {REGIMES[reg]['name']} (score {score:+d})",
                               "headline": A["headline"], "actions": A["do"], "why": A["why"]})
    st.events = (new_events[::-1] + st.events)[:40]
    return new_events


def contribution(key: str, state: str) -> int:
    inv = next(s[2] for s in SIGNALS if s[0] == key)
    v = {"up": 1, "down": -1}.get(state, 0)
    return -v if inv else v


def regime_score(st: State) -> int | None:
    known = [r for r in st.readings.values() if r.confirmed != "wait" and r.key not in NOT_SCORED]
    if len(known) < 3:
        return None
    return sum(contribution(r.key, r.confirmed) for r in known)


# --------------------------------------------------------------------------
# Alerts
# --------------------------------------------------------------------------


def alert(events: list[dict], console: Console) -> None:
    if not events:
        return
    important = [e for e in events if e.get("level") in ("ACT", "ADJUST")]
    if not important:
        return
    console.bell()
    title = f'{important[0]["level"]}: {important[0]["headline"]}'
    body = "; ".join(important[0]["actions"])
    try:
        if sys.platform == "darwin":
            subprocess.run(["osascript", "-e", f'display notification {json.dumps(body)} with title {json.dumps(title)}'],
                           timeout=5, capture_output=True)
        elif sys.platform.startswith("linux"):
            subprocess.run(["notify-send", title, body], timeout=5, capture_output=True)
    except Exception:
        pass
    topic = os.environ.get("NTFY_TOPIC")
    if topic:
        for e in important:
            try:
                msg = "\n".join(f"{i}. {a}" for i, a in enumerate(e["actions"], 1)) + f"\nWhy: {e.get('why', '')}"
                requests.post(f"https://ntfy.sh/{topic}", data=msg.encode(),
                              headers={"Title": f'{e["level"]}: {e["headline"]}'.encode("ascii", "ignore").decode(),
                                       "Priority": "high" if e["kind"] == "regime" else "default"},
                              timeout=10)
            except Exception:
                pass


def log_events(events: list[dict]) -> None:
    if not events:
        return
    HOME.mkdir(parents=True, exist_ok=True)
    with (HOME / "events.log").open("a") as f:
        for e in events:
            f.write(f"{e['time']}  [{e.get('level', '')}] {e.get('headline', '')}  ({e['title']})\n")
            for i, a in enumerate(e["actions"], 1):
                f.write(f"    {i}. {a}\n")
            if e.get("why"):
                f.write(f"    why: {e['why']}\n")


# --------------------------------------------------------------------------
# Display
# --------------------------------------------------------------------------


def fmt_val(key: str, v: float | None) -> str:
    if v is None:
        return "—"
    if key == "dom":
        return f"{v:.1f}%"
    if key == "usd":
        return f"{v:.2f}"
    return f"{v:,.0f}"


def fmt_chg(key: str, c: float | None) -> str:
    if c is None:
        return "—"
    return f"{c:+.2f} pt" if key == "dom" else f"{c:+.2f}%"


def state_text(key: str, state: str) -> Text:
    pts = contribution(key, state)
    color = "green3" if pts > 0 else "red3" if pts < 0 else "grey62"
    if state == "wait":
        color = "grey50"
    word = {"up": "rising", "down": "falling", "flat": "flat", "wait": "waiting"}[state]
    return Text(f"{ARROW[state]} {word}", style=color)


LEVEL_STYLE = {
    "ACT": ("bold white on red3", "red3"),
    "ADJUST": ("bold black on gold1", "gold1"),
    "SET": ("bold black on steel_blue1", "steel_blue1"),
    "INFO": ("grey85 on grey23", "grey50"),
}
ACTION_WINDOW = timedelta(hours=72)   # how long an action stays on the action board


def current_action(st: State):
    """Main action to show: the latest regime change (or start) in the window,
    otherwise the latest adjustment. Also returns newer adjustments."""
    now = datetime.now(timezone.utc)
    recent = [e for e in st.events
              if e.get("level") in ("ACT", "ADJUST", "SET")
              and now - datetime.fromisoformat(e["time"]) <= ACTION_WINDOW]
    if not recent:
        return None, []
    main = next((e for e in recent if e["level"] in ("ACT", "SET")), recent[0])
    extra = [e for e in recent if e is not main and e["level"] == "ADJUST"
             and e["time"] >= main["time"]][:3]
    return main, extra


def render(st: State, next_at: datetime | None, demo: bool, flash: bool, busy: bool = False) -> Layout:
    score = regime_score(st)
    reg = REGIMES.get(st.regime or "", None)

    # Header
    head = Table.grid(expand=True)
    head.add_column(ratio=1)
    head.add_column(justify="right")
    stamp = datetime.now().strftime("%a %d %b %Y  %H:%M:%S")
    mode = "  [black on yellow] DEMO DATA [/]" if demo else "  [black on green3] LIVE [/]"
    head.add_row(Text.from_markup(f"[bold]MONEY TIDE TERMINAL[/]{mode}"), Text(stamp, style="grey62"))

    # Regime block, with standing rules
    if reg:
        since = datetime.fromisoformat(st.regime_since).astimezone().strftime("%d %b %H:%M") if st.regime_since else ""
        rules = Table.grid(padding=(0, 2))
        rules.add_column(style="grey62")
        rules.add_column(style="bold")
        rules.add_row("Speculation", reg["deploy"])
        rules.add_row("Max risk", reg["risk"])
        rules.add_row("Trades", reg["trades"])
        rules.add_row("Core", reg["core"])
        rules.add_row("Emergency cash", "Never touch")
        rb = Group(
            Text.assemble(("REGIME  ", "grey62"), (f"  {reg['name']}  ", reg["style"]),
                          (f"   score {score:+d}  ·  since {since}", "grey62")),
            Text(""),
            score_meter(score),
            Text(""),
            Text("STANDING RULES", style="grey62"),
            rules,
        )
    else:
        rb = Group(Text("REGIME", style="grey62"), Text(""), Text("Waiting for at least 3 signals…", style="grey50"))
    regime_panel = Panel(rb, border_style=reg["color"] if reg else "grey37", padding=(1, 2))

    # Action board: the one thing to do right now
    act, extra = current_action(st)
    if act:
        lvl = act["level"]
        tag_style, border = LEVEL_STYLE[lvl]
        if flash:
            tag_style, border = "bold black on yellow", "yellow"
        when = datetime.fromisoformat(act["time"]).astimezone().strftime("%d %b %H:%M")
        steps = Table.grid(padding=(0, 1))
        steps.add_column(style="bold", no_wrap=True)
        steps.add_column()
        for i, x in enumerate(act["actions"], 1):
            steps.add_row(f"{i}.", Text(x, style="bold white"))
        body = Group(
            Text.assemble((f" {lvl} ", tag_style), "  ", (act["headline"], f"bold {border}")),
            Text(act["title"] + f"  ·  {when}", style="grey62"),
            Text(""),
            steps,
            Text("Why: " + act.get("why", ""), style="grey70"),
        )
        if extra:
            also = Table.grid(padding=(0, 1))
            also.add_column(no_wrap=True)
            also.add_column()
            for e in extra:
                also.add_row(Text(" ADJUST ", style=LEVEL_STYLE["ADJUST"][0]),
                             Text(e["actions"][0], style="white"))
            body = Group(body, Text(""), Text("ALSO", style="grey62"), also)
        title = "DO THIS NOW" if lvl in ("ACT", "SET") else "ADJUST"
    else:
        border = "green3"
        body = Group(
            Text.assemble((" HOLD ", "bold black on green3"), "  ", ("NO ACTION NEEDED", "bold green3")),
            Text(""),
            Text("Nothing has changed. Keep following the standing rules on the left.", style="white"),
            Text(""),
            Text("This board lights up with numbered steps when a signal or the regime changes.", style="grey62"),
        )
        title = "ACTION BOARD"
    action_panel = Panel(body, title=title, title_align="left", border_style=border, padding=(1, 2))

    # Signals table
    t = Table(expand=True, border_style="grey37", header_style="grey62", show_lines=False)
    t.add_column("Signal", ratio=4, no_wrap=True)
    t.add_column("Now", justify="right", ratio=2)
    t.add_column("4 wk ago", justify="right", ratio=2)
    t.add_column("Change", justify="right", ratio=2)
    t.add_column("State", ratio=2)
    t.add_column("Pts", justify="right", ratio=1)
    t.add_column("Data as of", ratio=2)
    t.add_column("Note", ratio=4, style="grey62")
    for key, label, inv, unit, cad in SIGNALS:
        r = st.readings.get(key)
        if not r:
            t.add_row(f"{label}\n[grey50]{unit} · {cad}[/]", "—", "—", "—", Text("… waiting", style="grey50"), "", "", "")
            continue
        note = r.note
        if r.pending:
            hrs = (datetime.now(timezone.utc) - datetime.fromisoformat(r.pending_since)).total_seconds() / 3600
            left = max(0.0, CONFIRM_SECONDS / 3600 - hrs)
            note = f"turning {r.pending}, confirms in " + (f"{left:.0f}h" if left >= 1 else f"{left*60:.0f}m")
        pts = contribution(key, r.confirmed) if r.confirmed != "wait" else 0
        t.add_row(f"{label}\n[grey50]{unit} · {cad}[/]", fmt_val(key, r.now), fmt_val(key, r.then),
                  fmt_chg(key, r.change), state_text(key, r.confirmed),
                  Text(f"{pts:+d}" if pts else "0", style="green3" if pts > 0 else "red3" if pts < 0 else "grey62"),
                  r.data_date or "—", Text(note, style="yellow" if r.pending else "grey62"))
    sig_panel = Panel(t, title="SIGNALS", title_align="left", border_style="grey37")

    # History: one line per alert
    ev = Table.grid(padding=(0, 1))
    ev.add_column(style="grey50", no_wrap=True)
    ev.add_column(no_wrap=True)
    ev.add_column(ratio=1)
    if not st.events:
        ev.add_row("", "", Text("No alerts yet.", style="grey50"))
    for e in st.events[:8]:
        when = datetime.fromisoformat(e["time"]).astimezone().strftime("%d %b %H:%M")
        lvl = e.get("level", "INFO")
        ev.add_row(when, Text(f" {lvl:<6} ", style=LEVEL_STYLE.get(lvl, LEVEL_STYLE["INFO"])[0]),
                   Text.assemble((e.get("headline", ""), "bold" if lvl != "INFO" else "grey70"),
                                 (f"   {e['title']}", "grey50")))
    ev_panel = Panel(ev, title="ALERT HISTORY", title_align="left", border_style="grey37")

    # Footer
    parts = []
    if busy:
        parts.append("fetching data…")
    if next_at:
        secs = max(0, int((next_at - datetime.now(timezone.utc)).total_seconds()))
        parts.append(f"next check in {secs // 60:02d}:{secs % 60:02d}")
    if st.last_ok:
        parts.append(f"last update {datetime.fromisoformat(st.last_ok).astimezone():%H:%M}")
    parts.append(f"changes confirm after {CONFIRM_SECONDS/3600:g}h" if CONFIRM_SECONDS >= 3600 else f"changes confirm after {CONFIRM_SECONDS:.0f}s")
    parts.append("Ctrl+C to quit")
    foot = Text("   ·   ".join(parts), style="grey50")
    if st.last_error:
        foot = Group(Text(f"Some sources failed, showing last good values: {st.last_error}", style="red3"), foot)

    layout = Layout()
    layout.split_column(
        Layout(head, size=1),
        Layout(name="top", size=17),
        Layout(sig_panel, size=len(SIGNALS) * 2 + 6),
        Layout(ev_panel, ratio=1, minimum_size=5),
        Layout(foot, size=2 if st.last_error else 1),
    )
    layout["top"].split_row(Layout(regime_panel, ratio=5), Layout(action_panel, ratio=6))
    return layout


def score_meter(score: int | None) -> Text:
    t = Text()
    for i in range(-5, 6):
        ch = "●" if i == score else "·"
        color = "red3" if i <= -2 else "green3" if i >= 2 else "steel_blue1"
        t.append(f" {ch} ", style=f"bold {color}" if i == score else color)
    return t


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# Opportunities: asset-class tilts by horizon (judgement-weighted, untested)
# --------------------------------------------------------------------------

HORIZONS = ["swing", "position", "cycle"]
DIR = {"up": 1, "flat": 0, "down": -1}

COMBOS = {
    "full":  ("Full tide in", "on", "Liquidity rising with a flat or falling dollar. The strongest risk-on setup these signals give.",
              "Mainly a position signal (1–3 months)", "Usually lasts 1–4 months"),
    "out":   ("Tide out", "off", "Liquidity falling while the dollar rises. The strongest risk-off setup.",
              "Swing to position (2–12 weeks)", "Usually lasts 2–8 weeks, sometimes longer"),
    "usd":   ("Dollar headwind", "warn", "A rising dollar with no liquidity push. Leans against metals, emerging markets and commodities.",
              "Mainly a swing signal (2–6 weeks)", "Dollar trends usually last 1–3 months"),
    "usonly":("US-only flow", "warn", "Liquidity rising but the dollar too. Money is flowing into the US rather than everywhere.",
              "Swing to position (2–12 weeks)", "Usually lasts weeks, rarely months"),
    "gold":  ("Gold window", "warn", "Liquidity falling with a weaker dollar. Historically a setup where gold beats stocks.",
              "Swing to position (2–12 weeks)", "Usually lasts 1–3 months"),
    "weak":  ("Weak dollar", "on", "The dollar is falling without a liquidity change. Supports metals, emerging markets and commodities.",
              "Mainly a swing signal (2–6 weeks)", "Dollar trends usually last 1–3 months"),
    "drain": ("Soft drain", "warn", "Liquidity falling, dollar flat. A mild headwind for risk assets.",
              "Swing to position (2–12 weeks)", "Varies"),
    "calm":  ("No clear tide", "neu", "Liquidity and the dollar are both flat. No macro edge in either direction.",
              "—", "—"),
}

ASSETS = [
    # key, name, group, weights per horizon {signal: weight, "bias": const}, needs, charts, lead, recheck key, trigger, reliability
    ("stocks", "Growth stocks", "Nasdaq · tech",
     {"swing": {"usd": -.75, "net": .5, "oil": -.5}, "position": {"net": 1, "m2": .5, "usd": -.5, "oil": -.25}, "cycle": {"m2": .75, "net": .25}},
     [], "Weekly trend · daily entries", "Liquidity leads tech by ~2–6 weeks", "net", "Net liquidity turning up upgrades swing and position", 3),
    ("btc", "BTC", "crypto · core",
     {"swing": {"stb": .75, "usd": -.5, "net": .25, "oil": -.25}, "position": {"net": .75, "m2": .75, "usd": -.25, "stb": .25}, "cycle": {"m2": .75, "bias": .5}},
     [], "Weekly trend · daily/4H entries", "Money supply leads BTC by roughly 10 weeks (varies a lot)", "m2", "Stablecoins rising upgrades swing", 3),
    ("alts", "Altcoins", "crypto · satellite",
     {"swing": {"stb": 1, "dom": -1, "usd": -.5, "net": .25, "oil": -.5}, "position": {"net": .75, "stb": .5, "dom": -.75}, "cycle": {"m2": .25}},
     ["dom"], "Daily trend · 4H/1H entries", "Stablecoin growth leads altcoin rallies by days to weeks", "dom", "Stablecoins up and dominance down together", 3),
    ("cash", "Dollar cash", "USD · T-bills",
     {"swing": {"usd": 1, "net": -.5, "oil": .25}, "position": {"usd": .4, "net": -.5}, "cycle": {"m2": -.25, "bias": -.75}},
     [], "Weekly", "Dollar trends typically run 1–3 months", "usd", "Dollar flat or falling downgrades swing", 3),
    ("gold", "Gold", "metals · precious",
     {"swing": {"usd": -1, "net": .25, "oil": .5}, "position": {"usd": -.5, "oil": .25, "bias": .5}, "cycle": {"m2": .25, "bias": .75}},
     [], "Weekly", "Dollar effect shows within 1–4 weeks", "usd", "Dollar falling upgrades swing", 2),
    ("metals", "Silver & copper", "metals · industrial",
     {"swing": {"usd": -1, "net": .25}, "position": {"usd": -.75, "net": .5, "m2": .25}, "cycle": {"m2": .25}},
     [], "Weekly trend · daily entries", "Dollar effect 1–4 weeks; also needs growth (not measured)", "usd", "Full tide in upgrades swing and position", 2),
    ("em", "Emerging markets", "stocks · EM incl. Thailand",
     {"swing": {"usd": -1.5, "net": .25, "oil": -.5}, "position": {"usd": -1, "net": .5, "oil": -.25}, "cycle": {"usd": -.25}},
     [], "Weekly", "Dollar moves hit EM within 2–8 weeks", "usd", "Dollar falling for 4+ weeks", 3),
    ("oil", "Oil & energy", "Brent · energy stocks",
     {"swing": {"oil": 1.25, "usd": -.25}, "position": {"oil": .75, "net": .25, "usd": -.25}, "cycle": {"oil": .25}},
     ["oil"], "Daily trend · 4H entries", "Oil trends react to supply news within days; shocks often fade within 1–3 months", "oil", "Oil turning flat or down after a spike downgrades swing", 2),
]

WHY = {
    "net": ("liquidity", "Net liquidity"), "usd": ("dollar", "Dollar"), "m2": ("money supply", "Money supply"),
    "stb": ("stablecoins", "Stablecoins"), "dom": ("BTC dominance", "BTC dominance"),
    "oil": ("oil", "Oil"),
}


def _tilt(score: float) -> str:
    if score >= 1.5: return "fav"
    if score >= .5: return "lean"
    if score > -.5: return "neu"
    if score > -1.5: return "lav"
    return "avoid"


def _next_dates(st: State) -> dict:
    now = datetime.now().astimezone()
    today = now.date()
    def nxt(weekday):  # 0=Mon
        d = today + timedelta(days=(weekday - today.weekday()) % 7 or 7)
        return d
    # M2: released around the 4th Tuesday of the month (US), next morning in Asia
    def fourth_tuesday(y, m):
        d = date(y, m, 1)
        first_tue = d + timedelta(days=(1 - d.weekday()) % 7)
        return first_tue + timedelta(days=21)
    m2 = fourth_tuesday(today.year, today.month) + timedelta(days=1)
    if m2 <= today:
        y, m = (today.year + (today.month == 12), today.month % 12 + 1)
        m2 = fourth_tuesday(y, m) + timedelta(days=1)
    dom = None
    if st.dom_history:
        first = datetime.fromisoformat(st.dom_history[0][0]).astimezone().date() + timedelta(days=7)
        dom = first if first > today else None
    return {"usd": nxt(0), "net": nxt(4), "m2": m2, "dom": dom, "stb": today + timedelta(days=1), "oil": today + timedelta(days=1)}


def opportunities(st: State) -> dict:
    sig = {}
    for k, r in st.readings.items():
        sig[k] = DIR.get(r.confirmed) if r.confirmed in DIR else None
    L, D, M, S, B = (sig.get(k) for k in ("net", "usd", "m2", "stb", "dom"))
    O = sig.get("oil")
    Lv, Dv = L or 0, D or 0
    if Lv == 1 and Dv <= 0: c = "full"
    elif Lv == -1 and Dv == 1: c = "out"
    elif Lv == 1 and Dv == 1: c = "usonly"
    elif Lv == -1 and Dv == -1: c = "gold"
    elif Lv == 0 and Dv == 1: c = "usd"
    elif Lv == 0 and Dv == -1: c = "weak"
    elif Lv == -1 and Dv == 0: c = "drain"
    else: c = "calm"
    name, tone, desc, horizon, run = COMBOS[c]

    # quadrant cells the current reading touches (flat = on the edge between two)
    liq = ["up"] if Lv == 1 else ["down"] if Lv == -1 else ["up", "down"]
    usd = ["up"] if Dv == 1 else ["down"] if Dv == -1 else ["up", "down"]
    macro_here = [f"{a}-{b}" for a in liq for b in usd]
    crypto_here = []
    if S is not None and B is not None:
        sv = ["up"] if S == 1 else ["down"] if S == -1 else ["up", "down"]
        bv = ["up"] if B == 1 else ["down"] if B == -1 else ["up", "down"]
        crypto_here = [f"{a}-{b}" for a in sv for b in bv]

    dates = _next_dates(st)
    assets = []
    for key, nm, grp, w, needs, charts, lead, rk, trig, rel in ASSETS:
        if w is None:
            assets.append({"key": key, "name": nm, "group": grp, "tilts": {h: {"tilt": "na", "score": None, "why": "Not measured by these signals"} for h in HORIZONS},
                           "best": "—", "charts": charts, "lead": lead, "recheck": None, "recheck_what": None, "trigger": trig, "reliability": rel, "drivers": []})
            continue
        missing = [n for n in needs if sig.get(n) is None]
        tilts = {}
        for h in HORIZONS:
            if missing and h != "cycle":
                tilts[h] = {"tilt": "wait", "score": None, "why": f"Waiting for {WHY[missing[0]][0]}"}
                continue
            sc, parts = 0.0, []
            for k, wt in w[h].items():
                if k == "bias":
                    sc += wt
                    parts.append(("debasement thesis" if wt > 0 else "long-run debasement", wt))
                    continue
                v = sig.get(k)
                if v:
                    sc += wt * v
                    parts.append((WHY[k][0] + (" ▲" if v > 0 else " ▼"), wt * v))
            parts.sort(key=lambda x: -abs(x[1]))
            pos = [p[0] for p in parts if p[1] > 0][:2]
            neg = [p[0] for p in parts if p[1] < 0][:2]
            why = ("Helped by " + ", ".join(pos) if pos else "") + ("; " if pos and neg else "") + ("held back by " + ", ".join(neg) if neg else "")
            tilts[h] = {"tilt": _tilt(sc), "score": round(sc, 2), "why": (why[:1].upper() + why[1:]) if why else "No signal moving"}
        scored = [(h, t["score"]) for h, t in tilts.items() if t["score"] is not None]
        best = "No edge right now"
        if scored:
            hmax = max(scored, key=lambda x: x[1]); hmin = min(scored, key=lambda x: x[1])
            if hmax[1] >= .5: best = f"Favoured at {hmax[0]} horizon"
            elif hmin[1] <= -.5: best = f"Avoid at {hmin[0]} horizon"
        drivers = []
        for k in {k for h in HORIZONS for k in w[h] if k != "bias"}:
            v = sig.get(k)
            label = {"net": "liq", "usd": "usd", "m2": "m2", "stb": "stables", "dom": "dom", "oil": "oil"}[k]
            arrow = "…" if v is None else ("▲" if v > 0 else "▼" if v < 0 else "■")
            wt = next((w[h][k] for h in ("position", "swing", "cycle") if k in w[h]), 0)
            eff = 0 if not v or not wt else (1 if wt * v > 0 else -1)
            drivers.append({"label": f"{label} {arrow}", "effect": eff})
        rd = dates.get(rk) if rk else None
        what = {"usd": "dollar index update", "net": "Fed balance sheet", "m2": "money supply release", "oil": "oil price update",
                "dom": "BTC dominance goes live", "stb": "stablecoin update"}.get(rk)
        if rk == "dom" and rd is None:
            rd, what = dates["stb"], "stablecoin update"
        assets.append({"key": key, "name": nm, "group": grp, "tilts": tilts, "best": best, "charts": charts, "lead": lead,
                       "recheck": rd.isoformat() if rd else None, "recheck_what": what, "trigger": trig, "reliability": rel, "drivers": drivers})

    cal = [
        {"date": dates["usd"].isoformat(), "what": "Dollar index", "affects": "Weekly update. Affects every swing call."},
        {"date": dates["net"].isoformat(), "what": "Fed balance sheet", "affects": "Net liquidity. Affects position calls."},
        {"date": dates["m2"].isoformat(), "what": "Money supply", "affects": "Monthly. Sets the BTC and growth-stock outlook ~10 weeks out.", "approx": True},
    ]
    if dates["dom"]:
        cal.insert(2, {"date": dates["dom"].isoformat(), "what": "BTC dominance goes live", "affects": "Activates the crypto map and altcoin calls.", "approx": True})
    cal.sort(key=lambda x: x["date"])
    return {"combo": {"key": c, "name": name, "tone": tone, "desc": desc, "horizon": horizon, "run": run},
            "signals": {k: sig.get(k) for k in ("net", "usd", "m2", "stb", "dom", "oil")},
            "oil_shock": bool(st.readings.get("oil") and st.readings["oil"].change is not None and st.readings["oil"].change >= 15),
            "oil_change": st.readings["oil"].change if st.readings.get("oil") else None,
            "macro_here": macro_here, "crypto_here": crypto_here, "assets": assets, "calendar": cal}


# --------------------------------------------------------------------------
# Web dashboard
# --------------------------------------------------------------------------


def snapshot(st: State, next_at, busy: bool, demo: bool) -> dict:
    score = regime_score(st)
    sigs = []
    for key, label, inv, unit, cad in SIGNALS:
        r = st.readings.get(key)
        d = asdict(r) if r else {"key": key, "confirmed": "wait", "raw": "wait"}
        d.update(label=label, inverted=inv, unit=unit, cadence=cad,
                 points=contribution(key, d.get("confirmed", "wait")) if r and r.confirmed != "wait" and key not in NOT_SCORED else 0,
                 scored=key not in NOT_SCORED,
                 effect=contribution(key, d.get("confirmed", "wait")) if r and r.confirmed != "wait" else 0,
                 chart=st.charts.get(key, []),
                 meaning={s2: {"level": SIGNAL_ACTIONS[(key, s2)][0], "do": SIGNAL_ACTIONS[(key, s2)][2], "why": SIGNAL_ACTIONS[(key, s2)][3]} for s2 in ("up", "down", "flat")})
        sigs.append(d)
    reg = REGIMES.get(st.regime or "")
    act, extra = current_action(st)
    return {
        "now": datetime.now(timezone.utc).isoformat(),
        "demo": demo, "busy": busy,
        "next_check": next_at.isoformat() if next_at else None,
        "last_ok": st.last_ok, "last_error": st.last_error,
        "confirm_hours": CONFIRM_SECONDS / 3600,
        "score": score,
        "regime": ({"key": st.regime, "since": st.regime_since,
                    **{k: v for k, v in reg.items() if k not in ("style", "color")}} if reg else None),
        "regimes": {k: {kk: vv for kk, vv in v.items() if kk not in ("style", "color")} for k, v in REGIMES.items()},
        "action": act, "also": extra,
        "signals": sigs,
        "events": st.events[:25],
        "opps": opportunities(st),
    }


def run_web(args, st: State, check, every: timedelta, port: int, state_path: Path | None = None) -> None:
    import threading
    import webbrowser
    from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

    page = Path(__file__).with_name("dashboard.html")
    state_path = state_path or (HOME / "state.json")
    ctl = {"next_at": datetime.now(timezone.utc), "busy": False, "force": False}

    def loop():
        while True:
            now = datetime.now(timezone.utc)
            if ctl["force"] or now >= ctl["next_at"]:
                ctl["force"], ctl["busy"] = False, True
                try:
                    events = check()
                    alert(events, Console(file=io.StringIO()))
                except Exception as e:
                    st.last_error = f"check failed: {e}"
                ctl["busy"] = False
                ctl["next_at"] = datetime.now(timezone.utc) + every
            time.sleep(1)

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.startswith("/api/state"):
                snap = snapshot(st, None if ctl["busy"] else ctl["next_at"], ctl["busy"], args.demo)
                self._send(200, json.dumps(snap).encode(), "application/json")
            elif self.path in ("/", "/index.html"):
                self._send(200, page.read_bytes(), "text/html; charset=utf-8")
            elif self.path.startswith("/api/rotation"):
                body = dict(ROT["result"] or {"ready": False, "loaded": 0, "total": 0, "errors": []})
                body["busy"] = ROT["busy"]
                body["regime"] = st.regime
                self._send(200, json.dumps(body, default=str).encode(), "application/json")
            elif self.path.startswith("/rotation"):
                self._send(200, Path(__file__).with_name("rotation.html").read_bytes(), "text/html; charset=utf-8")
            elif self.path.startswith("/opportunities"):
                self._send(200, Path(__file__).with_name("opportunities.html").read_bytes(), "text/html; charset=utf-8")
            else:
                self._send(404, b"not found", "text/plain")

        def do_POST(self):
            if self.path == "/api/rotation/coins":
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    req = json.loads(self.rfile.read(n) or b"{}")
                    cache = ROT["col"].cache
                    cache.setdefault("custom", [])
                    if req.get("action") == "add":
                        q = str(req.get("query", ""))[:40]
                        hit = rot.resolve(q)
                        if not hit:
                            self._send(404, json.dumps({"error": f"No coin found for '{q}'"}).encode(), "application/json"); return
                        if hit["id"] not in rot.custom_ids(cache):
                            cache["custom"].append(hit)
                        msg = {"added": hit}
                    elif req.get("action") == "remove":
                        cache["custom"] = [c for c in cache["custom"] if c.get("id") != req.get("id")]
                        msg = {"removed": req.get("id")}
                    else:
                        self._send(400, b'{"error":"bad request"}', "application/json"); return
                    ROT["col"].save()
                    ROT["wake"].set()
                    self._send(200, json.dumps(msg).encode(), "application/json")
                except Exception as e:
                    self._send(502, json.dumps({"error": f"Lookup failed: {type(e).__name__}. Try again in a minute."}).encode(), "application/json")
                return
            if self.path == "/api/refresh":
                ctl["force"] = True
                self._send(200, b"{}", "application/json")
            else:
                self._send(404, b"not found", "text/plain")

    import rotation as rot
    ROT = {"result": None, "busy": False, "col": rot.Collector(HOME), "wake": threading.Event()}

    def rot_loop():
        nonlocal rot
        import importlib
        col = ROT["col"]
        while True:
            ROT["wake"].clear()
            try:
                rot = importlib.reload(rot)   # pick up rule changes without a restart
                col.__class__ = rot.Collector
            except Exception:
                pass
            ROT["busy"] = True
            try:
                if not args.demo:
                    col.run()
                res = rot.analyse(col.cache, st.charts.get("stb"), st.rotation_stages)
                if res.get("ready"):
                    evs, st.rotation_stages = rot.stage_events(res, st.rotation_stages, st.regime)
                    for sct in res["sectors"]:
                        if sct.get("ready"):
                            sct["since"] = (st.rotation_stages.get(sct["key"]) or {}).get("since")
                    if evs:
                        st.events = (evs + st.events)[:40]
                        log_events(evs)
                        alert(evs, Console(file=io.StringIO()))
                    st.save(state_path)
                ROT["result"] = res
            except Exception as e:
                ROT["result"] = {"ready": False, "errors": [f"rotation failed: {e}"], "loaded": 0, "total": len(rot.ALL_COINS), "custom": col.cache.get("custom", [])}
            ROT["busy"] = False
            # fill history quickly at first, then every 30 minutes
            missing = [c for c in rot.coins_for(col.cache) if c not in col.cache.get("hist", {})]
            ROT["wake"].wait(60 if missing else 1800)

    threading.Thread(target=loop, daemon=True).start()
    threading.Thread(target=rot_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", port), H)
    url = f"http://localhost:{port}"
    print(f"Money Tide dashboard running at {url}  (keep this window open, Ctrl+C to stop)")
    if not args.no_open:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


def main() -> None:
    ap = argparse.ArgumentParser(description="Money Tide Terminal")
    ap.add_argument("--every", type=float, default=15, help="minutes between checks (default 15)")
    ap.add_argument("--once", action="store_true", help="print one snapshot and exit")
    ap.add_argument("--demo", action="store_true", help="simulated data, no internet needed")
    ap.add_argument("--web", action="store_true", help="open the dashboard in your browser")
    ap.add_argument("--port", type=int, default=8765, help="dashboard port (default 8765)")
    ap.add_argument("--no-open", action="store_true", help="don't open the browser automatically")
    args = ap.parse_args()

    console = Console()
    state_path = HOME / ("demo_state.json" if args.demo else "state.json")
    st = State.load(state_path)
    demo = Demo() if args.demo else None
    global CONFIRM_SECONDS
    confirm = timedelta(seconds=20) if args.demo else timedelta(hours=CONFIRM_HOURS)
    CONFIRM_SECONDS = confirm.total_seconds()
    every = timedelta(seconds=8) if args.demo and args.every == 15 else timedelta(minutes=args.every)

    def check() -> list[dict]:
        now = datetime.now(timezone.utc)
        fresh = demo.measure(st, now) if demo else measure_live(st, now)
        if fresh:
            st.last_ok = now.isoformat()
        events = apply_readings(st, fresh, now, confirm)
        st.save(state_path)
        log_events(events)
        return events

    if args.web:
        run_web(args, st, check, every, args.port, state_path)
        return

    if args.once:
        check()
        console.print(render(st, None, args.demo, False), height=40)
        return

    import threading
    next_at = datetime.now(timezone.utc)
    flash_until = datetime.min.replace(tzinfo=timezone.utc)
    worker = None
    result: dict = {}

    def run_check():
        try:
            result["events"] = check()
        except Exception as e:
            st.last_error = f"check failed: {e}"
            result["events"] = []

    with Live(render(st, next_at, args.demo, False), console=console, screen=True, refresh_per_second=2) as live:
        try:
            while True:
                now = datetime.now(timezone.utc)
                if worker is None and now >= next_at:
                    result.clear()
                    worker = threading.Thread(target=run_check, daemon=True)
                    worker.start()
                if worker is not None and not worker.is_alive():
                    worker = None
                    events = result.get("events", [])
                    if any(e.get("level") in ("ACT", "ADJUST") for e in events):
                        flash_until = now + timedelta(seconds=30)
                        alert(events, console)
                    next_at = now + every
                flashing = now < flash_until and int(now.timestamp()) % 2 == 0
                live.update(render(st, None if worker else next_at, args.demo, flashing, busy=worker is not None))
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
