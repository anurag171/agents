"""Vitta-Mantri Control Panel — Streamlit UI.

Manual trigger buttons for:
  1. Trend scheduler (ingest + save to Supabase)
  2. Listing scheduler (run listing job + save to Supabase)

Plus a link to the Trend Snapshot Comparison UI.

Run:
    streamlit run control_panel.py
"""

from __future__ import annotations

import requests
import streamlit as st

API_BASE = "http://127.0.0.1:8000"
COMPARE_URL = "http://localhost:8502"  # trend_compare.py default port

st.set_page_config(
    page_title="Vitta-Mantri — Control Panel",
    page_icon="\U0001F6E0\uFE0F",
    layout="wide",
)

st.title("\U0001F6E0\uFE0F Vitta-Mantri Control Panel")
st.caption("Manual scheduler triggers + comparison UI access. Flask API must be running (`python app.py`).")

# ------------------------------------------------------------------ helpers
def api_post(path: str, headers: dict | None = None, timeout: int = 180):
    try:
        r = requests.post(f"{API_BASE}{path}", headers=headers or {}, timeout=timeout)
        return r.status_code, r.json()
    except Exception as exc:
        return None, {"error": str(exc)}

def api_get(path: str, timeout: int = 30):
    try:
        r = requests.get(f"{API_BASE}{path}", timeout=timeout)
        return r.status_code, r.json()
    except Exception as exc:
        return None, {"error": str(exc)}

# ------------------------------------------------------------------ secrets
st.sidebar.header("API Secrets")
trend_secret = st.sidebar.text_input("Trend Cron Secret", type="password", value="embeddinghub17011983")
listing_secret = st.sidebar.text_input("Listing Cron Secret", type="password", value="embeddinghub17011983")

# ------------------------------------------------------------------ scheduler buttons
st.divider()
st.subheader("\U0001F527 Scheduler Triggers (manual)")

col1, col2 = st.columns(2)

with col1:
    st.markdown("### \U0001F4C8 Trend Scheduler")
    st.caption("Runs EOD ingestion: fetch → validate → DMA/RSI → regime → Supabase")
    if st.button("\U0001F680 Run Trend Ingest Now", use_container_width=True, type="primary"):
        code, data = api_post(
            "/api/trend/cron",
            headers={"X-Cron-Secret": trend_secret},
        )
        if code == 200:
            s = data.get("summary", {})
            st.success(
                f"Trend ingest complete — {s.get('success_tickers', 0)}/{s.get('total_tickers', 0)} tickers OK | "
                f"rows upserted: {s.get('rows_upserted', 0)}"
            )
            if data.get("supabase_saved"):
                st.info(f"Saved to Supabase: {data['supabase_saved'].get('row_count', 0)} rows")
            st.json(data)
        else:
            st.error(f"Trend ingest failed: {data}")

    if st.button("\U0001F504 Check Trend Scheduler Status", use_container_width=True):
        code, data = api_get("/api/trend/scheduler/status")
        if code == 200:
            st.json(data)
        else:
            st.error(f"Status failed: {data}")

with col2:
    st.markdown("### \U0001F4CA Listing Scheduler")
    st.caption("Runs NIFTY universe screen → LLM reconfirm → Supabase snapshot")
    if st.button("\U0001F680 Run Listing Job Now", use_container_width=True, type="primary"):
        code, data = api_post(
            "/api/listing/cron",
            headers={"X-Cron-Secret": listing_secret},
        )
        if code == 200:
            st.success(
                f"Listing job complete — {data.get('qualifying', 0)} qualifying stocks | "
                f"rows: {data.get('row_count', 0)}"
            )
            if data.get("snapshot"):
                st.info(f"Snapshot: {data['snapshot'].get('snapshot_date')} {data['snapshot'].get('slot')}")
            st.json(data)
        else:
            st.error(f"Listing job failed: {data}")

# ------------------------------------------------------------------ comparison UI link
st.divider()
st.subheader("\U0001F4CA Trend Snapshot Comparison UI")
st.caption("Visual side-by-side comparison of 2+ stored snapshots (regime, price, DMA, RSI).")

col_link, col_info = st.columns([2, 3])
with col_link:
    st.markdown(
        f"""
        <a href="{COMPARE_URL}" target="_blank">
            <button style="
                background-color:#1f77b4;
                color:white;
                border:none;
                padding:12px 24px;
                font-size:16px;
                border-radius:6px;
                cursor:pointer;
                width:100%;
            ">
            \U0001F50D Open Trend Comparison UI
            </button>
        </a>
        """,
        unsafe_allow_html=True,
    )
    st.caption(f"Runs on: `{COMPARE_URL}`")
    st.caption("Start it with: `streamlit run trend_compare.py`")

with col_info:
    st.info(
        "The Comparison UI reads from Supabase (`trend_snapshots` table). "
        "Run trend ingest at least once, then open the comparison page to see regime changes over time."
    )

# ------------------------------------------------------------------ latest status
st.divider()
st.subheader("\U0001F4CC Latest Trend Status (from Supabase)")

code, data = api_get("/api/trend/status")
if code == 200:
    rows = data.get("tickers", [])
    if rows:
        import pandas as pd
        df = pd.DataFrame(rows)
        st.dataframe(df, use_container_width=True, hide_index=True)
    else:
        st.info("No trend data stored yet. Run trend ingest first.")
else:
    st.warning("Could not fetch status from Flask API. Make sure `python app.py` is running.")

st.divider()
st.caption("Vitta-Mantri Control Panel · Supabase-only · No SQLite")
