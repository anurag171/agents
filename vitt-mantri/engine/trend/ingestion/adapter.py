"""Market-data ingestion adapter.

Primary: yfinance. Pluggable via :class:`BaseAdapter` so an official NSE
Bhavcopy adapter can be swapped in later without touching indicators/storage.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import date
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

from engine.trend.config.settings import get_settings

IST = ZoneInfo("Asia/Kolkata")


@dataclass(frozen=True)
class OHLCVRow:
    ticker: str
    trade_date: date
    open: float
    high: float
    low: float
    close: float
    volume: int
    adjusted_close: Optional[float] = None


class BaseAdapter(ABC):
    @abstractmethod
    def fetch_daily(self, ticker: str) -> pd.DataFrame:
        """Return a DataFrame indexed by trade_date (UTC-normalized to IST date)
        with columns: open, high, low, close, volume, adjusted_close.
        Empty DataFrame if no data."""
        ...


class YFinanceAdapter(BaseAdapter):
    """yfinance-backed EOD fetcher with manual exponential backoff retries."""

    def __init__(self) -> None:
        settings = get_settings()
        self.period = settings.history_period
        self.timeout = settings.yfinance_timeout
        self.max_retries = settings.yfinance_max_retries
        self.backoff_base = settings.yfinance_backoff_base
        self.min_wait = settings.yfinance_min_wait
        self.max_wait = settings.yfinance_max_wait

    def _download(self, ticker: str) -> pd.DataFrame:
        last_exc: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            try:
                return yf.download(
                    ticker,
                    period=self.period,
                    interval="1d",
                    progress=False,
                    auto_adjust=False,
                    threads=False,
                    timeout=self.timeout,
                )
            except Exception as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    wait = min(
                        self.max_wait,
                        self.min_wait * (self.backoff_base ** attempt),
                    )
                    import time as _time
                    _time.sleep(wait)
        raise last_exc or RuntimeError("download failed without exception")

    def fetch_daily(self, ticker: str) -> pd.DataFrame:
        raw = self._download(ticker)
        if raw is None or raw.empty:
            return pd.DataFrame(
                columns=["open", "high", "low", "close", "volume", "adjusted_close"]
            )

        df = raw.copy()

        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)

        df.columns = [str(c).strip().lower() for c in df.columns]

        required = {"open", "high", "low", "close", "volume"}
        missing = required - set(df.columns)
        if missing:
            return pd.DataFrame(
                columns=["open", "high", "low", "close", "volume", "adjusted_close"]
            )

        idx = df.index
        if idx.tz is None:
            idx = idx.tz_localize("UTC")
        trade_dates = idx.tz_convert(IST).date

        out = pd.DataFrame(
            {
                "open": df["open"].astype("float64"),
                "high": df["high"].astype("float64"),
                "low": df["low"].astype("float64"),
                "close": df["close"].astype("float64"),
                "volume": df["volume"].astype("float64"),
                "adjusted_close": (
                    df["adj close"].astype("float64")
                    if "adj close" in df.columns
                    else df["close"].astype("float64")
                ),
            },
            index=pd.to_datetime(trade_dates),
        )
        out.index.name = "trade_date"
        out = out[~out.index.duplicated(keep="first")]
        out = out.sort_index()
        return out


def fetch_all_daily(tickers: Iterable[str]) -> dict[str, pd.DataFrame]:
    """Fetch EOD data for every ticker. One adapter instance reused."""
    adapter = YFinanceAdapter()
    results: dict[str, pd.DataFrame] = {}
    for ticker in tickers:
        try:
            results[ticker] = adapter.fetch_daily(ticker)
        except Exception:
            results[ticker] = pd.DataFrame(
                columns=["open", "high", "low", "close", "volume", "adjusted_close"]
            )
    return results
