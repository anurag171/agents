"""Structured notifications: JSON logs + optional webhook dead-letter/summary."""

from __future__ import annotations

import json
import logging
import os
from typing import Any

import structlog
import requests

logger = structlog.get_logger(__name__)


def _event(**kwargs: Any) -> dict[str, Any]:
    return kwargs


def log_run(
    run_id: str,
    stage: str,
    *,
    duration_ms: float | None = None,
    rows_ingested: int | None = None,
    rows_upserted: int | None = None,
    errors: list[str] | None = None,
    level: str = "INFO",
    **extra: Any,
) -> None:
    """Emit a structured JSON log event for observability."""
    payload: dict[str, Any] = {
        "run_id": run_id,
        "level": level,
        **extra,
    }
    if duration_ms is not None:
        payload["duration_ms"] = round(duration_ms, 2)
    if rows_ingested is not None:
        payload["rows_ingested"] = rows_ingested
    if rows_upserted is not None:
        payload["rows_upserted"] = rows_upserted
    if errors:
        payload["errors"] = errors
        payload["error_count"] = len(errors)

    # structlog bound loggers take the event message positionally; passing it
    # only as a keyword raises TypeError and used to abort every ingest ticker.
    log_method = getattr(logger, level.lower(), logger.info)
    log_method(stage, **payload)


def _post_webhook(url: str, payload: dict[str, Any]) -> None:
    try:
        requests.post(url, json=payload, timeout=10)
    except Exception as exc:  # pragma: no cover - network edge
        logger.error("webhook_failed", url=url, error=str(exc))


def notify(
    *,
    run_id: str,
    status: str,
    summary: dict[str, Any],
    webhook_url: str | None = None,
    level: str = "INFO",
) -> None:
    """Send a run summary notification (console structured log + optional webhook)."""
    payload = {
        "run_id": run_id,
        "status": status,
        "summary": summary,
    }
    log_run(
        run_id,
        "run_summary",
        status=status,
        level=level,
        **summary,
    )
    if webhook_url:
        _post_webhook(webhook_url, payload)


def summarize_run(
    *,
    run_id: str,
    total_tickers: int,
    success_tickers: int,
    failed_tickers: list[str],
    rows_ingested: int,
    rows_upserted: int,
    duration_ms: float,
    webhook_url: str | None = None,
) -> dict[str, Any]:
    failure_fraction = (len(failed_tickers) / total_tickers) if total_tickers else 0.0
    status = "OK" if failure_fraction <= 0.2 else "DEGRADED"
    summary = {
        "total_tickers": total_tickers,
        "success_tickers": success_tickers,
        "failed_tickers": failed_tickers,
        "failed_count": len(failed_tickers),
        "failure_fraction": round(failure_fraction, 4),
        "rows_ingested": rows_ingested,
        "rows_upserted": rows_upserted,
        "duration_ms": round(duration_ms, 2),
    }
    notify(
        run_id=run_id,
        status=status,
        summary=summary,
        webhook_url=webhook_url,
        level="WARNING" if status == "DEGRADED" else "INFO",
    )
    return summary
