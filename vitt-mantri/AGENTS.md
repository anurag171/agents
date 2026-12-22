# AGENTS.md — vitt-mantri

High-signal instructions for agents working in this repo. Every line answers: "Would an agent likely miss this without help?"

## What this repo is

**Vitta-Mantri** — live stock-news decoder + fundamental screener.

- Flask app (`app.py`, port 8000): scrapes India + global news, AI-interprets headlines, maps direct/indirect financial impact into BUY / SELL / WATCH board.
- Streamlit app (`dashboard.py`, port 8766 by default): `/screener` (6-gate fundamental screen) + `/listing` (morning/evening listing snapshots with charts).

## Integrated: fundamental screener

The `fundamental_screener_v2` codebase has been integrated under `engine/fundamental/` as a new Vitta-Mantri capability. News gives the BUY/SELL/WATCH signal; fundamentals answer whether the stock passes the 6-gate screen (real earnings, growth, returns, valuation, balance sheet, promoters) plus trapdoors.

**Package:** `engine/fundamental/` — `screener.py`, `peer_discovery.py`, `supabase_store.py`, `listing.py`, `listing_job.py`, `scheduler.py`, `init_db.py`, `api.py`, `__init__.py`.

**Dashboard/Streamlit UI (repo root):** `dashboard.py` + `listing_page.py` — these are copied from `fundamental_screener_v2` with imports repointed to `engine.fundamental.*`. They reproduce the original look exactly: Altair charts, snapshot history selector, price/sector columns, LLM reconfirmation, pagination of saved screens.

## Entry points

| Command | Purpose |
|---|---|
| `python3 app.py` | Run Vitta-Mantri Flask device (port 8000) |
| `streamlit run dashboard.py` | Run Streamlit screener + listing dashboard |
| `python3 -m engine.fundamental.init_db` | Create Supabase tables (idempotent) |
| `python3 -m engine.fundamental.listing_job --universe "NIFTY 500"` | One-off listing snapshot |
| `python3 -m engine.fundamental.scheduler` | Scheduled listing at 09:30 & 15:30 IST |
| `python3 -m engine.fundamental.scheduler --on-demand` | Run immediately, then keep schedule |

Python is `.venv\Scripts\python.exe` at repo root.

## Flask routes (news device)

| Route | Purpose |
|---|---|
| `GET /api/briefing` | Full BUY/SELL/WATCH board from live news |
| `GET /api/refresh` | Force re-scrape |
| `GET /stream` | SSE stream of briefing updates |
| `GET /api/fundamental/screen?ticker=RELIANCE` | Single-stock fundamental screen |
| `GET /api/fundamental/assess?ticker=TCS` | Short board-friendly assessment |
| `GET /api/fundamental/saved?page=1` | Paginated saved screener assessments |
| `GET /api/fundamental/listing?universe=NIFTY%20500` | Latest listing snapshot |
| `GET /api/fundamental/listing?universe=NIFTY%20500&date=YYYY-MM-DD&slot=morning` | Specific stored snapshot |
| `GET /api/fundamental/listing/snapshots?universe=NIFTY%20500` | Stored snapshot metadata list (date, slot, time, row_count) |
| `POST /api/fundamental/listing/run` | Run listing job synchronously |
| `POST /api/fundamental/listing/run-async` | Start background listing run (supports `custom_tickers`, `use_llm`) |
| `GET /api/fundamental/listing/status` | Progress/status of background listing run |
| `GET /api/fundamental/listing/result` | Rows + errors of last background listing run |
| `GET /fundamental/screen` / `GET /fundamental/listing` | Flask UI pages (parity with original Streamlit screener/listing) |

## Streamlit routes

| Route | Purpose |
|---|---|
| `/screener` | Single-stock 6-gate screen with manual/LLM peers, Supabase cache |
| `/listing` | Listing snapshots: charts, price/sector, LLM verdicts, CSV download, snapshot history |

## Supabase / DB (non-obvious gotchas)

- `.env` is gitignored — create from `.env.example`. Add `SUPABASE_DB_PASSWORD=<password>` before `init_db`/scheduler will connect.
- Supabase defaults are pre-filled in `engine/fundamental/supabase_store.py`: host `db.sfshqukwdwqyizkbvxbc.supabase.co`, port 5432, db `postgres`, user `postgres`.
- Direct Postgres required for DDL (`init_db`); REST alone cannot create tables.
- `SUPABASE_DB_URL`/`DATABASE_URL` also supported; optional REST vars `SUPABASE_URL` + `SUPABASE_SERVICE_KEY`.
- The direct Supabase host `db.<ref>.supabase.co` is **IPv6-only**; on machines without IPv6 egress use the Supavisor pooler: host `aws-1-eu-west-1.pooler.supabase.com`, port 5432, user `postgres.<ref>` (set `SUPABASE_DB_HOST`, `SUPABASE_DB_USER` in `.env`).
- API responses are passed through `_json_safe` in `app.py` (NaN/Infinity -> null) because Python's JSON emits bare `NaN` that browsers' `JSON.parse` rejects (stored listing snapshots can contain NaN metrics).
- Screener cache: same IST date + same inputs + age <= 3h → served from Supabase only (no yfinance/LLM).
- Listing stock list is fully dynamic — every run downloads current NSE constituents, nothing hardcoded.
- Listing slots: `morning` before 12:30 IST, else `evening`. LLM reconfirms `>= 5` gates passed.

## Verification

```
C:\agents\vitt-mantri\.venv\Scripts\python.exe -m py_compile engine/fundamental/*.py engine/app.py dashboard.py listing_page.py
C:\agents\vitt-mantri\.venv\Scripts\python.exe -c "from engine.fundamental.api import screen_stock; print('imports OK')"
```

Flask health: `GET http://127.0.0.1:8000/health` → 200.
Streamlit health: `GET http://127.0.0.1:8766/_stcore/health` → 200; `/screener` → 200; `/listing` → 200.

No lint/typecheck config; `py_compile` is the de-facto check.

`tests/test_vercel_entrypoints.py` guards both Vercel deploy traps below:
`.venv\Scripts\python.exe -m pytest tests/test_vercel_entrypoints.py -q`

## Vercel deploy budget (do not regress)

- **Entrypoint shape:** every `api/*.py` must expose a top-level `class handler(BaseHTTPRequestHandler)` (or an `app`/`application` WSGI callable). A `def handler(request)` fails the build with *Could not find a top-level "app", "application", or "handler"*.
- **500 MB function limit:** `requirements.txt` is the *runtime* set for the Vercel bundle. It must stay lean — currently ~181 MB of Linux wheels. `streamlit` (→ pyarrow, pydeck, pillow, narwhals), `altair`, `sqlalchemy`, `fastapi[standard]` are local-dashboard only and belong in `requirements-dev.txt`; they pushed the bundle to 519.21 MB and broke the deploy.
- Local dev setup is now `pip install -r requirements-dev.txt` (it includes `-r requirements.txt`).
- `.vercelignore` excludes `.venv/` (~455 MB), `__pycache__`, `.env`, `tests/` and the Streamlit entrypoints from the upload. Secrets must live in Vercel Project Environment Variables, not `.env`.
- Adding a package: check its unpacked size first (`pip install --target` into a temp dir on `--platform manylinux2014_x86_64`), since one binary dep can add tens of MB.

## Windows quirks

- PowerShell: `$env:PYTHONIOENCODING='utf-8'` before python invocations.
- `__pycache__/` and `.env` are gitignored — never commit them.

## Files to treat as source of truth

- `app.py` — Flask app + routes (news + `/api/fundamental/*`).
- `dashboard.py` / `listing_page.py` — Streamlit screener + listing UI (copied from fundamental_screener_v2, imports repointed to `engine.fundamental.*`).
- `engine/fundamental/api.py` — Flask-friendly wrappers for screening.
- `engine/fundamental/screener.py` — 6-gate + trapdoor screening logic.
- `engine/fundamental/supabase_store.py` — DDL, cache, listing snapshots, pagination.
- `engine/fundamental/peer_discovery.py` — LLM chain: NaraRouter → OpenRouter → OpenCode.
- `engine/fundamental/listing.py` / `listing_job.py` / `scheduler.py` — scheduled listing runs.
- `engine/universe.py` — company → ticker map + theme definitions (news side).
- `engine/decoder.py` — headline → BUY/SELL/WATCH mapping (news side).
- `engine/ai.py` — LLM interpretation of headlines (news side).
- `.env.example` — template for `USER_LLM_API_KEY`, `USER_LLM_BASE_URL`, `USER_LLM_MODEL`.

## Relationship to fundamental_screener_v2

The original `fundamental_screener_v2` repo (at `C:\agents\fundamental_screener_v2`) is the source of truth for the screener code. Changes to screening logic should be made there first, then synced into `engine/fundamental/`. The vitt-mantri copy is a runtime integration — do not diverge the screening logic.
