"""Live entity resolution for stock/company names.

Provides resolvers for names/queries → tickers, names, exchanges.
Uses Yahoo Finance search (keyless) with a local JSON cache and TTL.
"""

import json
import os
import re
import time
from pathlib import Path
from typing import Optional, Dict, Any

import requests

CACHE_PATH = Path(__file__).with_name("universe_cache.json")
# Persistent cache: {"<query>”: {"ticker": “…”, "name”: “…”, “exchange”: “…”, "added_ms”: …}}
_CACHE: Dict[str, Dict[str, Any]] = {}
_CACHE_MTIME = 0

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

# In-memory cache for normalized query → resolved entity, avoiding repeated search.
# Normalizing: lowercase, strip punctuation, compact spaces.
def _norm(q: str) -> str:
    return re.sub(r"[^\w\s]", "", q.lower()).strip()


def _load_cache():
    global _CACHE, _CACHE_MTIME
    if not CACHE_PATH.is_file():
        _CACHE = {}
        return
    try:
        mtime = CACHE_PATH.stat().st_mtime
        if mtime > _CACHE_MTIME:
            with open(CACHE_PATH, "r", encoding="utf-8") as f:
                _CACHE = json.load(f)
            _CACHE_MTIME = mtime
    except Exception:
        _CACHE = {}


def _save_cache():
    try:
        with open(CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(_CACHE, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _resolve_with_yahoo(session: requests.Session, query: str, timeout: int) -> Optional[Dict[str, Any]]:
    """Search Yahoo Finance for the query; return first match for equity/ETF/index.

    Returns: {"ticker": <symbol>, "name": <shortname>, "exchange": <exch>, "quoteType": …}
    """
    try:
        r = session.get(
            "https://query1.finance.yahoo.com/v1/finance/search",
            params={"q": query, "quotesCount": 6, "newsCount": 0, "enableFuzzyQuery": False},
            timeout=timeout,
        )
        if r.status_code != 200:
            return None
        data = r.json()
        for q in data.get("quotes", []):
            qt = q.get("quoteType", "").upper()
            if qt not in ("EQUITY", "ETF", "INDEX"):
                continue
            sym = q.get("symbol")
            name = q.get("shortname") or q.get("longname")
            exch = q.get("exchange") or ""
            if sym and name:
                return {"ticker": sym, "name": name, "exchange": exch, "quoteType": qt}
    except Exception:
        pass
    return None


def resolve(session: Optional[requests.Session], query: str, timeout: int = 10) -> Dict[str, Any]:
    """Resolve a query; returns {ticker, name, exchange} (may be empty).

    Uses cache (5‑day freshness). If Yahoo fails or returns no match, returns {}
    but never raises.
    """
    if not query:
        return {}
    norm = _norm(query)
    _load_cache()
    cached = _CACHE.get(norm)
    now = time.time() * 1000
    if cached and (now - cached.get("added_ms", 0)) < (5 * 24 * 3600 * 1000):
        return {"ticker": cached.get("ticker"), "name": cached.get("name"), "exchange": cached.get("exchange")}

    sess = session or requests.Session()
    sess.headers.update(_HEADERS)
    try:
        sess.get("https://finance.yahoo.com/", timeout=4)
    except Exception:
        pass

    resolved = _resolve_with_yahoo(sess, query, timeout)
    entry = {"ticker": None, "name": None, "exchange": None, "added_ms": now}
    if resolved:
        entry.update(resolved)
        # Cache the resolution under the normalized query.
        _CACHE[norm] = entry
        _save_cache()
    return {k: entry[k] for k in ("ticker", "name", "exchange")}


def clear_cache():
    _CACHE = {}
    if CACHE_PATH.is_file():
        try:
            CACHE_PATH.unlink()
        except Exception:
            pass
