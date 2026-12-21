"""Vercel serverless function: one-off listing scheduler run (for Vercel Cron).

Vercel Cron hits this endpoint on a schedule; it runs the fundamental listing
job once and returns a JSON summary. Set LISTING_CRON_SECRET in .env / Vercel
env vars to protect the endpoint.

Local test:
    curl -X POST http://localhost:8000/api/listing/cron \
      -H "X-Cron-Secret: your-secret" \
      -H "Content-Type: application/json"
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from zoneinfo import ZoneInfo

from engine.fundamental.listing_job import run_listing_job
from engine.fundamental import supabase_store

IST = ZoneInfo("Asia/Kolkata")


def _response(payload: dict, status: int = 200) -> dict:
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",
        },
        "body": json.dumps(payload, default=str),
    }


def handler(request) -> dict:
    """Vercel Python serverless function entry point."""
    expected_secret = os.environ.get("LISTING_CRON_SECRET", "")
    provided_secret = None
    headers = getattr(request, "headers", {}) or {}
    if isinstance(headers, dict):
        provided_secret = headers.get("x-cron-secret") or headers.get("X-Cron-Secret")

    if expected_secret and provided_secret != expected_secret:
        return _response({"error": "unauthorized"}, 401)

    if not supabase_store.is_configured():
        return _response(
            {"ok": False, "error": "Supabase not configured"}, 503
        )

    if supabase_store.has_db_config():
        try:
            supabase_store.ensure_schema()
        except Exception as exc:
            return _response(
                {"ok": False, "error": f"schema ensure failed: {exc}"}, 500
            )

    run_id = datetime.now(IST).strftime("%Y%m%d%H%M%S")
    try:
        result = run_listing_job(
            universe="NIFTY 500",
            slot=None,  # auto slot based on time
            min_passed=5,
            max_workers=8,
            use_llm=True,
        )
        return _response({
            "ok": True,
            "run_id": run_id,
            "universe": result["universe"],
            "slot": result["slot"],
            "row_count": len(result["rows"]),
            "qualifying": result["qualifying"],
            "llm_reconfirmed": result["llm_reconfirmed"],
            "snapshot": result["snapshot"],
            "errors": result["errors"],
        })
    except Exception as exc:  # pragma: no cover - defensive
        return _response({
            "ok": False,
            "run_id": run_id,
            "error": str(exc),
        }, 500)
