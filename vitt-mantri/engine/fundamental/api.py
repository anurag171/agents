"""Flask-friendly API wrappers for the fundamental screener.

Provides non-interactive, JSON-serializable entry points for Vitta-Mantri:
    screen_stock(ticker, exchange="NSE", peers=None, ...) -> dict
    assess_ticker(ticker, exchange="NSE") -> dict   # short summary for board
    list_saved_screens(page=1, page_size=10) -> dict  # paginated history
"""

from __future__ import annotations

from typing import Optional

from .screener import (
    fetch_facts,
    screen,
    load_cached_screen,
    save_cached_screen,
    result_from_dict,
    ScreenResult,
    Gate,
)
from .supabase_store import (
    is_configured,
    list_screener_snapshots,
    get_latest_listing,
    get_listing_snapshot,
    list_listing_snapshots,
    make_screen_cache_key,
)
from .peer_discovery import (
    discover_peers,
    validate_manual_peers,
    validate_tickers,
    configured_providers,
)
from .listing import (
    screen_universe,
    reconfirm_verdicts,
    fetch_index_constituents,
    current_listing_slot,
)


def _gate_status(gate: Gate) -> str:
    if gate.passed is True:
        return "PASS"
    if gate.passed is False:
        return "FAIL"
    return "UNKNOWN"


def _result_summary(result: ScreenResult) -> dict:
    return {
        "ticker": result.ticker,
        "verdict": result.verdict,
        "score": result.score,
        "decided_count": result.decided_count,
        "reasons": list(result.reasons or []),
        "trapdoor": list(result.trapdoor or []),
        "peer_source": result.peer_source or "",
        "peer_warnings": list(result.peer_warnings or []),
        "llm_note": result.llm_note or "",
        "gates": [
            {
                "name": g.name,
                "passed": g.passed,
                "status": _gate_status(g),
                "detail": g.detail or "",
            }
            for g in (result.gates or [])
        ],
    }


def _facts_summary(facts: dict) -> dict:
    return {
        "ticker": facts.get("ticker"),
        "name": facts.get("name"),
        "sector": facts.get("sector"),
        "industry": facts.get("industry"),
        "is_bank": bool(facts.get("is_bank")),
        "pe": facts.get("pe"),
        "roe": facts.get("roe"),
        "debt_to_equity": facts.get("debt_to_equity"),
        "price": facts.get("price"),
        "op_cf": facts.get("op_cf"),
        "net_profit": facts.get("net_profit"),
        "profit_cagr_3y": facts.get("profit_cagr_3y"),
        "peer_pes": list(facts.get("peer_pes") or []),
        "peer_warnings": list(facts.get("peer_warnings") or []),
    }


def screen_stock(
    ticker: str,
    exchange: str = "NSE",
    peers: Optional[list[str]] = None,
    tip_received: bool = False,
    auditor_resigned: bool = False,
    dilution: bool = False,
    promoter_pledged: float = 0.0,
    promoter_trend: Optional[str] = None,
    llm_analyze: bool = False,
    save: bool = False,
    force_refresh: bool = False,
    llm_peers: bool = True,
) -> dict:
    """Screen a single stock end-to-end, non-interactively.

    Resolves the ticker, fetches yfinance facts, discovers peers (LLM chain
    or industry-map fallback), runs the 6-gate screen, optionally persists to
    Supabase, and returns a JSON-serializable dict.
    """
    exchange = (exchange or "NSE").strip().upper()
    suffix = ".NS" if exchange == "NSE" else ".BO"
    symbol = ticker.strip().upper()
    if not symbol.endswith((".NS", ".BO")):
        symbol = symbol + suffix

    user_peers = [p.strip().upper() for p in (peers or []) if p.strip()]

    # Build cache key (for lookup / save).
    query_hash = make_screen_cache_key(
        ticker=symbol,
        exchange=exchange,
        peers=user_peers,
        llm_peers=bool(not user_peers and llm_peers),
        tip_received=tip_received,
        auditor_resigned=auditor_resigned,
        dilution=dilution,
        promoter_pledged=promoter_pledged,
        promoter_trend=promoter_trend,
        llm_analyze=llm_analyze,
    )

    # Try cache first (unless Supabase isn't configured or a refresh is forced).
    if is_configured() and not force_refresh:
        try:
            cached = load_cached_screen(query_hash)
            if cached is not None:
                c_facts, c_result, c_at, c_time = cached
                return {
                    "source": "cache",
                    "screened_at": c_at,
                    "screened_time": c_time,
                    "facts": _facts_summary(c_facts),
                    "result": _result_summary(c_result),
                }
        except Exception:
            pass  # fall through to live screen

    # Discover peers (non-interactive).
    peer_result = None
    if user_peers:
        peer_result = validate_manual_peers(user_peers, default_suffix=suffix)
        discovered = peer_result.peers
        if len(discovered) < 2:
            detail = "; ".join(peer_result.warnings) if peer_result.warnings else ""
            raise ValueError(
                "Enter at least two valid peer tickers (or enable LLM auto-find) "
                "to evaluate the peer valuation gate." + (f" {detail}" if detail else "")
            )
    elif not llm_peers:
        raise ValueError(
            "Enter at least two peer tickers, or enable 'Auto-find peers via LLM'."
        )
    else:
        # Quick yfinance probe for name/industry, then LLM peer discovery.
        import yfinance as yf

        _info = {}
        try:
            _info = yf.Ticker(symbol).info or {}
        except Exception:
            pass
        peer_result = discover_peers(
            name=_info.get("longName", ticker),
            industry=_info.get("industry", ""),
            existing_user_peers=[],
            default_suffix=suffix,
        )
        discovered = peer_result.peers

    if peer_result is not None:
        for w in peer_result.warnings:
            pass  # collected into warnings below

    # Fetch facts + screen.
    facts = fetch_facts(symbol, discovered)
    res = screen(
        facts,
        tip_received=tip_received,
        auditor_resigned=auditor_resigned,
        dilution=dilution,
        promoter_pledged=promoter_pledged,
        promoter_trend=promoter_trend,
    )

    if peer_result is not None:
        res.peer_source = peer_result.source
        res.peer_warnings = list(peer_result.warnings)
    for w in facts.get("peer_warnings", []):
        if w not in res.peer_warnings:
            res.peer_warnings.append(w)

    if llm_analyze:
        from .screener import llm_analyze

        try:
            res.llm_note = llm_analyze(facts, res)
        except Exception:
            res.llm_note = ""

    # Optionally persist to Supabase.
    saved = False
    save_error = ""
    if save:
        try:
            saved, save_error = save_cached_screen(
                query_hash, symbol, facts, res
            )
        except Exception as exc:  # pragma: no cover
            saved = False
            save_error = str(exc)

    return {
        "source": "live",
        "screened_at": None,
        "screened_time": None,
        "facts": _facts_summary(facts),
        "result": _result_summary(res),
        "saved": saved,
        "save_error": save_error,
        "providers": configured_providers(),
    }


def assess_ticker(ticker: str, exchange: str = "NSE") -> dict:
    """Short board-friendly assessment for a ticker (no peer discovery)."""
    result = screen_stock(ticker, exchange=exchange, peers=None)
    facts = result["facts"]
    res = result["result"]
    return {
        "ticker": res["ticker"],
        "name": facts.get("name"),
        "sector": facts.get("sector"),
        "price": facts.get("price"),
        "verdict": res["verdict"],
        "score": res["score"],
        "decided_count": res["decided_count"],
        "gates": res["gates"],
        "reasons": res["reasons"],
        "trapdoor": res["trapdoor"],
        "source": result["source"],
    }


def list_saved_screens(page: int = 1, page_size: int = 10) -> dict:
    """Paginated list of saved screener assessments from Supabase."""
    return list_screener_snapshots(page=page, page_size=page_size)


def get_latest_listing_snapshot(universe: str = "NIFTY 500") -> Optional[dict]:
    """Return the latest listing snapshot for a universe."""
    return get_latest_listing(universe)


def list_listing_snapshot_metas(universe: str = "NIFTY 500", limit: int = 30) -> list:
    """Available listing snapshots for a universe, newest first."""
    try:
        return list_listing_snapshots(universe, limit=limit)
    except Exception:
        return []


def get_listing_snapshot_by_slot(
    universe: str = "NIFTY 500",
    snapshot_date: Optional[str] = None,
    slot: Optional[str] = None,
) -> Optional[dict]:
    """Return a specific stored snapshot, or the latest one when unspecified."""
    if snapshot_date and slot:
        return get_listing_snapshot(universe, snapshot_date, slot)
    return get_latest_listing(universe)
