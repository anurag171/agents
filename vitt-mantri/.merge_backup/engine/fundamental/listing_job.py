"""Scheduled/daily fundamental listing job.

Runs the NIFTY universe screen, asks the LLM chain to reconfirm qualifying
verdicts, and saves the snapshot to Supabase (date + morning/evening slot).

Usage:
    python listing_job.py --universe "NIFTY 500"
    python listing_job.py --universe "NIFTY 50" --slot morning --no-llm
    python listing_job.py --universe "NIFTY 50" --dry-run --no-llm
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[2] / ".env")

from .listing import (  # noqa: E402
    IST,
    current_listing_slot,
    fetch_index_constituents,
    normalize_symbol,
    reconfirm_verdicts,
    screen_universe,
)
from .peer_discovery import configured_providers  # noqa: E402
from . import supabase_store  # noqa: E402


def _log(message: str) -> None:
    stamp = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    print(f"[{stamp}] {message}", flush=True)


def run_listing_job(
    *,
    universe: str = "NIFTY 500",
    slot: str | None = None,
    min_passed: int = 5,
    max_workers: int = 8,
    use_llm: bool = True,
    dry_run: bool = False,
    progress_cb=None,
) -> dict:
    started = time.time()

    if not dry_run:
        if not supabase_store.is_configured():
            raise RuntimeError(
                "Supabase is not configured. Set SUPABASE_DB_PASSWORD or "
                "SUPABASE_DB_URL in .env before running the listing job."
            )
        if supabase_store.has_db_config():
            try:
                supabase_store.ensure_schema()
            except Exception as exc:
                _log(f"Schema ensure warning: {exc}")

    _log(f"Fetching constituents for {universe}...")
    constituents = fetch_index_constituents(universe)
    symbols = [normalize_symbol(row["symbol"]) for row in constituents]
    _log(f"Screening {len(symbols)} symbols with {max_workers} workers...")

    last_report = {"done": 0}

    def on_progress(done: int, total: int, symbol: str, err: str | None) -> None:
        if progress_cb is not None:
            try:
                progress_cb(done, total, symbol, err)
            except Exception:
                pass
        if done == total or done - last_report["done"] >= 25:
            last_report["done"] = done
            pct = (100.0 * done / total) if total else 100.0
            _log(f"Fetched {done}/{total} ({pct:.0f}%) last={symbol}")

    rows, errors = screen_universe(
        symbols,
        progress_cb=on_progress,
        max_workers=max_workers,
    )
    _log(f"Screened {len(rows)} stocks; fetch errors: {len(errors)}")

    confirmed = 0
    if use_llm:
        providers = configured_providers()
        if providers:
            _log(
                f"Reconfirming qualifying verdicts (>= {min_passed} gates) via "
                f"LLM chain: {' -> '.join(providers)}"
            )
            try:
                confirmed = reconfirm_verdicts(rows, min_passed=min_passed)
            except Exception as exc:
                _log(f"LLM reconfirmation failed: {str(exc)[:200]}")
        else:
            _log("No LLM provider configured; skipping verdict reconfirmation.")
    else:
        _log("LLM verdict reconfirmation disabled (--no-llm).")

    qualifying = [row for row in rows if int(row.get("Passed") or 0) >= min_passed]
    slot_value = slot or current_listing_slot()
    snapshot_meta = None
    if not dry_run:
        snapshot_meta = supabase_store.save_listing_snapshot(
            universe,
            slot_value,
            rows,
        )
        _log(
            f"Saved snapshot {universe} {snapshot_meta['snapshot_date']} "
            f"{slot_value} at {snapshot_meta.get('snapshot_time', '')} IST "
            f"({snapshot_meta['row_count']} rows)."
        )
    else:
        _log(
            f"Dry run: {len(qualifying)} stocks passed >= {min_passed} gates; "
            "nothing saved."
        )

    elapsed = time.time() - started
    _log(
        f"Done in {elapsed:.1f}s | rows={len(rows)} | errors={len(errors)} | "
        f"qualifying={len(qualifying)} | llm_reconfirmed={confirmed}"
    )
    return {
        "universe": universe,
        "slot": slot_value,
        "rows": rows,
        "errors": errors,
        "qualifying": len(qualifying),
        "llm_reconfirmed": confirmed,
        "snapshot": snapshot_meta,
        "elapsed_seconds": round(elapsed, 1),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run and save a fundamental listing snapshot.")
    ap.add_argument(
        "--universe",
        default="NIFTY 500",
        choices=("NIFTY 500", "NIFTY 100", "NIFTY 50"),
    )
    ap.add_argument(
        "--slot",
        choices=("morning", "evening"),
        default=None,
        help="Snapshot slot; defaults to morning before 12:30 IST else evening.",
    )
    ap.add_argument("--min-passed", type=int, default=5)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--no-llm", action="store_true", help="Skip LLM verdict reconfirmation.")
    ap.add_argument("--dry-run", action="store_true", help="Screen but do not write to Supabase.")
    args = ap.parse_args(argv)

    try:
        run_listing_job(
            universe=args.universe,
            slot=args.slot,
            min_passed=args.min_passed,
            max_workers=max(1, args.workers),
            use_llm=not args.no_llm,
            dry_run=args.dry_run,
        )
    except Exception as exc:
        _log(f"ERROR: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
