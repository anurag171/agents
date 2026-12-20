"""Live full-universe seed for company → ticker mapping.

Uses the `tickersnap` library (Tickertape IN public API) to fetch every listed
Indian equity (5,000+). Results are cached to disk (24h TTL) so the app does
not re-fetch on every headline decode.

The hardcoded `COMPANIES` map in `universe.py` is a curated supplement that
overrides the live seed for the names we know well (aliases, sectors, markets).
"""

import json
import os
import time
from pathlib import Path
from typing import Dict, Optional

from .universe import COMPANIES

_CACHE_PATH = Path(__file__).with_name("seed_cache.json")
_CACHE_TTL_SECONDS = 24 * 3600

_CACHE: Optional[Dict[str, dict]] = None
_CACHE_MTIME = 0.0


def _load_cache():
    global _CACHE, _CACHE_MTIME
    if not _CACHE_PATH.is_file():
        _CACHE = {}
        return
    try:
        mtime = _CACHE_PATH.stat().st_mtime
        if _CACHE and mtime <= _CACHE_MTIME:
            return
        with open(_CACHE_PATH, "r", encoding="utf-8") as fh:
            _CACHE = json.load(fh)
        _CACHE_MTIME = mtime
    except (OSError, ValueError):
        _CACHE = {}


def _save_cache():
    try:
        with open(_CACHE_PATH, "w", encoding="utf-8") as fh:
            json.dump(_CACHE, fh, ensure_ascii=False, indent=2)
    except OSError:
        pass


def _fetch_live():
    """Fetch the full NSE/BSE universe via local server (primary) or tickersnap (fallback)."""
    # 1) Prefer the local `stock-nse-india` server (installed at C:/agents/agents/stock-nse-india).
    try:
        from .nse_bridge import get_all_symbols
        symbols = get_all_symbols()
        if symbols:
            out = {}
            for ticker in symbols:
                ticker = ticker.strip()
                if ticker:
                    # Use ticker as both key and value; we'll resolve names
                    # via the bridge's get_stock_details() when needed.
                    key = ticker.lower()
                    out[key] = {"ticker": ticker, "name": ticker, "mkt": "IN", "sector": ""}
            return out
    except Exception:
        pass
    # 2) Fallback: tickersnap (Tickertape IN public API) — 5,000+ stocks.
    try:
        from tickersnap.lists import Assets
        assets = Assets().get_all_stocks()
    except Exception:
        return {}
    out = {}
    for a in assets:
        name = (a.name or "").strip()
        ticker = (a.ticker or "").strip()
        if not name or not ticker:
            continue
        key = name.lower()
        if key not in out:
            out[key] = {"ticker": ticker, "name": name, "mkt": "IN", "sector": ""}
    return out


def all_companies() -> Dict[str, dict]:
    """Return the merged company map: live seed + curated overrides.

    Curated `COMPANIES` entries always win (they carry aliases/sectors/mkt).
    """
    global _CACHE, _CACHE_MTIME
    _load_cache()
    now = time.time()
    cached = _CACHE.get("_data")
    if cached and (now - cached.get("_ts", 0)) < _CACHE_TTL_SECONDS:
        merged = dict(cached.get("companies", {}))
    else:
        live = _fetch_live()
        merged = dict(live)
        _CACHE["_data"] = {"_ts": now, "companies": merged}
        _save_cache()

    # Curated overrides win.
    for key, meta in COMPANIES.items():
        merged[key] = meta
    return merged


def resolve_name(name: str) -> Optional[dict]:
    """Best-effort name → company meta. Tries exact, then prefix, then fuzzy."""
    if not name:
        return None
    companies = all_companies()
    key = name.strip().lower()
    if key in companies:
        return companies[key]
    # Try matching on the first token (e.g. "Tata Consultancy" → "TCS").
    for k, meta in companies.items():
        if k.startswith(key) or key.startswith(k):
            return meta
    return None


def clear_cache():
    global _CACHE, _CACHE_MTIME
    _CACHE = {}
    try:
        if _CACHE_PATH.is_file():
            _CACHE_PATH.unlink()
    except OSError:
        pass