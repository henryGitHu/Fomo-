"""Paper-trading strategies for the "majors" bot (Freqtrade, Kraken spot, 1h candles).

Both strategies buy only, never short, never use leverage, and use only
candles that have already closed: every indicator below looks backwards
(rolling windows, exponential averages), so the backtests can't peek at
future prices. tests/test_majors.py checks this.

  TrendRider  rides a clear uptrend: buys a breakout above the last 20 hours'
              high while the 50-hour average is above the 200-hour average,
              then trails a stop and sells when the trend breaks.
  DipBuyer    buys short, sharp dips inside an uptrend (RSI under 35 and below
              the lower Bollinger band while the 50-hour average is above the
              200-hour average) and sells on the bounce.

Pick which one the bot trades with `scanner majors-use NAME`; `scanner
majors-test` backtests both on the candles collected so far.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from pandas import DataFrame

from freqtrade.strategy import IStrategy


# ---------------------------------------------------------------- indicators
def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False, min_periods=n).mean()


def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    """Wilder's RSI."""
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    down = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    rs = up / down.replace(0, np.nan)
    out = 100 - 100 / (1 + rs)
    return out.where(down != 0, 100.0)


def atr(df: DataFrame, n: int = 14) -> pd.Series:
    prev = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - prev).abs(), (df["low"] - prev).abs()],
                   axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def add_common(df: DataFrame) -> DataFrame:
    df["ema50"] = ema(df["close"], 50)
    df["ema200"] = ema(df["close"], 200)
    df["rsi"] = rsi(df["close"], 14)
    df["atr_pct"] = atr(df, 14) / df["close"] * 100
    df["vol_mean20"] = df["volume"].rolling(20, min_periods=20).mean()
    # Highest high of the 20 candles BEFORE this one (shift(1) = no peeking at the current candle).
    df["high20"] = df["high"].rolling(20, min_periods=20).max().shift(1)
    mid = df["close"].rolling(20, min_periods=20).mean()
    sd = df["close"].rolling(20, min_periods=20).std()
    df["bb_mid"] = mid
    df["bb_low"] = mid - 2 * sd
    return df


# ---------------------------------------------------------------- strategies
class TrendRider(IStrategy):
    INTERFACE_VERSION = 3
    timeframe = "1h"
    can_short = False
    startup_candle_count = 250
    process_only_new_candles = True

    # Take profit at +25% at most; normally the trailing stop or the trend exit sells first.
    minimal_roi = {"0": 0.25}
    stoploss = -0.08
    trailing_stop = True
    trailing_stop_positive = 0.03          # once up 6%, keep a stop 3% under the best price
    trailing_stop_positive_offset = 0.06
    trailing_only_offset_is_reached = True
    use_exit_signal = True
    exit_profit_only = False

    def populate_indicators(self, df: DataFrame, metadata: dict) -> DataFrame:
        return add_common(df)

    def populate_entry_trend(self, df: DataFrame, metadata: dict) -> DataFrame:
        cond = ((df["close"] > df["ema200"]) & (df["ema50"] > df["ema200"])
                & (df["close"] > df["high20"])               # breakout
                & (df["volume"] > df["vol_mean20"])          # with above-normal volume
                & (df["rsi"] < 75)                           # not already overheated
                & (df["atr_pct"] < 4)                        # skip chaotic markets
                & (df["volume"] > 0))
        df.loc[cond, ["enter_long", "enter_tag"]] = (1, "breakout")
        return df

    def populate_exit_trend(self, df: DataFrame, metadata: dict) -> DataFrame:
        df.loc[(df["close"] < df["ema50"]) & (df["volume"] > 0), ["exit_long", "exit_tag"]] = (1, "trend_break")
        return df


class DipBuyer(IStrategy):
    INTERFACE_VERSION = 3
    timeframe = "1h"
    can_short = False
    startup_candle_count = 250
    process_only_new_candles = True

    # Small, quick wins: +6% straight away, +3% after 12h, break-even after 48h.
    minimal_roi = {"0": 0.06, "720": 0.03, "2880": 0.0}
    stoploss = -0.06
    trailing_stop = False
    use_exit_signal = True
    exit_profit_only = False

    def populate_indicators(self, df: DataFrame, metadata: dict) -> DataFrame:
        return add_common(df)

    def populate_entry_trend(self, df: DataFrame, metadata: dict) -> DataFrame:
        cond = ((df["ema50"] > df["ema200"])                 # only dips inside an uptrend
                & (df["rsi"] < 35)
                & (df["close"] < df["bb_low"])
                & (df["volume"] > 0))
        df.loc[cond, ["enter_long", "enter_tag"]] = (1, "dip")
        return df

    def populate_exit_trend(self, df: DataFrame, metadata: dict) -> DataFrame:
        cond = ((df["rsi"] > 55) | (df["close"] > df["bb_mid"])) & (df["volume"] > 0)
        df.loc[cond, ["exit_long", "exit_tag"]] = (1, "bounce")
        return df
