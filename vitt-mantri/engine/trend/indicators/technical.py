"""Vectorized technical indicators and regime classification.

All functions operate on pandas Series/DataFrames and avoid row-wise loops.
Wilder's RSI is computed via ewm(alpha=1/period) — the standard production
approximation of Wilder's recursive smoothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import numpy as np
import pandas as pd

Regime = Literal["BULLISH", "BEARISH", "NEUTRAL_MIXED", "INSUFFICIENT_DATA"]


@dataclass(frozen=True)
class IndicatorConfig:
    rsi_period: int = 14
    dma_short: int = 20
    dma_long: int = 50
    volume_spike_multiplier: float = 2.0


def compute_wilder_rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """Wilder's RSI (vectorized approximation via ewm alpha=1/period)."""
    delta = close.diff()
    up = delta.clip(lower=0.0)
    down = (-delta).clip(lower=0.0)

    avg_up = up.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    avg_down = down.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()

    rs = avg_up / avg_down.replace(0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return rsi


def compute_indicators(
    df: pd.DataFrame,
    cfg: IndicatorConfig | None = None,
) -> pd.DataFrame:
    """Compute DMA_20, DMA_50, RSI_14, crossover signals, volume-spike flag.

    Input columns required: open, high, low, close, volume.
    Returns a copy with indicator columns added; does not mutate input.
    """
    if cfg is None:
        cfg = IndicatorConfig()

    out = df.copy()
    close = out["close"].astype("float64")
    volume = out["volume"].astype("float64")

    out["dma_20"] = close.rolling(window=cfg.dma_short, min_periods=cfg.dma_short).mean()
    out["dma_50"] = close.rolling(window=cfg.dma_long, min_periods=cfg.dma_long).mean()

    out["rsi_14"] = compute_wilder_rsi(close, period=cfg.rsi_period)

    short = out["dma_20"]
    long = out["dma_50"]
    bullish = (short > long) & (short.shift(1) <= long.shift(1))
    bearish = (short < long) & (short.shift(1) >= long.shift(1))
    out["crossover_signal"] = np.where(bullish, 1, np.where(bearish, -1, 0))

    vol_avg = volume.rolling(window=cfg.dma_short, min_periods=cfg.dma_short).mean()
    out["volume_spike"] = volume > (cfg.volume_spike_multiplier * vol_avg)

    out["price_above_dma20"] = close > out["dma_20"]
    out["price_above_dma50"] = close > out["dma_50"]
    out["dma20_above_dma50"] = out["dma_20"] > out["dma_50"]

    return out


def classify_regime(df: pd.DataFrame, cfg: IndicatorConfig | None = None) -> pd.Series:
    """Classify trend regime per row.

    BULLISH: close > DMA20 > DMA50 and RSI > 50
    BEARISH: close < DMA20 < DMA50 and RSI < 50
    NEUTRAL_MIXED: otherwise (when indicators exist)
    INSUFFICIENT_DATA: not enough history for DMA50/RSI
    """
    if cfg is None:
        cfg = IndicatorConfig()

    required = {"close", "dma_20", "dma_50", "rsi_14"}
    missing = required - set(df.columns)
    if missing:
        return pd.Series(
            ["INSUFFICIENT_DATA"] * len(df), index=df.index, dtype=object
        )

    close = df["close"]
    dma20 = df["dma_20"]
    dma50 = df["dma_50"]
    rsi = df["rsi_14"]

    has_dma50 = dma50.notna()
    has_rsi = rsi.notna()

    bullish = (
        has_dma50
        & has_rsi
        & (close > dma20)
        & (dma20 > dma50)
        & (rsi > 50.0)
    )
    bearish = (
        has_dma50
        & has_rsi
        & (close < dma20)
        & (dma20 < dma50)
        & (rsi < 50.0)
    )

    regime = np.where(
        bullish,
        "BULLISH",
        np.where(bearish, "BEARISH", "NEUTRAL_MIXED"),
    )
    regime = np.where(~has_dma50 | ~has_rsi, "INSUFFICIENT_DATA", regime)
    return pd.Series(regime, index=df.index, dtype=object)


def compute_signal(df: pd.DataFrame) -> pd.Series:
    """Derive a composite actionable signal from regime + crossover + volume."""
    regime = df.get("regime", pd.Series(["INSUFFICIENT_DATA"] * len(df), index=df.index))
    crossover = df.get("crossover_signal", pd.Series(0, index=df.index))
    vol_spike = df.get("volume_spike", pd.Series(False, index=df.index))

    signal = pd.Series("HOLD", index=df.index, dtype=object)
    strong_buy = (regime == "BULLISH") & (crossover == 1) & vol_spike
    buy = (regime == "BULLISH") & ((crossover == 1) | vol_spike)
    strong_sell = (regime == "BEARISH") & (crossover == -1) & vol_spike
    sell = (regime == "BEARISH") & ((crossover == -1) | vol_spike)

    signal[strong_buy] = "STRONG_BUY"
    signal[buy] = "BUY"
    signal[strong_sell] = "STRONG_SELL"
    signal[sell] = "SELL"
    return signal
