"""fundamental_screener — 6-gate + trapdoor stock screener.

Usage:
    python screener.py "RELIANCE" --exchange NSE
    python screener.py "KPITTECH" --exchange NSE --llm-peers --yes
    python screener.py "PASHUPATI" --exchange NSE --peers "KPRMILL" --tip-received
    python screener.py "TCS" --exchange NSE --llm-peers --llm-analyze --yes
"""
import argparse
import json
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
except ImportError:
    pass

try:
    import yfinance as yf
except ImportError:
    sys.exit("pip install yfinance")

from . import supabase_store
from .peer_discovery import (
    PeerDiscoveryResult,
    discover_peers,
    llm_call,
    llm_find_peers as _shared_llm_find_peers,
    validate_manual_peers,
)

BANK_KEYWORDS = ("bank", "finance", "financ", "nbfc", "capital", "credit")

# ----------------------------------------------------------------- verdict list
# Allowed: BUY_CANDIDATE | WATCHLIST | AVOID | AVOID_HARD_FAIL | INSUFFICIENT_DATA
# Note: BUY_CANDIDATE_WATCH_PRICE removed per refactor instructions — if a
# company passes all gates but is expensive vs peers, that is NOT a separate
# category; it is still a BUY_CANDIDATE provided it clears every other gate.

@dataclass
class Gate:
    name: str
    passed: bool | None   # True/False = decided; None = unknown/skipped
    detail: str = ""


@dataclass
class ScreenResult:
    ticker: str
    gates: list = field(default_factory=list)
    trapdoor: list = field(default_factory=list)
    score: int = 0         # number of gates with passed=True
    decided_count: int = 0 # number of gates with passed is not None
    verdict: str = "UNKNOWN"
    reasons: list = field(default_factory=list)
    llm_note: str = ""
    peer_source: str = ""  # where peers came from
    peer_warnings: list = field(default_factory=list)


def _safe(fn, default=None):
    try:
        return fn()
    except Exception:
        return default


def result_from_dict(data: dict) -> ScreenResult:
    """Rebuild a ScreenResult from a cached JSON/dict payload."""
    data = data or {}
    gates = [
        Gate(
            name=g.get("name", ""),
            passed=g.get("passed"),
            detail=g.get("detail", ""),
        )
        for g in (data.get("gates") or [])
        if isinstance(g, dict)
    ]
    return ScreenResult(
        ticker=data.get("ticker", ""),
        gates=gates,
        trapdoor=list(data.get("trapdoor") or []),
        score=int(data.get("score") or 0),
        decided_count=int(data.get("decided_count") or 0),
        verdict=data.get("verdict") or "UNKNOWN",
        reasons=list(data.get("reasons") or []),
        llm_note=data.get("llm_note") or "",
        peer_source=data.get("peer_source") or "",
        peer_warnings=list(data.get("peer_warnings") or []),
    )


def load_cached_screen(query_hash: str):
    """Return (facts, ScreenResult, screened_at, screened_time) if fresh.

    Only hits the database: no yfinance or LLM calls are made on a cache hit.
    """
    if not supabase_store.is_configured():
        return None
    try:
        cached = supabase_store.get_recent_screener(query_hash)
    except Exception as exc:
        print(f"   cache lookup failed: {exc}", file=sys.stderr)
        return None
    if not cached:
        return None
    facts = cached.get("facts") or {}
    result = result_from_dict(cached.get("result") or {})
    if not facts or not result.gates:
        return None
    return (
        facts,
        result,
        cached.get("screened_at", ""),
        cached.get("screened_time", ""),
    )


def save_cached_screen(query_hash: str, ticker: str, facts: dict, result: ScreenResult):
    """Persist a screen snapshot. Returns (saved, error_message)."""
    if not supabase_store.is_configured():
        return False, ""
    try:
        supabase_store.save_screener(query_hash, ticker, facts, asdict(result))
        return True, ""
    except Exception as exc:
        print(f"   cache save failed: {exc}", file=sys.stderr)
        return False, str(exc)


# ---------------------------------------------------------------- LLM helpers
# The provider chain (NaraRouter -> OpenRouter -> OpenCode) lives in
# peer_discovery.llm_call so peer discovery and screening share one implementation.
def _llm_call(prompt: str, max_tokens: int = 60) -> str:
    """Call via NaraRouter, then OpenRouter, then OpenCode."""
    return llm_call(prompt, max_tokens=max_tokens)


# legacy aliases retained so callers elsewhere still work
_openrouter_call = _llm_call


def llm_find_peers(name: str, industry: str, n: int = 3) -> list[str]:
    """Ask an LLM gateway for n listed peers. Returns [] on any failure."""
    return _shared_llm_find_peers(name, industry, n=n)


def llm_analyze(facts: dict, result: ScreenResult) -> str:
    """Ask LLM to interpret the screen in plain language. Returns '' on failure."""
    gate_lines = "\n".join(
        f"- {g.name}: {'PASS' if g.passed else 'FAIL' if g.passed is False else 'UNKNOWN'} ({g.detail})"
        for g in result.gates
    )
    prompt = (
        f"Stock: {facts['name']} ({facts['sector']} / {facts['industry']})\n"
        f"Verdict: {result.verdict} ({result.score}/{result.decided_count} gates passed)\n"
        f"Gates:\n{gate_lines}\n"
        f"Trapdoor: {', '.join(result.trapdoor) if result.trapdoor else 'none'}\n\n"
        "In 3-4 sentences, explain to a retail investor what this verdict means, "
        "the single biggest strength and single biggest risk, and what to watch "
        "in the next two quarterly results. No price targets. Plain language."
    )
    try:
        return _llm_call(prompt, max_tokens=220)
    except Exception as e:
        print(f"   LLM analysis failed: {e}", file=sys.stderr)
        return ""


# --------------------------------------------------------------- fetch
def build_facts(ticker: str, info: dict | None, fin, cf, peer_pes=None) -> dict:
    """Build the facts dict from already-fetched yfinance data."""
    info = info or {}
    facts = {
        "ticker": ticker,
        "name": info.get("longName") or info.get("shortName") or ticker,
        "sector": info.get("sector", ""),
        "industry": info.get("industry", ""),
        "is_bank": any(
            k in (info.get("longName", "") + " " + info.get("industry", "")).lower()
            for k in BANK_KEYWORDS
        ),
        "pe": info.get("trailingPE"),
        "roe": info.get("returnOnEquity"),
        "debt_to_equity": info.get("debtToEquity"),
        "price": (
            info.get("currentPrice")
            if info.get("currentPrice") is not None
            else info.get("regularMarketPrice")
            if info.get("regularMarketPrice") is not None
            else info.get("previousClose")
        ),
        "op_cf": None,
        "net_profit": None,
        "profit_cagr_3y": None,
        "peer_pes": [float(x) for x in (peer_pes or [])],
        "peer_warnings": [],
    }
    if cf is not None and not cf.empty and "Operating Cash Flow" in cf.index:
        facts["op_cf"] = float(cf.loc["Operating Cash Flow"].iloc[0])
    if fin is not None and not fin.empty and "Net Income" in fin.index:
        ni = fin.loc["Net Income"].dropna()
        if not ni.empty:
            facts["net_profit"] = float(ni.iloc[0])
            if (
                len(ni) >= 4
                and ni.iloc[-1] not in (0, None)
                and ni.iloc[0] > 0
                and ni.iloc[-1] > 0
            ):
                facts["profit_cagr_3y"] = (
                    (ni.iloc[0] / ni.iloc[-1]) ** (1 / 3) - 1
                ) * 100
    return facts


def fetch_facts(ticker: str, peers: list[str]) -> dict:
    t = yf.Ticker(ticker)
    info = _safe(lambda: t.info, {}) or {}
    fin = _safe(lambda: t.financials, None)
    cf = _safe(lambda: t.cashflow, None)

    facts = build_facts(ticker, info, fin, cf, peer_pes=[])
    for p in peers:
        try:
            peer_info = yf.Ticker(p).info or {}
            peer_pe = peer_info.get("trailingPE")
        except Exception:
            facts["peer_warnings"].append(
                f"could not fetch P/E for peer '{p}' — dropped"
            )
            continue
        if peer_pe is None:
            facts["peer_warnings"].append(
                f"no trailing P/E available for peer '{p}' — skipped"
            )
            continue
        facts["peer_pes"].append(float(peer_pe))
    return facts


# --------------------------------------------------------------- screen
def screen(
    facts: dict,
    tip_received: bool = False,
    auditor_resigned: bool = False,
    dilution: bool = False,
    promoter_pledged: float = 0.0,
    promoter_trend: str | None = None,
) -> ScreenResult:
    r = ScreenResult(ticker=facts.get("ticker") or facts["name"])
    np_, ocf = facts["net_profit"], facts["op_cf"]

    # Gate 1 — Real earnings
    if np_ is None or ocf is None:
        r.gates.append(Gate("real_earnings", None, "insufficient cash-flow data"))
    elif np_ <= 0:
        r.gates.append(Gate("real_earnings", False,
                            f"loss-making (net profit {np_:,.0f})"))
    else:
        ratio = ocf / np_
        r.gates.append(Gate("real_earnings", bool(ratio >= 0.8),
                            f"OCF/NP = {ratio:.2f} (need >= 0.80)"))

    # Gate 2 — Growth
    cagr = facts["profit_cagr_3y"]
    if cagr is not None:
        r.gates.append(Gate("growth", bool(cagr >= 10),
                            f"3-yr profit CAGR = {cagr:.1f}%"))
    else:
        r.gates.append(Gate("growth", None, "need 4 yrs of income data"))

    # Gate 3 — Returns
    roe = facts["roe"]
    if roe is not None:
        r.gates.append(Gate("returns", bool(roe * 100 >= 15),
                            f"ROE = {roe * 100:.1f}%"))
    else:
        r.gates.append(Gate("returns", None, "ROE unavailable"))

    # Gate 4 — Valuation (UNKNOWN is tolerated — doesn't block decision)
    pe, peers = facts["pe"], facts["peer_pes"]
    if pe and peers:
        avg = sum(peers) / len(peers)
        r.gates.append(Gate("valuation", bool(pe <= 1.25 * avg),
                            f"P/E {pe:.1f} vs peer avg {avg:.1f} (need <= {1.25 * avg:.1f})"))
    else:
        r.gates.append(Gate("valuation", None,
                            "no peers — pass --peers or --llm-peers"))

    # Gate 5 — Balance sheet (skip for banks)
    if facts["is_bank"]:
        r.gates.append(Gate("balance_sheet", None, "bank/NBFC — leverage gate skipped"))
    else:
        de = facts["debt_to_equity"]
        if de is not None:
            r.gates.append(Gate("balance_sheet", bool(de <= 50),
                                f"D/E = {de:.0f}% (need <= 50%)"))
        else:
            r.gates.append(Gate("balance_sheet", None, "D/E unavailable"))

    # Gate 6 — Promoters (manual check)
    if promoter_trend is None:
        r.gates.append(Gate("promoters", None,
                            "manual check: promoter pledge % + holding trend on screener.in"))
    else:
        ok = promoter_pledged == 0 and promoter_trend == "stable_or_rising"
        r.gates.append(Gate("promoters", ok,
                            f"pledged {promoter_pledged:.1f}%, trend {promoter_trend.replace('_', ' ')}"
                            + ("" if ok else " — any pledge or falling holding is a fail")))

    # Trapdoors (hard-fail overrides)
    if auditor_resigned:
        r.trapdoor.append("auditor resignation / qualified opinion")
    if dilution:
        r.trapdoor.append("repeated equity dilution")
    if tip_received:
        r.trapdoor.append("arrived as SMS/WhatsApp target-price tip")

    # ---- compute score and verdict ----
    decided = [g for g in r.gates if g.passed is not None]
    r.decided_count = len(decided)
    r.score = sum(1 for g in decided if g.passed)

    g1 = r.gates[0].passed
    g2 = r.gates[1].passed

    if r.trapdoor:
        r.verdict = "AVOID_HARD_FAIL"
        r.reasons = ["Trapdoor triggered: " + "; ".join(r.trapdoor)]
    elif r.decided_count < 4:
        r.verdict = "INSUFFICIENT_DATA"
        r.reasons = [
            "Too many gates unknown — fill data before trusting any verdict."
        ]
    elif r.score >= 5 and g1 is True:
        # All decided gates pass (including real_earnings) => strong buy candidate
        r.verdict = "BUY_CANDIDATE"
        r.reasons = [
            "Passes the facts screen. Accumulate in 2-3 tranches."
        ]
    elif (
        r.score >= 4
        and g1 is True
        and g2 is False
        and all(g.passed for g in decided if g.name != "growth")
    ):
        # Quality balance sheet & returns but growth is the only failed gate
        r.verdict = "WATCHLIST"
        r.reasons = [
            "Quality balance sheet and returns, but profit growth has stalled "
            "below 10%. Track two more quarters of results before adding."
        ]
    elif r.score >= 4:
        r.verdict = "WATCHLIST"
        r.reasons = ["Decent but has a gap — track two more quarters."]
    else:
        r.verdict = "AVOID"
        r.reasons = ["Fails the facts screen — profile of most portfolio destroyers."]
    return r


# --------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("ticker")
    ap.add_argument("--exchange", default="NSE", type=str.upper,
                    help="NSE (default) or BSE; NS/BO also accepted")
    ap.add_argument("--peers", default="",
                    help="comma-separated peer tickers (manual)")
    ap.add_argument("--llm-peers", action="store_true",
                    help="use NaraRouter -> OpenRouter -> OpenCode chain to auto-find peers")
    ap.add_argument("--llm-analyze", action="store_true",
                    help="ask LLM to interpret the verdict in plain language")
    ap.add_argument("--yes", action="store_true",
                    help="confirm the LLM API call (skips the prompt)")
    ap.add_argument("--tip-received", action="store_true")
    ap.add_argument("--auditor-resigned", action="store_true")
    ap.add_argument("--dilution", action="store_true")
    ap.add_argument("--pledged", type=float, default=0.0,
                    help="promoter pledged %%")
    ap.add_argument("--trend", choices=["stable_or_rising", "falling"],
                    default=None, help="promoter holding trend")
    ap.add_argument("--no-cache", action="store_true",
                    help="ignore the 3-hour same-day Supabase screener cache")
    a = ap.parse_args()

    exchange = a.exchange.strip().upper()
    if exchange in ("NSE", "NS"):
        exchange_label = "NSE"
        suffix = ".NS"
    elif exchange in ("BSE", "BO"):
        exchange_label = "BSE"
        suffix = ".BO"
    else:
        ap.error(f"unsupported exchange '{a.exchange}': use NSE or BSE")
    raw_ticker = a.ticker.strip().upper()
    my = raw_ticker if raw_ticker.endswith((".NS", ".BO")) else raw_ticker + suffix

    # ---------- resolve peers through the fallback chain ----------
    user_peers = [p.strip().upper() for p in a.peers.split(",") if p.strip()]
    peer_result: PeerDiscoveryResult | None = None

    query_hash = supabase_store.make_screen_cache_key(
        ticker=my,
        exchange=exchange_label,
        peers=user_peers,
        llm_peers=a.llm_peers,
        tip_received=a.tip_received,
        auditor_resigned=a.auditor_resigned,
        dilution=a.dilution,
        promoter_pledged=a.pledged,
        promoter_trend=a.trend,
        llm_analyze=a.llm_analyze,
    )
    if not a.no_cache:
        cached = load_cached_screen(query_hash)
        if cached is not None:
            c_facts, c_result, c_at, c_time = cached
            print(
                f"Using cached screener result from {c_at} "
                f"({c_time} IST, same IST date, <= 3h). Pass --no-cache to refresh.",
                file=sys.stderr,
            )
            print(json.dumps(
                {"facts": c_facts, "result": asdict(c_result)},
                indent=2,
                default=str,
            ))
            return

    if not user_peers and not a.llm_peers:
        # Nothing supplied — warn but proceed (Gate 4 will be UNKNOWN)
        peers = []
    elif user_peers and not a.llm_peers:
        # User supplied peers only: validate them and report any dropped ticker
        peer_result = validate_manual_peers(user_peers, default_suffix=suffix)
        peers = peer_result.peers
    else:
        # LLM path — show confirmation unless --yes
        proceed = True
        if not a.yes:
            if user_peers:
                ans = input(
                    "Use NaraRouter/OpenRouter/OpenCode LLM to supplement "
                    f"peers for {my}? [y/N] "
                )
                if ans.strip().lower() not in ("y", "yes"):
                    print("Peer augmentation cancelled.")
                    proceed = False
            else:
                ans = input(
                    f"Use NaraRouter/OpenRouter/OpenCode LLM to auto-find "
                    f"peers for {my}? [y/N] "
                )
                if ans.strip().lower() not in ("y", "yes"):
                    print("Peer lookup cancelled — Gate 4 will be UNKNOWN.")
                    proceed = False

        if not proceed:
            if user_peers:
                peer_result = validate_manual_peers(
                    user_peers, default_suffix=suffix
                )
                peers = peer_result.peers
            else:
                peers = []
        else:
            # Gather sector/industry from a quick yfinance probe first
            _info = _safe(lambda: yf.Ticker(my).info, {}) or {}
            peer_result = discover_peers(
                name=_info.get("longName", a.ticker),
                industry=_info.get("industry", ""),
                existing_user_peers=user_peers,
                default_suffix=suffix,
            )
            peers = peer_result.peers if peer_result.peers else []

    if peer_result is not None:
        for w in peer_result.warnings:
            print(f"   peer warning: {w}", file=sys.stderr)
        if not peers:
            print("   WARNING: no peers available; Gate 4 will be UNKNOWN.",
                  file=sys.stderr)

    # ---------- fetch & screen ----------
    facts = fetch_facts(my, peers)
    res = screen(
        facts,
        a.tip_received,
        a.auditor_resigned,
        a.dilution,
        promoter_pledged=a.pledged,
        promoter_trend=a.trend,
    )

    if peer_result is not None:
        res.peer_source = peer_result.source
        res.peer_warnings = list(peer_result.warnings)
    for w in facts.get("peer_warnings", []):
        print(f"   peer warning: {w}", file=sys.stderr)
        if w not in res.peer_warnings:
            res.peer_warnings.append(w)

    if a.llm_analyze:
        res.llm_note = llm_analyze(facts, res)

    # Save even when --no-cache was used, so a forced refresh replaces the
    # stale same-day row for subsequent normal runs.
    save_cached_screen(query_hash, my, facts, res)

    print(json.dumps({"facts": facts, "result": asdict(res)}, indent=2, default=str))


if __name__ == "__main__":
    main()
