"""Fundamental listing page — DB-backed listing snapshots + live run."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st
from dotenv import load_dotenv

from engine.fundamental.listing import (
    IST,
    current_listing_slot,
    fetch_index_constituents,
    normalize_symbol,
    reconfirm_verdicts,
    screen_universe,
)
from engine.fundamental.peer_discovery import configured_providers
from engine.fundamental import supabase_store

load_dotenv(Path(__file__).with_name(".env"))

st.set_page_config(
    page_title="Fundamental Listing",
    page_icon="📋",
    layout="wide",
)

st.title("Fundamental Listing")
st.write(
    "Screen an entire NSE universe through the same 6-gate fundamental rules. "
    "Snapshots are stored date-wise in Supabase and refreshed on the scheduled "
    "09:30 IST and 15:30 IST runs. The promoter gate remains a manual check on "
    "screener.in."
)

THRESHOLD_OPTIONS = {
    "5+ of 6 passed (recommended — all automatable gates pass)": 5,
    "All 6 of 6 passed (strict — requires promoter gate decided)": 6,
    "4+ of 6 passed (include WATCHLIST near-misses)": 4,
}

RECOMMENDATION_COLORS = {
    "BUY_CANDIDATE": "#2e7d32",
    "WATCHLIST": "#f39c12",
    "AVOID": "#d32f2f",
    "AVOID_HARD_FAIL": "#7f1d1d",
    "INSUFFICIENT_DATA": "#90a4ae",
}

SLOT_TIMES = {"morning": "09:30 IST", "evening": "15:30 IST"}


def _format_run_at(value) -> str:
    if not value:
        return ""
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    except Exception:
        return str(value)


def _format_time(value) -> str:
    """Format a timestamp or HH:MM:SS string as HH:MM:SS (IST)."""
    if not value:
        return ""
    text = str(value).strip()
    if len(text) <= 8 and ":" in text:
        return text
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(IST).strftime("%H:%M:%S")
    except Exception:
        return text


def _decorate_rows(rows: list[dict]) -> list[dict]:
    for row in rows:
        llm_verdict = row.get("LLM verdict") or ""
        row["Recommendation"] = llm_verdict or row.get("Verdict") or "UNKNOWN"
        if llm_verdict:
            row["LLM agrees"] = "Yes" if llm_verdict == row.get("Verdict") else "No"
        else:
            row["LLM agrees"] = "—"
    return rows


def _count_df(values: pd.Series, top_n: int | None = None) -> pd.DataFrame:
    cleaned = values.fillna("Unknown").astype(str).replace("", "Unknown")
    counts = cleaned.value_counts()
    if top_n is not None and len(counts) > top_n:
        top = counts.head(top_n)
        other = int(counts.iloc[top_n:].sum())
        counts = pd.concat([top, pd.Series({"Other": other})])
    total = max(1, int(counts.sum()))
    df = counts.reset_index()
    df.columns = ["Category", "Stocks"]
    df["Share %"] = (df["Stocks"] / total * 100).round(1)
    return df


def _donut_chart(
    counts: pd.DataFrame,
    title: str,
    color_scale: dict[str, str] | None = None,
) -> alt.Chart:
    color_encoding = alt.Color(
        "Category:N",
        title=None,
        legend=alt.Legend(orient="bottom"),
    )
    if color_scale:
        color_encoding = alt.Color(
            "Category:N",
            title=None,
            legend=alt.Legend(orient="bottom"),
            scale=alt.Scale(
                domain=list(color_scale),
                range=list(color_scale.values()),
            ),
        )
    base = alt.Chart(counts).encode(
        theta=alt.Theta("Stocks:Q", stack=True),
        color=color_encoding,
        tooltip=[
            alt.Tooltip("Category:N", title="Category"),
            alt.Tooltip("Stocks:Q", title="Stocks"),
            alt.Tooltip("Share %:Q", title="Share %", format=".1f"),
        ],
    )
    arcs = base.mark_arc(
        innerRadius=55,
        outerRadius=110,
        stroke="#ffffff",
        strokeWidth=1.5,
    )
    return arcs.properties(title=title, height=340)


def _display_df(rows: list[dict]) -> pd.DataFrame:
    display_columns = [
        "Ticker",
        "Company",
        "Sector",
        "Industry",
        "Price",
        "Passed",
        "Decided",
        "Verdict",
        "LLM verdict",
        "LLM agrees",
        "LLM reason",
        "Real earnings",
        "Growth",
        "ROE gate",
        "Valuation",
        "Balance sheet",
        "Promoters",
        "P/E",
        "Peer avg P/E",
        "Peers used",
        "ROE %",
        "D/E %",
        "3Y profit CAGR %",
        "OCF/NP",
        "Reasons",
    ]
    df = pd.DataFrame(rows)
    return df[[c for c in display_columns if c in df.columns]]


def _render_listing(
    rows: list[dict],
    errors: list[dict],
    meta: dict,
    min_passed: int,
    threshold_label: str,
) -> None:
    rows = _decorate_rows(rows)
    qualified = [row for row in rows if int(row.get("Passed") or 0) >= min_passed]

    st.divider()
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Snapshot", meta.get("snapshot_label", "Live"))
    m2.metric("Screened", len(rows))
    m3.metric(f"Passed >= {min_passed}", len(qualified))
    m4.metric(
        "LLM reconfirmed",
        sum(1 for row in rows if (row.get("LLM verdict") or "").strip()),
    )

    if meta.get("run_at"):
        snapshot_time = meta.get("snapshot_time") or _format_time(meta.get("run_at"))
        time_part = f"Snapshot time {snapshot_time} IST · " if snapshot_time else ""
        st.caption(
            f"{time_part}Run at {_format_run_at(meta['run_at'])} · {threshold_label}"
        )
    st.info(
        "Promoter holding/pledge is manual in batch mode, so a 5/6 stock has "
        "passed every automatable gate. Verify promoter data before acting. "
        "Peer valuation uses the average P/E of the same yfinance industry "
        "group inside the selected universe."
    )
    if errors:
        st.caption(f"Fetch errors in this run: {len(errors)}")

    st.subheader("Distribution")
    if not qualified:
        st.warning(
            "No stocks in this snapshot met the selected gate threshold. "
            "Try a lower threshold or a larger universe."
        )
    else:
        chart_source = pd.DataFrame(qualified)
        chart_source["Sector label"] = chart_source.get(
            "Sector", pd.Series([""] * len(chart_source))
        ).fillna("").astype(str)
        missing_sector = chart_source["Sector label"].str.strip() == ""
        if missing_sector.any():
            industry = chart_source.get(
                "Industry", pd.Series([""] * len(chart_source))
            ).fillna("").astype(str)
            chart_source.loc[missing_sector, "Sector label"] = industry[missing_sector]

        rec_counts = _count_df(chart_source["Recommendation"])
        sector_counts = _count_df(chart_source["Sector label"], top_n=8)

        col_left, col_right = st.columns(2)
        with col_left:
            st.altair_chart(
                _donut_chart(
                    rec_counts,
                    "Recommendation distribution (LLM-reconfirmed where available)",
                    RECOMMENDATION_COLORS,
                ),
                width="stretch",
            )
        with col_right:
            st.altair_chart(
                _donut_chart(
                    sector_counts,
                    "Sector distribution (qualifying stocks)",
                ),
                width="stretch",
            )

        sector_rec = (
            chart_source.groupby(["Sector label", "Recommendation"])
            .size()
            .reset_index(name="Stocks")
        )
        sector_rec = sector_rec.rename(columns={"Sector label": "Sector"})
        bar = (
            alt.Chart(sector_rec)
            .mark_bar()
            .encode(
                x=alt.X("Sector:N", sort="-y", title=None, axis=alt.Axis(labelAngle=-35)),
                y=alt.Y("Stocks:Q", title="Stocks"),
                color=alt.Color(
                    "Recommendation:N",
                    title=None,
                    scale=alt.Scale(
                        domain=list(RECOMMENDATION_COLORS),
                        range=list(RECOMMENDATION_COLORS.values()),
                    ),
                ),
                tooltip=["Sector:N", "Recommendation:N", "Stocks:Q"],
            )
            .properties(title="Sector-wise recommendations", height=300)
        )
        st.altair_chart(bar, width="stretch")

    st.subheader(f"Qualifying stocks ({len(qualified)})")
    if qualified:
        display_df = _display_df(qualified)
        st.dataframe(
            display_df,
            width="stretch",
            hide_index=True,
            column_config={
                "Price": st.column_config.NumberColumn("Price (₹)", format="%.2f"),
                "Passed": st.column_config.NumberColumn("Passed", format="%d"),
                "Decided": st.column_config.NumberColumn("Decided", format="%d"),
                "P/E": st.column_config.NumberColumn("P/E", format="%.2f"),
                "Peer avg P/E": st.column_config.NumberColumn("Peer avg P/E", format="%.2f"),
                "ROE %": st.column_config.NumberColumn("ROE %", format="%.2f"),
                "D/E %": st.column_config.NumberColumn("D/E %", format="%.2f"),
                "3Y profit CAGR %": st.column_config.NumberColumn("3Y profit CAGR %", format="%.2f"),
                "OCF/NP": st.column_config.NumberColumn("OCF/NP", format="%.2f"),
                "LLM reason": st.column_config.TextColumn("LLM reason", width="large"),
            },
        )
        csv_bytes = display_df.to_csv(index=False).encode("utf-8")
        universe_slug = str(meta.get("universe", "universe")).replace(" ", "_")
        date_slug = str(meta.get("snapshot_date", "latest"))
        st.download_button(
            "Download qualifying list as CSV",
            data=csv_bytes,
            file_name=f"fundamental_listing_{universe_slug}_{date_slug}.csv",
            mime="text/csv",
        )

    with st.expander(
        f"All screened stocks and fetch errors ({len(rows)} screened, {len(errors)} errors)"
    ):
        if rows:
            st.markdown("**All screened stocks**")
            all_df = pd.DataFrame(rows)
            st.dataframe(all_df, width="stretch", hide_index=True)
        if errors:
            st.markdown("**Fetch errors**")
            st.dataframe(pd.DataFrame(errors), width="stretch", hide_index=True)


# ------------------------------------------------------------------- controls
top_left, top_right = st.columns([2, 2])
universe = top_left.selectbox(
    "Universe",
    ("NIFTY 500", "NIFTY 100", "NIFTY 50", "Custom tickers"),
    index=0,
    key="listing_universe",
    help=(
        "NIFTY constituents are fetched live from NSE archives on every run "
        "(never a fixed list). Stored snapshots are loaded from Supabase for "
        "index universes."
    ),
)
threshold_label = top_right.selectbox(
    "Minimum gates passed",
    tuple(THRESHOLD_OPTIONS),
    index=0,
    key="listing_threshold",
)
min_passed = THRESHOLD_OPTIONS[threshold_label]

rows_to_render = None
errors_to_render: list[dict] = []
meta_to_render: dict = {}

if universe != "Custom tickers":
    if supabase_store.is_configured():
        try:
            snapshots = supabase_store.list_listing_snapshots(universe, limit=30)
        except Exception as exc:
            snapshots = []
            st.warning(
                "Could not read Supabase listing snapshots: "
                f"{str(exc)[:220]}. Run `python init_db.py` if tables are missing."
            )
        if snapshots:
            labels = []
            for snap in snapshots:
                snap_time = snap.get("snapshot_time") or _format_time(
                    snap.get("run_at")
                )
                labels.append(
                    f"{snap['snapshot_date']} · {snap['slot']} · "
                    f"{snap_time or '--:--:--'} IST · {snap['row_count']} stocks"
                )
            selected_label = st.selectbox(
                "Stored snapshot (date · slot · time)",
                labels,
                index=0,
                key=f"listing_snapshot_{universe}",
                help="Snapshots are saved at 09:30 IST (morning) and 15:30 IST (evening).",
            )
            selected_meta = snapshots[labels.index(selected_label)]
            try:
                snapshot = supabase_store.get_listing_snapshot(
                    universe,
                    selected_meta["snapshot_date"],
                    selected_meta["slot"],
                )
            except Exception as exc:
                snapshot = None
                st.warning(f"Could not load listing snapshot: {str(exc)[:220]}")
            if snapshot:
                rows_to_render = snapshot["rows"]
                snapshot_time = snapshot.get("snapshot_time") or _format_time(
                    snapshot.get("run_at")
                )
                meta_to_render = {
                    "universe": universe,
                    "snapshot_date": snapshot["snapshot_date"],
                    "slot": snapshot["slot"],
                    "snapshot_time": snapshot_time,
                    "run_at": snapshot.get("run_at", ""),
                    "snapshot_label": (
                        f"{snapshot['snapshot_date']} · {snapshot['slot']}"
                    ),
                }
        elif not st.session_state.get("live_listing"):
            st.info(
                f"No stored snapshot yet for {universe}. Start `python scheduler.py` "
                "(runs at 09:30 and 15:30 IST), run `python listing_job.py`, or use "
                "the manual live run below."
            )
    else:
        st.caption(
            "Supabase is not configured; showing live results only. Add "
            "SUPABASE_DB_PASSWORD to .env and run `python init_db.py` to persist "
            "morning/evening snapshots."
        )

live = st.session_state.get("live_listing")
if rows_to_render is None and live and live.get("universe") == universe:
    rows_to_render = live["rows"]
    errors_to_render = live.get("errors", [])
    meta_to_render = live.get("meta", {})

providers = configured_providers()
with st.expander(
    "Run live screening now (manual refresh)",
    expanded=rows_to_render is None,
):
    with st.form("listing_form"):
        custom_tickers = st.text_area(
            "Custom tickers (used only when Universe = Custom tickers)",
            placeholder="RELIANCE, TCS, INFY, HDFCBANK",
            help="Comma, space, or newline separated NSE/BSE ticker symbols.",
        )
        adv1, adv2 = st.columns(2)
        max_workers = adv1.slider(
            "Parallel fetch workers",
            min_value=2,
            max_value=16,
            value=8,
            help="Higher is faster but may hit yfinance rate limits.",
        )
        use_llm_reconfirm = adv2.checkbox(
            "Reconfirm qualifying verdicts via LLM",
            value=bool(providers),
            disabled=not providers,
            help=(
                "Available: " + " -> ".join(providers)
                if providers
                else "No LLM provider configured."
            ),
        )
        run_listing = st.form_submit_button("Run live listing", type="primary")

if run_listing:
    try:
        if universe == "Custom tickers":
            raw_symbols = [
                part for part in re.split(r"[\s,;]+", custom_tickers) if part.strip()
            ]
            symbols = [normalize_symbol(s) for s in raw_symbols]
            if not symbols:
                st.error("Enter at least one ticker for the custom universe.")
                st.stop()
        else:
            with st.spinner(f"Fetching {universe} constituents from NSE..."):
                constituents = fetch_index_constituents(universe)
            symbols = [normalize_symbol(row["symbol"]) for row in constituents]
    except Exception as exc:
        st.error(f"Could not load the universe: {exc}")
        st.stop()

    progress_bar = st.progress(0.0)
    progress_text = st.empty()

    def on_progress(done: int, total: int, symbol: str, err: str | None) -> None:
        if done == total or done % 5 == 0 or err:
            progress_bar.progress(done / total if total else 1.0)
            suffix = f" (last: {symbol}{' — error' if err else ''})"
            progress_text.caption(f"Fetched {done}/{total} symbols{suffix}")

    with st.spinner(f"Screening {len(symbols)} stocks..."):
        rows, errors = screen_universe(
            symbols,
            progress_cb=on_progress,
            max_workers=max_workers,
        )
    progress_bar.progress(1.0)
    progress_text.caption(f"Completed {len(rows)} stocks, {len(errors)} fetch errors.")

    confirmed = 0
    if use_llm_reconfirm and providers and rows:
        with st.spinner("Asking LLM to reconfirm qualifying verdicts..."):
            confirmed = reconfirm_verdicts(rows, min_passed=min_passed)
        if confirmed:
            st.info(f"LLM reconfirmed {confirmed} qualifying verdict(s).")

    saved_meta = None
    save_error = None
    if universe != "Custom tickers" and supabase_store.is_configured():
        slot = current_listing_slot()
        try:
            saved_meta = supabase_store.save_listing_snapshot(
                universe,
                slot,
                rows,
            )
        except Exception as exc:
            save_error = str(exc)

    if saved_meta is not None:
        st.success(
            f"Saved {saved_meta['row_count']} rows to Supabase for "
            f"{saved_meta['snapshot_date']} · {saved_meta['slot']} at "
            f"{saved_meta.get('snapshot_time', '')} IST."
        )
        st.session_state.pop("live_listing", None)
        st.session_state.pop(f"listing_snapshot_{universe}", None)
        st.rerun()
    else:
        if save_error:
            st.warning(
                "Could not save snapshot to Supabase (showing live results): "
                f"{save_error[:220]}"
            )
        now_ist = datetime.now(IST)
        live_meta = {
            "universe": universe,
            "snapshot_label": "Live",
            "snapshot_time": now_ist.strftime("%H:%M:%S"),
            "run_at": now_ist.astimezone(timezone.utc).isoformat(),
        }
        st.session_state["live_listing"] = {
            "universe": universe,
            "rows": rows,
            "errors": errors,
            "meta": live_meta,
        }
        rows_to_render = rows
        errors_to_render = errors
        meta_to_render = live_meta

if rows_to_render is not None:
    _render_listing(
        rows_to_render,
        errors_to_render,
        meta_to_render,
        min_passed,
        threshold_label,
    )
