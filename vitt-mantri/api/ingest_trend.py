"""Vercel serverless function: one-off trend ingestion (for Vercel Cron).

Vercel Cron hits this endpoint on a schedule; it runs ingest_all() once and
returns a JSON summary. Set TREND_CRON_SECRET in .env / Vercel env vars to
protect the endpoint.

Vercel's Python runtime requires one of these top-level names:
  - `app` / `application`: ASGI or WSGI callable
  - `handler`: a CLASS subclassing BaseHTTPRequestHandler
A plain `def handler(request)` is rejected at build time with
"Could not find a top-level \"app\", \"application\", or \"handler\"".

Local test (the Flask app serves the same cron path):
    curl -X POST http://localhost:8000/api/trend/cron \
      -H "X-Cron-Secret: your-secret" \
      -H "Content-Type: application/json"
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from http.server import BaseHTTPRequestHandler
from zoneinfo import ZoneInfo

from engine.trend.config.settings import get_settings
from engine.trend.pipeline import ingest_all

IST = ZoneInfo("Asia/Kolkata")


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


def _authorized(headers, expected: str) -> bool:
    """Accept our own X-Cron-Secret, or the bearer token Vercel Cron sends.

    Vercel Cron calls the path with `Authorization: Bearer $CRON_SECRET`
    automatically and does not send a custom header, so checking only
    X-Cron-Secret makes every scheduled run 401.
    """
    if not expected:
        return True
    if _header(headers, "x-cron-secret") == expected:
        return True
    auth = str(_header(headers, "authorization") or "").strip()
    return auth.lower() == f"bearer {expected}".lower()


def _handle(headers) -> tuple[int, dict]:
    """Pure request logic, kept separate from HTTP plumbing for testing."""
    expected_secret = (
        os.environ.get("TREND_CRON_SECRET")
        or os.environ.get("CRON_SECRET")
        or ""
    )
    if not _authorized(headers, expected_secret):
        return 401, {"error": "unauthorized"}

    settings = get_settings()
    run_id = datetime.now(IST).strftime("%Y%m%d%H%M%S")

    try:
        summary = ingest_all(watchlist_path=str(settings.watchlist_path), run_id=run_id)
        return 200, {
            "ok": True,
            "run_id": run_id,
            "summary": summary,
        }
    except Exception as exc:  # pragma: no cover - defensive
        return 500, {
            "ok": False,
            "run_id": run_id,
            "error": str(exc),
        }


class handler(BaseHTTPRequestHandler):
    """Vercel entrypoint: top-level class subclassing BaseHTTPRequestHandler."""

    def do_GET(self):
        self._dispatch()

    def do_POST(self):
        self._dispatch()

    def _dispatch(self):
        status, payload = _handle(self.headers)
        body = json.dumps(payload, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return
