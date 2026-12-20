"""
Money Tide · Rotation
Early-stage rotation scanner for crypto sectors.

Classifies each sector basket (and each coin) into a stage:
  1 ACCUMULATING   price flat, OBV rising, funding not crowded
  2 BREAKING OUT   outperforming BTC, breadth expanding, still uncrowded
  3 VIRAL          vertical move, crowded (funding/OI high), breadth saturated
  4 DISTRIBUTING   near highs but OBV no longer confirms, breadth narrowing
  5 RESET          after a run: sharp pullback, breadth collapsing, open interest falling
  0 COOLING        most coins below their 50-day average, losing to BTC
  - NEUTRAL        none of the above

All thresholds are judgement-set and untested.

Data (free, no keys):
  CoinGecko   daily price / volume / market cap history per coin (rate-limited, cached)
  Binance     perpetual funding rates (one call) and open interest history (cached)
  DefiLlama   stablecoin supply per chain
"""

from __future__ import annotations

import json
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import median

import requests

BROWSER = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "application/json,*/*",
}

SECTORS = {
    "l1":     ("Layer 1s", ["solana", "avalanche-2", "sui", "aptos", "near", "the-open-network", "cardano", "sei-network"]),
    "l2":     ("Layer 2s & infra", ["arbitrum", "optimism", "mantle", "polygon-ecosystem-token", "starknet", "chainlink"]),
    "defi":   ("DeFi", ["uniswap", "aave", "curve-dao-token", "lido-dao", "pendle", "ethena", "jupiter-exchange-solana", "hyperliquid", "injective-protocol"]),
    "ai":     ("AI", ["bittensor", "near", "fetch-ai", "render-token", "virtual-protocol", "akash-network"]),
    "rwa":    ("Real-world assets", ["ondo-finance", "chainlink", "centrifuge", "pendle"]),
    "meme":   ("Memecoins", ["dogecoin", "shiba-inu", "pepe", "bonk", "dogwifcoin", "floki"]),
    "pay":    ("Payments & privacy", ["ripple", "stellar", "litecoin", "bitcoin-cash", "tron", "zcash", "dash", "monero"]),
}
REFERENCE = ["bitcoin", "ethereum"]
ALL_COINS = sorted({c for _, cs in SECTORS.values() for c in cs} | set(REFERENCE))


def custom_ids(cache: dict) -> list:
    return [c["id"] for c in cache.get("custom", []) if c.get("id")]


def sectors_for(cache: dict) -> dict:
    sec = dict(SECTORS)
    mine = custom_ids(cache)
    if mine:
        sec["mine"] = ("Your coins", mine)
    return sec


def coins_for(cache: dict) -> list:
    return sorted(set(ALL_COINS) | set(custom_ids(cache)))


def resolve(query: str) -> dict | None:
    """Ticker or name -> CoinGecko coin (best-ranked exact symbol match)."""
    q = query.strip()
    if not q:
        return None
    r = requests.get("https://api.coingecko.com/api/v3/search", params={"query": q}, headers=BROWSER, timeout=20)
    r.raise_for_status()
    coins = r.json().get("coins", [])
    exact = [c for c in coins if c.get("symbol", "").lower() == q.lower() or c.get("id") == q.lower()]
    pool = exact or coins
    if not pool:
        return None
    pool.sort(key=lambda c: c.get("market_cap_rank") or 10**9)
    c = pool[0]
    return {"query": q, "id": c["id"], "symbol": c.get("symbol", "").upper(), "name": c.get("name", c["id"]),
            "rank": c.get("market_cap_rank")}
CHAINS = ["Ethereum", "Solana", "Base", "Arbitrum", "BSC", "Tron", "Sui", "Aptos", "Avalanche", "TON"]

HIST_TTL = timedelta(hours=12)       # refresh each coin's daily history twice a day
HIST_PER_RUN = 6                     # CoinGecko free tier allows only a few calls a minute
OI_TTL = timedelta(hours=6)
OI_PER_RUN = 12
CHAIN_TTL = timedelta(hours=3)

STAGES = {
    1: ("Accumulating", "Price flat while volume flows in. Early, not yet noticed."),
    2: ("Breaking out", "Beating BTC with breadth expanding, and still uncrowded."),
    3: ("Viral", "Vertical and crowded. Late for new entries."),
    4: ("Distributing", "Near highs but volume no longer confirms. Smart money exiting."),
    5: ("Reset", "Big run, now pulling back hard with leverage unwinding. Next setups form here."),
    0: ("Cooling", "Most coins below their 50-day average and losing to BTC."),
    -1: ("Neutral", "No clear stage."),
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------
# Data collection
# --------------------------------------------------------------------------


class Collector:
    def __init__(self, home: Path):
        self.path = home / "rotation_cache.json"
        self.cache = {"hist": {}, "symbols": {}, "funding": {}, "funding_t": None,
                      "oi": {}, "chains": {}, "errors": [], "last_run": None}
        try:
            self.cache.update(json.loads(self.path.read_text()))
        except Exception:
            pass

    def save(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.cache))
            tmp.replace(self.path)
        except Exception:
            pass

    def _stale(self, t, ttl):
        return not t or _now() - datetime.fromisoformat(t) > ttl

    def run(self) -> None:
        errors = []
        # 1. symbols + current snapshot (one call, at most every 20 minutes)
        if self._stale(self.cache.get("markets_t"), timedelta(minutes=20)) or not self.cache["symbols"]:
          try:
            r = requests.get("https://api.coingecko.com/api/v3/coins/markets",
                             params={"vs_currency": "usd", "ids": ",".join(coins_for(self.cache)), "per_page": 250,
                                     "price_change_percentage": "7d,30d"}, headers=BROWSER, timeout=25)
            r.raise_for_status()
            for c in r.json():
                self.cache["symbols"][c["id"]] = {"symbol": c["symbol"].upper(), "name": c["name"],
                                                  "price": c.get("current_price"), "mcap": c.get("market_cap"),
                                                  "ch7": c.get("price_change_percentage_7d_in_currency"),
                                                  "ch30": c.get("price_change_percentage_30d_in_currency")}
            self.cache["markets_t"] = _now().isoformat()
            time.sleep(12)
          except Exception as e:
            errors.append(f"CoinGecko markets: {type(e).__name__}")

        # 2. daily history, oldest first, a few per run
        due = sorted(coins_for(self.cache), key=lambda c: (self.cache["hist"].get(c) or {}).get("t") or "")
        n = 0
        for cid in due:
            if n >= HIST_PER_RUN:
                break
            h = self.cache["hist"].get(cid)
            if h and not self._stale(h.get("t"), HIST_TTL):
                continue
            n += 1
            try:
                r = requests.get(f"https://api.coingecko.com/api/v3/coins/{cid}/market_chart",
                                 params={"vs_currency": "usd", "days": 120, "interval": "daily"},
                                 headers=BROWSER, timeout=25)
                if r.status_code == 429:
                    self.cache["throttled"] = True
                    time.sleep(45)
                    continue
                r.raise_for_status()
                j = r.json()
                self.cache["hist"][cid] = {"t": _now().isoformat(), "prices": j.get("prices", []),
                                           "vols": j.get("total_volumes", []), "mcaps": j.get("market_caps", [])}
            except Exception as e:
                errors.append(f"history {cid}: {type(e).__name__}")
            time.sleep(12)

        # 3. funding rates, all perps in one call
        if self._stale(self.cache.get("funding_t"), timedelta(minutes=25)):
            try:
                r = requests.get("https://fapi.binance.com/fapi/v1/premiumIndex", headers=BROWSER, timeout=20)
                r.raise_for_status()
                self.cache["funding"] = {x["symbol"]: float(x.get("lastFundingRate") or 0) for x in r.json()}
                self.cache["funding_t"] = _now().isoformat()
            except Exception as e:
                errors.append(f"Binance funding: {type(e).__name__}")

        # 4. open interest history (7d change), a few per run
        n = 0
        for cid in coins_for(self.cache):
            sym = self.perp(cid)
            if not sym:
                continue
            o = self.cache["oi"].get(sym)
            if o and not self._stale(o.get("t"), OI_TTL):
                continue
            if n >= OI_PER_RUN:
                break
            n += 1
            try:
                r = requests.get("https://fapi.binance.com/futures/data/openInterestHist",
                                 params={"symbol": sym, "period": "1d", "limit": 15}, headers=BROWSER, timeout=15)
                r.raise_for_status()
                vals = [float(x["sumOpenInterestValue"]) for x in r.json()]
                self.cache["oi"][sym] = {"t": _now().isoformat(), "vals": vals}
            except Exception as e:
                errors.append(f"Binance OI {sym}: {type(e).__name__}")
            time.sleep(0.3)

        # 5. stablecoins per chain
        for ch in CHAINS:
            c = self.cache["chains"].get(ch)
            if c and not self._stale(c.get("t"), CHAIN_TTL):
                continue
            try:
                r = requests.get(f"https://stablecoins.llama.fi/stablecoincharts/{ch}", headers=BROWSER, timeout=20)
                r.raise_for_status()
                pts = []
                for p in r.json()[-60:]:
                    v = (p.get("totalCirculatingUSD") or p.get("totalCirculating") or {}).get("peggedUSD")
                    if v is not None:
                        pts.append([int(p["date"]), float(v)])
                self.cache["chains"][ch] = {"t": _now().isoformat(), "series": pts}
            except Exception as e:
                errors.append(f"DefiLlama {ch}: {type(e).__name__}")
            time.sleep(0.3)

        if n == 0 or all(self.cache["hist"].get(c) for c in coins_for(self.cache)):
            self.cache["throttled"] = False
        self.cache["errors"] = errors[:12]
        self.cache["last_run"] = _now().isoformat()
        self.save()

    def perp(self, cid: str) -> str | None:
        s = (self.cache["symbols"].get(cid) or {}).get("symbol")
        if not s:
            return None
        f = self.cache.get("funding") or {}
        for cand in (f"{s}USDT", f"1000{s}USDT", f"1000000{s}USDT"):
            if cand in f:
                return cand
        return None


# --------------------------------------------------------------------------
# Analysis
# --------------------------------------------------------------------------


def _daily(h: dict) -> dict:
    """date -> (close, volume, mcap); last point per day wins."""
    out = {}
    vols = {int(t): v for t, v in h.get("vols", [])}
    mcs = {int(t): v for t, v in h.get("mcaps", [])}
    for t, p in h.get("prices", []):
        d = datetime.fromtimestamp(int(t) / 1000, tz=timezone.utc).date()
        out[d] = (float(p), float(vols.get(int(t), 0) or 0), float(mcs.get(int(t), 0) or 0))
    return out


def _sma(xs, n):
    return sum(xs[-n:]) / n if len(xs) >= n else None


def coin_metrics(series: dict, btc: dict, funding: float | None, oi: list | None) -> dict | None:
    days = sorted(d for d in series if d in btc)
    if len(days) < 55:
        return None
    c = [series[d][0] for d in days]
    v = [series[d][1] for d in days]
    b = [btc[d][0] for d in days]
    if min(c[-31:]) <= 0:
        return None
    obv = [0.0]
    for i in range(1, len(c)):
        s = 1 if c[i] > c[i - 1] else -1 if c[i] < c[i - 1] else 0
        obv.append(obv[-1] + s * v[i])
    avgv = sum(v[-30:]) / 30 or 1
    obv14 = (obv[-1] - obv[-15]) / (avgv * 14)
    obv14_prev = (obv[-8] - obv[-22]) / (avgv * 14)
    ma20, ma50 = _sma(c, 20), _sma(c, 50)
    ma20_7 = sum(c[-27:-7]) / 20
    ret14 = c[-1] / c[-15] - 1
    ret30 = c[-1] / c[-31] - 1
    ret7 = c[-1] / c[-8] - 1
    rel14 = (c[-1] / c[-15]) / (b[-1] / b[-15]) - 1
    rel30 = (c[-1] / c[-31]) / (b[-1] / b[-31]) - 1
    hi30 = max(c[-30:])
    # size of the most recent run: peak in the last 45 days vs the low in the 45 days before that peak
    pk = max(range(len(c) - 45, len(c)), key=lambda i: c[i])
    base = min(c[max(0, pk - 45):pk + 1])
    run45 = c[pk] / base - 1 if base > 0 else 0
    from_peak45 = c[-1] / c[pk] - 1
    oi7 = None
    if oi and len(oi) >= 8 and oi[-8] > 0:
        oi7 = oi[-1] / oi[-8] - 1
    return {
        "ret7": ret7, "ret14": ret14, "ret30": ret30, "rel14": rel14, "rel30": rel30,
        "obv14": obv14, "obv14_prev": obv14_prev,
        "above20": c[-1] > ma20, "above50": c[-1] > ma50, "above20_7": c[-8] > ma20_7,
        "near_high": c[-1] >= 0.9 * hi30, "from_high": c[-1] / hi30 - 1,
        "run45": run45, "from_peak45": from_peak45,
        "funding": None if funding is None else funding * 100,   # % per 8h
        "oi7": oi7,
        "closes": [round(x, 8) for x in c[-60:]],
        "rel_series": [round((c[i] / c[-60]) / (b[i] / b[-60]), 5) for i in range(len(c) - 60, len(c))],
    }


def classify(m: dict, prev: int | None = None) -> tuple[int, list[str], int]:
    """Return (stage, reasons, checks_met). m has basket- or coin-level fields."""
    f = m.get("funding")
    oi7 = m.get("oi7")
    b20, b20t, b50 = m.get("breadth20"), m.get("breadth20_trend"), m.get("breadth50")
    div = m.get("div_share")
    hot = (f is not None and f >= 0.03) or (oi7 is not None and oi7 >= 0.30) or (b20 is not None and b20 >= 0.85)
    calm = f is None or f <= 0.01

    # 3 viral
    big = m["ret14"] >= 0.40 or m["ret30"] >= 0.80
    if big and hot:
        r = [f"Up {m['ret14']:.0%} in 14 days" if m["ret14"] >= .4 else f"Up {m['ret30']:.0%} in 30 days"]
        if f is not None and f >= 0.03: r.append(f"Funding {f:.3f}% per 8h: crowded longs")
        if oi7 is not None and oi7 >= 0.30: r.append(f"Open interest +{oi7:.0%} in 7 days")
        if b20 is not None and b20 >= 0.85: r.append(f"{b20:.0%} of coins above 20-day average")
        return 3, r, len(r)

    sector = b20 is not None
    run = max(m.get("run45", 0), m["ret30"])
    had_run = prev == 3 or run >= (0.20 if sector else 0.30)
    obv_down = m["obv14"] < -0.05 and m["obv14"] < m.get("obv14_prev", 0)
    off_peak = m.get("from_peak45", m.get("from_high", 0))
    ret7 = m.get("ret7", 0)

    # 4 distributing: after a run, volume has turned against price (OBV negative and falling)
    if had_run:
        obv_div = (div is not None and div >= 0.4) or (div is None and m.get("near_high") and m["obv14"] < 0)
        rolling = obv_down and -0.40 <= off_peak <= -0.05 and (m.get("above50", True) or off_peak > -0.20) \
            and (b20 is None or b20 <= 0.5)
        narrowing = b20t is not None and b20t <= -0.15 and (m.get("near_high_share") or 0) >= 0.3 and m["obv14"] < 0
        if obv_div or rolling or narrowing:
            r = [f"Ran {run:+.0%} into a peak in the last 45 days"]
            if obv_div: r.append("Price near highs but OBV falling")
            if rolling: r.append(f"OBV turned negative ({m.get('obv14_prev', 0):+.2f} → {m['obv14']:+.2f}), {off_peak:+.0%} from peak")
            if narrowing: r.append("Breadth narrowing")
            if m["rel14"] < -0.05: r.append(f"Losing to BTC ({m['rel14']:+.0%} in 14 days)")
            return 4, r, len(r)

    # 5 reset: after a run, a sharp pullback with leverage or breadth unwinding, but OBV still positive (healthy)
    dropping = ret7 <= (-0.05 if sector else -0.07)
    unwinding = (oi7 is not None and oi7 <= -0.10) or (b20t is not None and b20t <= -0.40) \
        or (not sector and not m.get("above20") and m.get("above20_7"))
    if run >= (0.10 if sector else 0.15) and dropping and unwinding and m["obv14"] >= 0:
        r = [f"Ran {run:+.0%} recently, {ret7:+.0%} this week"]
        if b20t is not None and b20t <= -0.40: r.append(f"Breadth collapsed ({b20t:+.0%} in a week)")
        if oi7 is not None and oi7 <= -0.10: r.append(f"Open interest {oi7:+.0%} in 7 days: leverage flushing")
        if not sector and not m.get("above20") and m.get("above20_7"): r.append("Lost its 20-day average this week")
        r.append("OBV still positive: pullback, not distribution")
        return 5, r, len(r)

    # 2 breaking out
    checks = [
        (m["rel14"] >= 0.05, f"Beating BTC by {m['rel14']:+.0%} in 14 days"),
        (0.08 <= m["ret14"] < 0.40, f"Up {m['ret14']:.0%} in 14 days, not vertical yet"),
        (b20 is None or (b20 >= 0.5 and (b20t or 0) >= 0), "Breadth expanding" if b20 is not None else "Above 20-day average"),
        (f is None or f < 0.03, "Funding not crowded" if f is not None else "No perp data"),
        (m["obv14"] > 0, "OBV confirming"),
        (m.get("ret7", 0) >= -0.03 and m["obv14"] >= 0.7 * max(m.get("obv14_prev", 0), 0),
         "Momentum holding this week" if m.get("ret7", 0) >= -0.03 and m["obv14"] >= 0.7 * max(m.get("obv14_prev", 0), 0)
         else ("Fading: " + (f"{m.get('ret7', 0):+.0%} this week" if m.get("ret7", 0) < -0.03 else "OBV slowing"))),
    ]
    if b20 is None:
        checks[2] = (bool(m.get("above20")), "Above 20-day average")
    met = [t for ok, t in checks if ok]
    if len(met) == len(checks):
        return 2, met, len(met)

    # 1 accumulating
    checks1 = [
        (-0.08 <= m["ret14"] <= 0.10, f"Price flat ({m['ret14']:+.0%} in 14 days)"),
        (m["obv14"] >= 0.15, "OBV rising while price flat"),
        (m["obv14"] > m.get("obv14_prev", 0), "OBV accelerating"),
        (calm, "Funding neutral or negative" if f is not None else "No perp data"),
        (b20t is None or b20t >= 0, "Breadth stable or improving"),
    ]
    met1 = [t for ok, t in checks1 if ok]
    # core = flat price, OBV rising, funding calm; plus either OBV accelerating or breadth holding
    core = checks1[0][0] and checks1[1][0] and checks1[3][0]
    if core and (checks1[2][0] or (b20t is not None and b20t >= 0)) or (core and b20t is None):
        return 1, met1, len(met1)

    # 0 cooling
    if (b50 is not None and b50 <= 0.3 and m["rel14"] < 0) or (b50 is None and not m.get("above50") and m["rel14"] < -0.05):
        return 0, ["Mostly below 50-day average", f"Losing to BTC ({m['rel14']:+.0%} in 14 days)"], 2

    # closest candidate, for "watch" info
    best = max(((len(met), 2, met), (len(met1), 1, met1)), key=lambda x: x[0])
    total = len(checks) if best[1] == 2 else len(checks1)
    fails = [t for ok, t in (checks if best[1] == 2 else checks1) if not ok]
    return -1, [f"Closest: {STAGES[best[1]][0].lower()} ({best[0]} of {total} checks)"] + best[2][:2] + (["Missing: " + fails[0]] if fails else []), best[0]


def analyse(cache: dict, stb_chart: list | None, prev_stages: dict) -> dict:
    hist = cache.get("hist", {})
    if "bitcoin" not in hist:
        return {"ready": False, "loaded": len(hist), "total": len(coins_for(cache)), "custom": cache.get("custom", []), "errors": cache.get("errors", []), "throttled": cache.get("throttled")}
    btc = _daily(hist["bitcoin"])
    coins = {}
    syms = cache.get("symbols", {})
    col = Collector.__new__(Collector)
    col.cache = cache
    SEC = sectors_for(cache)
    ALL = coins_for(cache)
    for cid in ALL:
        if cid == "bitcoin" or cid not in hist:
            continue
        sym = col.perp(cid)
        f = cache.get("funding", {}).get(sym) if sym else None
        oi = (cache.get("oi", {}).get(sym) or {}).get("vals") if sym else None
        m = coin_metrics(_daily(hist[cid]), btc, f, oi)
        if not m:
            continue
        m["id"] = cid
        m["symbol"] = (syms.get(cid) or {}).get("symbol", cid[:5].upper())
        m["name"] = (syms.get(cid) or {}).get("name", cid)
        m["sectors"] = [k for k, (_, cs) in SEC.items() if cid in cs]
        m["mine"] = cid in custom_ids(cache)
        st, why, met = classify(m)
        m.update(stage=st, why=why, met=met)
        coins[cid] = m

    # sectors
    sectors = []
    for key, (label, ids) in SEC.items():
        ms = [coins[c] for c in ids if c in coins]
        if len(ms) < (1 if key == "mine" else 3):
            sectors.append({"key": key, "name": label, "ready": False, "n": len(ms), "of": len(ids)})
            continue
        fund = [x["funding"] for x in ms if x["funding"] is not None]
        ois = [x["oi7"] for x in ms if x["oi7"] is not None]
        bm = {
            "ret7": median(x["ret7"] for x in ms), "ret14": median(x["ret14"] for x in ms),
            "ret30": median(x["ret30"] for x in ms), "rel14": median(x["rel14"] for x in ms),
            "rel30": median(x["rel30"] for x in ms),
            "obv14": median(x["obv14"] for x in ms), "obv14_prev": median(x["obv14_prev"] for x in ms),
            "run45": median(x["run45"] for x in ms), "from_peak45": median(x["from_peak45"] for x in ms),
            "breadth20": sum(x["above20"] for x in ms) / len(ms),
            "breadth20_7": sum(x["above20_7"] for x in ms) / len(ms),
            "breadth50": sum(x["above50"] for x in ms) / len(ms),
            "near_high_share": sum(x["near_high"] for x in ms) / len(ms),
            "div_share": sum(1 for x in ms if x["near_high"] and x["obv14"] < 0) / len(ms),
            "funding": median(fund) if fund else None, "oi7": median(ois) if ois else None,
        }
        bm["breadth20_trend"] = bm["breadth20"] - bm["breadth20_7"]
        prev = (prev_stages.get(key) or {}).get("stage")
        st, why, met = classify(bm, prev)
        leaders = sorted(ms, key=lambda x: (x["obv14"] > 0, x["rel14"]), reverse=True)[:3]
        # sector relative-strength line (equal-weight, vs BTC)
        n = min(len(x["rel_series"]) for x in ms)
        rel_line = [round(median(x["rel_series"][-n + i] for x in ms), 4) for i in range(n)]
        sectors.append({"key": key, "name": label, "ready": True, "n": len(ms), "of": len(ids), **bm,
                        "stage": st, "why": why, "met": met,
                        "leaders": [{"symbol": x["symbol"], "rel14": x["rel14"], "obv14": x["obv14"]} for x in leaders],
                        "biggest": [x["symbol"] for x in sorted(ms, key=lambda x: -((syms.get(x["id"]) or {}).get("mcap") or 0))[:3]],
                        "members": [x["symbol"] for x in ms], "rel_line": rel_line})

    # global rotation gauges
    alts = [m for c, m in coins.items() if c != "ethereum" and c in ALL_COINS]
    g = {}
    if alts:
        g["breadth20"] = sum(x["above20"] for x in alts) / len(alts)
        g["breadth20_7"] = sum(x["above20_7"] for x in alts) / len(alts)
        g["breadth50"] = sum(x["above50"] for x in alts) / len(alts)
        g["alt_rel14"] = median(x["rel14"] for x in alts)
        fund = [x["funding"] for x in alts if x["funding"] is not None]
        g["funding"] = median(fund) if fund else None
    if "ethereum" in coins:
        g["ethbtc14"] = coins["ethereum"]["rel14"]
        g["ethbtc30"] = coins["ethereum"]["rel30"]
    # dominance proxy: BTC share of the tracked basket's market cap
    dailies = {cid: _daily(hist[cid]) for cid in ALL_COINS if cid != "bitcoin" and cid in hist}  # fixed set, so the proxy is stable
    dom = []
    for d in sorted(btc)[-60:]:
        tot, ok = btc[d][2], 0
        for dd in dailies.values():
            if d in dd and dd[d][2]:
                tot += dd[d][2]; ok += 1
        if ok >= 10 and tot:
            dom.append([d.isoformat(), round(btc[d][2] / tot * 100, 2)])
    if len(dom) >= 31:
        cur = dom[-1][1]
        g["dom_proxy"] = cur
        g["dom_ch7"] = cur - dom[-8][1]
        g["dom_ch30"] = cur - dom[-31][1]
        g["dom_max30"] = max(x[1] for x in dom[-30:])
        g["dom_rolling_over"] = g["dom_ch7"] <= -0.5 and cur < g["dom_max30"] - 1
        g["dom_series"] = dom
    # stablecoin acceleration (from main dashboard series)
    if stb_chart and len(stb_chart) >= 29:
        v = [x[1] for x in stb_chart]
        ch7 = v[-1] / v[-8] - 1
        ch28 = v[-1] / v[-29] - 1
        g["stb_ch7"], g["stb_ch28"] = ch7, ch28
        g["stb_accel"] = ch7 > 0.003 and ch7 > (ch28 / 4) * 1.5

    # overall phase
    phase, phase_why = "Mixed", []
    if g.get("breadth50") is not None:
        b20, b20t = g["breadth20"], g["breadth20"] - g["breadth20_7"]
        if g.get("dom_rolling_over") and g["alt_rel14"] > 0 and b20 >= 0.5:
            phase = "Rotation underway"
        elif (g.get("dom_ch7", 0) < 0 or (g.get("ethbtc14") or 0) > 0.03) and b20t > 0.1:
            phase = "Rotation starting"
        elif g["breadth50"] <= 0.3 and g["alt_rel14"] < 0:
            phase = "Risk-off for alts"
        elif g["alt_rel14"] < -0.03:
            phase = "BTC season"
        if g.get("dom_rolling_over"): phase_why.append("BTC dominance rolling over")
        elif g.get("dom_ch7") is not None: phase_why.append(f"Dominance {g['dom_ch7']:+.1f} pt in 7 days")
        if g.get("ethbtc14") is not None: phase_why.append(f"ETH/BTC {g['ethbtc14']:+.1%} in 14 days")
        phase_why.append(f"{b20:.0%} of alts above 20-day avg ({b20t:+.0%} vs a week ago)")
        if g.get("stb_accel"): phase_why.append("Stablecoin growth accelerating")
    g["phase"], g["phase_why"] = phase, phase_why

    # chain flows
    chains = []
    for ch, c in (cache.get("chains") or {}).items():
        s = c.get("series") or []
        if len(s) >= 29 and s[-8][1] and s[-29][1]:
            chains.append({"chain": ch, "now": s[-1][1], "ch7": s[-1][1] / s[-8][1] - 1, "ch28": s[-1][1] / s[-29][1] - 1})
    chains.sort(key=lambda x: -x["ch7"])

    coin_list = sorted(coins.values(), key=lambda x: (x["stage"] in (1, 2), x["rel14"]), reverse=True)
    for x in coin_list:
        x.pop("closes", None)
        x.pop("rel_series", None)
    return {"ready": True, "loaded": sum(1 for c in ALL if c in hist), "total": len(ALL), "custom": cache.get("custom", []), "errors": cache.get("errors", []), "throttled": cache.get("throttled"),
            "last_run": cache.get("last_run"), "global": g, "sectors": sectors, "coins": coin_list, "chains": chains,
            "stage_names": {str(k): v for k, v in STAGES.items()}}


# --------------------------------------------------------------------------
# Alerts
# --------------------------------------------------------------------------

def stage_events(result: dict, prev_stages: dict, regime: str | None) -> tuple[list, dict]:
    """Compare sector stages with the previous run; return (events, new_stage_map)."""
    now = _now().isoformat()
    events, new = [], dict(prev_stages)
    first_run = not prev_stages
    for s in result.get("sectors", []):
        if not s.get("ready"):
            continue
        key, st = s["key"], s["stage"]
        if key == "mine":
            continue   # your coins get per-coin alerts below
        old = (prev_stages.get(key) or {}).get("stage")
        if old == st:
            continue
        new[key] = {"stage": st, "since": now}
        if first_run or old is None:
            continue
        leaders = ", ".join(x["symbol"] for x in s["leaders"][:2])
        risk_off = regime == "off"
        nm = s["name"]
        if st == 1:
            ev = ("ADJUST", f"WATCH {nm.upper()}",
                  [f"Add {nm} to your watchlist, leaders: {leaders}",
                   "Check daily OBV and ICT levels on the leaders",
                   "No position yet, or a quarter-size starter if your own setup confirms"])
        elif st == 2:
            ev = ("ADJUST", f"EARLY ROTATION: {nm.upper()}",
                  (["Regime is risk-off: paper-trade only, no real position"] if risk_off else
                   [f"Starter position: a quarter to half of normal size in {leaders}",
                    "Stop below the breakout level on the daily chart",
                    "Add the rest only if it holds a week and breadth keeps rising"]))
        elif st == 3:
            ev = ("ADJUST", f"VIRAL: {nm.upper()}, NO NEW ENTRIES",
                  ["Don't open new positions in this sector", "Trail stops on what you hold",
                   "Take partial profits into strength"])
        elif st == 5:
            ev = ("ADJUST", f"RESET: {nm.upper()}",
                  ["Don't buy the first dip blindly",
                   "Wait for OBV to stop falling and a higher low on the daily chart",
                   "Keep it on the watchlist: the next accumulating setups form here"])
        elif st == 4:
            ev = ("ADJUST", f"DISTRIBUTION: {nm.upper()}",
                  ["Take profits on remaining positions", "Exit the weakest coins first",
                   "Volume no longer confirms price"])
        else:
            continue
        lvl, head, acts = ev
        events.append({"time": now, "kind": "rotation", "level": lvl, "key": key,
                       "title": f"{nm}: {STAGES.get(old, ('?',))[0]} → {STAGES[st][0]}",
                       "headline": head, "actions": acts, "why": "; ".join(s["why"][:3])})

    # your own coins: alert per coin
    COIN_ACT = {
        1: ("WATCH {s}: ACCUMULATING", ["OBV rising while price is flat on {s}", "Check your daily OBV and ICT levels", "No position yet, or a quarter-size starter if your setup confirms"]),
        2: ("{s}: BREAKING OUT EARLY", ["Starter position: a quarter to half of normal size", "Stop below the breakout level on the daily chart", "Add only if it holds a week with OBV confirming"]),
        3: ("{s}: VIRAL, NO NEW ENTRIES", ["Don't add here", "Trail stops", "Take partial profits into strength"]),
        4: ("{s}: DISTRIBUTING", ["Take profits", "Volume no longer confirms price"]),
        5: ("{s}: RESET", ["Don't buy the first dip blindly", "Wait for OBV to stop falling and a higher low", "Keep on watchlist"]),
    }
    for c in result.get("coins", []):
        if not c.get("mine"):
            continue
        key, st = f"coin:{c['id']}", c["stage"]
        old = (prev_stages.get(key) or {}).get("stage")
        if old == st:
            continue
        new[key] = {"stage": st, "since": now}
        if old is None or st not in COIN_ACT:
            continue
        head, acts = COIN_ACT[st]
        if st == 2 and regime == "off":
            acts = ["Regime is risk-off: paper-trade only, no real position"]
        events.append({"time": now, "kind": "rotation", "level": "ADJUST", "key": key,
                       "title": f"{c['symbol']}: {STAGES.get(old, ('?',))[0]} → {STAGES[st][0]}",
                       "headline": head.format(s=c["symbol"]), "actions": [a.format(s=c["symbol"]) for a in acts],
                       "why": "; ".join(c["why"][:3])})
    return events, new
