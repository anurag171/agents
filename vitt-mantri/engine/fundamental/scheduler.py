"""Long-running scheduler for the fundamental listing job.

Runs the listing job at 09:30 IST (morning) and 15:30 IST (evening) every day
and saves snapshots to Supabase. The Streamlit listing page reads the latest
saved snapshot.

Usage:
    python scheduler.py
    python scheduler.py --universe "NIFTY 100"
    python scheduler.py --run-now          # execute once immediately and exit
    python scheduler.py --on-demand        # run immediately, then keep the schedule
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[2] / ".env")

from .listing import IST  # noqa: E402
from .listing_job import run_listing_job  # noqa: E402
from . import supabase_store  # noqa: E402

SCHEDULE_TIMES = ((9, 30, "morning"), (15, 30, "evening"))


def next_scheduled_run(now: datetime | None = None) -> tuple[datetime, str]:
    """Return the next (aware IST datetime, slot label) at 09:30 or 15:30."""
    now_ist = (now or datetime.now(IST)).astimezone(IST)
    candidates: list[tuple[datetime, str]] = []
    for day_offset in (0, 1):
        day = (now_ist + timedelta(days=day_offset)).date()
        for hour, minute, slot in SCHEDULE_TIMES:
            candidate = datetime(day.year, day.month, day.day, hour, minute, tzinfo=IST)
            if candidate > now_ist:
                candidates.append((candidate, slot))
    candidates.sort(key=lambda item: item[0])
    return candidates[0]


def _log(message: str) -> None:
    stamp = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    print(f"[{stamp}] {message}", flush=True)


def _run_job(args: argparse.Namespace, slot: str | None = None) -> bool:
    """Run one listing job. Returns True on success, False on failure."""
    try:
        run_listing_job(
            universe=args.universe,
            slot=slot,
            min_passed=args.min_passed,
            max_workers=max(1, args.workers),
            use_llm=not args.no_llm,
        )
        return True
    except Exception as exc:
        _log(f"ERROR: listing job failed: {exc}")
        return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run listing job at 09:30 and 15:30 IST.")
    ap.add_argument(
        "--universe",
        default="NIFTY 500",
        choices=("NIFTY 500", "NIFTY 100", "NIFTY 50"),
    )
    ap.add_argument("--min-passed", type=int, default=5)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument(
        "--run-now",
        action="store_true",
        help="Run one listing job immediately (auto slot) and exit.",
    )
    ap.add_argument(
        "--run-first",
        "--on-demand",
        dest="run_first",
        action="store_true",
        help=(
            "Run one listing job immediately, then keep running at the "
            "09:30/15:30 IST schedule (on-demand mode)."
        ),
    )
    args = ap.parse_args(argv)

    if not supabase_store.is_configured():
        _log(
            "ERROR: Supabase is not configured. Add SUPABASE_DB_PASSWORD or "
            "SUPABASE_DB_URL to .env before starting the scheduler."
        )
        return 1

    if supabase_store.has_db_config():
        try:
            result = supabase_store.ensure_schema()
            _log(
                "Supabase schema ready: "
                + ", ".join(result.get("tables") or [])
            )
        except Exception as exc:
            _log(f"ERROR: could not ensure Supabase schema: {exc}")
            return 1

    if args.run_now:
        return 0 if _run_job(args) else 1

    if args.run_first:
        _log(
            "On-demand mode: running the listing job immediately, then "
            "continuing at 09:30 and 15:30 IST."
        )
        _run_job(args)

    _log(
        f"Scheduler started for {args.universe} at 09:30 and 15:30 IST. "
        "Press Ctrl+C to stop."
    )
    while True:
        target, slot = next_scheduled_run()
        _log(f"Next run: {target.strftime('%Y-%m-%d %H:%M')} IST ({slot})")
        while True:
            remaining = (target - datetime.now(IST)).total_seconds()
            if remaining <= 0:
                break
            time.sleep(min(30.0, max(0.5, remaining)))
        _run_job(args, slot=slot)
        # Small pause so next_scheduled_run never re-picks the just-completed slot.
        time.sleep(2)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        _log("Scheduler stopped.")
        sys.exit(0)
