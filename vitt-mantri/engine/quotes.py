"""Market tape: real levels for indices, FX, commodities, rates, vol.

Provider chain per symbol (all keyless/open):
1. Yahoo Finance chart API — needs the A1/A3 consent cookies, which are
   obtained by touching https://finance.yahoo.com/ first. (fc.yahoo.com no
   longer sets the A3 cookie; that was the old bootstrap and it 429'd everything.)
2. NSE allIndices API — for NIFTY 50 / BANK NIFTY / SENSEX-family rows.
3. Frankfurter (ECB) — for USDINR.
4. Otherwise None -> UI renders "n/a". Never invents a number.
"""

import requests

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

SYMBOLS = [
    ("NIFTY 50", "^NSEI"),
    ("SENSEX", "^BSESN"),
    ("BANK NIFTY", "^NSEBANK"),
    ("S&P 500", "^GSPC"),
    ("NASDAQ 100", "^NDX"),
    ("DOW", "^DJI"),
    ("USDINR", "INR=X"),
    ("BRENT", "BZ=F"),
    ("WTI", "CL=F"),
    ("US 10Y", "^TNX"),
    ("VIX", "^VIX"),
    ("GOLD", "GC=F"),
]

# NSE allIndices fallback mapping (label -> index name in the NSE payload).
NSE_INDEX_NAMES = {
    "NIFTY 50": "NIFTY 50",
    "BANK NIFTY": "NIFTY BANK",
    "NIFTY IT": "NIFTY IT",
}

_FRANKFURTER = "https://api.frankfurter.dev/v1/latest"


def _bootstrap(session):
    """Yahoo 429s keyless chart calls unless the session carries A1/A3 cookies.

    finance.yahoo.com sets them; fc.yahoo.com no longer does.
    """
    try:
        session.get("https://finance.yahoo.com/", timeout=8)
    except requests.RequestException:
        pass


def _yahoo_chart(session, symbol, timeout):
    for host in ("query1", "query2"):
        try:
            r = session.get(
                f"https://{host}.finance.yahoo.com/v8/finance/chart/{symbol}",
                params={"range": "1d", "interval": "1d"},
                timeout=timeout,
            )
            if r.status_code != 200:
                continue
            result = (r.json().get("chart") or {}).get("result") or []
            meta = (result[0] if result else {}).get("meta") or {}
            price = meta.get("regularMarketPrice")
            prev = meta.get("chartPreviousClose") or meta.get("previousClose")
            change = None
            if isinstance(price, (int, float)) and isinstance(prev, (int, float)) and prev:
                change = round((price - prev) / prev * 100, 2)
            if price is not None:
                return {"price": price, "change_pct": change}
        except (requests.RequestException, ValueError, KeyError, IndexError, TypeError):
            continue
    return None


def _nse_indices(session, timeout, cache={}):
    """NSE allIndices: {label: {"last": x, "change_pct": y}} or empty dict."""
    if "data" in cache:
        return cache["data"]
    try:
        session.get("https://www.nseindia.com/", timeout=timeout)
        r = session.get(
            "https://www.nseindia.com/api/allIndices",
            timeout=timeout,
            headers={"Referer": "https://www.nseindia.com/", "Accept": "application/json"},
        )
        if r.status_code != 200:
            cache["data"] = {}
            return {}
        rows = (r.json() or {}).get("data") or []
        out = {}
        for row in rows:
            name = row.get("index")
            last = row.get("last")
            pct = row.get("percentChange")
            if name and isinstance(last, (int, float)):
                out[name.strip().upper()] = {
                    "price": last,
                    "change_pct": pct if isinstance(pct, (int, float)) else None,
                }
        cache["data"] = out
        return out
    except (requests.RequestException, ValueError, TypeError):
        cache["data"] = {}
        return {}


def _fx_inr(session, timeout):
    """Frankfurter (ECB) USD->INR. No intraday change vs previous session."""
    try:
        r = session.get(_FRANKFURTER, params={"base": "USD", "symbols": "INR"}, timeout=timeout)
        if r.status_code != 200:
            return None
        rate = (r.json().get("rates") or {}).get("INR")
        if isinstance(rate, (int, float)):
            return {"price": round(rate, 3), "change_pct": None}
    except (requests.RequestException, ValueError, TypeError):
        pass
    return None


def fetch_tape(timeout=6):
    session = requests.Session()
    session.headers.update(_HEADERS)
    _bootstrap(session)
    tape = []
    for label, symbol in SYMBOLS:
        row = _yahoo_chart(session, symbol, timeout)
        if row is None:
            nse = _nse_indices(session, timeout)
            hit = nse.get(NSE_INDEX_NAMES.get(label, ""), {})
            if hit.get("price") is not None:
                row = {"price": hit["price"], "change_pct": hit.get("change_pct")}
        if row is None and label == "USDINR":
            row = _fx_inr(session, timeout)
        if row is None:
            row = {"price": None, "change_pct": None}
        tape.append({"label": label, "symbol": symbol, **row})
    return tape
