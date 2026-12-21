"""Vercel serverless function: one-off trend ingestion (for Vercel Cron).

Vercel Cron hits this endpoint on a schedule; it runs ingest_all() once and
returns a JSON summary. Set TREND_CRON_SECRET in .env / Vercel env vars to
protect the endpoint.

Local test:
    curl -X POST http://localhost:8000/api/trend/cron \
      -H "X-Cron-Secret: your-secret" \
      -H "Content-Type: application/json"
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from zoneinfo import ZoneInfo

from engine.trend.config.settings import get_settings
from engine.trend.pipeline import ingest_all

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
    # Basic secret protection
    expected_secret = os.environ.get("TREND_CRON_SECRET", "")
    provided_secret = None
    headers = getattr(request, "headers", {}) or {}
    if isinstance(headers, dict):
        provided_secret = headers.get("x-cron-secret") or headers.get("X-Cron-Secret")

    if expected_secret and provided_secret != expected_secret:
        return _response({"error": "unauthorized"}, 401)

    settings = get_settings()
    run_id = datetime.now(IST).strftime("%Y%m%d%H%M%S")

    try:
        summary = ingest_all(watchlist_path=str(settings.watchlist_path), run_id=run_id)
        return _response({
            "ok": True,
            "run_id": run_id,
            "summary": summary,
        })
    except Exception as exc:  # pragma: no cover - defensive
        return _response({
            "ok": False,
            "run_id": run_id,
            "error": str(exc),
        }, 500)
