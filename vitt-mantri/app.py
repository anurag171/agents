import json
import math
import os
import threading
import time
from dotenv import load_dotenv
from pathlib import Path
from datetime import datetime, timezone

from flask import Flask, Response, jsonify, render_template, request, stream_with_context

from engine.ai import apply_ai, configured as ai_configured, interpret_batch
from engine.decoder import aggregate_board, decode_item
from engine.fundamental.api import (
    screen_stock,
    assess_ticker,
    list_saved_screens,
    get_latest_listing_snapshot,
    list_listing_snapshot_metas,
    get_listing_snapshot_by_slot,
)
from engine.fundamental.listing_job import run_listing_job
from engine.fundamental.peer_discovery import configured_providers
from engine.fundamental import supabase_store
from engine.quotes import fetch_tape
from engine.scraper import scrape_all
from engine import settings
from engine.trend.config.settings import get_settings
from engine.trend.pipeline import ingest_all, latest_status, load_watchlist, regime_history


WATCHLIST = settings.watchlist_tickers()


def _json_safe(obj):
    """Recursively replace non-finite floats (NaN/Infinity) with None.

    Python's json emits bare NaN/Infinity, which is invalid JSON for browsers
    (JSON.parse throws). Stored listing snapshots can contain NaN metrics such
    as OCF/NP from yfinance, so sanitize before jsonify.
    """
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    return obj



def _load_user_llm_env():
    path = os.path.join(os.path.dirname(__file__), ".env")
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if key.startswith("USER_LLM_") and key not in os.environ:
                os.environ[key] = value.strip().strip('"').strip("'")


_load_user_llm_env()

# Load full .env for SUPABASE_DB_*, WATCHLIST_PATH, etc. (not just USER_LLM_*)
load_dotenv(Path(__file__).with_name(".env"))


_load_user_llm_env()

app = Flask(__name__)

app.config["TEMPLATES_AUTO_RELOAD"] = True
STATE = {
    "news": [],
    "board": [],
    "errors": [],
    "coverage": [],
    "tape": [],
    "interpreter": "rules",
    "updated_at": None,
    "cycle": 0,
    "lock": threading.Lock(),
}

REFRESH_SECONDS = 90


def _pack(decoded, board, errors, coverage, updated_at, cycle, interpreter="rules", tape=None):
    return {
        "updated_at": updated_at,
        "cycle": cycle,
        "count": len(decoded),
        "errors": errors,
        "coverage": coverage,
        "tape": tape if tape is not None else [],
        "watchlist_size": len(WATCHLIST),
        "interpreter": interpreter,
        "ai_ready": ai_configured(),
        "news": decoded,
        "board": board,
        "buys": [r for r in board if r["action"] == "BUY"],
        "sells": [r for r in board if r["action"] == "SELL"],
        "watch": [r for r in board if r["action"] == "WATCH"],
    }


def _build():
    try:
        tape = fetch_tape()
    except Exception:
        tape = []  # fetch_tape already degrades per-symbol; this only guards a total blow-up
    raw, errors, coverage = scrape_all()
    decoded = []
    for item in raw:
        parsed = decode_item(item)
        if parsed:
            decoded.append(parsed)
    ai_map, interpreter = interpret_batch(decoded)
    decoded = apply_ai(decoded, ai_map, interpreter)
    board = aggregate_board(decoded)
    for row in board:
        row["watchlist"] = row["ticker"] in WATCHLIST
    with STATE["lock"]:
        STATE["news"] = decoded
        STATE["board"] = board
        STATE["errors"] = errors
        STATE["coverage"] = coverage
        STATE["tape"] = tape
        STATE["interpreter"] = interpreter
        STATE["updated_at"] = datetime.now(timezone.utc).isoformat()
        STATE["cycle"] += 1
        return _pack(decoded, board, errors, coverage, STATE["updated_at"], STATE["cycle"], interpreter, tape)


def _snapshot():
    with STATE["lock"]:
        return _pack(
            list(STATE["news"]),
            list(STATE["board"]),
            list(STATE["errors"]),
            list(STATE["coverage"]),
            STATE["updated_at"],
            STATE["cycle"],
            STATE.get("interpreter") or "rules",
            list(STATE.get("tape") or []),
        )


def _loop():
    while True:
        try:
            _build()
        except Exception as exc:
            with STATE["lock"]:
                STATE["errors"] = [str(exc)]
        time.sleep(REFRESH_SECONDS)


@app.route("/")
def home():
    return render_template("index.html")


@app.route("/health")
def health():
    return jsonify({"ok": True, "updated_at": STATE["updated_at"], "cycle": STATE["cycle"]})


@app.route("/api/briefing")
def briefing():
    ticker = (request.args.get("ticker") or "").upper().strip()
    snap = _snapshot()
    if ticker:
        snap["board"] = [r for r in snap["board"] if r["ticker"] == ticker]
        snap["news"] = [
            n for n in snap["news"]
            if any(s["ticker"] == ticker for s in n.get("signals", []))
            or any(x.get("ticker") == ticker for x in n.get("named", []))
        ]
        snap["buys"] = [r for r in snap["board"] if r["action"] == "BUY"]
        snap["sells"] = [r for r in snap["board"] if r["action"] == "SELL"]
        snap["watch"] = [r for r in snap["board"] if r["action"] == "WATCH"]
    return jsonify(snap)


@app.route("/api/refresh", methods=["POST", "GET"])
def refresh():
    return jsonify(_build())


@app.route("/stream")
def stream():
    def gen():
        last = -1
        while True:
            snap = _snapshot()
            cycle = snap.get("cycle") or 0
            if cycle != last:
                last = cycle
                yield f"data: {json.dumps(snap)}\n\n"
            else:
                yield ": ping\n\n"
            time.sleep(4)

    return Response(stream_with_context(gen()), mimetype="text/event-stream", headers={
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    })


# ------------------------------------------------------------------ fundamental screener routes

@app.route("/api/fundamental/screen", methods=["GET"])
def fundamental_screen():
    """Screen a single stock through the 6-gate + trapdoor fundamental screener.

    Query params:
        ticker        (required) stock symbol, e.g. RELIANCE or RELIANCE.NS
        exchange      NSE (default) or BSE
        peers         comma-separated peer tickers (optional)
        tip_received  "1" if the stock came from a tip/SMS (trapdoor)
        auditor_resigned "1" if auditor resigned (trapdoor)
        dilution      "1" if repeated equity dilution (trapdoor)
        save          "1" to persist to Supabase (if configured)
    """
    ticker = (request.args.get("ticker") or "").strip()
    if not ticker:
        return jsonify({"error": "ticker is required"}), 400
    exchange = request.args.get("exchange") or "NSE"
    peers_raw = request.args.get("peers") or ""
    peers = [p.strip() for p in peers_raw.split(",") if p.strip()] if peers_raw else None
    try:
        promoter_pledged = float(request.args.get("promoter_pledged") or 0)
    except ValueError:
        promoter_pledged = 0.0
    promoter_trend = (request.args.get("promoter_trend") or "").strip() or None
    if promoter_trend not in ("stable_or_rising", "falling"):
        promoter_trend = None
    try:
        result = screen_stock(
            ticker=ticker,
            exchange=exchange,
            peers=peers,
            tip_received=request.args.get("tip_received") == "1",
            auditor_resigned=request.args.get("auditor_resigned") == "1",
            dilution=request.args.get("dilution") == "1",
            promoter_pledged=promoter_pledged,
            promoter_trend=promoter_trend,
            llm_analyze=request.args.get("llm_analyze") == "1",
            save=request.args.get("save") == "1",
            force_refresh=request.args.get("force_refresh") == "1",
            llm_peers=request.args.get("llm_peers", "1") != "0",
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500
    return jsonify(_json_safe(result))


@app.route("/api/fundamental/assess", methods=["GET"])
def fundamental_assess():
    """Short board-friendly assessment for a ticker (no peer discovery)."""
    ticker = (request.args.get("ticker") or "").strip()
    if not ticker:
        return jsonify({"error": "ticker is required"}), 400
    exchange = request.args.get("exchange") or "NSE"
    return jsonify(_json_safe(assess_ticker(ticker, exchange=exchange)))


@app.route("/api/fundamental/saved", methods=["GET"])
def fundamental_saved():
    """Paginated list of saved screener assessments from Supabase."""
    page = int(request.args.get("page") or 1)
    page_size = int(request.args.get("page_size") or 10)
    try:
        data = list_saved_screens(page=page, page_size=page_size)
    except Exception as exc:
        return jsonify({
            "error": f"Supabase is unreachable: {exc}",
            "page": page, "page_size": page_size, "total": 0, "pages": 1, "rows": [],
        }), 503
    return jsonify(_json_safe(data))


@app.route("/api/fundamental/listing", methods=["GET"])
def fundamental_listing():
    """Latest listing snapshot, or a specific date+slot when given."""
    universe = request.args.get("universe") or "NIFTY 500"
    snapshot_date = request.args.get("date") or None
    slot = request.args.get("slot") or None
    try:
        snapshot = get_listing_snapshot_by_slot(universe, snapshot_date, slot)
    except Exception as exc:
        return jsonify({"error": f"Supabase is unreachable: {exc}"}), 503
    return jsonify(_json_safe(snapshot))


@app.route("/api/fundamental/listing/snapshots", methods=["GET"])
def fundamental_listing_snapshots():
    """List available stored snapshots (date, slot, time, row_count) for a universe."""
    universe = request.args.get("universe") or "NIFTY 500"
    try:
        limit = int(request.args.get("limit") or 30)
    except ValueError:
        limit = 30
    return jsonify({
        "universe": universe,
        "snapshots": list_listing_snapshot_metas(universe, limit=limit),
    })


@app.route("/api/fundamental/listing/run", methods=["POST"])
def fundamental_listing_run():
    """Run a listing job synchronously and return the result."""
    universe = (request.json or {}).get("universe") or "NIFTY 500"
    min_passed = int((request.json or {}).get("min_passed") or 5)
    workers = int((request.json or {}).get("workers") or 8)
    try:
        result = run_listing_job(
            universe=universe,
            min_passed=min_passed,
            max_workers=workers,
            use_llm=True,
        )
        return jsonify({
            "universe": result["universe"],
            "slot": result["slot"],
            "row_count": len(result["rows"]),
            "qualifying": result["qualifying"],
            "llm_reconfirmed": result["llm_reconfirmed"],
            "snapshot_date": result["snapshot"]["snapshot_date"] if result["snapshot"] else None,
            "snapshot_time": result["snapshot"].get("snapshot_time") if result["snapshot"] else None,
            "errors": result["errors"],
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


# ------------------------------------------------------------------ async listing job

LISTING_JOB = {
    "running": False,
    "universe": None,
    "min_passed": 5,
    "use_llm": True,
    "started_at": None,
    "finished_at": None,
    "progress": {"done": 0, "total": 0, "symbol": "", "error": None},
    "result": None,
    "rows": [],
    "errors": [],
    "error": None,
    "lock": threading.RLock(),
}


def _listing_job_snapshot():
    with LISTING_JOB["lock"]:
        return {
            "running": LISTING_JOB["running"],
            "universe": LISTING_JOB["universe"],
            "min_passed": LISTING_JOB["min_passed"],
            "use_llm": LISTING_JOB["use_llm"],
            "started_at": LISTING_JOB["started_at"],
            "finished_at": LISTING_JOB["finished_at"],
            "progress": dict(LISTING_JOB["progress"]),
            "result": LISTING_JOB["result"],
            "error": LISTING_JOB["error"],
        }


def _run_listing_job_thread(universe, min_passed, workers, custom_tickers, use_llm):
    def on_progress(done, total, symbol, err):
        with LISTING_JOB["lock"]:
            LISTING_JOB["progress"] = {
                "done": done,
                "total": total,
                "symbol": str(symbol),
                "error": err,
            }

    try:
        if custom_tickers:
            from engine.fundamental.listing import (
                normalize_symbol,
                reconfirm_verdicts,
                screen_universe,
                current_listing_slot,
            )

            symbols = [normalize_symbol(s) for s in custom_tickers if s and s.strip()]
            rows, errors = screen_universe(
                symbols,
                progress_cb=on_progress,
                max_workers=workers,
            )
            confirmed = 0
            if use_llm and rows:
                try:
                    confirmed = reconfirm_verdicts(rows, min_passed=min_passed)
                except Exception:
                    confirmed = 0
            summary = {
                "universe": "Custom tickers",
                "slot": current_listing_slot(),
                "row_count": len(rows),
                "qualifying": sum(1 for r in rows if int(r.get("Passed") or 0) >= min_passed),
                "llm_reconfirmed": confirmed,
                "snapshot_date": None,
                "snapshot_time": None,
                "errors": errors,
                "saved": False,
            }
        else:
            result = run_listing_job(
                universe=universe,
                min_passed=min_passed,
                max_workers=workers,
                use_llm=use_llm,
                progress_cb=on_progress,
            )
            rows = result["rows"]
            errors = result["errors"]
            summary = {
                "universe": result["universe"],
                "slot": result["slot"],
                "row_count": len(rows),
                "qualifying": result["qualifying"],
                "llm_reconfirmed": result["llm_reconfirmed"],
                "snapshot_date": result["snapshot"]["snapshot_date"] if result["snapshot"] else None,
                "snapshot_time": result["snapshot"].get("snapshot_time") if result["snapshot"] else None,
                "errors": errors,
                "saved": result["snapshot"] is not None,
            }
        with LISTING_JOB["lock"]:
            LISTING_JOB["result"] = summary
            LISTING_JOB["rows"] = rows
            LISTING_JOB["errors"] = errors
            LISTING_JOB["error"] = None
    except Exception as exc:
        with LISTING_JOB["lock"]:
            LISTING_JOB["error"] = str(exc)
            LISTING_JOB["result"] = None
            LISTING_JOB["rows"] = []
            LISTING_JOB["errors"] = []
    finally:
        with LISTING_JOB["lock"]:
            LISTING_JOB["running"] = False
            LISTING_JOB["finished_at"] = datetime.now(timezone.utc).isoformat()


@app.route("/api/fundamental/listing/run-async", methods=["POST"])
def fundamental_listing_run_async():
    """Start a listing job in a background thread and return its status."""
    payload = request.json or {}
    universe = payload.get("universe") or "NIFTY 500"
    min_passed = int(payload.get("min_passed") or 5)
    workers = int(payload.get("workers") or 8)
    use_llm = bool(payload.get("use_llm", True))
    custom_tickers = payload.get("custom_tickers") or []
    if isinstance(custom_tickers, str):
        custom_tickers = [part.strip() for part in custom_tickers.replace("\n", ",").split(",") if part.strip()]
    if custom_tickers:
        universe = "Custom tickers"
    with LISTING_JOB["lock"]:
        already_running = LISTING_JOB["running"]
        if not already_running:
            LISTING_JOB.update({
                "running": True,
                "universe": universe,
                "min_passed": min_passed,
                "use_llm": use_llm,
                "started_at": datetime.now(timezone.utc).isoformat(),
                "finished_at": None,
                "progress": {"done": 0, "total": 0, "symbol": "", "error": None},
                "result": None,
                "rows": [],
                "errors": [],
                "error": None,
            })
    if already_running:
        snapshot = _listing_job_snapshot()
        return jsonify({**snapshot, "error": "A listing run is already in progress."}), 409
    t = threading.Thread(
        target=_run_listing_job_thread,
        args=(universe, min_passed, workers, custom_tickers, use_llm),
        daemon=True,
    )
    t.start()
    return jsonify(_listing_job_snapshot()), 202


@app.route("/api/fundamental/listing/result", methods=["GET"])
def fundamental_listing_result():
    """Full rows + errors of the most recent async listing run."""
    with LISTING_JOB["lock"]:
        return jsonify(_json_safe({
            "result": LISTING_JOB["result"],
            "rows": list(LISTING_JOB["rows"]),
            "errors": list(LISTING_JOB["errors"]),
            "error": LISTING_JOB["error"],
        }))


@app.route("/api/fundamental/listing/status", methods=["GET"])
def fundamental_listing_status():
    """Status of the background listing job."""
    return jsonify(_listing_job_snapshot())


# ------------------------------------------------------------------ trend pipeline (ingestion + indicators + storage)

TREND_JOB = {
    "running": False,
    "universe": None,
    "batch_size": 8,
    "started_at": None,
    "finished_at": None,
    "progress": {"done": 0, "total": 0, "symbol": "", "error": None},
    "result": None,
    "errors": [],
    "error": None,
    "lock": threading.RLock(),
}


def _summary_view(summary):
    """Drop the raw row payload from an ingest summary before it hits JSON.

    ingest_all() attaches every computed OHLC row (tens of thousands) under
    "rows" for the persistence step. That must never be serialised to a client.
    """
    if not isinstance(summary, dict):
        return summary
    return {k: v for k, v in summary.items() if k != "rows"}


def _trend_job_snapshot():
    with TREND_JOB["lock"]:
        return {
            "running": TREND_JOB["running"],
            "universe": TREND_JOB["universe"],
            "batch_size": TREND_JOB["batch_size"],
            "started_at": TREND_JOB["started_at"],
            "finished_at": TREND_JOB["finished_at"],
            "progress": dict(TREND_JOB["progress"]),
            "result": _summary_view(TREND_JOB["result"]),
            "saved": TREND_JOB.get("saved"),
            "error": TREND_JOB["error"],
        }


def _persist_trend_rows(rows, backfill_days=0):
    """Write an ingest run to Supabase.

    backfill_days > 0 seeds one snapshot per trailing trade date so the
    comparison view has history to work with on a fresh install.
    """
    if not rows:
        return None
    if not supabase_store.is_configured():
        return {"error": "Supabase not configured"}
    if backfill_days and int(backfill_days) > 0:
        return supabase_store.save_trend_snapshot_history(rows, days=int(backfill_days))
    return supabase_store.save_trend_snapshot(rows)


def _run_trend_ingest_thread(watchlist_path, batch_size, backfill_days=0):
    def on_progress(done, total, symbol, err):
        with TREND_JOB["lock"]:
            TREND_JOB["progress"] = {
                "done": done,
                "total": total,
                "symbol": str(symbol),
                "error": err,
            }

    try:
        with TREND_JOB["lock"]:
            TREND_JOB["running"] = True
            TREND_JOB["started_at"] = datetime.now(timezone.utc).isoformat()
            TREND_JOB["finished_at"] = None
            TREND_JOB["result"] = None
            TREND_JOB["errors"] = []
            TREND_JOB["error"] = None
            TREND_JOB["progress"] = {"done": 0, "total": 0, "symbol": "", "error": None}

        settings = get_settings()
        wl = watchlist_path or str(settings.watchlist_path)
        try:
            total = len(load_watchlist(wl))
        except Exception:
            total = 0
        with TREND_JOB["lock"]:
            TREND_JOB["progress"] = {"done": 0, "total": total, "symbol": "", "error": None}
        summary = ingest_all(watchlist_path=wl)
        with TREND_JOB["lock"]:
            TREND_JOB["progress"] = {
                "done": int(summary.get("success_tickers") or 0) + int(summary.get("failed_count") or 0),
                "total": total,
                "symbol": "",
                "error": None,
            }
        try:
            saved = _persist_trend_rows(summary.get("rows") or [], backfill_days)
        except Exception as exc:
            saved = {"error": str(exc)}
        with TREND_JOB["lock"]:
            TREND_JOB["result"] = _summary_view(summary)
            TREND_JOB["saved"] = saved
            TREND_JOB["error"] = None
    except Exception as exc:
        with TREND_JOB["lock"]:
            TREND_JOB["error"] = str(exc)
            TREND_JOB["result"] = None
    finally:
        with TREND_JOB["lock"]:
            TREND_JOB["running"] = False
            TREND_JOB["finished_at"] = datetime.now(timezone.utc).isoformat()


@app.route("/api/trend/ingest", methods=["POST"])
def trend_ingest():
    """Start a background trend ingestion run for the configured watchlist."""
    payload = request.json or {}
    watchlist_path = payload.get("watchlist_path")
    batch_size = int(payload.get("batch_size") or 8)
    backfill_days = int(payload.get("backfill_days") or 0)
    with TREND_JOB["lock"]:
        already_running = TREND_JOB["running"]
        if not already_running:
            TREND_JOB.update({
                "running": True,
                "universe": watchlist_path or str(get_settings().watchlist_path),
                "batch_size": batch_size,
                "started_at": datetime.now(timezone.utc).isoformat(),
                "finished_at": None,
                "progress": {"done": 0, "total": 0, "symbol": "", "error": None},
                "result": None,
                "saved": None,
                "errors": [],
                "error": None,
            })
    if already_running:
        return jsonify({**_trend_job_snapshot(), "error": "A trend ingest run is already in progress."}), 409
    t = threading.Thread(
        target=_run_trend_ingest_thread,
        args=(watchlist_path, batch_size, backfill_days),
        daemon=True,
    )
    t.start()
    return jsonify(_trend_job_snapshot()), 202


@app.route("/api/trend/ingest/status", methods=["GET"])
def trend_ingest_status():
    """Status of the background trend ingest job."""
    return jsonify(_trend_job_snapshot())


@app.route("/api/trend/status", methods=["GET"])
def trend_status():
    """Latest regime + signal per ticker from storage."""
    try:
        data = latest_status()
        return jsonify({"tickers": data})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/trend/query", methods=["GET"])
def trend_query():
    """Regime history for a single ticker."""
    ticker = (request.args.get("ticker") or "").strip().upper()
    if not ticker:
        return jsonify({"error": "ticker is required"}), 400
    if not ticker.endswith((".NS", ".BO")):
        ticker = ticker + ".NS"
    start_date = request.args.get("start_date") or None
    end_date = request.args.get("end_date") or None
    try:
        rows = regime_history(ticker, start_date=start_date, end_date=end_date)
        return jsonify({"ticker": ticker, "rows": rows})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


# ------------------------------------------------------------------ trend cron (Vercel / scheduled)


def _cron_authorized() -> bool:
    expected = os.environ.get("TREND_CRON_SECRET", "")
    if not expected:
        return False
    provided = (
        request.headers.get("X-Cron-Secret")
        or request.headers.get("x-cron-secret")
        or request.args.get("secret")
    )
    return provided == expected


@app.route("/api/trend/cron", methods=["POST", "GET"])
def trend_cron():
    """Synchronous one-off trend ingestion for schedulers / Vercel Cron.

    Protected by TREND_CRON_SECRET. Runs ingest_all() inline and returns the
    summary (no background thread -- safe for serverless containers).
    """
    if not _cron_authorized():
        return jsonify({"error": "unauthorized"}), 401
    if not supabase_store.is_configured():
        return jsonify({"error": "Supabase not configured"}), 503
    settings = get_settings()
    try:
        summary = ingest_all(watchlist_path=str(settings.watchlist_path))
        rows = summary.get("rows") or []
        backfill_days = int(request.args.get("backfill_days") or 0)
        supabase_saved = _persist_trend_rows(rows, backfill_days)
        return jsonify({
            "ok": True,
            "summary": {
                "total_tickers": summary.get("total_tickers"),
                "success_tickers": summary.get("success_tickers"),
                "failed_count": summary.get("failed_count"),
                "rows_ingested": summary.get("rows_ingested"),
                "failure_fraction": summary.get("failure_fraction"),
                "circuit_breaker_tripped": summary.get("circuit_breaker_tripped"),
            },
            "supabase_saved": supabase_saved,
            "errors": summary.get("failed_tickers", []),
        })
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


# ------------------------------------------------------------------ listing cron (Vercel / scheduled)


def _listing_cron_authorized() -> bool:
    expected = os.environ.get("LISTING_CRON_SECRET", "")
    if not expected:
        return False
    provided = (
        request.headers.get("X-Cron-Secret")
        or request.headers.get("x-cron-secret")
        or request.args.get("secret")
    )
    return provided == expected


@app.route("/api/listing/cron", methods=["POST", "GET"])
def listing_cron():
    """Synchronous one-off listing job for schedulers / Vercel Cron.

    Protected by LISTING_CRON_SECRET. Runs run_listing_job() inline and returns
    the summary (no background thread -- safe for serverless containers).
    """
    if not _listing_cron_authorized():
        return jsonify({"error": "unauthorized"}), 401
    if not supabase_store.is_configured():
        return jsonify({"error": "Supabase not configured"}), 503
    try:
        result = run_listing_job(
            universe="NIFTY 500",
            slot=None,
            min_passed=5,
            max_workers=8,
            use_llm=True,
        )
        return jsonify({
            "ok": True,
            "universe": result["universe"],
            "slot": result["slot"],
            "row_count": len(result["rows"]),
            "qualifying": result["qualifying"],
            "llm_reconfirmed": result["llm_reconfirmed"],
            "snapshot": result["snapshot"],
            "errors": result["errors"],
        })
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


# ------------------------------------------------------------------ trend snapshot comparison (UI + API)


@app.route("/api/trend/compare/dates", methods=["GET"])
def trend_compare_dates():
    """List available trend snapshot dates, newest first, with metadata."""
    if not supabase_store.is_configured():
        return jsonify({"error": "Supabase not configured"}), 503
    try:
        snapshots = supabase_store.list_trend_snapshot_meta(limit=100)
        return jsonify({
            "dates": [s["date"] for s in snapshots],
            "snapshots": snapshots,
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/trend/compare/data", methods=["GET"])
def trend_compare_data():
    """Return merged trend rows for the given snapshot dates.

    Query params:
        dates   repeated date strings, e.g. ?dates=2026-12-18&dates=2026-12-19
    """
    if not supabase_store.is_configured():
        return jsonify({"error": "Supabase not configured"}), 503
    dates = [d for d in dict.fromkeys(request.args.getlist("dates")) if d]
    if not dates:
        return jsonify({"error": "provide at least one ?dates="}), 400
    dates = sorted(dates)
    try:
        merged: dict[str, dict] = {}
        for d in dates:
            rows = supabase_store.get_trend_snapshot_by_date(d)
            for r in rows:
                ticker = r.get("ticker")
                if not ticker:
                    continue
                if ticker not in merged:
                    merged[ticker] = {"ticker": ticker}
                suffix = d.replace("-", "")
                merged[ticker][f"trade_date_{suffix}"] = r.get("trade_date")
                merged[ticker][f"close_{suffix}"] = r.get("close")
                merged[ticker][f"dma_20_{suffix}"] = r.get("dma_20")
                merged[ticker][f"dma_50_{suffix}"] = r.get("dma_50")
                merged[ticker][f"rsi_14_{suffix}"] = r.get("rsi_14")
                merged[ticker][f"regime_{suffix}"] = r.get("regime")
                merged[ticker][f"signal_{suffix}"] = r.get("signal")
        rows = list(merged.values())
        # Sort by the first date's regime rank (bullish first), then ticker.
        regime_rank = {
            "BULLISH": 0,
            "NEUTRAL_MIXED": 1,
            "BEARISH": 2,
            "INSUFFICIENT_DATA": 3,
            "": 4,
            None: 4,
        }
        first_suffix = dates[0].replace("-", "")
        rows.sort(
            key=lambda r: (
                regime_rank.get(r.get(f"regime_{first_suffix}"), 4),
                r["ticker"],
            )
        )
        return jsonify({"dates": dates, "rows": _json_safe(rows)})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/trend/compare")
def trend_compare_page():
    """Render the trend snapshot comparison page."""
    return render_template("trend_compare.html")


# ------------------------------------------------------------------ fundamental UI pages

@app.route("/fundamental/screen")
def fundamental_screen_page():
    return render_template(
        "fundamental_screen.html",
        providers=configured_providers(),
        supabase_ready=supabase_store.is_configured(),
    )


@app.route("/fundamental/listing")
def fundamental_listing_page():
    return render_template(
        "fundamental_listing.html",
        providers=configured_providers(),
    )


# ------------------------------------------------------------------ trend background scheduler


TREND_SCHEDULER = {
    "enabled": False,
    "running": False,
    "last_run": None,
    "last_summary": None,
    "last_error": None,
    "lock": threading.RLock(),
}


def _trend_scheduler_loop() -> None:
    """Background thread: run trend ingestion daily at 18:30 IST."""
    import time as _time
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")

    while True:
        with TREND_SCHEDULER["lock"]:
            enabled = TREND_SCHEDULER["enabled"]
        if not enabled:
            _time.sleep(5)
            continue

        # Compute next 18:30 IST
        now = datetime.now(IST)
        target = now.replace(hour=18, minute=30, second=0, microsecond=0)
        if target <= now:
            from datetime import timedelta
            target = target + timedelta(days=1)

        _time.sleep(min(60.0, max(1.0, (target - datetime.now(IST)).total_seconds())))

        # Wait until target time
        while True:
            with TREND_SCHEDULER["lock"]:
                if not TREND_SCHEDULER["enabled"]:
                    break
            remaining = (target - datetime.now(IST)).total_seconds()
            if remaining <= 0:
                break
            _time.sleep(min(30.0, max(0.5, remaining)))

        with TREND_SCHEDULER["lock"]:
            if not TREND_SCHEDULER["enabled"]:
                break
            TREND_SCHEDULER["running"] = True

        try:
            if not supabase_store.is_configured():
                raise RuntimeError("Supabase not configured")
            if supabase_store.has_db_config():
                supabase_store.ensure_schema()
            settings = get_settings()
            summary = ingest_all(watchlist_path=str(settings.watchlist_path))
            rows = summary.get("rows") or []
            supabase_saved = None
            if rows:
                supabase_saved = supabase_store.save_trend_snapshot(rows)
                summary["supabase_saved"] = supabase_saved
            with TREND_SCHEDULER["lock"]:
                TREND_SCHEDULER["last_run"] = datetime.now(IST).isoformat()
                TREND_SCHEDULER["last_summary"] = _summary_view(summary)
                TREND_SCHEDULER["last_error"] = None
                TREND_SCHEDULER["running"] = False
        except Exception as exc:
            with TREND_SCHEDULER["lock"]:
                TREND_SCHEDULER["last_error"] = str(exc)
                TREND_SCHEDULER["running"] = False


@app.route("/api/trend/scheduler/status", methods=["GET"])
def trend_scheduler_status():
    """Background trend scheduler status.

    TREND_SCHEDULER holds an RLock, which jsonify cannot serialise -- return an
    explicit payload instead of dict(TREND_SCHEDULER).
    """
    with TREND_SCHEDULER["lock"]:
        payload = {
            "enabled": TREND_SCHEDULER["enabled"],
            "running": TREND_SCHEDULER["running"],
            "last_run": TREND_SCHEDULER["last_run"],
            "last_error": TREND_SCHEDULER["last_error"],
            "last_summary": _summary_view(TREND_SCHEDULER["last_summary"]),
        }
    return jsonify(payload)


@app.route("/api/trend/scheduler/toggle", methods=["POST"])
def trend_scheduler_toggle():
    """Enable/disable the background trend scheduler thread."""
    payload = request.json or {}
    enable = bool(payload.get("enabled", True))
    with TREND_SCHEDULER["lock"]:
        was_enabled = TREND_SCHEDULER["enabled"]
        TREND_SCHEDULER["enabled"] = enable
        if enable and not was_enabled:
            t = threading.Thread(target=_trend_scheduler_loop, daemon=True)
            t.start()
    return jsonify({"enabled": TREND_SCHEDULER["enabled"]})


def start_worker():
    t = threading.Thread(target=_loop, daemon=True)
    t.start()


start_worker()

# Auto-enable the trend background scheduler so it runs daily at 18:30 IST
# without anyone needing to hit an endpoint.
with TREND_SCHEDULER["lock"]:
    if not TREND_SCHEDULER["enabled"]:
        TREND_SCHEDULER["enabled"] = True
        _t = threading.Thread(target=_trend_scheduler_loop, daemon=True)
        _t.start()

if __name__ == "__main__":
    threading.Thread(target=_build, daemon=True).start()
    app.run(host="0.0.0.0", port=8000, debug=False, threaded=True)
