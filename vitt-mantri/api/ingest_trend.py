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


def _header(headers, name):
    """Read a header from a dict-like, case-insensitively, without assuming type."""
    if not headers:
        return None
    try:
        value = headers.get(name)
    except Exception:
        value = None
    if value is not None:
        return value
    try:
        for key, val in headers.items():
            if str(key).lower() == name.lower():
                return val
    except Exception:
        return None
    return None


def _authorized(request, expected: str) -> bool:
    """Accept our own X-Cron-Secret, or the bearer token Vercel Cron sends.

    Vercel Cron calls the path with `Authorization: Bearer $CRON_SECRET`
    automatically and does not send a custom header, so checking only
    X-Cron-Secret makes every scheduled run 401.
    """
    if not expected:
        return True
    headers = getattr(request, "headers", {}) or {}
    if _header(headers, "x-cron-secret") == expected:
        return True
    auth = str(_header(headers, "authorization") or "").strip()
    return auth.lower() == f"bearer {expected}".lower()


def handler(request) -> dict:
    """Vercel Python serverless function entry point."""
    # Basic secret protection
    expected_secret = (
        os.environ.get("TREND_CRON_SECRET")
        or os.environ.get("CRON_SECRET")
        or ""
    )
    if not _authorized(request, expected_secret):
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
