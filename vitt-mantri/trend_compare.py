"""Trend Snapshot Comparison — Streamlit UI.

Compares stored trend snapshots (2 or more dates) side by side:
- Regime changes (BULLISH / BEARISH / NEUTRAL_MIXED / INSUFFICIENT_DATA)
- Close price, DMA 20/50, RSI 14 deltas
- Color-coded regime transition heatmap

Run:
    streamlit run trend_compare.py
"""

from __future__ import annotations

import pandas as pd
import streamlit as st
import altair as alt

from engine.fundamental import supabase_store

st.set_page_config(
    page_title="Vitta-Mantri — Trend Snapshot Compare",
    page_icon="📊",
    layout="wide",
)

st.title("📊 Trend Snapshot Comparison")
st.caption(
    "Compare stored trend snapshots across 2+ dates. Regime, price, DMA, and RSI "
    "changes are shown side by side. Data comes from Supabase (trend_snapshots)."
)

# ------------------------------------------------------------------ helpers
REGIME_COLORS = {
    "BULLISH": "#2e7d32",
    "BEARISH": "#c62828",
    "NEUTRAL_MIXED": "#f9a825",
    "INSUFFICIENT_DATA": "#9e9e9e",
    None: "#9e9e9e",
}


def _load_dates() -> list[str]:
    if not supabase_store.is_configured():
        return []
    return supabase_store.list_trend_snapshot_dates(limit=100)


def _load_snapshot(snapshot_date: str) -> pd.DataFrame:
    rows = supabase_store.get_trend_snapshot_by_date(snapshot_date)
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    # Normalize types
    for col in ("close", "dma_20", "dma_50", "rsi_14"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    df["snapshot_date"] = snapshot_date
    return df


# ------------------------------------------------------------------ sidebar
st.sidebar.header("Snapshot Selection")

dates = _load_dates()
if not dates:
    st.sidebar.warning("Supabase not configured or no snapshots found.")
    st.stop()

selected_dates = st.sidebar.multiselect(
    "Select snapshots to compare (2 or more)",
    options=dates,
    default=dates[:2] if len(dates) >= 2 else dates,
    help="Pick at least 2 dates to see differences.",
)

min_date = st.sidebar.number_input(
    "Min rows per snapshot (filter tickers with data)",
    min_value=1,
    max_value=5000,
    value=1,
)

# ------------------------------------------------------------------ load data
if len(selected_dates) < 2:
    st.info("Select at least 2 snapshots to compare.")
    st.stop()

dfs: dict[str, pd.DataFrame] = {}
with st.spinner("Fetching snapshots from Supabase…"):
    for d in selected_dates:
        df = _load_snapshot(d)
        if not df.empty:
            dfs[d] = df

if not dfs:
    st.error("No data found for selected dates.")
    st.stop()

# ------------------------------------------------------------------ merge on ticker
merged: pd.DataFrame | None = None
for i, (d, df) in enumerate(dfs.items()):
    keep = ["ticker", "trade_date", "close", "dma_20", "dma_50", "rsi_14", "regime", "signal"]
    keep = [c for c in keep if c in df.columns]
    df_sub = df[keep].copy()
    suffix = f"_{d.replace('-', '')}"
    df_sub.columns = [c if c == "ticker" else f"{c}{suffix}" for c in df_sub.columns]
    if merged is None:
        merged = df_sub
    else:
        merged = merged.merge(df_sub, on="ticker", how="outer")

# ------------------------------------------------------------------ regime change heatmap
st.divider()
st.subheader("🎯 Regime Change Heatmap")

regime_cols = [c for c in merged.columns if c.startswith("regime_")]
if len(regime_cols) >= 2:
    regime_df = merged[["ticker"] + regime_cols].copy()
    regime_df.columns = ["ticker"] + [c.replace("regime_", "") for c in regime_cols]

    # Melt for Altair
    melted = regime_df.melt(id_vars=["ticker"], var_name="date", value_name="regime")
    melted["date"] = melted["date"].str.replace("_", "-")

    # Color scale
    color_scale = alt.Scale(
        domain=list(REGIME_COLORS.keys()),
        range=list(REGIME_COLORS.values()),
    )

    heatmap = (
        alt.Chart(melted)
        .mark_rect()
        .encode(
            x=alt.X("date:N", title="Snapshot Date", sort=selected_dates),
            y=alt.Y("ticker:N", title="Ticker", sort="-x"),
            color=alt.Color("regime:N", scale=color_scale, title="Regime"),
            tooltip=["ticker", "date", "regime"],
        )
        .properties(height=max(300, 25 * len(regime_df)))
    )
    st.altair_chart(heatmap, use_container_width=True)

    # Regime transition summary
    st.write("**Regime transitions (first → last selected date):**")
    first_date = regime_cols[0].replace("regime_", "")
    last_date = regime_cols[-1].replace("regime_", "")
    transitions = (
        regime_df.groupby([first_date, last_date])
        .size()
        .reset_index(name="count")
        .sort_values("count", ascending=False)
    )
    transitions.columns = [first_date, last_date, "Tickers"]
    st.dataframe(transitions, use_container_width=True, hide_index=True)
else:
    st.warning("Regime data not available in stored snapshots.")

# ------------------------------------------------------------------ price / RSI deltas
st.divider()
st.subheader("📈 Price & Indicator Deltas")

# Build delta rows
delta_records = []
ticker_col = "ticker"
for i in range(len(selected_dates) - 1):
    d_from = selected_dates[i]
    d_to = selected_dates[i + 1]
    fs = d_from.replace("-", "")
    ts = d_to.replace("-", "")

    close_from = f"close_{fs}"
    close_to = f"close_{ts}"
    rsi_from = f"rsi_14_{fs}"
    rsi_to = f"rsi_14_{ts}"

    sub = merged[[ticker_col, close_from, close_to, rsi_from, rsi_to]].dropna(
        subset=[close_from, close_to]
    )
    for _, row in sub.iterrows():
        c_from = row[close_from]
        c_to = row[close_to]
        r_from = row[rsi_from] if rsi_from in row and pd.notna(row[rsi_from]) else None
        r_to = row[rsi_to] if rsi_to in row and pd.notna(row[rsi_to]) else None
        delta_records.append({
            "ticker": row[ticker_col],
            "from_date": d_from,
            "to_date": d_to,
            "close_from": c_from,
            "close_to": c_to,
            "close_change_pct": round(((c_to - c_from) / c_from * 100), 2) if c_from else None,
            "rsi_from": r_from,
            "rsi_to": r_to,
            "rsi_change": round((r_to - r_from), 2) if (r_from is not None and r_to is not None) else None,
        })

if delta_records:
    delta_df = pd.DataFrame(delta_records)

    # Price change chart
    price_chart = (
        alt.Chart(delta_df.dropna(subset=["close_change_pct"]))
        .mark_bar()
        .encode(
            x=alt.X("close_change_pct:Q", title="Close Change %"),
            y=alt.Y("ticker:N", title="Ticker", sort="-x"),
            color=alt.condition(
                alt.datum.close_change_pct > 0,
                alt.value("#2e7d32"),
                alt.value("#c62828"),
            ),
            tooltip=["ticker", "from_date", "to_date", "close_change_pct"],
        )
        .properties(height=max(300, 20 * len(delta_df)))
    )
    st.altair_chart(price_chart, use_container_width=True)

    # RSI change chart
    rsi_delta = delta_df.dropna(subset=["rsi_change"])
    if not rsi_delta.empty:
        rsi_chart = (
            alt.Chart(rsi_delta)
            .mark_bar()
            .encode(
                x=alt.X("rsi_change:Q", title="RSI Change (points)"),
                y=alt.Y("ticker:N", title="Ticker", sort="-x"),
                color=alt.condition(
                    alt.datum.rsi_change > 0,
                    alt.value("#1f77b4"),
                    alt.value("#ff7f0e"),
                ),
                tooltip=["ticker", "from_date", "to_date", "rsi_change"],
            )
            .properties(height=max(300, 20 * len(rsi_delta)))
        )
        st.altair_chart(rsi_chart, use_container_width=True)

    # Delta table
    st.write("**Detailed changes:**")
    st.dataframe(delta_df, use_container_width=True, hide_index=True)
else:
    st.warning("No overlapping ticker data between selected dates.")

# ------------------------------------------------------------------ raw merged table
st.divider()
st.subheader("🔍 Merged Snapshot Data (all tickers)")
st.dataframe(merged, use_container_width=True, hide_index=True)

st.divider()
st.caption("Vitta-Mantri Trend Snapshot Compare · Supabase-backed · No SQLite")
