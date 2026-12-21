"""Supabase persistence helpers for screener and listing snapshots.

Supports either:
  - Supabase REST/PostgREST using SUPABASE_URL + SUPABASE_SERVICE_KEY
  - Direct Postgres using SUPABASE_DB_URL or SUPABASE_DB_PASSWORD (+ host defaults)

Two small, date-partitioned-by-column tables are used:
  - public.screener_snapshots : cached single-stock screens for 3h same-day reuse
  - public.listing_snapshots  : morning/evening batch listing snapshots
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30), name="IST")

DEFAULT_SUPABASE_HOST = "db.sfshqukwdwqyizkbvxbc.supabase.co"
DEFAULT_SUPABASE_PROJECT_URL = "https://sfshqukwdwqyizkbvxbc.supabase.co"
DEFAULT_SUPABASE_PORT = "5432"
DEFAULT_SUPABASE_DB = "postgres"
DEFAULT_SUPABASE_USER = "postgres"

LISTING_SLOTS = ("morning", "evening")

SCHEMA_STATEMENTS = (
    """
    create table if not exists public.screener_snapshots (
        query_hash     char(64) not null,
        screened_date  date not null,
        screened_at    timestamptz not null default now(),
        screened_time  text not null default '',
        ticker         text not null,
        facts          jsonb not null,
        result         jsonb not null,
        primary key (query_hash, screened_date)
    )
    """,
    """
    alter table public.screener_snapshots
        add column if not exists screened_time text not null default ''
    """,
    """
    update public.screener_snapshots
    set screened_time = to_char(screened_at at time zone 'Asia/Kolkata', 'HH24:MI:SS')
    where screened_time is null or screened_time = ''
    """,
    """
    create index if not exists screener_snapshots_date_idx
        on public.screener_snapshots (screened_date)
    """,
    """
    create index if not exists screener_snapshots_at_idx
        on public.screener_snapshots (screened_at desc)
    """,
    """
    create table if not exists public.listing_snapshots (
        universe        text not null,
        snapshot_date   date not null,
        slot            text not null check (slot in ('morning', 'evening')),
        snapshot_time   text not null default '',
        ticker          text not null,
        company         text not null default '',
        sector          text not null default '',
        industry        text not null default '',
        price           numeric(14, 2),
        passed          smallint not null default 0,
        decided         smallint not null default 0,
        verdict         text not null default '',
        llm_verdict     text not null default '',
        llm_reason      text not null default '',
        pe              numeric(10, 2),
        peer_avg_pe     numeric(10, 2),
        peers_used      smallint not null default 0,
        roe_pct         numeric(8, 2),
        de_pct          numeric(8, 2),
        profit_cagr_3y  numeric(8, 2),
        ocf_np          numeric(8, 2),
        gates           jsonb not null default '{}'::jsonb,
        reasons         text not null default '',
        run_at          timestamptz not null default now(),
        primary key (universe, snapshot_date, slot, ticker)
    )
    """,
    """
    alter table public.listing_snapshots
        add column if not exists snapshot_time text not null default ''
    """,
    """
    update public.listing_snapshots
    set snapshot_time = to_char(run_at at time zone 'Asia/Kolkata', 'HH24:MI:SS')
    where snapshot_time is null or snapshot_time = ''
    """,
    """
    create index if not exists listing_snapshots_latest_idx
        on public.listing_snapshots (universe, snapshot_date desc, slot desc)
    """,
    """
    create index if not exists listing_snapshots_date_idx
        on public.listing_snapshots (snapshot_date)
    """,
    """
    create table if not exists public.trend_snapshots (
        snapshot_date   date not null,
        run_at          timestamptz not null default now(),
        snapshot_time   text not null default '',
        ticker          text not null,
        trade_date      date not null,
        close           numeric(14, 4),
        dma_20          numeric(14, 4),
        dma_50          numeric(14, 4),
        rsi_14          numeric(8, 2),
        regime          text not null default '',
        signal          text not null default '',
        primary key (snapshot_date, ticker)
    )
    """,
    """
    create index if not exists trend_snapshots_date_idx
        on public.trend_snapshots (snapshot_date desc)
    """,
    """
    create index if not exists trend_snapshots_ticker_idx
        on public.trend_snapshots (ticker, snapshot_date desc)
    """,
)


def _env(name: str) -> str:
    return os.environ.get(name, "").strip().strip("\"'")


def supabase_url() -> str:
    url = _env("SUPABASE_URL")
    if url:
        return url.rstrip("/")
    host = _env("SUPABASE_DB_HOST") or _env("SUPABASE_HOST") or DEFAULT_SUPABASE_HOST
    if host.startswith("db."):
        return "https://" + host[3:]
    return DEFAULT_SUPABASE_PROJECT_URL


def supabase_key() -> str:
    for name in (
        "SUPABASE_SERVICE_KEY",
        "SUPABASE_SERVICE_ROLE_KEY",
        "SUPABASE_ANON_KEY",
        "SUPABASE_KEY",
        "SUPABASE_PUBLISHABLE_KEY",
    ):
        value = _env(name)
        if value:
            return value
    return ""


def supabase_dsn() -> str:
    # Prefer individual SUPABASE_DB_* vars over DATABASE_URL, because DATABASE_URL
    # is often misconfigured (wrong host/user) and points at the IPv6-only direct
    # host instead of the IPv4 Supavisor pooler.
    password = (
        _env("SUPABASE_DB_PASSWORD")
        or _env("POSTGRES_PASSWORD")
        or _env("PGPASSWORD")
    )
    if not password:
        return ""
    host = _env("SUPABASE_DB_HOST") or _env("SUPABASE_HOST") or DEFAULT_SUPABASE_HOST
    port = _env("SUPABASE_DB_PORT") or DEFAULT_SUPABASE_PORT
    database = _env("SUPABASE_DB_NAME") or DEFAULT_SUPABASE_DB
    user = _env("SUPABASE_DB_USER") or DEFAULT_SUPABASE_USER
    user_q = urllib.parse.quote(user, safe="")
    pass_q = urllib.parse.quote(password, safe="")
    return f"postgresql://{user_q}:{pass_q}@{host}:{port}/{database}?sslmode=require"


def has_rest_config() -> bool:
    return bool(supabase_url() and supabase_key())


def has_db_config() -> bool:
    return bool(supabase_dsn())


def is_configured() -> bool:
    return has_rest_config() or has_db_config()


def _sanitize_json(value):
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): _sanitize_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json(v) for v in value]
    if hasattr(value, "item"):
        try:
            return _sanitize_json(value.item())
        except Exception:
            pass
    return str(value)


def _request(
    method: str,
    path: str,
    *,
    params: dict | None = None,
    payload=None,
    prefer: str | None = None,
    return_headers: bool = False,
):
    url = supabase_url() + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    key = supabase_key()
    headers = {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if prefer:
        headers["Prefer"] = prefer
    data = None
    if payload is not None:
        data = json.dumps(_sanitize_json(payload), allow_nan=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    response_headers: dict[str, str] = {}
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            if return_headers:
                response_headers = {
                    str(name).lower(): str(value)
                    for name, value in resp.headers.items()
                }
        parsed = json.loads(raw.decode("utf-8")) if raw else None
        if return_headers:
            return parsed, response_headers
        return parsed
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:400]
        except Exception:
            pass
        raise RuntimeError(f"Supabase {method} {path} failed: {exc.code} {body}") from exc
    except Exception as exc:
        raise RuntimeError(f"Supabase {method} {path} failed: {exc}") from exc


def _db_connect():
    try:
        import psycopg
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError(
            "psycopg is not installed. Run: pip install 'psycopg[binary]>=3.1'"
        ) from exc
    return psycopg.connect(supabase_dsn(), connect_timeout=15)


def ensure_schema() -> dict:
    """Create both snapshot tables and indexes if they do not exist.

    Requires direct Postgres configuration (SUPABASE_DB_PASSWORD or
    SUPABASE_DB_URL) because Supabase REST/PostgREST cannot run DDL.
    """
    if not has_db_config():
        raise RuntimeError(
            "Direct Postgres config is required to create tables. Set "
            "SUPABASE_DB_PASSWORD or SUPABASE_DB_URL in .env (host/port/db/user "
            "default to the project's Supabase database)."
        )
    with _db_connect() as conn:
        with conn.cursor() as cur:
            for statement in SCHEMA_STATEMENTS:
                cur.execute(statement)
            cur.execute(
                """
                select table_name
                from information_schema.tables
                where table_schema = 'public'
                  and table_name in ('screener_snapshots', 'listing_snapshots', 'trend_snapshots')
                order by table_name
                """
            )
            tables = [row[0] for row in cur.fetchall()]
        conn.commit()
    return {"tables": tables, "statements": len(SCHEMA_STATEMENTS)}



# ------------------------------------------------------------------ trend snapshots

def latest_row_per_ticker(rows: list[dict]) -> list[dict]:
    """Collapse a multi-date history feed to the newest row per ticker.

    trend_snapshots is keyed by (snapshot_date, ticker): exactly one row per
    ticker per snapshot. The ingestion pipeline returns the full OHLC history
    (one row per trade date), so without this collapse every insert collides on
    the primary key and the whole snapshot is lost.
    """
    latest: dict[str, dict] = {}
    for r in rows:
        ticker = str(r.get("ticker") or "").strip()
        if not ticker:
            continue
        trade_date = str(r.get("trade_date") or "")
        current = latest.get(ticker)
        if current is None or trade_date >= str(current.get("trade_date") or ""):
            latest[ticker] = r
    return list(latest.values())


def save_trend_snapshot(
    rows: list[dict],
    snapshot_date: str | None = None,
    run_at: str | None = None,
) -> dict:
    if not is_configured():
        raise RuntimeError(
            "Supabase is not configured. Set SUPABASE_URL + SUPABASE_SERVICE_KEY "
            "or SUPABASE_DB_URL/SUPABASE_DB_PASSWORD."
        )
    now_ist = datetime.now(IST)
    snapshot_date = snapshot_date or now_ist.date().isoformat()
    run_at = run_at or now_ist.astimezone(timezone.utc).isoformat()
    snapshot_time = _time_from_ts(run_at) or now_ist.strftime("%H:%M:%S")

    docs = []
    for r in latest_row_per_ticker(rows):
        docs.append({
            "snapshot_date": snapshot_date,
            "snapshot_time": snapshot_time,
            "ticker": r.get("ticker", ""),
            "trade_date": str(r.get("trade_date", "")),
            "close": r.get("close"),
            "dma_20": r.get("dma_20"),
            "dma_50": r.get("dma_50"),
            "rsi_14": r.get("rsi_14"),
            "regime": r.get("regime", ""),
            "signal": r.get("signal", ""),
            "run_at": run_at,
        })
    if not docs:
        raise RuntimeError(
            "Refusing to save an empty trend snapshot (previous snapshot kept)."
        )

    if has_rest_config():
        _request(
            "DELETE",
            "/rest/v1/trend_snapshots",
            params={"snapshot_date": f"eq.{snapshot_date}"},
            prefer="return=minimal",
        )
        for start in range(0, len(docs), 200):
            _request(
                "POST",
                "/rest/v1/trend_snapshots",
                params={
                    "on_conflict": "snapshot_date,ticker",
                },
                payload=docs[start : start + 200],
                prefer="resolution=merge-duplicates,return=minimal",
            )
        return {
            "snapshot_date": snapshot_date,
            "snapshot_time": snapshot_time,
            "run_at": run_at,
            "row_count": len(docs),
        }

    with _db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                delete from public.trend_snapshots
                where snapshot_date = %s
                """,
                (snapshot_date,),
            )
            cols = [
                "snapshot_date", "snapshot_time", "ticker", "trade_date",
                "close", "dma_20", "dma_50", "rsi_14", "regime", "signal",
                "run_at",
            ]
            placeholders = ", ".join("%s" for _ in cols)
            values = []
            for d in docs:
                values.append((
                    d["snapshot_date"],
                    d["snapshot_time"],
                    d["ticker"],
                    d["trade_date"],
                    d["close"],
                    d["dma_20"],
                    d["dma_50"],
                    d["rsi_14"],
                    d["regime"],
                    d["signal"],
                    d["run_at"],
                ))
            if values:
                cur.executemany(
                    f"""
                    insert into public.trend_snapshots ({', '.join(cols)})
                    values ({placeholders})
                    on conflict (snapshot_date, ticker) do update set
                        snapshot_time = excluded.snapshot_time,
                        trade_date    = excluded.trade_date,
                        close         = excluded.close,
                        dma_20        = excluded.dma_20,
                        dma_50        = excluded.dma_50,
                        rsi_14        = excluded.rsi_14,
                        regime        = excluded.regime,
                        signal        = excluded.signal,
                        run_at        = excluded.run_at
                    """,
                    values,
                )
        conn.commit()
    return {
        "snapshot_date": snapshot_date,
        "snapshot_time": snapshot_time,
        "run_at": run_at,
        "row_count": len(docs),
    }



def save_trend_snapshot_history(
    rows: list[dict],
    days: int = 30,
    run_at: str | None = None,
) -> dict:
    """Seed one snapshot per trade date from a full-history ingest.

    The daily job only ever writes the current session, so a fresh install has
    a single date and nothing to compare. This writes the trailing ``days``
    trade dates as their own snapshots (snapshot_date == trade_date), which is
    the honest mapping: each row is that session's close/regime as computed
    from the same indicator pipeline.

    Postgres path is one DELETE + one executemany, not per-date round trips:
    30 separate save_trend_snapshot() calls against the remote pooler took
    minutes and timed out the UI's polling loop.
    """
    if not is_configured():
        raise RuntimeError(
            "Supabase is not configured. Set SUPABASE_URL + SUPABASE_SERVICE_KEY "
            "or SUPABASE_DB_URL/SUPABASE_DB_PASSWORD."
        )
    days = max(1, int(days))
    now_ist = datetime.now(IST)
    run_at = run_at or now_ist.astimezone(timezone.utc).isoformat()
    snapshot_time = _time_from_ts(run_at) or now_ist.strftime("%H:%M:%S")

    by_date: dict[str, dict[str, dict]] = {}
    for r in rows:
        ticker = str(r.get("ticker") or "").strip()
        trade_date = str(r.get("trade_date") or "").strip()
        if not ticker or not trade_date:
            continue
        by_date.setdefault(trade_date, {})[ticker] = r

    trade_dates = sorted(by_date)[-days:]
    if not trade_dates:
        return {"snapshot_dates": [], "date_count": 0, "row_count": 0, "failures": []}

    if has_rest_config():
        saved: list[str] = []
        failures: list[str] = []
        for trade_date in trade_dates:
            try:
                save_trend_snapshot(
                    list(by_date[trade_date].values()),
                    snapshot_date=trade_date,
                    run_at=run_at,
                )
                saved.append(trade_date)
            except Exception as exc:  # keep going; one bad date must not kill the seed
                failures.append(f"{trade_date}: {exc}")
        return {
            "snapshot_dates": saved,
            "date_count": len(saved),
            "row_count": sum(len(by_date[d]) for d in saved),
            "failures": failures,
        }

    values = []
    for trade_date in trade_dates:
        for r in by_date[trade_date].values():
            values.append((
                trade_date,
                snapshot_time,
                r.get("ticker", ""),
                trade_date,
                r.get("close"),
                r.get("dma_20"),
                r.get("dma_50"),
                r.get("rsi_14"),
                r.get("regime", ""),
                r.get("signal", ""),
                run_at,
            ))

    with _db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "delete from public.trend_snapshots where snapshot_date = any(%s)",
                (trade_dates,),
            )
            cur.executemany(
                """
                insert into public.trend_snapshots (
                    snapshot_date, snapshot_time, ticker, trade_date, close,
                    dma_20, dma_50, rsi_14, regime, signal, run_at
                )
                values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                on conflict (snapshot_date, ticker) do update set
                    snapshot_time = excluded.snapshot_time,
                    trade_date    = excluded.trade_date,
                    close         = excluded.close,
                    dma_20        = excluded.dma_20,
                    dma_50        = excluded.dma_50,
                    rsi_14        = excluded.rsi_14,
                    regime        = excluded.regime,
                    signal        = excluded.signal,
                    run_at        = excluded.run_at
                """,
                values,
            )
        conn.commit()

    return {
        "snapshot_dates": trade_dates,
        "date_count": len(trade_dates),
        "row_count": len(values),
        "failures": [],
    }


# ------------------------------------------------------------------ trend snapshots (read)

def get_latest_trend(ticker: str) -> list[dict]:
    """Return the latest trend row for a ticker from Supabase."""
    if not is_configured():
        return []
    if has_rest_config():
        try:
            data = _request(
                "GET",
                "/rest/v1/trend_snapshots",
                params={"ticker": f"eq.{ticker}", "order": "snapshot_date.desc", "limit": "1"},
            )
            return data or []
        except Exception:
            return []
    with _db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT snapshot_date, snapshot_time, ticker, trade_date, close,
                       dma_20, dma_50, rsi_14, regime, signal, run_at
                FROM public.trend_snapshots
                WHERE ticker = %s
                ORDER BY snapshot_date DESC, trade_date DESC
                LIMIT 1
                """,
                (ticker,),
            )
            cols = [desc[0] for desc in cur.description]
            rows = cur.fetchall()
    return [dict(zip(cols, row)) for row in rows]


def get_trend_history(
    ticker: str,
    start_date: str | None = None,
    end_date: str | None = None,
) -> list[dict]:
    """Return trend history for a ticker from Supabase."""
    if not is_configured():
        return []
    if has_rest_config():
        try:
            params = {"ticker": f"eq.{ticker}", "order": "trade_date.asc"}
            if start_date:
                params["trade_date"] = f"gte.{start_date}"
            if end_date:
                # need a second param for lte; rest.v1 handles one filter per key,
                # so combine via operator on the same key isn't directly supported.
                # Use a single combined filter via trade_date range.
                pass
            data = _request("GET", "/rest/v1/trend_snapshots", params=params)
            rows = data or []
            if end_date:
                rows = [r for r in rows if str(r.get("trade_date", "")) <= end_date]
            return rows
        except Exception:
            return []
    with _db_connect() as conn:
        with conn.cursor() as cur:
            query = """
                SELECT snapshot_date, snapshot_time, ticker, trade_date, close,
                       dma_20, dma_50, rsi_14, regime, signal, run_at
                FROM public.trend_snapshots
                WHERE ticker = %s
            """
            params: list = [ticker]
            if start_date:
                query += " AND trade_date >= %s"
                params.append(start_date)
            if end_date:
                query += " AND trade_date <= %s"
                params.append(end_date)
            query += " ORDER BY trade_date ASC"
            cur.execute(query, tuple(params))
            cols = [desc[0] for desc in cur.description]
            rows = cur.fetchall()
    return [dict(zip(cols, row)) for row in rows]


# ------------------------------------------------------------------ screener

def make_screen_cache_key(
    *,
    ticker: str,
    exchange: str,
    peers: list[str] | None,
    llm_peers: bool,
    tip_received: bool,
    auditor_resigned: bool,
    dilution: bool,
    promoter_pledged: float,
    promoter_trend: str | None,
    llm_analyze: bool,
) -> str:
    canonical = {
        "ticker": ticker.strip().upper(),
        "exchange": exchange.strip().upper(),
        "peers": sorted(p.strip().upper() for p in (peers or []) if p.strip()),
        "llm_peers": bool(llm_peers),
        "tip_received": bool(tip_received),
        "auditor_resigned": bool(auditor_resigned),
        "dilution": bool(dilution),
        "promoter_pledged": float(promoter_pledged or 0.0),
        "promoter_trend": promoter_trend,
        "llm_analyze": bool(llm_analyze),
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _parse_ts(value) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        ts = str(value).strip()
        if ts.endswith("Z"):
            ts = ts[:-1] + "+00:00"
        dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _time_from_ts(value) -> str:
    """Format a timestamp as IST HH:MM:SS (hh24:mi:ss)."""
    if not value:
        return ""
    try:
        return _parse_ts(value).astimezone(IST).strftime("%H:%M:%S")
    except Exception:
        return ""


def get_recent_screener(
    query_hash: str,
    max_age_hours: float = 3.0,
    now: datetime | None = None,
) -> dict | None:
    """Return same-IST-date cached screen if age <= max_age_hours."""
    if not is_configured():
        return None
    now_ist = (now or datetime.now(timezone.utc)).astimezone(IST)
    screened_date = now_ist.date().isoformat()
    now_utc = now_ist.astimezone(timezone.utc)

    row = None
    if has_rest_config():
        rows = _request(
            "GET",
            "/rest/v1/screener_snapshots",
            params={
                "query_hash": f"eq.{query_hash}",
                "screened_date": f"eq.{screened_date}",
                "select": "screened_at,screened_time,ticker,facts,result",
                "order": "screened_at.desc",
                "limit": "1",
            },
        )
        row = rows[0] if rows else None
    else:
        with _db_connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    select screened_at, screened_time, ticker, facts, result
                    from public.screener_snapshots
                    where query_hash = %s and screened_date = %s
                    order by screened_at desc
                    limit 1
                    """,
                    (query_hash, screened_date),
                )
                row = cur.fetchone()
    if not row:
        return None

    if isinstance(row, dict):
        screened_at = row.get("screened_at")
        screened_time = row.get("screened_time")
        ticker, facts, result = (
            row.get("ticker"),
            row.get("facts"),
            row.get("result"),
        )
    else:
        screened_at, screened_time, ticker, facts, result = row

    try:
        age = now_utc - _parse_ts(screened_at)
    except Exception:
        return None
    if age < timedelta(0) or age > timedelta(hours=max_age_hours):
        return None
    return {
        "screened_at": screened_at.isoformat() if isinstance(screened_at, datetime) else str(screened_at),
        "screened_time": str(screened_time) if screened_time else _time_from_ts(screened_at),
        "screened_date": screened_date,
        "ticker": ticker,
        "facts": facts,
        "result": result,
    }


def save_screener(
    query_hash: str,
    ticker: str,
    facts: dict,
    result: dict,
    now: datetime | None = None,
) -> None:
    if not is_configured():
        return
    now_ist = (now or datetime.now(timezone.utc)).astimezone(IST)
    row = {
        "query_hash": query_hash,
        "screened_date": now_ist.date().isoformat(),
        "screened_at": now_ist.astimezone(timezone.utc).isoformat(),
        "screened_time": now_ist.strftime("%H:%M:%S"),
        "ticker": ticker,
        "facts": _sanitize_json(facts),
        "result": _sanitize_json(result),
    }
    if has_rest_config():
        _request(
            "POST",
            "/rest/v1/screener_snapshots",
            params={"on_conflict": "query_hash,screened_date"},
            payload=row,
            prefer="resolution=merge-duplicates,return=minimal",
        )
        return
    with _db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                insert into public.screener_snapshots
                    (query_hash, screened_date, screened_at, screened_time,
                     ticker, facts, result)
                values (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb)
                on conflict (query_hash, screened_date) do update set
                    screened_at = excluded.screened_at,
                    screened_time = excluded.screened_time,
                    ticker = excluded.ticker,
                    facts = excluded.facts,
                    result = excluded.result
                """,
                (
                    row["query_hash"],
                    row["screened_date"],
                    row["screened_at"],
                    row["screened_time"],
                    row["ticker"],
                    json.dumps(row["facts"]),
                    json.dumps(row["result"]),
                ),
            )
        conn.commit()


def _json_dict(value) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _content_range_total(headers: dict | None) -> int:
    value = str((headers or {}).get("content-range") or "")
    if "/" not in value:
        return 0
    tail = value.rsplit("/", 1)[-1].strip()
    return int(tail) if tail.isdigit() else 0


def _screener_row_to_page(row: dict) -> dict:
    screened_at = row.get("screened_at")
    screened_date = row.get("screened_date")
    return {
        "query_hash": row.get("query_hash") or "",
        "screened_date": (
            screened_date.isoformat()
            if hasattr(screened_date, "isoformat")
            else str(screened_date or "")
        ),
        "screened_at": (
            screened_at.isoformat()
            if hasattr(screened_at, "isoformat")
            else str(screened_at or "")
        ),
        "screened_time": str(row.get("screened_time") or "")
        or _time_from_ts(screened_at),
        "ticker": row.get("ticker") or "",
        "facts": _json_dict(row.get("facts")),
        "result": _json_dict(row.get("result")),
    }


def list_screener_snapshots(page: int = 1, page_size: int = 10) -> dict:
    """Return one page of saved screener assessments, newest first.

    Works with direct Postgres and REST. Returns the page rows plus
    ``total`` and ``pages`` so the dashboard can build pagination controls.
    """
    page_size = max(1, min(int(page_size or 10), 100))
    page = max(1, int(page or 1))
    if not is_configured():
        return {
            "page": 1,
            "page_size": page_size,
            "total": 0,
            "pages": 1,
            "rows": [],
        }

    if has_rest_config():
        _, headers = _request(
            "GET",
            "/rest/v1/screener_snapshots",
            params={"select": "query_hash", "limit": "1"},
            prefer="count=exact",
            return_headers=True,
        )
        total = _content_range_total(headers)
        pages = max(1, (total + page_size - 1) // page_size) if total else 1
        page = min(page, pages)
        offset = (page - 1) * page_size
        raw_rows = _request(
            "GET",
            "/rest/v1/screener_snapshots",
            params={
                "select": (
                    "query_hash,screened_date,screened_at,screened_time,"
                    "ticker,facts,result"
                ),
                "order": "screened_at.desc",
                "limit": str(page_size),
                "offset": str(offset),
            },
        ) or []
        if total == 0 and raw_rows:
            total = offset + len(raw_rows)
            pages = page
        return {
            "page": page,
            "page_size": page_size,
            "total": total,
            "pages": pages,
            "rows": [_screener_row_to_page(row) for row in raw_rows],
        }

    with _db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute("select count(*) from public.screener_snapshots")
            count_row = cur.fetchone()
            total = int(count_row[0] or 0) if count_row else 0
            pages = max(1, (total + page_size - 1) // page_size) if total else 1
            page = min(page, pages)
            offset = (page - 1) * page_size
            cur.execute(
                """
                select query_hash, screened_date, screened_at, screened_time,
                       ticker, facts, result
                from public.screener_snapshots
                order by screened_at desc
                limit %s offset %s
                """,
                (page_size, offset),
            )
            names = [d[0] for d in cur.description]
            raw_rows = [dict(zip(names, r)) for r in cur.fetchall()]
    return {
        "page": page,
        "page_size": page_size,
        "total": total,
        "pages": pages,
        "rows": [_screener_row_to_page(row) for row in raw_rows],
    }


# ------------------------------------------------------------------- listing

_LISTING_COLUMNS = (
    "universe",
    "snapshot_date",
    "slot",
    "snapshot_time",
    "ticker",
    "company",
    "sector",
    "industry",
    "price",
    "passed",
    "decided",
    "verdict",
    "llm_verdict",
    "llm_reason",
    "pe",
    "peer_avg_pe",
    "peers_used",
    "roe_pct",
    "de_pct",
    "profit_cagr_3y",
    "ocf_np",
    "gates",
    "reasons",
    "run_at",
)


def listing_doc_from_row(
    row: dict,
    *,
    universe: str,
    snapshot_date: str,
    slot: str,
    run_at: str,
    snapshot_time: str = "",
) -> dict:
    gates = row.get("gates") or {
        "real_earnings": row.get("Real earnings", "UNKNOWN"),
        "growth": row.get("Growth", "UNKNOWN"),
        "returns": row.get("ROE gate", "UNKNOWN"),
        "valuation": row.get("Valuation", "UNKNOWN"),
        "balance_sheet": row.get("Balance sheet", "UNKNOWN"),
        "promoters": row.get("Promoters", "UNKNOWN"),
    }
    peers_used = row.get("Peers used", row.get("peers_used", 0))
    return {
        "universe": universe,
        "snapshot_date": snapshot_date,
        "slot": slot,
        "snapshot_time": snapshot_time,
        "ticker": row.get("Ticker") or row.get("ticker"),
        "company": row.get("Company") or row.get("company") or "",
        "sector": row.get("Sector") or row.get("sector") or "",
        "industry": row.get("Industry") or row.get("industry") or "",
        "price": row.get("Price") if row.get("Price") is not None else row.get("price"),
        "passed": int(row.get("Passed", row.get("passed", 0)) or 0),
        "decided": int(row.get("Decided", row.get("decided", 0)) or 0),
        "verdict": row.get("Verdict") or row.get("verdict") or "",
        "llm_verdict": row.get("LLM verdict") or row.get("llm_verdict") or "",
        "llm_reason": row.get("LLM reason") or row.get("llm_reason") or "",
        "pe": row.get("P/E") if row.get("P/E") is not None else row.get("pe"),
        "peer_avg_pe": row.get("Peer avg P/E") if row.get("Peer avg P/E") is not None else row.get("peer_avg_pe"),
        "peers_used": int(peers_used or 0),
        "roe_pct": row.get("ROE %") if row.get("ROE %") is not None else row.get("roe_pct"),
        "de_pct": row.get("D/E %") if row.get("D/E %") is not None else row.get("de_pct"),
        "profit_cagr_3y": row.get("3Y profit CAGR %") if row.get("3Y profit CAGR %") is not None else row.get("profit_cagr_3y"),
        "ocf_np": row.get("OCF/NP") if row.get("OCF/NP") is not None else row.get("ocf_np"),
        "gates": gates,
        "reasons": row.get("Reasons") or row.get("reasons") or "",
        "run_at": run_at,
    }


def save_listing_snapshot(
    universe: str,
    slot: str,
    rows: list[dict],
    snapshot_date: str | None = None,
    run_at: str | None = None,
) -> dict:
    if slot not in LISTING_SLOTS:
        raise ValueError(f"slot must be one of {LISTING_SLOTS}, got {slot!r}")
    if not is_configured():
        raise RuntimeError(
            "Supabase is not configured. Set SUPABASE_URL + SUPABASE_SERVICE_KEY "
            "or SUPABASE_DB_URL/SUPABASE_DB_PASSWORD."
        )
    now_ist = datetime.now(IST)
    snapshot_date = snapshot_date or now_ist.date().isoformat()
    run_at = run_at or now_ist.astimezone(timezone.utc).isoformat()
    snapshot_time = _time_from_ts(run_at) or now_ist.strftime("%H:%M:%S")
    docs = [
        listing_doc_from_row(
            row,
            universe=universe,
            snapshot_date=snapshot_date,
            slot=slot,
            run_at=run_at,
            snapshot_time=snapshot_time,
        )
        for row in rows
    ]
    if not docs:
        raise RuntimeError(
            "Refusing to save an empty listing snapshot (previous snapshot kept)."
        )
    if has_rest_config():
        _request(
            "DELETE",
            "/rest/v1/listing_snapshots",
            params={
                "universe": f"eq.{universe}",
                "snapshot_date": f"eq.{snapshot_date}",
                "slot": f"eq.{slot}",
            },
            prefer="return=minimal",
        )
        for start in range(0, len(docs), 200):
            _request(
                "POST",
                "/rest/v1/listing_snapshots",
                params={
                    "on_conflict": "universe,snapshot_date,slot,ticker",
                },
                payload=docs[start : start + 200],
                prefer="resolution=merge-duplicates,return=minimal",
            )
        return {
            "universe": universe,
            "snapshot_date": snapshot_date,
            "slot": slot,
            "snapshot_time": snapshot_time,
            "run_at": run_at,
            "row_count": len(docs),
        }

    with _db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                delete from public.listing_snapshots
                where universe = %s and snapshot_date = %s and slot = %s
                """,
                (universe, snapshot_date, slot),
            )
            cols = ", ".join(_LISTING_COLUMNS)
            placeholders = ", ".join(
                "%s::jsonb" if col == "gates" else "%s" for col in _LISTING_COLUMNS
            )
            values = []
            for d in docs:
                values.append((
                    d["universe"],
                    d["snapshot_date"],
                    d["slot"],
                    d["snapshot_time"],
                    d["ticker"],
                    d["company"],
                    d["sector"],
                    d["industry"],
                    d["price"],
                    d["passed"],
                    d["decided"],
                    d["verdict"],
                    d["llm_verdict"],
                    d["llm_reason"],
                    d["pe"],
                    d["peer_avg_pe"],
                    d["peers_used"],
                    d["roe_pct"],
                    d["de_pct"],
                    d["profit_cagr_3y"],
                    d["ocf_np"],
                    json.dumps(d["gates"]),
                    d["reasons"],
                    d["run_at"],
                ))
            if values:
                cur.executemany(
                    f"insert into public.listing_snapshots ({cols}) values ({placeholders})",
                    values,
                )
        conn.commit()
    return {
        "universe": universe,
        "snapshot_date": snapshot_date,
        "slot": slot,
        "snapshot_time": snapshot_time,
        "run_at": run_at,
        "row_count": len(docs),
    }


def _row_from_db_to_page(row: dict) -> dict:
    gates = row.get("gates") or {}
    if isinstance(gates, str):
        try:
            gates = json.loads(gates)
        except Exception:
            gates = {}
    return {
        "Ticker": row.get("ticker"),
        "Company": row.get("company"),
        "Sector": row.get("sector") or "",
        "Industry": row.get("industry") or "",
        "Price": float(row["price"]) if row.get("price") is not None else None,
        "Passed": int(row.get("passed") or 0),
        "Decided": int(row.get("decided") or 0),
        "Verdict": row.get("verdict") or "",
        "LLM verdict": row.get("llm_verdict") or "",
        "LLM reason": row.get("llm_reason") or "",
        "Real earnings": gates.get("real_earnings", "UNKNOWN"),
        "Growth": gates.get("growth", "UNKNOWN"),
        "ROE gate": gates.get("returns", "UNKNOWN"),
        "Valuation": gates.get("valuation", "UNKNOWN"),
        "Balance sheet": gates.get("balance_sheet", "UNKNOWN"),
        "Promoters": gates.get("promoters", "UNKNOWN"),
        "P/E": float(row["pe"]) if row.get("pe") is not None else None,
        "Peer avg P/E": float(row["peer_avg_pe"]) if row.get("peer_avg_pe") is not None else None,
        "Peers used": int(row.get("peers_used") or 0),
        "ROE %": float(row["roe_pct"]) if row.get("roe_pct") is not None else None,
        "D/E %": float(row["de_pct"]) if row.get("de_pct") is not None else None,
        "3Y profit CAGR %": float(row["profit_cagr_3y"]) if row.get("profit_cagr_3y") is not None else None,
        "OCF/NP": float(row["ocf_np"]) if row.get("ocf_np") is not None else None,
        "Reasons": row.get("reasons") or "",
    }


def list_listing_snapshots(universe: str, limit: int = 30) -> list[dict]:
    """Return available listing snapshots for a universe, newest first."""
    if not is_configured():
        return []
    if has_rest_config():
        raw = _request(
            "GET",
            "/rest/v1/listing_snapshots",
            params={
                "universe": f"eq.{universe}",
                "select": "snapshot_date,slot,snapshot_time,run_at",
                "order": "snapshot_date.desc,run_at.desc",
                "limit": "5000",
            },
        ) or []
        seen: dict[tuple[str, str], dict] = {}
        for row in raw:
            key = (str(row.get("snapshot_date")), str(row.get("slot")))
            snapshot_time = str(row.get("snapshot_time") or "")
            entry = seen.get(key)
            if entry is None:
                seen[key] = {
                    "snapshot_date": key[0],
                    "slot": key[1],
                    "snapshot_time": snapshot_time,
                    "run_at": str(row.get("run_at") or ""),
                    "row_count": 1,
                }
            else:
                entry["row_count"] += 1
                if str(row.get("run_at") or "") > entry["run_at"]:
                    entry["run_at"] = str(row.get("run_at") or "")
                    entry["snapshot_time"] = snapshot_time
                elif snapshot_time and not entry["snapshot_time"]:
                    entry["snapshot_time"] = snapshot_time
        ordered = sorted(
            seen.values(),
            key=lambda item: (item["snapshot_date"], item["run_at"]),
            reverse=True,
        )
        return ordered[:limit]

    with _db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                select snapshot_date, slot, max(run_at) as run_at,
                       max(snapshot_time) as snapshot_time, count(*) as row_count
                from public.listing_snapshots
                where universe = %s
                group by snapshot_date, slot
                order by snapshot_date desc, max(run_at) desc
                limit %s
                """,
                (universe, limit),
            )
            snapshots = []
            for snapshot_date, slot, run_at, snapshot_time, row_count in cur.fetchall():
                run_at_str = run_at.isoformat() if hasattr(run_at, "isoformat") else str(run_at or "")
                snapshots.append({
                    "snapshot_date": snapshot_date.isoformat() if hasattr(snapshot_date, "isoformat") else str(snapshot_date),
                    "slot": slot,
                    "snapshot_time": str(snapshot_time or "") or _time_from_ts(run_at),
                    "run_at": run_at_str,
                    "row_count": int(row_count or 0),
                })
            return snapshots


def get_listing_snapshot(universe: str, snapshot_date: str, slot: str) -> dict | None:
    """Return one stored listing snapshot (all rows) from Supabase."""
    if not is_configured():
        return None
    if has_rest_config():
        rows = _request(
            "GET",
            "/rest/v1/listing_snapshots",
            params={
                "universe": f"eq.{universe}",
                "snapshot_date": f"eq.{snapshot_date}",
                "slot": f"eq.{slot}",
                "select": "*",
                "order": "passed.desc,pe.asc.nullslast",
                "limit": "2000",
            },
        ) or []
        if not rows:
            return None
        run_at = max((str(r.get("run_at") or "") for r in rows), default="")
        snapshot_time = max(
            (str(r.get("snapshot_time") or "") for r in rows),
            default="",
        ) or _time_from_ts(run_at)
        return {
            "universe": universe,
            "snapshot_date": snapshot_date,
            "slot": slot,
            "snapshot_time": snapshot_time,
            "run_at": run_at,
            "rows": [_row_from_db_to_page(r) for r in rows],
        }

    with _db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                select ticker, company, sector, industry, price, passed, decided,
                       verdict, llm_verdict, llm_reason, pe, peer_avg_pe, peers_used,
                       roe_pct, de_pct, profit_cagr_3y, ocf_np, gates, reasons,
                       run_at, snapshot_time
                from public.listing_snapshots
                where universe = %s and snapshot_date = %s and slot = %s
                order by passed desc, pe asc nulls last
                """,
                (universe, snapshot_date, slot),
            )
            names = [d[0] for d in cur.description]
            raw_rows = [dict(zip(names, r)) for r in cur.fetchall()]
    if not raw_rows:
        return None
    run_vals = [r.get("run_at") for r in raw_rows if r.get("run_at") is not None]
    run_at_val = max(run_vals) if run_vals else ""
    run_at = run_at_val.isoformat() if hasattr(run_at_val, "isoformat") else str(run_at_val)
    snapshot_time = max(
        (str(r.get("snapshot_time") or "") for r in raw_rows),
        default="",
    ) or _time_from_ts(run_at_val)
    return {
        "universe": universe,
        "snapshot_date": str(snapshot_date),
        "slot": slot,
        "snapshot_time": snapshot_time,
        "run_at": run_at,
        "rows": [_row_from_db_to_page(r) for r in raw_rows],
    }



# ------------------------------------------------------------------ trend snapshot comparison

def list_trend_snapshot_dates(limit: int = 50) -> list[str]:
    """Return distinct snapshot dates available in trend_snapshots, newest first."""
    if not is_configured():
        return []
    if has_rest_config():
        try:
            raw = _request(
                "GET",
                "/rest/v1/trend_snapshots",
                params={
                    "select": "snapshot_date,run_at",
                    "order": "snapshot_date.desc,run_at.desc",
                    "limit": "5000",
                },
            ) or []
            seen: dict[str, str] = {}
            for row in raw:
                d = str(row.get("snapshot_date") or "")
                ra = str(row.get("run_at") or "")
                if d and (d not in seen or ra > seen[d]):
                    seen[d] = ra
            ordered = sorted(seen.keys(), reverse=True)
            return ordered[:limit]
        except Exception:
            return []
    with _db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                select snapshot_date, max(run_at) as run_at
                from public.trend_snapshots
                group by snapshot_date
                order by snapshot_date desc
                limit %s
                """,
                (limit,),
            )
            rows = cur.fetchall()
    return [str(r[0].isoformat() if hasattr(r[0], "isoformat") else r[0]) for r in rows]


def list_trend_snapshot_meta(limit: int = 100) -> list[dict]:
    """Per-date snapshot metadata: ticker count, run time, trade date span."""
    if not is_configured():
        return []
    with _db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                select snapshot_date,
                       count(*)            as tickers,
                       max(run_at)         as run_at,
                       max(trade_date)     as trade_date,
                       max(snapshot_time)  as snapshot_time
                from public.trend_snapshots
                group by snapshot_date
                order by snapshot_date desc
                limit %s
                """,
                (limit,),
            )
            names = [d[0] for d in cur.description]
            rows = [dict(zip(names, r)) for r in cur.fetchall()]
    out = []
    for r in rows:
        out.append({
            "date": str(r["snapshot_date"]),
            "tickers": int(r["tickers"] or 0),
            "run_at": r["run_at"].isoformat() if hasattr(r["run_at"], "isoformat") else r["run_at"],
            "trade_date": str(r["trade_date"]),
            "snapshot_time": r["snapshot_time"] or "",
        })
    return out


def get_trend_snapshot_by_date(snapshot_date: str) -> list[dict]:
    """Return all trend rows for a given snapshot_date from Supabase."""
    if not is_configured():
        return []
    if has_rest_config():
        try:
            rows = _request(
                "GET",
                "/rest/v1/trend_snapshots",
                params={
                    "snapshot_date": f"eq.{snapshot_date}",
                    "select": "*",
                    "order": "regime,ticker",
                    "limit": "5000",
                },
            ) or []
            return rows
        except Exception:
            return []
    with _db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                select snapshot_date, snapshot_time, ticker, trade_date, close,
                       dma_20, dma_50, rsi_14, regime, signal, run_at
                from public.trend_snapshots
                where snapshot_date = %s
                order by regime, ticker
                """,
                (snapshot_date,),
            )
            names = [d[0] for d in cur.description]
            return [dict(zip(names, r)) for r in cur.fetchall()]


# ------------------------------------------------------------------ screener

def get_latest_listing(universe: str = "NIFTY 500") -> dict | None:
    if not is_configured():
        return None
    snapshots = list_listing_snapshots(universe, limit=1)
    if not snapshots:
        return None
    meta = snapshots[0]
    return get_listing_snapshot(
        universe,
        meta["snapshot_date"],
        meta["slot"],
    )
