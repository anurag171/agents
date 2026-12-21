"""Application configuration via pydantic-settings. Zero hardcoded secrets."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class TrendSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Database (separate from Vitta-Mantri's Supabase; SQLite default)
    db_url: str = Field(
        default="sqlite:///./data/trends.db",
        description="SQLAlchemy database URL for trend data",
    )

    # Watchlist
    watchlist_path: Path = Field(default=Path("./watchlist.yaml"))
    nse_constituents_auto: bool = Field(default=False)
    batch_size: int = Field(default=8, ge=1, le=50)

    # Ingestion / yfinance
    # Indicators need ~60 sessions and the jump validator 260; "max" pulled 20
    # years per ticker (130k rows) and made an ingest take ~2 minutes.
    history_period: str = Field(default="2y")
    yfinance_timeout: int = Field(default=30, ge=1, le=300)
    yfinance_max_retries: int = Field(default=3, ge=0, le=10)
    yfinance_backoff_base: float = Field(default=2.0, ge=1.0, le=10.0)
    yfinance_min_wait: float = Field(default=1.0, ge=0.1, le=60.0)
    yfinance_max_wait: float = Field(default=30.0, ge=1.0, le=300.0)

    # Indicators
    rsi_period: int = Field(default=14, ge=2, le=50)
    dma_short: int = Field(default=20, ge=1, le=200)
    dma_long: int = Field(default=50, ge=1, le=400)
    volume_spike_multiplier: float = Field(default=2.0, ge=1.0, le=10.0)

    # Circuit breaker
    max_ticker_failure_fraction: float = Field(
        default=0.20, ge=0.0, le=1.0,
        description="Exit non-zero if failure fraction exceeds this",
    )

    # Notifications
    notification_webhook_url: str = Field(default="")
    notification_level: str = Field(default="INFO")

    # Logging
    log_level: str = Field(default="INFO")
    log_format: Literal["json", "console"] = Field(default="json")

    @field_validator("watchlist_path")
    @classmethod
    def _resolve_watchlist(cls, v: Path) -> Path:
        return v.expanduser().resolve()

    @field_validator("log_level")
    @classmethod
    def _valid_log_level(cls, v: str) -> str:
        allowed = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        if v.upper() not in allowed:
            raise ValueError(f"log_level must be one of {allowed}")
        return v.upper()

    @field_validator("notification_level")
    @classmethod
    def _valid_notification_level(cls, v: str) -> str:
        allowed = {"INFO", "WARNING", "ERROR"}
        if v.upper() not in allowed:
            raise ValueError(f"notification_level must be one of {allowed}")
        return v.upper()


_settings: TrendSettings | None = None


def get_settings() -> TrendSettings:
    global _settings
    if _settings is None:
        _settings = TrendSettings()
    return _settings
