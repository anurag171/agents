"""Core pipeline orchestration callable from Flask routes.

No SQLite. Computation only; persistence goes through Supabase via
engine.fundamental.supabase_store.save_trend_snapshot / read helpers.
"""

from __future__ import annotations

import time
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import structlog
import yaml

from engine.trend.config.settings import get_settings
from engine.trend.ingestion.adapter import fetch_all_daily
from engine.trend.indicators.technical import (
    IndicatorConfig,
    classify_regime,
    compute_indicators,
    compute_signal,
)
from engine.trend.notifications.alerts import log_run, summarize_run
from engine.trend.validation.quality import validate_ohlcv
from engine.fundamental import supabase_store

IST = ZoneInfo("Asia/Kolkata")
logger = structlog.get_logger(__name__)


def load_watchlist(path) -> list[str]:
    with open(path, "r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    tickers = list(data.get("watchlist") or [])
    seen = set()
    clean = []
    for t in tickers:
        t = t.strip().upper()
        if t and t not in seen:
            seen.add(t)
            clean.append(t)
    return clean


def _to_rows(ticker: str, df_with_indicators) -> list[dict]:
    rows = []
    for trade_date, row in df_with_indicators.iterrows():
        trade_date_val = (
            trade_date.date() if hasattr(trade_date, "date") else trade_date
        )

        def _f(v):
            try:
                f = float(v)
                return f if f == f else None
            except Exception:
                return None

        rows.append({
            "ticker": ticker,
            "trade_date": trade_date_val,
            "open": _f(row["open"]),
            "high": _f(row["high"]),
            "low": _f(row["low"]),
            "close": _f(row["close"]),
            "volume": int(row["volume"]) if row["volume"] == row["volume"] else 0,
            "adjusted_close": _f(row.get("adjusted_close")),
            "dma_20": _f(row.get("dma_20")),
            "dma_50": _f(row.get("dma_50")),
            "rsi_14": _f(row.get("rsi_14")),
            "regime": row.get("regime"),
            "signal": row.get("signal"),
        })
    return rows


def _ingest_ticker(ticker: str, raw_df, cfg: IndicatorConfig, run_id: str):
    """Fetch+validate+indicate for one ticker. Returns (rows, error|None)."""
    start = time.perf_counter()
    try:
        if raw_df is None or raw_df.empty:
            return [], f"{ticker}: empty data"

        val = validate_ohlcv(raw_df, ticker)
        if not val.passed:
            return [], f"{ticker}: quality check failed -> {'; '.join(val.reasons)}"

        ind = compute_indicators(raw_df, cfg)
        ind["regime"] = classify_regime(ind, cfg)
        ind["signal"] = compute_signal(ind)

        rows = _to_rows(ticker, ind)
        duration_ms = (time.perf_counter() - start) * 1000
        log_run(
            run_id,
            "ingest_ticker",
            ticker=ticker,
            rows_ingested=len(rows),
            duration_ms=duration_ms,
            level="INFO",
        )
        return rows, None
    except Exception as exc:
        duration_ms = (time.perf_counter() - start) * 1000
        log_run(
            run_id,
            "ingest_ticker",
            ticker=ticker,
            error=str(exc)[:200],
            duration_ms=duration_ms,
            level="ERROR",
        )
        return [], f"{ticker}: {exc}"


def ingest_all(watchlist_path: str | Path | None = None, run_id: str | None = None) -> dict[str, Any]:
    """Run the full daily EOD ingest for the watchlist.

    No SQLite. Returns computed rows so the caller can persist to Supabase.
    """
    settings = get_settings()
    if run_id is None:
        run_id = datetime.now(IST).strftime("%Y%m%d%H%M%S")
    path = Path(watchlist_path) if watchlist_path else settings.watchlist_path
    tickers = load_watchlist(path)
    cfg = IndicatorConfig(
        rsi_period=settings.rsi_period,
        dma_short=settings.dma_short,
        dma_long=settings.dma_long,
        volume_spike_multiplier=settings.volume_spike_multiplier,
    )

    all_data = fetch_all_daily(tickers)

    all_rows: list[dict] = []
    failed: list[str] = []
    rows_ingested = 0
    start_all = time.perf_counter()

    for ticker in tickers:
        rows, err = _ingest_ticker(ticker, all_data.get(ticker), cfg, run_id)
        rows_ingested += len(rows)
        if err:
            failed.append(err)
        else:
            all_rows.extend(rows)

    duration_ms = (time.perf_counter() - start_all) * 1000
    summary = summarize_run(
        run_id=run_id,
        total_tickers=len(tickers),
        success_tickers=len(tickers) - len(failed),
        failed_tickers=failed,
        rows_ingested=rows_ingested,
        rows_upserted=0,  # persistence handled by caller via Supabase
        duration_ms=duration_ms,
        webhook_url=settings.notification_webhook_url or None,
    )

    failure_fraction = (len(failed) / len(tickers)) if tickers else 0.0
    summary["circuit_breaker_tripped"] = bool(failure_fraction > settings.max_ticker_failure_fraction)
    summary["rows"] = all_rows  # expose rows for Supabase persistence
    return summary


def latest_status(watchlist_path: str | Path | None = None) -> list[dict]:
    """Latest regime + signal per ticker from Supabase."""
    settings = get_settings()
    path = Path(watchlist_path) if watchlist_path else settings.watchlist_path
    tickers = load_watchlist(path)
    results = []
    for ticker in tickers:
        rows = supabase_store.get_latest_trend(ticker)
        if not rows:
            results.append({
                "ticker": ticker,
                "trade_date": None,
                "close": None,
                "regime": None,
                "signal": None,
            })
            continue
        latest = rows[-1]
        results.append({
            "ticker": ticker,
            "trade_date": latest.get("trade_date"),
            "close": latest.get("close"),
            "regime": latest.get("regime"),
            "signal": latest.get("signal"),
        })
    return results


def regime_history(
    ticker: str,
    start_date: date | None = None,
    end_date: date | None = None,
) -> list[dict]:
    """Regime history for a single ticker from Supabase."""
    return supabase_store.get_trend_history(
        ticker,
        start_date=start_date.isoformat() if start_date else None,
        end_date=end_date.isoformat() if end_date else None,
    )
