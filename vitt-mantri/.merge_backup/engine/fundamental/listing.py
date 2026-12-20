"""Batch screening helpers for the fundamental listing page.

The single-stock screen uses user/LLM-supplied peers. For a universe-wide
listing, peers are inferred from the same yfinance industry group inside the
screened universe, which keeps the batch run fast and deterministic.
"""

from __future__ import annotations

import csv
import io
import json
import re
import sys
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Callable

import yfinance as yf

from .screener import build_facts, screen


IST = timezone(timedelta(hours=5, minutes=30), name="IST")

ALLOWED_VERDICTS = {
    "BUY_CANDIDATE",
    "WATCHLIST",
    "AVOID",
    "AVOID_HARD_FAIL",
    "INSUFFICIENT_DATA",
}


NSE_INDEX_FILES = {
    "NIFTY 50": "ind_nifty50list.csv",
    "NIFTY 100": "ind_nifty100list.csv",
    "NIFTY 500": "ind_nifty500list.csv",
}

_NSE_ARCHIVES = (
    "https://archives.nseindia.com/content/indices/",
    "https://nsearchives.nseindia.com/content/indices/",
)


def normalize_symbol(symbol: str) -> str:
    s = symbol.strip().upper()
    if not s:
        return ""
    if s.endswith((".NS", ".BO")):
        return s
    return s + ".NS"


def fetch_index_constituents(index_name: str) -> list[dict]:
    """Download the current NSE index constituents as [{symbol, company, nse_industry}].

    Always fetched live from the NSE archive CSVs on every call — no cached or
    hardcoded stock list — so additions/removals by NSE are picked up on the
    next listing run.
    """
    filename = NSE_INDEX_FILES.get(index_name)
    if not filename:
        raise ValueError(f"unsupported NSE index: {index_name}")
    last_err: Exception | None = None
    for base in _NSE_ARCHIVES:
        url = base + filename
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0",
                    "Accept": "text/csv,*/*",
                },
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                text = resp.read().decode("utf-8-sig", errors="replace")
            rows = list(csv.DictReader(io.StringIO(text)))
            out: list[dict] = []
            for row in rows:
                symbol = (row.get("Symbol") or "").strip().upper()
                if not symbol:
                    continue
                out.append({
                    "symbol": symbol,
                    "company": (row.get("Company Name") or "").strip(),
                    "nse_industry": (row.get("Industry") or "").strip(),
                })
            if out:
                return out
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"could not fetch {index_name} constituents: {last_err}")


def _fetch_raw(symbol: str) -> dict:
    """Fetch fresh yfinance data for one symbol (never cached across runs)."""
    t = yf.Ticker(symbol)
    try:
        info = t.info or {}
    except Exception:
        info = {}
    try:
        fin = t.financials
    except Exception:
        fin = None
    try:
        cf = t.cashflow
    except Exception:
        cf = None
    return {"info": info, "financials": fin, "cashflow": cf}


def current_listing_slot(now: datetime | None = None) -> str:
    """Return 'morning' before 12:30 IST, else 'evening'."""
    now_ist = (now or datetime.now(timezone.utc)).astimezone(IST)
    return "morning" if (now_ist.hour, now_ist.minute) < (12, 30) else "evening"


def _gate_status(result, facts: dict, gate_name: str) -> str:
    for gate in result.gates:
        if gate.name != gate_name:
            continue
        if gate.passed is True:
            return "PASS"
        if gate.passed is False:
            return "FAIL"
        if gate_name == "balance_sheet" and facts.get("is_bank"):
            return "SKIPPED"
        return "UNKNOWN"
    return "UNKNOWN"


def _build_row(facts: dict, result, peer_pes: list[float]) -> dict:
    pe = facts.get("pe")
    roe = facts.get("roe")
    np_ = facts.get("net_profit")
    ocf = facts.get("op_cf")
    price = facts.get("price")
    peer_avg = sum(peer_pes) / len(peer_pes) if peer_pes else None
    return {
        "Ticker": facts["ticker"],
        "Company": facts["name"],
        "Industry": facts.get("industry") or "",
        "Sector": facts.get("sector") or "",
        "Price": round(float(price), 2) if isinstance(price, (int, float)) else None,
        "Passed": result.score,
        "Decided": result.decided_count,
        "Verdict": result.verdict,
        "LLM verdict": "",
        "LLM reason": "",
        "Real earnings": _gate_status(result, facts, "real_earnings"),
        "Growth": _gate_status(result, facts, "growth"),
        "ROE gate": _gate_status(result, facts, "returns"),
        "Valuation": _gate_status(result, facts, "valuation"),
        "Balance sheet": _gate_status(result, facts, "balance_sheet"),
        "Promoters": _gate_status(result, facts, "promoters"),
        "P/E": round(pe, 2) if isinstance(pe, (int, float)) else None,
        "Peer avg P/E": round(peer_avg, 2) if peer_avg is not None else None,
        "Peers used": len(peer_pes),
        "ROE %": round(roe * 100, 2) if isinstance(roe, (int, float)) else None,
        "D/E %": round(facts["debt_to_equity"], 2)
        if isinstance(facts.get("debt_to_equity"), (int, float)) else None,
        "3Y profit CAGR %": round(facts["profit_cagr_3y"], 2)
        if isinstance(facts.get("profit_cagr_3y"), (int, float)) else None,
        "OCF/NP": round(ocf / np_, 2)
        if isinstance(np_, (int, float)) and np_ > 0
        and isinstance(ocf, (int, float)) else None,
        "Peer source": "industry group" if peer_pes else "none",
        "Reasons": "; ".join(result.reasons),
    }


def screen_universe(
    symbols: list[str],
    progress_cb: Callable[[int, int, str, str | None], None] | None = None,
    max_workers: int = 8,
) -> tuple[list[dict], list[dict]]:
    """Fetch, peer-group and screen symbols.

    Returns (rows, errors). Rows contain one dict per successfully processed
    symbol; errors contain symbols whose data could not be fetched.
    """
    normalized: list[str] = []
    seen: set[str] = set()
    for raw_symbol in symbols:
        symbol = normalize_symbol(raw_symbol)
        if symbol and symbol not in seen:
            seen.add(symbol)
            normalized.append(symbol)

    total = len(normalized)
    raw_data: dict[str, dict] = {}
    errors: list[dict] = []
    done = 0

    def fetch_one(symbol: str) -> dict:
        data = _fetch_raw(symbol)
        info = data["info"] or {}
        if not (info.get("shortName") or info.get("longName")):
            raise RuntimeError("not found / no quote data")
        return data

    with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
        futures = {pool.submit(fetch_one, sym): sym for sym in normalized}
        for future in as_completed(futures):
            symbol = futures[future]
            err: str | None = None
            try:
                raw_data[symbol] = future.result()
            except Exception as exc:
                err = str(exc).splitlines()[0][:200]
                errors.append({"Ticker": symbol, "Error": err})
            done += 1
            if progress_cb is not None:
                progress_cb(done, total, symbol, err)

    groups: dict[str, list[str]] = defaultdict(list)
    industry_keys: dict[str, str] = {}
    for symbol, data in raw_data.items():
        info = data["info"]
        key = (
            info.get("industry")
            or info.get("sector")
            or "unknown"
        ).strip().lower()
        industry_keys[symbol] = key
        groups[key].append(symbol)

    rows: list[dict] = []
    for symbol, data in raw_data.items():
        info = data["info"]
        key = industry_keys[symbol]
        peer_pes: list[float] = []
        for other in groups.get(key, []):
            if other == symbol:
                continue
            other_pe = (raw_data[other]["info"] or {}).get("trailingPE")
            if isinstance(other_pe, (int, float)) and other_pe > 0:
                peer_pes.append(float(other_pe))
        facts = build_facts(
            symbol,
            info,
            data["financials"],
            data["cashflow"],
            peer_pes=peer_pes,
        )
        result = screen(facts)
        result.peer_source = "industry_group" if peer_pes else "none"
        rows.append(_build_row(facts, result, peer_pes))

    rows.sort(
        key=lambda row: (
            -int(row["Passed"]),
            -int(row["Decided"]),
            row["Peers used"] == 0,
            row["P/E"] if isinstance(row["P/E"], (int, float)) else float("inf"),
        )
    )
    errors.sort(key=lambda row: row["Ticker"])
    return rows, errors


# ------------------------------------------------------- LLM reconfirmation

def _fmt_num(value) -> str:
    if isinstance(value, (int, float)):
        return f"{value:.2f}"
    return "NA"


def _row_gate_summary(row: dict) -> str:
    pairs = (
        ("real_earnings", row.get("Real earnings")),
        ("growth", row.get("Growth")),
        ("returns", row.get("ROE gate")),
        ("valuation", row.get("Valuation")),
        ("balance_sheet", row.get("Balance sheet")),
        ("promoters", row.get("Promoters")),
    )
    return ",".join(f"{name}={status}" for name, status in pairs if status)


def _parse_reconfirm_response(raw: str) -> list[dict]:
    text = (raw or "").strip()
    if not text:
        return []
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```$", "", text)
    data = None
    try:
        data = json.loads(text)
    except Exception:
        start = text.find("[")
        end = text.rfind("]")
        if start != -1 and end > start:
            try:
                data = json.loads(text[start : end + 1])
            except Exception:
                data = None
    if isinstance(data, dict):
        if "ticker" in data:
            data = [data]
        else:
            for key in ("results", "stocks", "verdicts", "data"):
                if isinstance(data.get(key), list):
                    data = data[key]
                    break
            else:
                data = []
    if not isinstance(data, list):
        return []

    parsed: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        ticker = str(item.get("ticker") or item.get("symbol") or "").strip().upper()
        verdict = (
            str(item.get("verdict") or item.get("recommendation") or "")
            .strip()
            .upper()
            .replace(" ", "_")
        )
        reason = str(item.get("reason") or item.get("rationale") or "").strip()
        if not ticker or verdict not in ALLOWED_VERDICTS:
            continue
        parsed.append({
            "ticker": ticker,
            "verdict": verdict,
            "reason": reason[:280],
        })
    return parsed


def reconfirm_verdicts(
    rows: list[dict],
    *,
    min_passed: int = 5,
    batch_size: int = 12,
    max_rows: int = 200,
    provider: str | None = None,
) -> int:
    """Ask the LLM chain to reconfirm the screener verdict for qualifying rows.

    Mutates rows by setting 'LLM verdict' and 'LLM reason'. Failures are
    non-fatal and leave those fields blank. Returns the number reconfirmed.
    """
    from .peer_discovery import llm_call

    for row in rows:
        row.setdefault("LLM verdict", "")
        row.setdefault("LLM reason", "")

    targets = [
        row for row in rows
        if int(row.get("Passed") or 0) >= min_passed
    ][:max_rows]
    if not targets:
        return 0

    confirmed = 0
    batch_size = max(1, batch_size)
    for start in range(0, len(targets), batch_size):
        batch = targets[start : start + batch_size]
        stock_lines = []
        for idx, row in enumerate(batch, 1):
            ticker = str(row.get("Ticker") or "").upper()
            reasons = str(row.get("Reasons") or "")[:120]
            stock_lines.append(
                f"{idx}. {ticker} | screen={row.get('Verdict', '')} | "
                f"{int(row.get('Passed') or 0)}/{int(row.get('Decided') or 0)} gates | "
                f"gates: {_row_gate_summary(row)} | "
                f"P/E={_fmt_num(row.get('P/E'))} vs peer={_fmt_num(row.get('Peer avg P/E'))} | "
                f"ROE={_fmt_num(row.get('ROE %'))}% | D/E={_fmt_num(row.get('D/E %'))}% | "
                f"3Y CAGR={_fmt_num(row.get('3Y profit CAGR %'))}% | "
                f"OCF/NP={_fmt_num(row.get('OCF/NP'))} | reasons: {reasons}"
            )
        prompt = (
            "You are a conservative fundamental analyst. Reconfirm the 6-gate screener "
            "verdict for each Indian stock below.\n"
            "Verdict rules:\n"
            "- BUY_CANDIDATE: 5+ gates passed including real_earnings, no trapdoor.\n"
            "- WATCHLIST: 4 gates passed, or a quality business with one failed gate.\n"
            "- AVOID: 3 or fewer gates passed.\n"
            "- AVOID_HARD_FAIL: trapdoor triggered.\n"
            "- INSUFFICIENT_DATA: fewer than 4 gates determined.\n"
            "The gate PASS/FAIL values supplied below are authoritative — do NOT turn a "
            "PASS gate into FAIL or vice versa. For example valuation=PASS means P/E is "
            "within the screener's 1.25x peer-average limit. Reconfirm only whether the "
            "screen verdict label is consistent with the supplied gates and reasons; "
            "return the same verdict unless the label contradicts the rules. Promoters "
            "gate is always UNKNOWN in batch mode (manual check); never fail a stock "
            "solely because of it. Use ONLY the supplied data; do not invent numbers.\n"
            "Return ONLY a JSON array, one object per stock in the same order, with keys "
            'ticker, verdict, reason. Example: [{"ticker":"TCS.NS","verdict":"WATCHLIST",'
            '"reason":"Short reason in <=20 words."}]\n'
            "Stocks:\n"
            + "\n".join(stock_lines)
        )
        max_tokens = min(2400, max(400, 120 * len(batch)))
        try:
            raw = llm_call(prompt, max_tokens=max_tokens, provider=provider)
        except Exception as exc:
            detail = str(exc).replace("\n", " ").strip()[:200]
            print(
                f"   LLM reconfirmation failed for batch {start // batch_size + 1}: {detail}",
                file=sys.stderr,
            )
            continue
        parsed = _parse_reconfirm_response(raw)
        if not parsed:
            snippet = raw.replace("\n", " ").strip()[:200]
            print(
                f"   LLM reconfirmation batch {start // batch_size + 1} returned no "
                f"parseable verdicts: {snippet}",
                file=sys.stderr,
            )
            continue
        by_symbol: dict[str, dict] = {}
        for item in parsed:
            sym = item["ticker"]
            by_symbol[sym] = item
            by_symbol.setdefault(sym.split(".")[0], item)
        for row in batch:
            ticker = str(row.get("Ticker") or "").upper()
            item = by_symbol.get(ticker) or by_symbol.get(ticker.split(".")[0])
            if item:
                row["LLM verdict"] = item["verdict"]
                row["LLM reason"] = item["reason"]
                confirmed += 1
        print(
            f"   LLM reconfirmed batch {start // batch_size + 1}: "
            f"{len(parsed)} parsed ({confirmed}/{len(targets)} total)",
            file=sys.stderr,
        )
    return confirmed
