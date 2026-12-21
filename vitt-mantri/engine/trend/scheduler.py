"""Scheduled trend ingestion job — Supabase only.

Mirrors listing_scheduler.py pattern:
  - Requires Supabase configuration (no SQLite fallback)
  - Ensures schema (creates trend_snapshots table)
  - Runs trend ingestion (fetch -> validate -> DMA/RSI -> regime)
  - Saves results to Supabase trend_snapshots table

Modes:
  --run-now        Run one ingestion immediately and exit.  (for Vercel Cron)
  --on-demand      Run immediately, then keep looping at 18:30 IST daily.
  (default)        Long-running loop at 18:30 IST every day (after NSE close).

Usage:
    python -m engine.trend.scheduler --run-now
    python -m engine.trend.scheduler --on-demand
    python -m engine.trend.scheduler --watchlist ./watchlist.yaml

Environment (required):
    SUPABASE_DB_PASSWORD or SUPABASE_URL + SUPABASE_SERVICE_KEY
    WATCHLIST_PATH         path to watchlist YAML (default ./watchlist.yaml)
    MAX_TICKER_FAILURE_FRACTION   circuit-breaker threshold (default 0.20)
    NOTIFICATION_WEBHOOK_URL      optional webhook for run summary
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[2] / ".env")

from engine.fundamental import supabase_store  # noqa: E402
from engine.trend.config.settings import get_settings  # noqa: E402
from engine.trend.pipeline import ingest_all  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")

# Run after NSE close (15:30 IST) so the day's candle is fully printed.
SCHEDULE_TIME_IST = (18, 30)  # hour, minute


def _log(message: str) -> None:
    stamp = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    print(f"[{stamp}] {message}", flush=True)


def next_scheduled_run(now: datetime | None = None) -> datetime:
    """Return the next aware-IST datetime at 18:30 today or tomorrow."""
    now_ist = (now or datetime.now(IST)).astimezone(IST)
    for day_offset in (0, 1):
        day = (now_ist + timedelta(days=day_offset)).date()
        candidate = datetime(
            day.year, day.month, day.day,
            SCHEDULE_TIME_IST[0], SCHEDULE_TIME_IST[1], tzinfo=IST,
        )
        if candidate > now_ist:
            return candidate
    return (now_ist + timedelta(days=1)).replace(
        hour=SCHEDULE_TIME_IST[0],
        minute=SCHEDULE_TIME_IST[1],
        second=0,
        microsecond=0,
        tzinfo=IST,
    )


def _run_ingestion(watchlist_path: str | None) -> dict:
    """Run one trend ingestion and persist to Supabase.

    Requires Supabase to be configured. Exits non-zero if not.
    """
    settings = get_settings()
    wl = watchlist_path or str(settings.watchlist_path)

    if not supabase_store.is_configured():
        raise RuntimeError(
            "Supabase is not configured. Set SUPABASE_DB_PASSWORD or "
            "SUPABASE_URL + SUPABASE_SERVICE_KEY in .env before running."
        )

    if supabase_store.has_db_config():
        try:
            result = supabase_store.ensure_schema()
            _log(
                "Supabase schema ready: "
                + ", ".join(result.get("tables") or [])
            )
        except Exception as exc:
            _log(f"WARNING: could not ensure Supabase schema: {exc}")
            _log("Ingestion will still run; rows will not be persisted to Supabase.")

    _log(f"Starting trend ingestion for watchlist: {wl}")
    summary = ingest_all(watchlist_path=wl)

    _log(
        f"Ingestion done | tickers={summary.get('total_tickers')} | "
        f"success={summary.get('success_tickers')} | "
        f"failed={summary.get('failed_count')} | "
        f"circuit_breaker={'TRIPPED' if summary.get('circuit_breaker_tripped') else 'OK'}"
    )

    # Persist to Supabase trend_snapshots
    rows = summary.get("rows") or []
    supabase_saved = None
    if rows:
        try:
            supabase_saved = supabase_store.save_trend_snapshot(rows)
            _log(
                f"Saved {supabase_saved['row_count']} trend rows to Supabase "
                f"({supabase_saved['snapshot_date']})"
            )
        except Exception as exc:
            _log(f"WARNING: Supabase save failed: {exc}")
            _log("Rows computed but not persisted. Check Supabase connectivity.")
    else:
        _log("No rows to save to Supabase.")

    summary["supabase_saved"] = supabase_saved
    if summary.get("failed_tickers"):
        _log("Failed tickers: " + ", ".join(summary["failed_tickers"]))
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Run trend ingestion on a schedule (default 18:30 IST daily). Supabase only."
    )
    ap.add_argument(
        "--watchlist",
        default=None,
        help="Path to watchlist YAML (defaults to WATCHLIST_PATH / ./watchlist.yaml)",
    )
    ap.add_argument(
        "--run-now",
        action="store_true",
        help="Run one ingestion immediately and exit. Ideal for Vercel Cron.",
    )
    ap.add_argument(
        "--on-demand",
        action="store_true",
        help="Run once immediately, then keep the 18:30 IST daily schedule.",
    )
    args = ap.parse_args(argv)

    settings = get_settings()
    _log(
        f"Trend scheduler | watchlist={args.watchlist or settings.watchlist_path} | "
        f"schedule=18:30 IST daily | Supabase-only"
    )

    if args.run_now:
        _run_ingestion(args.watchlist)
        return 0

    if args.on_demand:
        _log("On-demand mode: running ingestion immediately, then daily at 18:30 IST.")
        _run_ingestion(args.watchlist)

    _log("Trend scheduler started. Press Ctrl+C to stop.")
    while True:
        target = next_scheduled_run()
        _log(f"Next run: {target.strftime('%Y-%m-%d %H:%M')} IST")
        while True:
            remaining = (target - datetime.now(IST)).total_seconds()
            if remaining <= 0:
                break
            time.sleep(min(30.0, max(0.5, remaining)))
        _run_ingestion(args.watchlist)
        time.sleep(2)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        _log("Trend scheduler stopped.")
        sys.exit(0)
