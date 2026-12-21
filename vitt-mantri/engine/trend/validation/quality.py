"""Data-quality checks and circuit breakers.

Rejects: negative/zero prices, High < Low, extreme single-day jumps (>40%)
without an explicit split flag, and non-finite values where history permits.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import pandas as pd


class ValidationError(Exception):
    """Raised when a ticker fails data-quality circuit breakers."""


@dataclass(frozen=True)
class ValidationResult:
    passed: bool
    rejected_count: int
    reasons: list[str]


def _reject(reasons: list[str], reason: str) -> None:
    reasons.append(reason)


def validate_ohlcv(
    df: pd.DataFrame,
    ticker: str,
    max_single_day_jump_pct: float = 40.0,
    jump_lookback: int = 260,
) -> ValidationResult:
    """Validate one ticker's OHLCV DataFrame.

    Returns a ValidationResult. Does NOT raise; callers decide whether to
    treat failure as a dead-letter or skip.
    """
    reasons: list[str] = []

    if df is None or df.empty:
        return ValidationResult(False, 0, ["empty dataframe"])

    required = {"open", "high", "low", "close", "volume"}
    missing = required - set(df.columns)
    if missing:
        return ValidationResult(False, 0, [f"missing columns: {sorted(missing)}"])

    price_cols = ["open", "high", "low", "close"]
    for col in price_cols:
        bad = df[col].isna() | df[col].isin([float("inf"), float("-inf")])
        if bad.any():
            _reject(reasons, f"{col} has {int(bad.sum())} non-finite values")

    for col in price_cols:
        bad = (df[col] <= 0).fillna(False)
        if bad.any():
            _reject(reasons, f"{col} has {int(bad.sum())} zero/negative values")

    bad_hl = (df["high"] < df["low"]).fillna(False)
    if bad_hl.any():
        _reject(reasons, f"high<low on {int(bad_hl.sum())} rows")

    bad_hc = (df["high"] < df["close"]).fillna(False)
    bad_lc = (df["low"] > df["close"]).fillna(False)
    if bad_hc.any() or bad_lc.any():
        _reject(reasons, "close outside high/low range")

    bad_vol = (df["volume"] < 0).fillna(False)
    if bad_vol.any():
        _reject(reasons, f"negative volume on {int(bad_vol.sum())} rows")

    # Jump test is scoped to the recent window and uses split-adjusted prices
    # when available. Testing the full "max" history on raw close flagged every
    # name that ever split or issued a bonus (RELIANCE, TCS, LT, KOTAKBANK,
    # TATASTEEL, ONGC, BAJFINANCE) and silently dropped them from the pipeline.
    rejected = 0
    if "close" in df.columns and len(df) > 1:
        window = df.tail(int(jump_lookback) + 1)
        series = window["close"]
        if "adjusted_close" in window.columns:
            adj = window["adjusted_close"]
            if adj.notna().all() and (adj > 0).all():
                series = adj
        prev_close = series.shift(1)
        pct_change = (series / prev_close - 1.0) * 100.0
        extreme = (pct_change.abs() > max_single_day_jump_pct).fillna(False)
        rejected = int(extreme.sum())
        if rejected:
            _reject(
                reasons,
                f"{rejected} close jumps exceed {max_single_day_jump_pct}% single day",
            )

    passed = len(reasons) == 0
    return ValidationResult(passed=passed, rejected_count=rejected, reasons=reasons)


def assert_finite_indicators(df: pd.DataFrame, min_history: int = 60) -> list[str]:
    """Assert DMA/RSI finite where sufficient lookback exists. Returns reasons."""
    reasons: list[str] = []
    if len(df) < min_history:
        return reasons

    for col in ("dma_20", "dma_50", "rsi_14"):
        if col in df.columns:
            bad = df[col].isna() | df[col].isin([float("inf"), float("-inf")])
            tail_bad = bad.iloc[-min_history:]
            if tail_bad.any():
                reasons.append(f"{col} non-finite in last {min_history} rows")
    return reasons
