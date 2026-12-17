#!/usr/bin/env python3
"""
Crypto INTRADAY price-action scanner (v2).

Every run (GitHub runs it every 15 minutes) it:
  1. Picks the top 100 USDT spot coins by 24h volume (Binance first, OKX as backup).
  2. Downloads closed 15m and 1H candles (public data, no API key).
  3. Looks for setups on the last closed candle of each timeframe:
       market structure : HH/HL, LH/LL, BOS, CHoCH
       smart money      : Order Block retest, Fair Value Gap retest, Liquidity Sweep
       zones            : support / resistance, Break & Retest, candlestick patterns at zones
       trendlines       : break and bounce/rejection
       chart patterns   : Cup & Handle, Bull/Bear Flag, Symmetrical / Ascending / Descending
                          Triangle, Rising / Falling Wedge, Rectangle, Double Top/Bottom,
                          Head & Shoulders (and inverse)
  4. For every NEW setup it builds an entry plan (entry, stop loss, T1, T2, R:R) and
     checks the 4H structure as a higher-timeframe bias.
  5. Sends only the new setups to Telegram. Already-sent setups are remembered in state.json.

Telegram token / chat id come from TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.
Missing -> dry run (prints only).  Set SEND_EMPTY=true to get a message even when
there is nothing new (used for manual test runs).

This is an alert tool, not trading advice. Always confirm on the chart.
"""
import json
import os
import sys
import time
from datetime import datetime, timezone, timedelta

import requests

# ------------------------------------------------------------------ settings
TOP_N = 100
TIMEFRAMES = ["15m", "1H"]       # timeframes that produce alerts ("5m" also works, see note in README)
BIAS_TF = "4H"                   # higher timeframe used only for the bias line
CANDLE_LIMIT = 300
PIVOT_N = 3
EXCHANGES = ["binance", "okx"]   # Binance first; OKX only if Binance fails
REQUEST_PAUSE = 0.15
MAX_ALERTS_PER_RUN = 12
MIN_RR = 1.5                     # setups whose reward:risk (to T2) is lower are dropped
# REQUIRE_BIAS=True : only send setups that agree with the 4H structure (fewer, cleaner alerts).
# REQUIRE_BIAS=False: chart patterns and CHoCH (STRONG_KINDS) are sent even against the 4H bias;
#                     everything else still needs agreement. Expect many more alerts.
REQUIRE_BIAS = True
STRONG_KINDS = ("choch", "cup_handle", "bull_flag", "bear_flag", "double_top", "double_bottom",
                "head_shoulders", "inv_head_shoulders", "sym_triangle", "asc_triangle",
                "desc_triangle", "rising_wedge", "falling_wedge", "rectangle")
STATE_PATH = os.environ.get("STATE_PATH", "state.json")
STATE_KEEP_SECONDS = 3 * 86400

SKIP_BASES = {
    "USDT", "USDC", "FDUSD", "TUSD", "DAI", "USDP", "USDD", "PYUSD", "USDE",
    "USDG", "USD1", "XUSD", "BUSD", "EUR", "EURI", "AEUR", "USDS", "RLUSD",
    "WBTC", "WETH", "STETH", "WSTETH", "WBETH", "BETH", "CBBTC", "WEETH",
}


# ------------------------------------------------------------------ helpers
def fmt(p):
    return f"{p:,.2f}" if abs(p) >= 100 else f"{p:.6g}"


def get_json(url, params=None, retries=3):
    last = "unknown error"
    for i in range(retries):
        try:
            r = requests.get(url, params=params, timeout=20)
            if r.status_code == 200:
                return r.json()
            last = f"HTTP {r.status_code}"
            if r.status_code in (403, 451):
                break
            if r.status_code in (418, 429):
                time.sleep(2 * (i + 1))
        except requests.RequestException as e:
            last = str(e)
            time.sleep(1)
    raise RuntimeError(last)


# ---------------------------------------------------------------- exchanges
class OKX:
    name = "OKX"
    BASE = "https://www.okx.com"
    BAR = {"5m": "5m", "15m": "15m", "1H": "1H", "4H": "4H", "1D": "1D"}

    def top_symbols(self, n):
        d = get_json(self.BASE + "/api/v5/market/tickers", {"instType": "SPOT"})
        rows = []
        for t in d.get("data", []):
            inst = t.get("instId", "")
            if not inst.endswith("-USDT"):
                continue
            base = inst.split("-")[0]
            if base in SKIP_BASES:
                continue
            try:
                vol = float(t["volCcy24h"])
            except (KeyError, ValueError, TypeError):
                continue
            rows.append((vol, base, inst))
        rows.sort(reverse=True)
        return [(b, i) for _, b, i in rows[:n]]

    def candles(self, inst, tf):
        d = get_json(self.BASE + "/api/v5/market/candles",
                     {"instId": inst, "bar": self.BAR[tf], "limit": CANDLE_LIMIT})
        rows = [r for r in d.get("data", []) if r[8] == "1"]  # closed candles only
        rows.reverse()
        return {
            "t": [int(r[0]) for r in rows],
            "o": [float(r[1]) for r in rows],
            "h": [float(r[2]) for r in rows],
            "l": [float(r[3]) for r in rows],
            "c": [float(r[4]) for r in rows],
        }


class Binance:
    name = "Binance"
    BASE = "https://data-api.binance.vision"
    INTERVAL = {"5m": "5m", "15m": "15m", "1H": "1h", "4H": "4h", "1D": "1d"}

    def top_symbols(self, n):
        d = get_json(self.BASE + "/api/v3/ticker/24hr")
        rows = []
        for t in d:
            sym = t.get("symbol", "")
            if not sym.endswith("USDT"):
                continue
            base = sym[:-4]
            if base in SKIP_BASES:
                continue
            try:
                vol = float(t["quoteVolume"])
            except (KeyError, ValueError, TypeError):
                continue
            rows.append((vol, base, sym))
        rows.sort(reverse=True)
        return [(b, s) for _, b, s in rows[:n]]

    def candles(self, sym, tf):
        d = get_json(self.BASE + "/api/v3/klines",
                     {"symbol": sym, "interval": self.INTERVAL[tf], "limit": CANDLE_LIMIT})
        now_ms = int(time.time() * 1000)
        rows = [r for r in d if int(r[6]) < now_ms]  # drop the still-open candle
        return {
            "t": [int(r[0]) for r in rows],
            "o": [float(r[1]) for r in rows],
            "h": [float(r[2]) for r in rows],
            "l": [float(r[3]) for r in rows],
            "c": [float(r[4]) for r in rows],
        }


EXCHANGE_CLASSES = {"okx": OKX, "binance": Binance}


# ------------------------------------------------------------ basic analysis
def calc_atr(h, l, c, n=14):
    trs = [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
           for i in range(1, len(c))]
    if not trs:
        return 0.0
    w = trs[-n:]
    return sum(w) / len(w)


def find_pivots(h, l, n=PIVOT_N):
    """Confirmed swing highs / lows as lists of (index, price)."""
    highs, lows = [], []
    for i in range(n, len(h) - n):
        if h[i] > max(h[i - n:i]) and h[i] >= max(h[i + 1:i + n + 1]):
            highs.append((i, h[i]))
        if l[i] < min(l[i - n:i]) and l[i] <= min(l[i + 1:i + n + 1]):
            lows.append((i, l[i]))
    return highs, lows


def trend_state(highs, lows):
    if len(highs) >= 2 and len(lows) >= 2:
        hh = highs[-1][1] > highs[-2][1]
        hl = lows[-1][1] > lows[-2][1]
        if hh and hl:
            return "bull"
        if not hh and not hl:
            return "bear"
    return "range"


def line_val(p1, p2, x):
    (i1, a), (i2, b) = p1, p2
    return a + (b - a) / (i2 - i1) * (x - i1)


def regress_slope(vals):
    n = len(vals)
    if n < 2:
        return 0.0
    xm = (n - 1) / 2
    ym = sum(vals) / n
    num = sum((i - xm) * (v - ym) for i, v in enumerate(vals))
    den = sum((i - xm) ** 2 for i in range(n))
    return num / den


def sr_zones(highs, lows, tol):
    """Cluster swing points into support/resistance levels (>= 2 touches)."""
    prices = sorted([p for _, p in highs] + [p for _, p in lows])
    zones, cur = [], []
    for p in prices:
        if cur and p - sum(cur) / len(cur) > tol:
            zones.append(cur)
            cur = []
        cur.append(p)
    if cur:
        zones.append(cur)
    return [sum(z) / len(z) for z in zones if len(z) >= 2]


def sig(direction, kind, text, stop_ref, level=None, alt="retest", target=None):
    """A setup. level = broken level (alt='retest') or trigger price (alt='trigger')."""
    return {"dir": direction, "kind": kind, "text": text, "stop_ref": stop_ref,
            "level": level, "alt": alt, "target": target}


# ------------------------------------------------------------------ detectors
def structure_signals(c, highs, lows):
    out = []
    if not highs or not lows or len(c) < 3:
        return out
    trend = trend_state(highs, lows)
    sh, sl = highs[-1][1], lows[-1][1]
    if c[-1] > sh and c[-2] <= sh:
        if trend == "bear":
            out.append(sig("bull", "choch", f"Bullish CHoCH: close above swing high {fmt(sh)} after a downtrend (LH/LL), possible reversal", sl, level=sh))
        else:
            out.append(sig("bull", "bos", f"Bullish BOS: close above swing high {fmt(sh)}", sl, level=sh))
    if c[-1] < sl and c[-2] >= sl:
        if trend == "bull":
            out.append(sig("bear", "choch", f"Bearish CHoCH: close below swing low {fmt(sl)} after an uptrend (HH/HL), possible reversal", sh, level=sl))
        else:
            out.append(sig("bear", "bos", f"Bearish BOS: close below swing low {fmt(sl)}", sh, level=sl))
    return out


def candle_patterns(o, h, l, c):
    res = []

    def body(i): return abs(c[i] - o[i])
    def rng(i): return h[i] - l[i]
    def upper(i): return h[i] - max(o[i], c[i])
    def lower(i): return min(o[i], c[i]) - l[i]
    def bull(i): return c[i] > o[i]
    def bear(i): return c[i] < o[i]

    if bear(-2) and bull(-1) and o[-1] <= c[-2] and c[-1] >= o[-2] and body(-1) > body(-2):
        res.append(("bull", "Bullish Engulfing"))
    if bull(-2) and bear(-1) and o[-1] >= c[-2] and c[-1] <= o[-2] and body(-1) > body(-2):
        res.append(("bear", "Bearish Engulfing"))
    b = body(-1)
    if rng(-1) > 0 and b > 0:
        if lower(-1) >= 2 * b and upper(-1) <= b:
            res.append(("bull", "Hammer"))
        if upper(-1) >= 2 * b and lower(-1) <= b:
            res.append(("bear", "Shooting Star"))
    if rng(-3) > 0 and body(-3) >= 0.5 * rng(-3) and body(-2) <= 0.3 * body(-3):
        if bear(-3) and bull(-1) and c[-1] > (o[-3] + c[-3]) / 2:
            res.append(("bull", "Morning Star"))
        if bull(-3) and bear(-1) and c[-1] < (o[-3] + c[-3]) / 2:
            res.append(("bear", "Evening Star"))
    return res


def candle_at_zone_signals(o, h, l, c, zones, atr):
    out = []
    tol = 0.6 * atr
    low3, high3 = min(l[-3:]), max(h[-3:])
    for direction, name in candle_patterns(o, h, l, c):
        if direction == "bull":
            z = next((z for z in zones if abs(low3 - z) <= tol), None)
            if z is not None:
                above = [x for x in zones if x > c[-1] + atr]
                out.append(sig("bull", "candle_" + name, f"{name} near support {fmt(z)}", low3,
                               level=h[-1], alt="trigger", target=min(above) if above else None))
        else:
            z = next((z for z in zones if abs(high3 - z) <= tol), None)
            if z is not None:
                below = [x for x in zones if x < c[-1] - atr]
                out.append(sig("bear", "candle_" + name, f"{name} near resistance {fmt(z)}", high3,
                               level=l[-1], alt="trigger", target=max(below) if below else None))
    return out


def trendline_signals(o, h, l, c, highs, lows, atr):
    out = []
    n = len(c)
    tol = 0.3 * atr
    if len(lows) >= 2:
        p1, p2 = lows[-2], lows[-1]
        if p2[1] > p1[1] and p2[0] - p1[0] >= 5 and p2[0] >= n - 60:
            if all(c[k] >= line_val(p1, p2, k) - tol for k in range(p2[0] + 1, n - 1)):
                v, vp = line_val(p1, p2, n - 1), line_val(p1, p2, n - 2)
                if c[-1] < v and c[-2] >= vp:
                    out.append(sig("bear", "tl_break", f"Ascending trendline broken (close below) {fmt(v)}", max(h[-5:]), level=v))
                elif l[-1] <= v + tol and c[-1] > v and c[-1] > o[-1]:
                    out.append(sig("bull", "tl_bounce", f"Bounce from ascending trendline {fmt(v)}", min(l[-3:]), level=h[-1], alt="trigger"))
    if len(highs) >= 2:
        p1, p2 = highs[-2], highs[-1]
        if p2[1] < p1[1] and p2[0] - p1[0] >= 5 and p2[0] >= n - 60:
            if all(c[k] <= line_val(p1, p2, k) + tol for k in range(p2[0] + 1, n - 1)):
                v, vp = line_val(p1, p2, n - 1), line_val(p1, p2, n - 2)
                if c[-1] > v and c[-2] <= vp:
                    out.append(sig("bull", "tl_break", f"Descending trendline breakout (close above) {fmt(v)}", min(l[-5:]), level=v))
                elif h[-1] >= v - tol and c[-1] < v and c[-1] < o[-1]:
                    out.append(sig("bear", "tl_reject", f"Rejection from descending trendline {fmt(v)}", max(h[-3:]), level=l[-1], alt="trigger"))
    return out


CONSOL_NAMES = {
    "sym_triangle": "Symmetrical Triangle", "asc_triangle": "Ascending Triangle",
    "desc_triangle": "Descending Triangle", "rising_wedge": "Rising Wedge",
    "falling_wedge": "Falling Wedge", "rectangle": "Rectangle (Range)",
}


def consolidation_signal(c, highs, lows, atr):
    """Triangles, wedges and rectangles from the last 2-3 swing points."""
    n = len(c)
    rh = [p for p in highs if p[0] >= n - 90][-3:]
    rl = [p for p in lows if p[0] >= n - 90][-3:]
    if len(rh) < 2 or len(rl) < 2 or len(rh) + len(rl) < 4:
        return None
    span_u, span_l = rh[-1][0] - rh[0][0], rl[-1][0] - rl[0][0]
    if span_u < 6 or span_l < 6:
        return None
    U, Lw = (rh[0], rh[-1]), (rl[0], rl[-1])
    su = (rh[-1][1] - rh[0][1]) / span_u
    sl = (rl[-1][1] - rl[0][1]) / span_l
    start = max(rh[0][0], rl[0][0])
    w_start = line_val(*U, start) - line_val(*Lw, start)
    w_end = line_val(*U, n - 1) - line_val(*Lw, n - 1)
    if w_start <= 0 or w_end <= 0:
        return None
    flat_u = abs(su) * span_u <= 0.6 * atr
    flat_l = abs(sl) * span_l <= 0.6 * atr
    converging = w_end <= 0.7 * w_start
    kind = None
    if flat_u and flat_l and w_start >= 2 * atr:
        kind = "rectangle"
    elif converging:
        if su < 0 < sl:
            kind = "sym_triangle"
        elif flat_u and sl > 0:
            kind = "asc_triangle"
        elif flat_l and su < 0:
            kind = "desc_triangle"
        elif su > 0 and sl > 0:
            kind = "rising_wedge"
        elif su < 0 and sl < 0:
            kind = "falling_wedge"
    if not kind:
        return None
    tol = 0.3 * atr
    for k in range(start, n - 1):
        if not (line_val(*Lw, k) - tol <= c[k] <= line_val(*U, k) + tol):
            return None
    up_now, up_prev = line_val(*U, n - 1), line_val(*U, n - 2)
    lo_now, lo_prev = line_val(*Lw, n - 1), line_val(*Lw, n - 2)
    name = CONSOL_NAMES[kind]
    if c[-1] > up_now and c[-2] <= up_prev:
        return sig("bull", kind, f"{name} breakout: close above {fmt(up_now)}", rl[-1][1],
                   level=up_now, target=up_now + w_start)
    if c[-1] < lo_now and c[-2] >= lo_prev:
        return sig("bear", kind, f"{name} breakdown: close below {fmt(lo_now)}", rh[-1][1],
                   level=lo_now, target=lo_now - w_start)
    return None


def flag_signal(h, l, c, atr):
    n = len(c)
    e = n - 1
    for L in range(5, 16):
        s = e - L
        if s - 5 < 0:
            break
        cons_h, cons_l = max(h[s:e]), min(l[s:e])
        slope = regress_slope(c[s:e])
        for J in range(5, 16):
            a = s - J
            if a < 0:
                break
            seg_h, seg_l = h[a:s], l[a:s]
            hi, lo = max(seg_h), min(seg_l)
            hi_i, lo_i = a + seg_h.index(hi), a + seg_l.index(lo)
            imp = hi - lo
            if imp < 3 * atr:
                continue
            if (lo_i < hi_i and hi_i >= s - 3 and cons_h <= hi + 0.5 * atr
                    and cons_l >= hi - 0.5 * imp and slope <= 0.05 * atr and c[-1] > cons_h):
                return sig("bull", "bull_flag", f"Bull Flag breakout: close above {fmt(cons_h)}", cons_l,
                           level=cons_h, target=cons_h + imp)
            if (hi_i < lo_i and lo_i >= s - 3 and cons_l >= lo - 0.5 * atr
                    and cons_h <= lo + 0.5 * imp and slope >= -0.05 * atr and c[-1] < cons_l):
                return sig("bear", "bear_flag", f"Bear Flag breakdown: close below {fmt(cons_l)}", cons_h,
                           level=cons_l, target=cons_l - imp)
    return None


def cup_handle_signal(h, l, c):
    n = len(c)
    W = min(110, n - 1)
    base = n - 1 - W
    zone_end = base + int(W * 0.4)
    if zone_end <= base:
        return None
    left_idx = max(range(base, zone_end), key=lambda i: h[i])
    left_high = h[left_idx]
    lo_from, lo_to = left_idx + 10, n - 1 - 8
    if lo_from >= lo_to:
        return None
    bottom_idx = min(range(lo_from, lo_to), key=lambda i: l[i])
    bottom_low = l[bottom_idx]
    depth = (left_high - bottom_low) / left_high
    if not 0.12 <= depth <= 0.5:
        return None
    r_from = bottom_idx + 8
    if r_from >= n - 1:
        return None
    right_idx = max(range(r_from, n - 1), key=lambda i: h[i])
    rim = h[right_idx]
    if abs(rim - left_high) / left_high > 0.05:
        return None
    handle_len = n - 2 - right_idx
    if not 3 <= handle_len <= 20:
        return None
    handle_low = min(l[right_idx + 1:n - 1])
    if handle_low < rim - 0.5 * (rim - bottom_low):
        return None
    cup_closes = sorted(c[left_idx:right_idx + 1])
    if cup_closes[len(cup_closes) // 2] > bottom_low + 0.4 * (rim - bottom_low):
        return None
    if c[-1] > rim and c[-2] <= rim:
        return sig("bull", "cup_handle", f"Cup & Handle breakout: close above rim {fmt(rim)}", handle_low,
                   level=rim, target=rim + (rim - bottom_low))
    return None


def double_signals(c, l, h, highs, lows, atr):
    n = len(c)
    out = []
    tol = 0.8 * atr
    if len(highs) >= 2:
        (i1, p1), (i2, p2) = highs[-2], highs[-1]
        if i2 >= n - 80 and 8 <= i2 - i1 <= 70 and abs(p1 - p2) <= tol:
            neck = min(l[i1:i2 + 1])
            top = max(p1, p2)
            if (min(p1, p2) - neck >= 1.5 * atr and c[-1] < neck and c[-2] >= neck
                    and all(c[k] >= neck - 0.3 * atr for k in range(i2 + 1, n - 1))):
                out.append(sig("bear", "double_top", f"Double Top: close below neckline {fmt(neck)}", top,
                               level=neck, target=neck - (top - neck)))
    if len(lows) >= 2:
        (i1, p1), (i2, p2) = lows[-2], lows[-1]
        if i2 >= n - 80 and 8 <= i2 - i1 <= 70 and abs(p1 - p2) <= tol:
            neck = max(h[i1:i2 + 1])
            bot = min(p1, p2)
            if (neck - max(p1, p2) >= 1.5 * atr and c[-1] > neck and c[-2] <= neck
                    and all(c[k] <= neck + 0.3 * atr for k in range(i2 + 1, n - 1))):
                out.append(sig("bull", "double_bottom", f"Double Bottom: close above neckline {fmt(neck)}", bot,
                               level=neck, target=neck + (neck - bot)))
    return out


def head_shoulders_signals(h, l, c, highs, lows, atr):
    n = len(c)
    out = []
    tol = 0.3 * atr
    if len(highs) >= 3:
        (a, pa), (b, pb), (d, pd) = highs[-3:]
        if d >= n - 120 and pb > pa and pb > pd:
            t1 = min(range(a, b + 1), key=lambda i: l[i])
            t2 = min(range(b, d + 1), key=lambda i: l[i])
            q1, q2 = (t1, l[t1]), (t2, l[t2])
            if t2 > t1:
                prom = pb - (q1[1] + q2[1]) / 2
                if (prom >= 2 * atr and abs(pa - pd) <= 0.3 * prom
                        and pb - max(pa, pd) >= 0.2 * prom):
                    v, vp = line_val(q1, q2, n - 1), line_val(q1, q2, n - 2)
                    if (c[-1] < v and c[-2] >= vp
                            and all(c[k] >= line_val(q1, q2, k) - tol for k in range(d + 1, n - 1))):
                        head_h = pb - line_val(q1, q2, b)
                        out.append(sig("bear", "head_shoulders", f"Head & Shoulders: close below neckline {fmt(v)}", pd,
                                       level=v, target=v - head_h))
    if len(lows) >= 3:
        (a, pa), (b, pb), (d, pd) = lows[-3:]
        if d >= n - 120 and pb < pa and pb < pd:
            t1 = max(range(a, b + 1), key=lambda i: h[i])
            t2 = max(range(b, d + 1), key=lambda i: h[i])
            q1, q2 = (t1, h[t1]), (t2, h[t2])
            if t2 > t1:
                prom = (q1[1] + q2[1]) / 2 - pb
                if (prom >= 2 * atr and abs(pa - pd) <= 0.3 * prom
                        and min(pa, pd) - pb >= 0.2 * prom):
                    v, vp = line_val(q1, q2, n - 1), line_val(q1, q2, n - 2)
                    if (c[-1] > v and c[-2] <= vp
                            and all(c[k] <= line_val(q1, q2, k) + tol for k in range(d + 1, n - 1))):
                        head_h = line_val(q1, q2, b) - pb
                        out.append(sig("bull", "inv_head_shoulders", f"Inverse Head & Shoulders: close above neckline {fmt(v)}", pd,
                                       level=v, target=v + head_h))
    return out


def sweep_signals(o, h, l, c, highs, lows, atr):
    """Liquidity sweep: wick takes out a recent swing point, candle closes back inside."""
    n = len(c)
    out = []
    rng = h[-1] - l[-1]
    if rng < 0.6 * atr:
        return out
    hits = [p for i, p in highs if i >= n - 40 and h[-1] > p and c[-1] < p]
    if hits and h[-1] - max(o[-1], c[-1]) >= 0.4 * rng:
        p = max(hits)
        out.append(sig("bear", "sweep_high", f"Liquidity Sweep: stops above {fmt(p)} taken, closed back below", h[-1],
                       level=l[-1], alt="trigger"))
    hits = [p for i, p in lows if i >= n - 40 and l[-1] < p and c[-1] > p]
    if hits and min(o[-1], c[-1]) - l[-1] >= 0.4 * rng:
        p = min(hits)
        out.append(sig("bull", "sweep_low", f"Liquidity Sweep: stops below {fmt(p)} taken, closed back above", l[-1],
                       level=h[-1], alt="trigger"))
    return out


def fvg_signals(o, h, l, c, atr):
    """First retest of an unfilled Fair Value Gap."""
    n = len(c)
    out = []
    got_bull = got_bear = False
    for k in range(n - 3, max(n - 60, 2), -1):
        if not got_bull and l[k] > h[k - 2] and l[k] - h[k - 2] >= 0.4 * atr:
            z_lo, z_hi = h[k - 2], l[k]
            if (all(l[j] > z_hi for j in range(k + 1, n - 1)) and l[-1] <= z_hi
                    and c[-1] > z_lo and c[-1] > o[-1]):
                out.append(sig("bull", "fvg", f"FVG retest: first return to bullish gap zone {fmt(z_lo)}-{fmt(z_hi)}", z_lo,
                               level=h[-1], alt="trigger"))
                got_bull = True
        if not got_bear and h[k] < l[k - 2] and l[k - 2] - h[k] >= 0.4 * atr:
            z_lo, z_hi = h[k], l[k - 2]
            if (all(h[j] < z_lo for j in range(k + 1, n - 1)) and h[-1] >= z_lo
                    and c[-1] < z_hi and c[-1] < o[-1]):
                out.append(sig("bear", "fvg", f"FVG retest: first return to bearish gap zone {fmt(z_lo)}-{fmt(z_hi)}", z_hi,
                               level=l[-1], alt="trigger"))
                got_bear = True
    return out


def ob_signals(o, h, l, c, atr):
    """Order Block: last opposite candle before a strong displacement, first retest."""
    n = len(c)
    out = []
    got_bull = got_bear = False
    for k in range(n - 6, max(n - 70, 1), -1):
        if not got_bull and c[k] < o[k] and max(c[k + 1:k + 4]) > h[k] + 1.2 * atr:
            if (all(l[j] > h[k] for j in range(k + 4, n - 1)) and l[-1] <= h[k]
                    and c[-1] > l[k] and c[-1] > o[-1]):
                out.append(sig("bull", "ob", f"Order Block retest: bullish OB zone {fmt(l[k])}-{fmt(h[k])}", l[k],
                               level=h[-1], alt="trigger"))
                got_bull = True
        if not got_bear and c[k] > o[k] and min(c[k + 1:k + 4]) < l[k] - 1.2 * atr:
            if (all(h[j] < l[k] for j in range(k + 4, n - 1)) and h[-1] >= l[k]
                    and c[-1] < h[k] and c[-1] < o[-1]):
                out.append(sig("bear", "ob", f"Order Block retest: bearish OB zone {fmt(l[k])}-{fmt(h[k])}", h[k],
                               level=l[-1], alt="trigger"))
                got_bear = True
    return out


def break_retest_signals(o, h, l, c, zones, atr):
    n = len(c)
    out = []
    tol = 0.4 * atr
    for z in zones:
        for j in range(n - 2, max(n - 16, 1), -1):
            if c[j - 1] <= z < c[j]:
                if (j <= n - 3 and all(c[k] >= z - tol for k in range(j, n - 1))
                        and l[-1] <= z + tol and c[-1] > z and c[-1] > o[-1]
                        and max(c[j:n - 1]) - z >= 0.8 * atr):
                    out.append(sig("bull", "break_retest", f"Break & Retest: resistance {fmt(z)} broken, now support, retested",
                                   min(l[-3:]), level=h[-1], alt="trigger"))
                break
            if c[j - 1] >= z > c[j]:
                if (j <= n - 3 and all(c[k] <= z + tol for k in range(j, n - 1))
                        and h[-1] >= z - tol and c[-1] < z and c[-1] < o[-1]
                        and z - min(c[j:n - 1]) >= 0.8 * atr):
                    out.append(sig("bear", "break_retest", f"Break & Retest: support {fmt(z)} broken, now resistance, retested",
                                   max(h[-3:]), level=l[-1], alt="trigger"))
                break
    return out


def analyze(data):
    o, h, l, c = data["o"], data["h"], data["l"], data["c"]
    atr = calc_atr(h, l, c)
    if atr <= 0 or len(c) < 80:
        return [], atr
    highs, lows = find_pivots(h, l)
    zones = sr_zones(highs[-20:], lows[-20:], 0.5 * atr)
    sigs = []
    sigs += structure_signals(c, highs, lows)
    sigs += candle_at_zone_signals(o, h, l, c, zones, atr)
    sigs += trendline_signals(o, h, l, c, highs, lows, atr)
    sigs += break_retest_signals(o, h, l, c, zones, atr)
    sigs += sweep_signals(o, h, l, c, highs, lows, atr)
    sigs += fvg_signals(o, h, l, c, atr)
    sigs += ob_signals(o, h, l, c, atr)
    sigs += double_signals(c, l, h, highs, lows, atr)
    sigs += head_shoulders_signals(h, l, c, highs, lows, atr)
    for s in (consolidation_signal(c, highs, lows, atr),
              flag_signal(h, l, c, atr),
              cup_handle_signal(h, l, c)):
        if s:
            sigs.append(s)
    return sigs, atr


# --------------------------------------------------------------- entry plan
def make_plan(s, close, atr):
    sgn = 1 if s["dir"] == "bull" else -1
    stop = s["stop_ref"] - sgn * 0.2 * atr
    trig = s["level"] if s["alt"] == "trigger" and s["level"] is not None else None
    e0 = trig if trig is not None else close
    if (e0 - stop) * sgn < 0.6 * atr:
        stop = e0 - sgn * 0.6 * atr
    risk = (e0 - stop) * sgn

    m = s.get("target")
    if m is not None and (m - e0) * sgn > 0:
        t2, t2_label = m, "Pattern target"
        t1 = e0 + sgn * min(1.5 * risk, 0.6 * abs(m - e0))
    else:
        t1, t2, t2_label = e0 + sgn * 1.5 * risk, e0 + sgn * 3 * risk, "3R"

    side = "above" if sgn > 0 else "below"
    entries = []
    if trig is not None:
        entries.append((f"Trigger (on break {side})", trig))
    else:
        entries.append(("Market (at close)", close))
        lvl = s.get("level")
        if lvl is not None and (close - lvl) * sgn > 0.1 * atr and (lvl - stop) * sgn >= 0.3 * atr:
            entries.append(("On retest", lvl))
    entries = [(lbl, p, (t2 - p) * sgn / ((p - stop) * sgn)) for lbl, p in entries]

    notes = []
    if entries[0][2] < 1.5:
        notes.append("⚠️ Low reward:risk (below 1.5), trade may not form")
    if risk > 4 * atr:
        notes.append("⚠️ Stop is far, keep position size small")
    return {"stop": stop, "entries": entries, "t1": t1, "t2": t2, "t2_label": t2_label, "notes": notes}


BIAS_LABEL = {"bull": "Bullish", "bear": "Bearish", "range": "Range"}

URDU_NOTE = {
    "choch": "مارکیٹ کا ٹرینڈ بدلنے کا پہلا اشارہ: پچھلے ٹرینڈ کا آخری سوئنگ ٹوٹ گیا ہے۔ ری ٹیسٹ کا انتظار کرنا بہتر ہے۔",
    "bos": "ٹرینڈ جاری رہنے کا اشارہ: قیمت نے پچھلا سوئنگ ہائی یا لو توڑ دیا ہے۔",
    "tl_break": "ٹرینڈ لائن ٹوٹ گئی ہے، یعنی پچھلا ٹرینڈ کمزور ہو رہا ہے۔",
    "tl_bounce": "قیمت ٹرینڈ لائن کو چھو کر واپس مڑی ہے، یعنی لائن ابھی کام کر رہی ہے۔",
    "tl_reject": "قیمت ٹرینڈ لائن کو چھو کر واپس مڑی ہے، یعنی لائن ابھی کام کر رہی ہے۔",
    "break_retest": "ٹوٹا ہوا لیول واپس آ کر ٹیسٹ ہوا اور ٹک گیا۔ یہ مضبوط انٹری سیٹ اپ سمجھا جاتا ہے۔",
    "sweep_high": "قیمت نے سوئنگ کے پار اسٹاپس اڑائے اور واپس اندر آ گئی۔ یہ جھوٹا بریک آؤٹ ہو سکتا ہے۔",
    "sweep_low": "قیمت نے سوئنگ کے پار اسٹاپس اڑائے اور واپس اندر آ گئی۔ یہ جھوٹا بریک آؤٹ ہو سکتا ہے۔",
    "fvg": "تیز موو میں جو گیپ بنا تھا، قیمت پہلی بار اس زون میں واپس آئی ہے۔ یہاں سے ردعمل کی امید ہوتی ہے۔",
    "ob": "جس آخری مخالف کینڈل سے تیز موو شروع ہوا تھا، قیمت پہلی بار اس کے زون میں واپس آئی ہے۔",
    "double_top": "پلٹاؤ کا پیٹرن مکمل ہوا: نیک لائن نیچے ٹوٹ گئی، نیچے کی طرف موو کا امکان ہے۔",
    "head_shoulders": "پلٹاؤ کا پیٹرن مکمل ہوا: نیک لائن نیچے ٹوٹ گئی، نیچے کی طرف موو کا امکان ہے۔",
    "double_bottom": "پلٹاؤ کا پیٹرن مکمل ہوا: نیک لائن اوپر ٹوٹ گئی، اوپر کی طرف موو کا امکان ہے۔",
    "inv_head_shoulders": "پلٹاؤ کا پیٹرن مکمل ہوا: نیک لائن اوپر ٹوٹ گئی، اوپر کی طرف موو کا امکان ہے۔",
}
URDU_PATTERN = "پیٹرن کی لائن توڑ کر کلوز ہوئی ہے۔ ہدف پیٹرن کی اونچائی یا چوڑائی سے ناپا گیا ہے۔"
URDU_CANDLE = "کینڈل پیٹرن سپورٹ یا ریزسٹنس کے قریب بنا ہے، جو پلٹاؤ کا اشارہ دے سکتا ہے۔ انٹری تب جب اگلی کینڈل ٹرگر کو توڑے۔"


def urdu_note(kind):
    if kind.startswith("candle_"):
        return URDU_CANDLE
    if kind in URDU_NOTE:
        return URDU_NOTE[kind]
    if kind in STRONG_KINDS:
        return URDU_PATTERN
    return ""


def format_alert(base, tf, s, price, plan, bias):
    icon = "🟢" if s["dir"] == "bull" else "🔴"
    lines = [f"{icon} {base} | {tf} | Price {fmt(price)}", f"Signal: {s['text']}"]
    if bias:
        mark = "✅ aligned" if bias == s["dir"] else ("⚠️ against" if bias != "range" else "↔️")
        lines.append(f"{BIAS_TF} bias: {BIAS_LABEL[bias]} {mark}")
    for lbl, p, rr in plan["entries"]:
        lines.append(f"Entry - {lbl}: {fmt(p)} (R:R 1:{rr:.1f})")
    lines.append(f"Stop Loss: {fmt(plan['stop'])}")
    lines.append(f"T1: {fmt(plan['t1'])} | T2: {fmt(plan['t2'])} ({plan['t2_label']})")
    lines += plan["notes"]
    note = urdu_note(s["kind"])
    if note:
        lines.append("وضاحت: " + note)
    return "\n".join(lines)


# ----------------------------------------------------------------- telegram
def send_telegram(token, chat_id, text):
    r = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data={"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"},
        timeout=20,
    )
    if r.status_code != 200:
        raise RuntimeError(f"Telegram error {r.status_code}: {r.text[:200]}")


def chunk_blocks(blocks, limit=3800):
    msgs, cur = [], ""
    for b in blocks:
        if cur and len(cur) + len(b) + 2 > limit:
            msgs.append(cur)
            cur = ""
        cur += b + "\n\n"
    if cur.strip():
        msgs.append(cur)
    return msgs


def deliver(blocks, token, chat_id):
    for msg in chunk_blocks(blocks):
        if token and chat_id:
            send_telegram(token, chat_id, msg)
        else:
            print(msg)
            print("-" * 40)


# -------------------------------------------------------------------- state
def load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path, state):
    cutoff = time.time() - STATE_KEEP_SECONDS
    state = {k: v for k, v in state.items() if v >= cutoff}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f)


# --------------------------------------------------------------------- main
def get_bias(exch, inst, cache):
    if inst not in cache:
        try:
            d = exch.candles(inst, BIAS_TF)
            hh, ll = find_pivots(d["h"], d["l"])
            cache[inst] = trend_state(hh, ll)
        except Exception:  # noqa: BLE001
            cache[inst] = None
    return cache[inst]


def main():
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    send_empty = os.environ.get("SEND_EMPTY", "").lower() == "true"
    if not (token and chat_id):
        print("Telegram settings missing: dry run, printing only.\n")

    exch, coins, errors = None, None, []
    for key in EXCHANGES:
        try:
            cand = EXCHANGE_CLASSES[key]()
            coins = cand.top_symbols(TOP_N)
            if coins:
                exch = cand
                break
        except Exception as e:  # noqa: BLE001
            errors.append(f"{key}: {e}")
    if not exch:
        msg = "❌ اسکین نہیں ہو سکا: کسی ایکسچینج سے ڈیٹا نہیں ملا۔\n" + "\n".join(errors)
        deliver([msg], token, chat_id)
        print(msg, file=sys.stderr)
        sys.exit(1)

    state = load_state(STATE_PATH)
    now_ts = time.time()
    new_items = []   # (base, inst, tf, signal, last_close, atr)
    failed = 0
    for base, inst in coins:
        for tf in TIMEFRAMES:
            try:
                data = exch.candles(inst, tf)
            except Exception:  # noqa: BLE001
                failed += 1
                continue
            time.sleep(REQUEST_PAUSE)
            if len(data["c"]) < 80:
                continue
            try:
                sigs, atr = analyze(data)
            except Exception as e:  # noqa: BLE001
                print(f"analysis error {base} {tf}: {e}", file=sys.stderr)
                continue
            t_last = data["t"][-1]
            for s in sigs:
                key = f"{base}|{tf}|{s['kind']}|{s['dir']}|{t_last}"
                if key in state:
                    continue
                state[key] = now_ts
                new_items.append((base, inst, tf, s, data["c"][-1], atr))

    bias_cache = {}
    alerts = []
    for base, inst, tf, s, price, atr in new_items:
        plan = make_plan(s, price, atr)
        if plan["entries"][0][2] < MIN_RR:
            continue
        bias = get_bias(exch, inst, bias_cache)
        aligned = bias == s["dir"]
        if not aligned and (REQUIRE_BIAS or s["kind"] not in STRONG_KINDS):
            continue
        plan["notes"] = [n for n in plan["notes"] if "reward:risk" not in n]
        strong = 1 if s["kind"] in STRONG_KINDS else 0
        alerts.append((strong, plan["entries"][0][2], base, tf, s, price, plan, bias))
    alerts.sort(key=lambda a: (-a[0], -a[1]))   # chart patterns first, then best reward:risk

    now = datetime.now(timezone(timedelta(hours=4)))
    if not alerts:
        if send_empty:
            deliver([f"✅ اسکین مکمل ({now:%H:%M} دبئی، {exch.name}): کوئی نیا سیٹ اپ نہیں۔"], token, chat_id)
        else:
            print("No new setups.")
        save_state(STATE_PATH, state)
        return

    shown = alerts[:MAX_ALERTS_PER_RUN]
    header = (f"📊 Intraday Scan - {now:%d %b, %H:%M} (Dubai)\n"
              f"Exchange: {exch.name} | New setups: {len(alerts)} | Timeframes: {', '.join(TIMEFRAMES)}")
    blocks = [header]
    for _, _, base, tf, s, price, plan, bias in shown:
        blocks.append(format_alert(base, tf, s, price, plan, bias))
    if len(alerts) > len(shown):
        blocks.append(f"... and {len(alerts) - len(shown)} more setups (not shown due to limit)")
    if failed:
        blocks.append(f"Note: {failed} data requests failed.")
    blocks.append("⚠️ یہ خودکار الرٹ ہے، ٹریڈ کا مشورہ نہیں۔ انٹری سے پہلے چارٹ پر خود تصدیق کریں، اسٹاپ لاس ضرور لگائیں، اور ایک ٹریڈ میں اکاؤنٹ کا 1% سے زیادہ رسک نہ لیں۔")
    deliver(blocks, token, chat_id)
    save_state(STATE_PATH, state)   # only after a successful send


if __name__ == "__main__":
    main()
