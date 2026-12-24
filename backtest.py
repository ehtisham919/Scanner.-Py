
import os
import time
import argparse
import requests
import numpy as np
import pandas as pd

# ==========================================
# SETTINGS
# ==========================================

BASE = "https://www.okx.com"
INTERVAL = "15m"

STRATEGIES = [
    "SMC_Liquidity",
    "CRT_Liquidity",
    "VWAP_Reversal",
    "Opening_Range",
    "EMA_ADX_Pullback",
    "Momentum_Volume",
    "Fib_Pullback",
    "RSI_MACD_Divergence",
    "BB_KC_Squeeze",
    "Supertrend_ADX",
    "Ichimoku",
    "Donchian_Breakout"
]

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "CryptoStrategyBacktester/1.0"
})


# ==========================================
# API
# ==========================================

def api(path, params=None):
    response = SESSION.get(
        BASE + path,
        params=params,
        timeout=30
    )

    response.raise_for_status()
    result = response.json()

    if result.get("code") != "0":
        raise RuntimeError(
            f"OKX API error: {result.get('msg', 'Unknown error')}"
        )

    return result.get("data", [])


# ==========================================
# GET TOP USDT PERPETUAL SYMBOLS
# ==========================================

def get_symbols(top):

    instruments = api(
        "/api/v5/public/instruments",
        {"instType": "SWAP"}
    )

    tickers = api(
        "/api/v5/market/tickers",
        {"instType": "SWAP"}
    )

    valid_symbols = {
        x["instId"]
        for x in instruments
        if x.get("settleCcy") == "USDT"
        and x.get("state") == "live"
    }

    rows = [
        x for x in tickers
        if x["instId"] in valid_symbols
    ]

    rows.sort(
        key=lambda x: float(x.get("volCcy24h", 0) or 0),
        reverse=True
    )

    return [
        x["instId"] for x in rows[:top]
    ]


# ==========================================
# DOWNLOAD HISTORICAL 15M DATA
# ==========================================

def get_data(symbol, days):

    end = int(time.time() * 1000)
    start = end - days * 24 * 60 * 60 * 1000

    rows = []
    cursor = None

    while True:

        params = {
            "instId": symbol,
            "bar": INTERVAL,
            "limit": "100"
        }

        if cursor is not None:
            params["after"] = str(cursor)

        data = api(
            "/api/v5/market/history-candles",
            params
        )

        if not data:
            break

        rows.extend(data)

        oldest = min(int(x[0]) for x in data)

        if oldest <= start:
            break

        if cursor is not None and oldest >= cursor:
            break

        cursor = oldest

        time.sleep(0.12)

    if not rows:
        return pd.DataFrame()

    df = pd.DataFrame(
        rows,
        columns=[
            "time", "open", "high", "low", "close",
            "volume", "vol_currency", "vol_quote", "confirm"
        ]
    )

    df["time"] = pd.to_numeric(df["time"])

    df = df.drop_duplicates("time")

    df = df[
        (df["time"] >= start)
        & (df["time"] <= end)
        & (df["confirm"] == "1")
    ].copy()

    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = df[col].astype(float)

    df["time"] = pd.to_datetime(
        df["time"],
        unit="ms",
        utc=True
    )

    df = df.sort_values("time")
    df = df.set_index("time")

    return df[
        ["open", "high", "low", "close", "volume"]
    ]


# ==========================================
# INDICATORS
# ==========================================

def indicators(df):

    c = df["close"]
    h = df["high"]
    l = df["low"]
    v = df["volume"]

    # EMA
    df["ema20"] = c.ewm(span=20, adjust=False).mean()
    df["ema50"] = c.ewm(span=50, adjust=False).mean()
    df["ema200"] = c.ewm(span=200, adjust=False).mean()

    # RSI
    delta = c.diff()

    gain = delta.clip(lower=0).rolling(14).mean()
    loss = -delta.clip(upper=0).rolling(14).mean()

    rs = gain / loss.replace(0, np.nan)

    df["rsi"] = 100 - (100 / (1 + rs))

    # ATR
    tr = pd.concat(
        [
            h - l,
            (h - c.shift()).abs(),
            (l - c.shift()).abs()
        ],
        axis=1
    ).max(axis=1)

    df["atr"] = tr.rolling(14).mean()

    # ADX
    up = h.diff()
    down = -l.diff()

    plus_dm = up.where(
        (up > down) & (up > 0), 0
    )

    minus_dm = down.where(
        (down > up) & (down > 0), 0
    )

    plus_di = (
        100 * plus_dm.rolling(14).mean()
        / df["atr"]
    )

    minus_di = (
        100 * minus_dm.rolling(14).mean()
        / df["atr"]
    )

    dx = (
        100 * (plus_di - minus_di).abs()
        / (plus_di + minus_di).replace(0, np.nan)
    )

    df["adx"] = dx.rolling(14).mean()

    # Volume average
    df["vol_ma"] = v.rolling(20).mean()

    # Daily VWAP
    day_key = df.index.floor("D")

    df["vwap"] = (
        (c * v).groupby(day_key).cumsum()
        / v.groupby(day_key).cumsum()
    )

    # MACD
    fast = c.ewm(span=12, adjust=False).mean()
    slow = c.ewm(span=26, adjust=False).mean()

    macd = fast - slow

    df["macd_hist"] = (
        macd - macd.ewm(span=9, adjust=False).mean()
    )

    # Bollinger Bands
    df["bb_mid"] = c.rolling(20).mean()

    std = c.rolling(20).std()

    df["bb_upper"] = df["bb_mid"] + 2 * std
    df["bb_lower"] = df["bb_mid"] - 2 * std

    # Keltner Channel
    df["kc_upper"] = df["bb_mid"] + 1.5 * df["atr"]
    df["kc_lower"] = df["bb_mid"] - 1.5 * df["atr"]

    # Donchian
    df["don_high"] = h.shift(1).rolling(20).max()
    df["don_low"] = l.shift(1).rolling(20).min()

    # Previous completed UTC day levels
    daily = df.resample("1D").agg({
        "high": "max",
        "low": "min"
    })

    daily["prev_high"] = daily["high"].shift(1)
    daily["prev_low"] = daily["low"].shift(1)

    df["prev_day_high"] = (
        daily["prev_high"].reindex(
            df.index, method="ffill"
        )
    )

    df["prev_day_low"] = (
        daily["prev_low"].reindex(
            df.index, method="ffill"
        )
    )

    # Opening Range: first hour of UTC day
    opening_bars = df.groupby(day_key).head(4)

    opening = opening_bars.groupby(
        opening_bars.index.floor("D")
    ).agg({
        "high": "max",
        "low": "min"
    })

    df["or_high"] = [
        opening.loc[d, "high"] if d in opening.index else np.nan
        for d in day_key
    ]

    df["or_low"] = [
        opening.loc[d, "low"] if d in opening.index else np.nan
        for d in day_key
    ]

    # Completed 4H trend
    four = df.resample("4h").agg({
        "close": "last",
        "high": "max",
        "low": "min"
    }).dropna()

    four["ema"] = four["close"].ewm(
        span=50,
        adjust=False
    ).mean()

    four["trend"] = np.where(
        four["close"] > four["ema"],
        1,
        -1
    )

    four["trend"] = four["trend"].shift(1)

    df["trend4h"] = four["trend"].reindex(
        df.index,
        method="ffill"
    )

    # Ichimoku
    tenkan = (
        h.rolling(9).max()
        + l.rolling(9).min()
    ) / 2

    kijun = (
        h.rolling(26).max()
        + l.rolling(26).min()
    ) / 2

    span_a = (tenkan + kijun) / 2

    span_b = (
        h.rolling(52).max()
        + l.rolling(52).min()
    ) / 2

    df["tenkan"] = tenkan
    df["kijun"] = kijun

    df["cloud_top"] = pd.concat(
        [span_a, span_b], axis=1
    ).max(axis=1)

    df["cloud_bottom"] = pd.concat(
        [span_a, span_b], axis=1
    ).min(axis=1)

    # Previous swing levels
    df["swing_high"] = h.shift(1).rolling(10).max()
    df["swing_low"] = l.shift(1).rolling(10).min()

    return df


# ==========================================
# STRATEGY SIGNALS
# ==========================================

def make_signals(df):

    c = df["close"]
    o = df["open"]
    h = df["high"]
    l = df["low"]
    r = df["rsi"]

    trend = df["trend4h"]

    bull_sweep = (
        (l < df["swing_low"])
        & (c > df["swing_low"])
    )

    bear_sweep = (
        (h > df["swing_high"])
        & (c < df["swing_high"])
    )

    bull_bos = c > df["swing_high"]
    bear_bos = c < df["swing_low"]

    # CRT
    crt_long = (
        (l < df["prev_day_low"])
        & (c > df["prev_day_low"])
    )

    crt_short = (
        (h > df["prev_day_high"])
        & (c < df["prev_day_high"])
    )

    bull_candle = (
        (c > o) & (c > c.shift(1))
    )

    bear_candle = (
        (c < o) & (c < c.shift(1))
    )

    # Fibonacci approximation
    recent_high = h.shift(1).rolling(50).max()
    recent_low = l.shift(1).rolling(50).min()

    fib_long = (
        recent_high
        - (recent_high - recent_low) * 0.618
    )

    fib_short = (
        recent_low
        + (recent_high - recent_low) * 0.618
    )

    # Squeeze
    squeeze = (
        (df["bb_upper"] < df["kc_upper"])
        & (df["bb_lower"] > df["kc_lower"])
    )

    # Opening range signals only after first hour
    after_opening_range = (
        df.index.hour * 60 + df.index.minute >= 60
    )

    signals = {}

    # 1. SMC + Liquidity
    signals["SMC_Liquidity"] = np.select(
        [
            bull_sweep
            & bull_bos.shift(1).fillna(False)
            & (trend == 1),

            bear_sweep
            & bear_bos.shift(1).fillna(False)
            & (trend == -1)
        ],
        [1, -1],
        default=0
    )

    # 2. CRT + Liquidity
    signals["CRT_Liquidity"] = np.select(
        [
            crt_long & bull_candle,
            crt_short & bear_candle
        ],
        [1, -1],
        default=0
    )

    # 3. VWAP Reversal
    signals["VWAP_Reversal"] = np.select(
        [
            (c < df["vwap"] - df["atr"]) & (r < 30),
            (c > df["vwap"] + df["atr"]) & (r > 70)
        ],
        [1, -1],
        default=0
    )

    # 4. Opening Range Breakout
    signals["Opening_Range"] = np.select(
        [
            after_opening_range
            & (c > df["or_high"])
            & (df["volume"] > df["vol_ma"]),

            after_opening_range
            & (c < df["or_low"])
            & (df["volume"] > df["vol_ma"])
        ],
        [1, -1],
        default=0
    )

    # 5. EMA + ADX Pullback
    signals["EMA_ADX_Pullback"] = np.select(
        [
            (trend == 1)
            & (df["ema20"] > df["ema50"])
            & (l <= df["ema20"])
            & (c > df["ema20"])
            & (df["adx"] > 20),

            (trend == -1)
            & (df["ema20"] < df["ema50"])
            & (h >= df["ema20"])
            & (c < df["ema20"])
            & (df["adx"] > 20)
        ],
        [1, -1],
        default=0
    )

    # 6. Momentum + Volume
    signals["Momentum_Volume"] = np.select(
        [
            (c > df["swing_high"])
            & (df["volume"] > 1.5 * df["vol_ma"])
            & (r > 55),

            (c < df["swing_low"])
            & (df["volume"] > 1.5 * df["vol_ma"])
            & (r < 45)
        ],
        [1, -1],
        default=0
    )

    # 7. Fibonacci Pullback
    signals["Fib_Pullback"] = np.select(
        [
            (trend == 1)
            & (l <= fib_long)
            & (c > fib_long)
            & bull_candle,

            (trend == -1)
            & (h >= fib_short)
            & (c < fib_short)
            & bear_candle
        ],
        [1, -1],
        default=0
    )

    # 8. RSI + MACD Divergence approximation
    signals["RSI_MACD_Divergence"] = np.select(
        [
            (l < l.shift(1).rolling(10).min())
            & (r > r.shift(1).rolling(10).min())
            & (df["macd_hist"] > df["macd_hist"].shift(1)),

            (h > h.shift(1).rolling(10).max())
            & (r < r.shift(1).rolling(10).max())
            & (df["macd_hist"] < df["macd_hist"].shift(1))
        ],
        [1, -1],
        default=0
    )

    # 9. Bollinger + Keltner Squeeze
    signals["BB_KC_Squeeze"] = np.select(
        [
            squeeze.shift(1).fillna(False)
            & (c > df["bb_upper"])
            & (df["volume"] > df["vol_ma"]),

            squeeze.shift(1).fillna(False)
            & (c < df["bb_lower"])
            & (df["volume"] > df["vol_ma"])
        ],
        [1, -1],
        default=0
    )

    # 10. Trend following approximation
    signals["Supertrend_ADX"] = np.select(
        [
            (c > df["ema50"])
            & (df["ema20"] > df["ema50"])
            & (df["adx"] > 25),

            (c < df["ema50"])
            & (df["ema20"] < df["ema50"])
            & (df["adx"] > 25)
        ],
        [1, -1],
        default=0
    )

    # 11. Ichimoku
    signals["Ichimoku"] = np.select(
        [
            (c > df["cloud_top"])
            & (df["tenkan"] > df["kijun"])
            & (c > df["kijun"]),

            (c < df["cloud_bottom"])
            & (df["tenkan"] < df["kijun"])
            & (c < df["kijun"])
        ],
        [1, -1],
        default=0
    )

    # 12. Donchian Breakout
    signals["Donchian_Breakout"] = np.select(
        [
            (c > df["don_high"])
            & (df["volume"] > df["vol_ma"]),

            (c < df["don_low"])
            & (df["volume"] > df["vol_ma"])
        ],
        [1, -1],
        default=0
    )

    for name, values in signals.items():
        df[name] = values

    return df


# ==========================================
# BACKTEST ENGINE
# ==========================================

def run_backtest(
    df,
    symbol,
    strategy,
    risk=0.005,
    fee=0.0005,
    slippage=0.0002
):

    trades = []

    signal = df[strategy].fillna(0).to_numpy()

    opens = df["open"].to_numpy()
    highs = df["high"].to_numpy()
    lows = df["low"].to_numpy()
    closes = df["close"].to_numpy()
    atrs = df["atr"].to_numpy()

    times = df.index

    equity = 10000.0
    i = 250

    while i < len(df) - 2:

        direction = int(signal[i])

        if (
            direction == 0
            or not np.isfinite(atrs[i])
            or atrs[i] <= 0
        ):
            i += 1
            continue

        entry_i = i + 1

        entry = (
            opens[entry_i]
            * (1 + slippage * direction)
        )

        stop_distance = 1.5 * atrs[i]

        stop = entry - direction * stop_distance
        target = entry + direction * stop_distance * 2

        risk_cash = equity * risk

        quantity = risk_cash / stop_distance

        exit_price = closes[entry_i]
        exit_i = entry_i
        reason = "TIME"

        for j in range(
            entry_i,
            min(entry_i + 96, len(df))
        ):

            if direction == 1:
                hit_stop = lows[j] <= stop
                hit_target = highs[j] >= target
            else:
                hit_stop = highs[j] >= stop
                hit_target = lows[j] <= target

            # Conservative: SL first if both hit
            if hit_stop:
                exit_price = stop
                exit_i = j
                reason = "SL"
                break

            if hit_target:
                exit_price = target
                exit_i = j
                reason = "TP"
                break

            exit_price = closes[j]
            exit_i = j

        exit_price *= (
            1 - slippage * direction
        )

        gross = (
            (exit_price - entry)
            * quantity
            * direction
        )

        costs = (
            (entry + exit_price)
            * quantity
            * fee
        )

        pnl = gross - costs

        previous_equity = equity
        equity += pnl

        trades.append({
            "symbol": symbol,
            "strategy": strategy,
            "entry_time": str(times[entry_i]),
            "exit_time": str(times[exit_i]),
            "side": "LONG" if direction == 1 else "SHORT",
            "entry": entry,
            "exit": exit_price,
            "stop": stop,
            "target": target,
            "result": reason,
            "pnl_usdt": pnl,
            "return_pct": (
                pnl / max(previous_equity, 1) * 100
            )
        })

        i = exit_i + 1

    return trades


# ==========================================
# SUMMARY REPORT
# ==========================================

def create_summary(trades_df):

    summary = trades_df.groupby("strategy").agg(
        trades=("pnl_usdt", "count"),

        wins=("pnl_usdt", lambda x: (x > 0).sum()),

        losses=("pnl_usdt", lambda x: (x < 0).sum()),

        total_pnl=("pnl_usdt", "sum"),

        average_pnl=("pnl_usdt", "mean"),

        best_trade=("pnl_usdt", "max"),

        worst_trade=("pnl_usdt", "min")
    ).reset_index()

    summary["win_rate_pct"] = (
        summary["wins"] / summary["trades"] * 100
    ).round(2)

    profits = trades_df.groupby("strategy")["pnl_usdt"].apply(
        lambda x: x[x > 0].sum()
    )

    losses = trades_df.groupby("strategy")["pnl_usdt"].apply(
        lambda x: abs(x[x < 0].sum())
    )

    summary["profit_factor"] = summary["strategy"].map(
        lambda s: (
            profits[s] / losses[s]
            if losses[s] > 0
            else np.inf if profits[s] > 0 else 0
        )
    )

    summary["total_pnl"] = summary["total_pnl"].round(2)
    summary["average_pnl"] = summary["average_pnl"].round(2)
    summary["profit_factor"] = summary["profit_factor"].round(2)

    return summary.sort_values(
        "total_pnl",
        ascending=False
    )


# ==========================================
# MAIN
# ==========================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument("--days", type=int, default=180)
    parser.add_argument("--top", type=int, default=30)
    parser.add_argument("--risk", type=float, default=0.005)
    parser.add_argument("--fee", type=float, default=0.0005)
    parser.add_argument("--slippage", type=float, default=0.0002)

    args = parser.parse_args()

    if args.days < 30 or args.top < 1:
        raise ValueError("Days must be at least 30 and top at least 1.")

    os.makedirs("results", exist_ok=True)

    all_trades = []

    print("================================")
    print("12 STRATEGY BACKTEST STARTED")
    print("Exchange: OKX")
    print("Timeframe: 15 Minutes")
    print("================================")

    symbols = get_symbols(args.top)

    print("Symbols selected:", len(symbols))

    for n, symbol in enumerate(symbols, 1):

        try:

            print(
                f"\n[{n}/{len(symbols)}] Downloading {symbol}"
            )

            df = get_data(symbol, args.days)

            if len(df) < 500:
                print("Not enough historical data:", symbol)
                continue

            df = indicators(df)
            df = make_signals(df)

            for strategy in STRATEGIES:

                trades = run_backtest(
                    df,
                    symbol,
                    strategy,
                    risk=args.risk,
                    fee=args.fee,
                    slippage=args.slippage
                )

                all_trades.extend(trades)

                print(
                    strategy,
                    "trades:",
                    len(trades)
                )

        except Exception as e:

            print(
                "ERROR:",
                symbol,
                str(e)
            )

    trades_df = pd.DataFrame(all_trades)

    trades_df.to_csv(
        "results/trades.csv",
        index=False
    )

    if trades_df.empty:

        print("\nNo trades found.")

        pd.DataFrame().to_csv(
            "results/summary.csv",
            index=False
        )

        return

    summary = create_summary(trades_df)

    summary.to_csv(
        "results/summary.csv",
        index=False
    )

    print("\n================================")
    print("BACKTEST COMPLETE")
    print("================================")

    print(summary.to_string(index=False))

    print("\nResults saved:")
    print("results/trades.csv")
    print("results/summary.csv")


if __name__ == "__main__":
    main()
