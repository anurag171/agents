"""Streamlit dashboard for the fundamental stock screener."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import streamlit as st
from dotenv import load_dotenv

from engine.fundamental.peer_discovery import (
    configured_providers,
    validate_manual_peers,
    validate_tickers,
)
from engine.fundamental.screener import (
    fetch_facts,
    llm_analyze,
    llm_find_peers,
    load_cached_screen,
    result_from_dict,
    save_cached_screen,
    screen,
)
from engine.fundamental import supabase_store


load_dotenv(Path(__file__).with_name(".env"))


GATE_LABELS = {
    "real_earnings": "Real earnings",
    "growth": "Profit growth",
    "returns": "Return on equity",
    "valuation": "Peer valuation",
    "balance_sheet": "Balance sheet",
    "promoters": "Promoter quality",
}

IST = timezone(timedelta(hours=5, minutes=30), name="IST")


def _format_ist_time(value) -> str:
    """Format an ISO timestamp or time-only string as HH:MM:SS IST."""
    if not value:
        return ""
    text = str(value).strip()
    if len(text) <= 8 and text.count(":") >= 1:
        return text
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(IST).strftime("%H:%M:%S")
    except Exception:
        return text

VERDICT_COLORS = {
    "BUY_CANDIDATE": "green",
    "BUY_CANDIDATE_WATCH_PRICE": "green",
    "WATCHLIST": "orange",
    "AVOID": "red",
    "AVOID_HARD_FAIL": "red",
    "INSUFFICIENT_DATA": "gray",
}


def _format_value(value, suffix=""):
    return "N/A" if value is None else f"{value:,.2f}{suffix}"


def _render_results(facts, result):
    st.subheader(facts["name"])
    if facts["sector"] or facts["industry"]:
        st.caption(" · ".join(part for part in (facts["sector"], facts["industry"]) if part))

    passed = sum(gate.passed is True for gate in result.gates)
    decided = sum(gate.passed is not None for gate in result.gates)
    verdict_color = VERDICT_COLORS.get(result.verdict, "gray")
    st.markdown(
        f"## :{verdict_color}[{result.verdict.replace('_', ' ')}]"
    )
    st.caption(f"{passed} gates passed · {decided} of 6 determined")

    if result.trapdoor:
        st.error("Hard-fail trapdoor: " + "; ".join(result.trapdoor))
    for reason in result.reasons:
        st.write(reason)
    for warning in result.peer_warnings:
        st.warning(warning)

    if result.llm_note:
        with st.expander("LLM interpretation", expanded=True):
            st.write(result.llm_note)

    st.markdown("### Fundamental snapshot")
    metrics = st.columns(4)
    metric_values = (
        ("P/E", _format_value(facts["pe"])),
        ("ROE", _format_value(facts["roe"] * 100 if facts["roe"] is not None else None, "%")),
        ("Debt / equity", _format_value(facts["debt_to_equity"], "%")),
        ("3-year profit CAGR", _format_value(facts["profit_cagr_3y"], "%")),
    )
    for column, (label, value) in zip(metrics, metric_values):
        column.metric(label, value)

    st.markdown("### Gate indicators")
    for start in range(0, len(result.gates), 3):
        row = st.columns(3)
        for column, gate in zip(row, result.gates[start : start + 3]):
            with column:
                with st.container(border=True):
                    label = GATE_LABELS.get(gate.name, gate.name.replace("_", " ").title())
                    if gate.passed is True:
                        status = ":green[PASS]"
                    elif gate.passed is False:
                        status = ":red[FAIL]"
                    elif gate.name == "balance_sheet" and facts["is_bank"]:
                        status = ":blue[SKIPPED]"
                    else:
                        status = ":orange[UNKNOWN]"
                    st.markdown(f"**{label}** · {status}")
                    st.caption(gate.detail)

    if result.verdict == "INSUFFICIENT_DATA":
        st.info(
            "The screener instructions require at least four determined gates. "
            "Check missing fundamentals and verify promoter data on screener.in."
        )
    st.caption(
        "Screening indicators only—not investment advice. Verify source data and filings "
        "before making decisions. Promoter information is entered manually."
    )


def _history_facts_view(row: dict) -> dict:
    """Fill defaults so older cached facts can be rendered safely."""
    facts = dict(row.get("facts") or {})
    facts.setdefault("name", row.get("ticker") or "")
    facts.setdefault("sector", "")
    facts.setdefault("industry", "")
    facts.setdefault("pe", None)
    facts.setdefault("roe", None)
    facts.setdefault("debt_to_equity", None)
    facts.setdefault("profit_cagr_3y", None)
    facts.setdefault("is_bank", False)
    return facts


def _render_history_report(row: dict) -> None:
    facts = _history_facts_view(row)
    try:
        result = result_from_dict(row.get("result") or {})
    except Exception as exc:
        st.warning(f"Could not parse saved assessment: {exc}")
        return

    meta = []
    if row.get("screened_date"):
        meta.append(f"Screened {row['screened_date']}")
    if row.get("screened_time"):
        meta.append(f"at {row['screened_time']} IST")
    if row.get("ticker"):
        meta.append(f"Ticker {row['ticker']}")
    price = facts.get("price")
    if isinstance(price, (int, float)):
        meta.append(f"Price ₹{price:,.2f}")

    st.markdown("#### Read-only screening report")
    if meta:
        st.caption(" · ".join(meta))
    with st.container(border=True):
        _render_results(facts, result)


def _render_previous_screens() -> None:
    if not supabase_store.is_configured():
        return
    st.divider()
    st.subheader("Previous screenings")
    st.caption(
        "Saved screener assessments from Supabase in pages, newest first. "
        "Click a row to open its read-only assessment report."
    )
    page_size = st.selectbox(
        "Rows per page",
        (5, 10, 20, 50),
        index=1,
        key="history_page_size",
    )
    if st.session_state.get("_history_page_size") != page_size:
        st.session_state["history_page"] = 1
        st.session_state["_history_page_size"] = page_size
    page = max(1, int(st.session_state.get("history_page", 1)))

    try:
        data = supabase_store.list_screener_snapshots(page=page, page_size=page_size)
    except Exception as exc:
        st.warning(
            "Could not load previous screenings from Supabase: "
            f"{str(exc)[:220]}. Run `python init_db.py` if tables are missing."
        )
        return

    page = int(data.get("page", 1))
    pages = int(data.get("pages", 1))
    total = int(data.get("total", 0))
    rows = data.get("rows") or []
    st.session_state["history_page"] = page

    if total == 0 or not rows:
        st.info("No previous screenings saved yet. Run a screen to create the first one.")
        return

    left, middle, right = st.columns([1, 2, 1])
    with left:
        if st.button("← Newer", disabled=page <= 1, key="history_prev"):
            st.session_state["history_page"] = max(1, page - 1)
            st.rerun()
    with middle:
        st.caption(
            f"Page {page} of {pages} · {total} saved screening"
            f"{'s' if total != 1 else ''}"
        )
    with right:
        if st.button("Older →", disabled=page >= pages, key="history_next"):
            st.session_state["history_page"] = min(pages, page + 1)
            st.rerun()

    summary = []
    for row in rows:
        facts = _history_facts_view(row)
        result = row.get("result") or {}
        verdict = str(result.get("verdict") or "UNKNOWN")
        passed = int(result.get("score") or 0)
        decided = int(result.get("decided_count") or 0)
        reasons = " · ".join(str(r) for r in (result.get("reasons") or []))
        roe = facts.get("roe")
        summary.append({
            "Date": row.get("screened_date") or "",
            "Time IST": row.get("screened_time") or "",
            "Ticker": row.get("ticker") or facts.get("ticker") or "",
            "Company": facts.get("name") or "",
            "Verdict": verdict,
            "Passed": passed,
            "Decided": decided,
            "Price": facts.get("price"),
            "P/E": facts.get("pe"),
            "ROE %": round(roe * 100, 2) if isinstance(roe, (int, float)) else None,
            "Reasons": reasons[:180],
        })

    event = st.dataframe(
        summary,
        hide_index=True,
        width="stretch",
        key=f"history_table_{page}_{page_size}",
        on_select="rerun",
        selection_mode="single-row",
        column_config={
            "Passed": st.column_config.NumberColumn(format="%d"),
            "Decided": st.column_config.NumberColumn(format="%d"),
            "Price": st.column_config.NumberColumn("Price (₹)", format="%.2f"),
            "P/E": st.column_config.NumberColumn(format="%.2f"),
            "ROE %": st.column_config.NumberColumn(format="%.2f"),
            "Reasons": st.column_config.TextColumn(width="large"),
        },
    )

    selected_rows = []
    try:
        selected_rows = list(event.selection.rows)
    except Exception:
        selected_rows = []
    if selected_rows:
        selected_index = int(selected_rows[0])
        if 0 <= selected_index < len(rows):
            _render_history_report(rows[selected_index])
    else:
        st.caption(
            "Select a row in the table above to view its full read-only assessment."
        )

    if pages > 1:
        bottom_left, bottom_mid, bottom_right = st.columns([1, 2, 1])
        with bottom_left:
            if st.button("← Newer", disabled=page <= 1, key="history_prev_bottom"):
                st.session_state["history_page"] = max(1, page - 1)
                st.rerun()
        with bottom_mid:
            st.caption(f"Page {page} of {pages}")
        with bottom_right:
            if st.button("Older →", disabled=page >= pages, key="history_next_bottom"):
                st.session_state["history_page"] = min(pages, page + 1)
                st.rerun()


def main():
    st.set_page_config(
        page_title="Fundamental Screener",
        page_icon="📊",
        layout="wide",
    )
    st.title("Fundamental Screener")
    st.write("Evaluate an Indian stock against six fundamental gates and three trapdoors.")

    with st.form("screen_form"):
        st.subheader("Stock")
        symbol_col, exchange_col = st.columns([3, 1])
        ticker = symbol_col.text_input("Ticker", placeholder="RELIANCE").strip().upper()
        exchange = exchange_col.selectbox("Exchange", ("NSE", "BSE"))

        peer_col, llm_col = st.columns([3, 1])
        peer_symbols = peer_col.text_input(
            "Peer tickers (required unless LLM is used)",
            placeholder="KPRMILL, TRIDENT",
            help="Enter 2–3 comparable companies; Gate 4 remains unknown without peers.",
        )
        providers = configured_providers()
        llm_available = bool(providers)
        use_llm = llm_col.checkbox(
            "Auto-find peers via LLM",
            value=False,
            disabled=not llm_available,
            help=(
                "Uses NaraRouter -> OpenRouter -> OpenCode to suggest peers. "
                + (
                    "No LLM provider configured."
                    if not llm_available
                    else "Available: " + " -> ".join(providers)
                )
            ),
        )

        st.subheader("Manual checks")
        checked = st.checkbox(
            "I checked promoter shareholding and pledge data on screener.in"
        )
        promoter_col, trend_col = st.columns(2)
        pledged = promoter_col.number_input(
            "Promoter shares pledged (%)",
            min_value=0.0,
            max_value=100.0,
            value=0.0,
            step=0.1,
            disabled=not checked,
            help="Only enable the manual check after verifying current filings.",
        )
        trend_options = {
            "Not checked": None,
            "Stable / rising": "stable_or_rising",
            "Falling": "falling",
        }
        trend_label = trend_col.selectbox(
            "Promoter holding trend",
            tuple(trend_options),
            disabled=not checked,
        )

        st.subheader("Trapdoor flags")
        flag_col1, flag_col2, flag_col3 = st.columns(3)
        auditor_resigned = flag_col1.checkbox("Auditor resigned / qualified opinion")
        dilution = flag_col2.checkbox("Repeated equity dilution")
        tip_received = flag_col3.checkbox("Stock came from a tip / target-price message")

        st.subheader("Analysis")
        llm_analyze_flag = st.checkbox(
            "Ask LLM to interpret the verdict",
            value=False,
            disabled=not llm_available,
            help="Adds a plain-language explanation of the verdict, biggest strength, and biggest risk.",
        )
        force_refresh = False
        if supabase_store.is_configured():
            force_refresh = st.checkbox(
                "Force fresh fetch (ignore 3-hour Supabase cache)",
                value=False,
                help=(
                    "A screen with the same inputs on the same IST date is served "
                    "from Supabase if it is under 3 hours old."
                ),
            )

        submitted = st.form_submit_button("Run screen", type="primary")

    if submitted:
        st.session_state.pop("screen_result", None)
        st.session_state.pop("screen_cache_info", None)
        raw_peers = [part.strip().upper() for part in peer_symbols.split(",") if part.strip()]
        if not ticker:
            st.error("Enter a stock ticker.")
            return
        suffix = ".NS" if exchange == "NSE" else ".BO"
        symbol = ticker if ticker.endswith((".NS", ".BO")) else ticker + suffix
        promoter_pledged_value = pledged if checked else 0.0
        promoter_trend_value = trend_options[trend_label]
        llm_auto_peers = bool(use_llm and not raw_peers)

        query_hash = supabase_store.make_screen_cache_key(
            ticker=symbol,
            exchange=exchange,
            peers=raw_peers,
            llm_peers=llm_auto_peers,
            tip_received=tip_received,
            auditor_resigned=auditor_resigned,
            dilution=dilution,
            promoter_pledged=promoter_pledged_value,
            promoter_trend=promoter_trend_value,
            llm_analyze=llm_analyze_flag,
        )

        cache_hit = False
        if not force_refresh:
            cached = load_cached_screen(query_hash)
            if cached is not None:
                facts, result, screened_at, screened_time = cached
                st.session_state["screen_result"] = (facts, result)
                st.session_state["screen_cache_info"] = {
                    "source": "cache",
                    "screened_at": screened_at,
                    "screened_time": screened_time,
                }
                cache_hit = True

        if not cache_hit:
            peers = list(raw_peers)
            extra_warnings: list[str] = []
            peer_result = None
            if not peers and use_llm:
                with st.spinner("Asking LLM for peer companies..."):
                    _info = {}
                    try:
                        import yfinance as yf
                        _info = yf.Ticker(symbol).info or {}
                    except Exception:
                        pass
                    found = llm_find_peers(
                        _info.get("longName", ticker),
                        _info.get("industry", ""),
                    )
                if found:
                    normalized = [
                        p if p.endswith((".NS", ".BO")) else p + suffix
                        for p in found
                    ]
                    valid, invalid = validate_tickers(normalized)
                    for bad in invalid:
                        extra_warnings.append(
                            f"LLM peer '{bad}' not found via yfinance — dropped"
                        )
                    if valid:
                        peers = valid
                        st.info("LLM suggested peers: " + ", ".join(peers))
                else:
                    st.warning("LLM returned no peers. Enter them manually.")
            elif peers:
                peer_result = validate_manual_peers(peers, default_suffix=suffix)
                peers = peer_result.peers

            if len(peers) < 2:
                for warning in extra_warnings:
                    st.warning(warning)
                if peer_result is not None:
                    for warning in peer_result.warnings:
                        st.warning(warning)
                st.error("Enter at least two valid peer tickers (or enable LLM auto-find) to evaluate Gate 4.")
                return

            with st.spinner(f"Fetching fundamentals for {symbol}..."):
                try:
                    facts = fetch_facts(symbol, peers)
                    result = screen(
                        facts,
                        tip_received=tip_received,
                        auditor_resigned=auditor_resigned,
                        dilution=dilution,
                        promoter_pledged=promoter_pledged_value,
                        promoter_trend=promoter_trend_value,
                    )
                    if peer_result is not None:
                        result.peer_source = peer_result.source
                        result.peer_warnings = list(peer_result.warnings)
                    for warning in facts.get("peer_warnings", []):
                        if warning not in result.peer_warnings:
                            result.peer_warnings.append(warning)
                    for warning in extra_warnings:
                        if warning not in result.peer_warnings:
                            result.peer_warnings.append(warning)
                    if llm_analyze_flag:
                        with st.spinner("Asking LLM to interpret..."):
                            result.llm_note = llm_analyze(facts, result)
                    saved, save_error = save_cached_screen(
                        query_hash, symbol, facts, result
                    )
                    st.session_state["screen_result"] = (facts, result)
                    st.session_state["screen_cache_info"] = {
                        "source": "live",
                        "saved": saved,
                        "save_error": save_error,
                        "screened_time": datetime.now(IST).strftime("%H:%M:%S"),
                    }
                except Exception as exc:
                    st.error(f"Could not complete the screen: {exc}")

    if "screen_result" in st.session_state:
        facts, result = st.session_state["screen_result"]
        cache_info = st.session_state.get("screen_cache_info") or {}
        st.divider()
        if cache_info.get("source") == "cache":
            screened_time = _format_ist_time(
                cache_info.get("screened_time") or cache_info.get("screened_at")
            )
            st.caption(
                "Loaded from Supabase cache — screened at "
                f"{screened_time} IST ({cache_info.get('screened_at', '')}; "
                "same IST date, <= 3h)."
            )
        elif cache_info.get("saved"):
            saved_time = cache_info.get("screened_time") or ""
            suffix = f" at {saved_time} IST" if saved_time else ""
            st.caption(f"Saved to Supabase screener cache{suffix}.")
        elif cache_info.get("save_error"):
            st.caption(f"Supabase cache save skipped: {cache_info['save_error'][:160]}")
        _render_results(facts, result)

    _render_previous_screens()


if __name__ == "__main__":
    nav = st.navigation([
        st.Page(main, title="Screener", icon="📊", url_path="screener", default=True),
        st.Page(
            "listing_page.py",
            title="Fundamental Listing",
            icon="📋",
            url_path="listing",
        ),
    ])
    nav.run()
