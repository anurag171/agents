import json
import math
import os
import threading
import time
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

app = Flask(__name__)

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


def start_worker():
    t = threading.Thread(target=_loop, daemon=True)
    t.start()


start_worker()

if __name__ == "__main__":
    threading.Thread(target=_build, daemon=True).start()
    app.run(host="0.0.0.0", port=8000, debug=False, threaded=True)
