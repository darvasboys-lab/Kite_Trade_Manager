"""Explicit, staged FYERS scans. No market-data requests on page rendering."""
from __future__ import annotations

from datetime import datetime
from hashlib import sha256
from html import escape
from decimal import Decimal, InvalidOperation
import time
import pandas as pd
import streamlit as st

from .ce_eod_remote import IST
from .fyers_ui import connected_fyers, _scope
from .fyers_readonly import (
    FyersDataError, fetch_cash_quotes, fetch_chain, resolve_expiry_timestamp,
    fetch_daily_levels, fetch_r1_intraday_bars, fetch_futures_quotes,
)
from .screener import INDEX_SYMBOLS, choose_expiry, expiry_options
from .technical_ui import attach_technical_columns
from .r1_today import session_r1_cross
from .tradingview_links import clickable_stock_frame, TRADINGVIEW_SYMBOL_DISPLAY, tradingview_chart_url
from .mobile_cards import card_pages, card_value, phone_layout, sort_ce5_rows, card_disclosure
from .table_layout import dataframe_key, autofit_column_config, autofit_enabled, click_autofit, financial_column_config

BATCH = 35
BATCH_INTERVAL_SECONDS = 60.0
HISTORY_BATCH = 10
STATE = "ccs_selective_scan"
FUTURES_STATE = "ccs_futures_discount_snapshot"
FUTURES_MAX_LAKH = 7
R1_ALL = "Include all stocks"
R1_ABOVE = "Above R1 only"
R1_COLUMN = "> R1"



# Import the legacy scanner stack only when a scan or catalogue is requested.
# Cached-only Home uses neither of these paths.
def otm_home_dataframe(*args, **kwargs):
    from .otm_home import otm_home_dataframe as build
    return build(*args, **kwargs)


def filter_home_contracts(*args, **kwargs):
    from .otm_home import filter_home_contracts as apply
    return apply(*args, **kwargs)


def attach_futures_columns(*args, **kwargs):
    from .otm_home import attach_futures_columns as attach
    return attach(*args, **kwargs)


def _auto_universe():
    from .screener_ui import _auto_universe as load
    return load()


def _stamp():
    return datetime.now(IST).strftime("%d %b %H:%M:%S IST")


def new_snapshot(key, expiry, maximum, minimum, r1_filter=R1_ALL):
    return dict(key=key, expiry=expiry, maximum=maximum, minimum=minimum,
                cash={}, calls={}, straddles={}, attempted=set(), levels={},
                r1_filter=r1_filter, levels_day="", history_attempted=set(),
                crosses={}, r1_day="", cash_at="", options_at="", epoch=None,
                error="", stopped=False, auto_scan=False, next_batch_at=0.0,
                scan_day="")


def contract_candidates(available, snapshot):
    frame = otm_home_dataframe(available, snapshot["cash"], {},
                               expiry=snapshot["expiry"])
    frame = filter_home_contracts(frame, snapshot["maximum"])
    return frame.sort_values("Contract size (₹)", na_position="last")


def premium_rows(available, snapshot):
    frame = otm_home_dataframe(available, snapshot["cash"], snapshot["calls"],
                               straddles=snapshot["straddles"], expiry=snapshot["expiry"])
    frame = filter_home_contracts(frame, snapshot["maximum"])
    values = pd.to_numeric(frame["5%+ OTM CE (%)"], errors="coerce")
    return frame.loc[values.notna() & (values > snapshot["minimum"])].reset_index(drop=True)


def _ensure_history_day(snapshot, today):
    if snapshot.get("levels_day") != today.isoformat():
        snapshot["levels"] = {}
        snapshot["history_attempted"] = set()
        snapshot["levels_day"] = today.isoformat()


def r1_status(cmp, levels):
    """Strictly above the current monthly pivot; missing evidence is unknown."""
    try:
        price = Decimal(str(cmp))
        pivot = Decimal(str(getattr(levels, "monthly_r1", None)))
        if price.is_finite() and pivot.is_finite() and price > 0 and pivot > 0:
            return "✅ Yes" if price > pivot else "No"
    except (InvalidOperation, ValueError, TypeError):
        pass
    return "—"


def qualified_rows(available, snapshot):
    frame = premium_rows(available, snapshot)
    frame[R1_COLUMN] = [
        r1_status(cmp, snapshot["levels"].get(symbol))
        for symbol, cmp in zip(frame["Stock"], frame["CMP (₹)"])
    ]
    if snapshot.get("r1_filter", R1_ALL) == R1_ABOVE:
        frame = frame.loc[frame[R1_COLUMN] == "✅ Yes"]
    return frame.reset_index(drop=True)


def pending_r1_symbols(available, snapshot):
    attempted = snapshot.get("history_attempted", set())
    return [s for s in premium_rows(available, snapshot)["Stock"]
            if s not in snapshot["levels"] and s not in attempted]


def load_shortlist_history(access, snapshot, symbols, *, today=None):
    """One daily history per shortlisted name; shared with Market Screener."""
    today = today or datetime.now(IST).date()
    _ensure_history_day(snapshot, today)
    if snapshot["stopped"]:
        return 0
    attempted = snapshot.setdefault("history_attempted", set())
    count = 0
    try:
        for symbol in list(dict.fromkeys(symbols))[:HISTORY_BATCH]:
            if symbol in snapshot["levels"] or symbol in attempted:
                continue
            attempted.add(symbol)
            snapshot["levels"][symbol] = fetch_daily_levels(access, symbol, day=today)
            count += 1
    except FyersDataError as exc:
        snapshot["error"] = str(exc)
        snapshot["stopped"] = True
    except Exception:
        snapshot["error"] = "Daily history scan stopped."
        snapshot["stopped"] = True
    return count


def next_option_batch(access, available, snapshot, *, limit=BATCH, ranked_candidates=None):
    """Only contract-qualified, previously unattempted names; no retry loop."""
    candidates = (contract_candidates(available, snapshot)["Stock"].tolist()
                  if ranked_candidates is None else ranked_candidates)
    pending = [s for s in candidates if s not in snapshot["attempted"]][:max(0, min(BATCH, limit))]
    if not pending or snapshot["stopped"]:
        return 0
    snapshot["error"] = ""
    done = 0
    try:
        if not snapshot["epoch"]:
            snapshot["epoch"], _ = resolve_expiry_timestamp(access, snapshot["expiry"], probe=pending[0])
        for symbol in pending:
            snapshot["attempted"].add(symbol)
            call, straddle = fetch_chain(access, symbol, snapshot["expiry"], snapshot["epoch"])
            if call is not None:
                snapshot["calls"][symbol] = call
            if straddle is not None:
                snapshot["straddles"][symbol] = straddle
            done += 1
    except FyersDataError as exc:
        snapshot["error"] = str(exc)
        snapshot["stopped"] = True
    except Exception:
        snapshot["error"] = "Option scan stopped after unexpected data error."
        snapshot["stopped"] = True
    snapshot["options_at"] = _stamp()
    return done


def pending_option_symbols(available, snapshot):
    return [s for s in contract_candidates(available, snapshot)["Stock"]
            if s not in snapshot["attempted"]]


def automatic_work_pending(available, snapshot):
    return bool(pending_option_symbols(available, snapshot)
                or pending_r1_symbols(available, snapshot))


def run_automatic_batch(access, available, snapshot, *, now=None):
    """At most one batch per minute; all requests share existing FYERS pacing.

    Synchronous execution on the Streamlit session thread prevents overlapping
    automatic batches. A late tick never catches up by issuing extra batches.
    """
    now = time.monotonic() if now is None else now
    if (not snapshot.get("auto_scan") or snapshot["stopped"]
            or not snapshot["cash_at"]):
        return False
    if snapshot.get("scan_day") != datetime.now(IST).date().isoformat():
        snapshot["auto_scan"] = False
        return False
    if not automatic_work_pending(available, snapshot):
        snapshot["auto_scan"] = False
        return False
    if now < snapshot.get("next_batch_at", 0.0):
        return False
    # Reserve the next time slot BEFORE doing I/O, including on error.
    snapshot["next_batch_at"] = now + BATCH_INTERVAL_SECONDS
    next_option_batch(access, available, snapshot)
    if not snapshot["stopped"]:
        load_shortlist_history(access, snapshot, pending_r1_symbols(available, snapshot))
    if snapshot["stopped"] or not automatic_work_pending(available, snapshot):
        snapshot["auto_scan"] = False
    return True


@st.fragment(run_every="3s")
def _automatic_scan_heartbeat():
    """Only mounted on Home; never continue after navigation or logout."""
    if (st.session_state.get("ccs_stock_strategy_active")
            or st.session_state.get("ccs_legacy_full_scan")
            or st.session_state.get("ccs_selective_page") != "◎ OTM CE Home"):
        return
    access = connected_fyers()
    snapshot = _snapshot(access)
    data = st.session_state.get("fno_universe_data")
    if not snapshot or not data or not snapshot.get("auto_scan"):
        return
    available = _universe_rows(data[0], snapshot["expiry"])
    if run_automatic_batch(access, available, snapshot):
        st.rerun(scope="app")
    elif not snapshot.get("auto_scan"):
        st.rerun(scope="app")
    else:
        seconds = max(0, int(snapshot.get("next_batch_at", 0) - time.monotonic()))
        st.caption(f"Automatic scan active · next batch in ~{seconds}s · "
                   f"up to {BATCH} new option chains per minute.")


def _snapshot(access):
    snap = st.session_state.get(STATE)
    if not access or not snap or snap["key"] != _scope(access, [], snap["expiry"]):
        return None
    return snap


def _universe_rows(universe, expiry):
    return [item for item in universe
            if item.entry.symbol not in INDEX_SYMBOLS and expiry in item.entry.lots]


STRATEGY_COLUMNS = {
    "5%+ OTM CE (%)": "Covered call",
    "ATM Straddle Total (₹)": "Short straddle",
    "Straddle (%)": "Short straddle",
}


def strategy_cell_target(event, frame):
    """Resolve only a valid quoted action cell to its original dataframe row."""
    if not isinstance(event, dict):
        return None
    selection = event.get("selection")
    cells = selection.get("cells") if isinstance(selection, dict) else None
    if not isinstance(cells, (list, tuple)) or len(cells) != 1:
        return None
    cell = cells[0]
    if not isinstance(cell, (list, tuple)) or len(cell) != 2:
        return None
    index, column = cell
    if (type(index) is not int or not 0 <= index < len(frame)
            or not isinstance(column, str) or column not in STRATEGY_COLUMNS
            or column not in frame.columns):
        return None
    row = frame.iloc[index]
    try:
        price = Decimal(str(row[column]))
        if not price.is_finite() or price <= 0:
            return None
    except (InvalidOperation, TypeError, ValueError):
        return None
    return row["Stock"], STRATEGY_COLUMNS[column]


def _strategy_cell_callback(key, frame, entries, expiry, snapshot_key, scan_day):
    """Callback uses the exact displayed snapshot, never a newly sorted frame."""
    if (st.session_state.get("ccs_selective_page") != "◎ OTM CE Home"
            or st.session_state.get("ccs_legacy_full_scan")
            or st.session_state.get("ccs_stock_strategy_active")):
        return
    access = connected_fyers()
    snapshot = _snapshot(access)
    if (not snapshot or snapshot["key"] != snapshot_key
            or snapshot["expiry"] != expiry or snapshot.get("scan_day") != scan_day):
        return
    target = strategy_cell_target(st.session_state.get(key), frame)
    if target and target[0] in entries:
        from .stock_strategy_ui import activate_strategy
        symbol, preset = target
        activate_strategy(symbol, entries[symbol], expiry, preset)


def _display(frame, *, market=False, futures=False, strategy_context=None, forced_view=None):
    kind = "futures" if futures else "market" if market else "home"
    if forced_view is not None:
        view = forced_view
    elif phone_layout():
        with st.expander("Display options"):
            view = st.radio("Results layout", ["Full table", "Mobile cards"], horizontal=True,
                            index=1, key=f"ccs_results_layout_{kind}")
            if view == "Full table" and st.button("Auto-fit", key=f"ccs_mobile_fit_{kind}"):
                click_autofit(st.session_state)
    else:
        view = st.radio("Results layout", ["Full table", "Mobile cards"], horizontal=True,
                        index=0, key=f"ccs_results_layout_{kind}")
    if view == "Mobile cards":
        _display_mobile_cards(frame, kind, strategy_context=strategy_context)
        return
    config = {
        "CMP (₹)": st.column_config.NumberColumn("CMP (₹)", format="₹%.2f"),
        R1_COLUMN: st.column_config.TextColumn("> R1", help="CMP strictly above current monthly R1. Dash = not verified."),
        "Lot size": st.column_config.NumberColumn("Lot size", format="%d"),
        "Contract size (₹)": st.column_config.NumberColumn("Contract size (₹)", format="₹%.2f"),
        "5%+ OTM CE (%)": st.column_config.NumberColumn("CE ≥ +5% (%)", format="%.2f%%", help="Click the quoted CE percentage to build a covered call."),
        "ATM Straddle Total (₹)": st.column_config.NumberColumn("ATM Straddle Total (₹)", format="₹%.2f", help="Click to build a short ATM straddle."),
        "Straddle (%)": st.column_config.NumberColumn("Straddle (%)", format="%.2f%%", help="Click to build a short ATM straddle."),
        "Futures Price (₹)": st.column_config.NumberColumn("Futures Price (₹)", format="₹%.2f"),
        "Futures vs CMP (%)": st.column_config.NumberColumn("Futures vs CMP (%)", format="%+.2f%%"),
    }
    raw_frame = frame.copy(deep=True) if strategy_context is not None else None
    # Display-only link: retain raw NSE symbols in snapshots and CSV exports.
    frame = clickable_stock_frame(frame, source="Stock", target="TradingView chart")
    config["Stock"] = None
    config["TradingView chart"] = st.column_config.LinkColumn(
        "Stock", display_text=TRADINGVIEW_SYMBOL_DISPLAY,
        help="Click the stock symbol to open its NSE cash chart in TradingView.",
    )
    key = dataframe_key("selective_futures" if futures else "selective_market" if market else "selective_home", st.session_state)
    selection = {}
    if strategy_context is not None and not raw_frame.empty:
        from functools import partial
        entries, expiry, snapshot_key, scan_day = strategy_context
        digest = sha256((snapshot_key + raw_frame.to_json(orient="split")).encode()).hexdigest()[:20]
        serial = st.session_state.get("ccs_strategy_launch_serial", 0)
        key += f"_cells_{digest}_{serial}"
        selection = dict(selection_mode="single-cell",
                         on_select=partial(_strategy_cell_callback, key, raw_frame,
                                           entries, expiry, snapshot_key, scan_day))
    st.dataframe(frame, hide_index=True, use_container_width=True, height=520,
                 key=key, column_config=autofit_column_config(financial_column_config(frame,config), autofit_enabled(st.session_state)),
                 **selection)


def _mobile_card_face(row, symbol, *, home=False, strike="—"):
    if home:
        size = pd.to_numeric(row.get("Contract size (₹)"), errors="coerce")
        size_text = f"₹{size / 100000:.2f}L" if pd.notna(size) else "—"
        lot = card_value(row.get("Lot size"), "Lot size")
        return (
            f'<div class="ccs-ios-stockhead"><span class="ccs-ios-logo">{escape(symbol[:1])}</span>'
            f'<div><b>{escape(symbol)}</b><small>{escape(strike)}</small></div>'
            f'<strong>{escape(card_value(row.get("CMP (₹)"), "CMP (₹)"))}</strong></div>'
            '<div class="ccs-ios-saved-tiles">'
            f'<div class="ccs-opportunity-straddle"><small>STRADDLE</small><strong>{escape(card_value(row.get("Straddle (%)"), "Straddle (%)"))}</strong></div>'
            f'<div class="ccs-opportunity-ce"><small>5% OTM CE</small><strong>{escape(card_value(row.get("5%+ OTM CE (%)"), "5%+ OTM CE (%)"))}</strong></div></div>'
            f'<div class="ccs-ios-foot"><span>{escape(size_text)}</span><span>Lot {escape(lot)}</span></div>'
        )
    primary = ("CMP (₹)", "Futures Price (₹)", "Futures vs CMP (%)",
               "Contract size (₹)", "Lot size")
    cells = [f'<div><small>{escape(col)}</small><strong>{escape(card_value(row[col], col))}</strong></div>'
             for col in primary if col in row]
    return (f'<div class="ccs-card-symbol">{escape(symbol)}</div>'
            + '<div class="ccs-card-grid">' + ''.join(cells) + '</div>')


def _mobile_card_fields(row, current=None, symbol=None):
    fields = [(col, card_value(row[col], col)) for col in row.index if col != "Stock"]
    if current is not None and symbol is not None:
        levels = current["levels"].get(symbol)
        price = pd.to_numeric(row.get("CMP (₹)"), errors="coerce")
        if levels is None or pd.isna(price):
            fields.append(("Technical indicators", "EMA history not yet verified"))
        else:
            technical = attach_technical_columns(
                pd.DataFrame({"Symbol": [symbol], "Last price (₹)": [price]}),
                current["levels"], stage=4)
            for col in technical.columns:
                if col not in ("Symbol", "Last price (₹)"):
                    fields.append((col, str(technical.iloc[0][col]).replace("✅", "✓").replace("❌", "×")))
        cross = current.get("crosses", {}).get(symbol)
        fields.append(("R1 crossed today", str(cross.first_bar_time) if cross else "Not confirmed"))
        quote = current["calls"].get(symbol)
        atm = current["straddles"].get(symbol)
        if quote is not None:
            fields.extend([("Selected call", f"{quote.strike:.2f} CE"),
                           ("Call premium", f"₹{quote.call_ltp:.2f}")])
        if atm is not None:
            fields.extend([("ATM strike", f"{atm.strike:.2f} CE + PE"),
                           ("CE + PE premium", f"₹{atm.call_ltp + atm.put_ltp:.2f}")])
    return fields


def _card_snapshot_matches(current, strategy_context, symbol):
    if not current or strategy_context is None:
        return False
    entries, expiry, snapshot_key, scan_day = strategy_context
    return (current["key"] == snapshot_key and current["expiry"] == expiry
            and current.get("scan_day") == scan_day and symbol in entries)


def _mobile_card_actions(current, strategy_context, symbol, ident, row, expiry_hint=None):
    valid=_card_snapshot_matches(current, strategy_context, symbol)
    expiry=strategy_context[1] if valid else expiry_hint
    # Native controls only appear below the expanded card. Recheck the accepted
    # snapshot on action; opening the disclosure itself never launches anything.
    with st.container(key=f"ccs_card_details_actions_{ident}"):
        from .current_positions_ui import setup_button
        setup_button(symbol,ident,row,expiry)
        if not valid:
            return
        entries, expiry, _, _ = strategy_context
        for label, preset, quotes in (
            ("Build covered call", "Covered call", current["calls"]),
            ("Build ATM straddle", "Short straddle", current["straddles"]),
        ):
            if st.button(label, key=f"ccs_card_launch_{ident}_{preset}",
                         disabled=symbol not in quotes, use_container_width=True):
                fresh = _snapshot(connected_fyers())
                if (_card_snapshot_matches(fresh, strategy_context, symbol)
                        and symbol in fresh["calls" if preset == "Covered call" else "straddles"]):
                    from .stock_strategy_ui import launch_strategy
                    launch_strategy(symbol, entries[symbol], expiry, preset)
                else:
                    st.warning("Scan changed. Select a current opportunity.")


def _display_mobile_cards(frame, kind, strategy_context=None):
    """Render compact existing snapshots; no new data requests or sorting."""
    if frame.empty:
        st.info("No matching results yet.")
        return
    if phone_layout() and kind == "home":
        limit_key = "ccs_home_card_limit"
        limit = max(12, int(st.session_state.get(limit_key,12)))
        start, end = 0, min(limit,len(frame))
    else:
        pages = card_pages(len(frame))
        page = st.selectbox("Result page", list(range(pages)),
                            format_func=lambda i: f"{i + 1} / {pages}",
                            key=f"ccs_cards_page_{kind}")
        start, end = page * 8, min((page+1)*8,len(frame))
    st.caption(f"Showing {start + 1}–{end} of {len(frame)}")
    for _, row in frame.iloc[start:end].iterrows():
        symbol = str(row["Stock"])
        ident = f"{kind}_{sha256(symbol.encode()).hexdigest()[:16]}"
        current = _snapshot(connected_fyers()) if strategy_context is not None else None
        if not _card_snapshot_matches(current, strategy_context, symbol):
            current = None
        quote = current["calls"].get(symbol) if current else None
        strike = f"{quote.strike.normalize():f} CE" if quote is not None else "—"
        with st.container(border=True, key=f"ccs_ios_card_{ident}"):
            face = _mobile_card_face(row, symbol, home=kind == "home" and strategy_context is not None, strike=strike)
            fields = _mobile_card_fields(row, current if kind == "home" else None, symbol)
            st.html(card_disclosure(face, fields, tradingview_chart_url(symbol)))
            if kind == "home":
                _mobile_card_actions(current, strategy_context, symbol, ident, row)
    if phone_layout() and kind == "home" and end < len(frame):
        if st.button("Show more stocks", key="ccs_home_more", use_container_width=True):
            st.session_state[limit_key] = limit + 12
            st.rerun()


def futures_discount_frame(available, cash, futures, expiry):
    """Every priced contract strictly below 7 lakh, independent of CE/R1."""
    frame = otm_home_dataframe(available, cash, {}, expiry=expiry)
    frame = filter_home_contracts(frame, FUTURES_MAX_LAKH)
    frame = frame[["Stock", "CMP (₹)", "Lot size", "Contract size (₹)"]]
    frame = attach_futures_columns(frame, futures)
    return frame.sort_values(["Futures vs CMP (%)", "Stock"], ascending=[True, True],
                             na_position="last").reset_index(drop=True)


def load_futures_discount(access, universe, expiry):
    """One explicit full-universe cash snapshot, then batched qualified futures."""
    available = _universe_rows(universe, expiry)
    cash = fetch_cash_quotes(access, [item.entry.symbol for item in available])
    candidate = futures_discount_frame(available, cash, {}, expiry)
    symbols = candidate["Stock"].tolist()
    quotes = fetch_futures_quotes(access, symbols, expiry) if symbols else {}
    return futures_discount_frame(available, cash, quotes, expiry), len(available), len(cash)


def render_futures_discount(access, universe, expiry):
    key = (_scope(access, [], expiry), datetime.now(IST).date().isoformat())
    state = st.session_state.get(FUTURES_STATE)
    if not state or state["key"] != key:
        state = dict(key=key, expiry=expiry, frame=None, error="", at="")
        st.session_state[FUTURES_STATE] = state
    st.markdown("### Futures · Discount to Premium")
    st.caption(f"{expiry} · CMP × selected-expiry lot < ₹7,00,000 · independent of CE premium and R1 filters")
    a,b = st.columns(2)
    if a.button("Refresh all futures", key="ccs_futures_refresh", use_container_width=True):
        render_futures_discount_request(access, universe, expiry)
        st.rerun()
    if b.button("Hide futures / return to shortlist", key="ccs_futures_hide", use_container_width=True):
        st.session_state.pop(FUTURES_STATE, None)
        st.rerun()
    if state["error"]:
        st.warning(state["error"] + " · No automatic retry. Refresh manually.")
    frame = state["frame"]
    if frame is None:
        if not state["error"]:
            st.info("Snapshot expired or broker changed. Refresh manually to load the selected month.")
        return
    basis = pd.to_numeric(frame["Futures vs CMP (%)"], errors="coerce")
    priced = basis.notna()
    x,y,z = st.columns(3)
    x.metric("Contracts below ₹7 lakh",len(frame))
    y.metric("Trading at discount",int((basis<0).sum()))
    z.metric("Futures prices available",int(priced.sum()))
    st.caption(f"Snapshot requested {state['at']} · cash quotes {state['cash']}/{state['total']} eligible stocks. Missing futures prices appear last; missing CMP cannot establish contract size.")
    st.caption("Basis = (futures − CMP) / CMP × 100. Cash and futures are sequential snapshots, not simultaneous fills.")
    _display(frame, futures=True)
    st.download_button("Download futures CSV",frame.to_csv(index=False),file_name="ccs-futures-discount.csv",key="ccs_futures_csv")


def render_futures_discount_request(access, universe, expiry):
    # Request is only made after an explicit form submit or refresh click.
    key = (_scope(access, [], expiry), datetime.now(IST).date().isoformat())
    state = dict(key=key, expiry=expiry, frame=None, error="", at="")
    try:
        with st.spinner("Loading all sub-₹7 lakh stock futures in quote batches…"):
            state["frame"], state["total"], state["cash"] = load_futures_discount(access, universe, expiry)
        state["at"] = _stamp()
    except FyersDataError as exc:
        state["error"] = str(exc)
    except Exception:
        state["error"] = "Futures quote request stopped."
    st.session_state[FUTURES_STATE] = state



def render_home_fyers_unlock():
    """Daily mobile authorization stays on Home; Settings is only for setup."""
    import sys
    from .mobile_fyers_vault import MobileVault, VaultError, exists
    from .fyers_ui import _local_callback_allowed, reset_fyers_login_attempt
    from .fyers_readonly import (authorization_url, exchange_code, new_state,
                                parse_authorization_return)
    from . import fyers_local_oauth as oauth

    state = st.session_state
    if sys.platform == "win32" or not (exists() or state.get("_fyers_mobile_vault")):
        st.button("Set up FYERS" if sys.platform != "win32" else "Connection settings",
                  key="ccs_ios_connect_settings", use_container_width=True,
                  on_click=lambda: state.update(ccs_selective_page="⚙ Settings"))
        return
    if not state.get("ccs_home_fyers_unlock"):
        st.button("Unlock FYERS", key="ccs_home_fyers_start", type="primary",
                  use_container_width=True,
                  on_click=lambda: state.update(ccs_home_fyers_unlock=True))
        return

    def finish(access, note):
        state["_fyers_access"] = access
        state["fno_fyers_select_on_next_run"] = True
        state["_fyers_session_note"] = note
        state.pop("ccs_home_fyers_unlock", None)
        reset_fyers_login_attempt(state)
        st.rerun()

    if st.button("Cancel", key="ccs_home_fyers_cancel"):
        state.pop("ccs_home_fyers_unlock", None)
        reset_fyers_login_attempt(state)
        st.rerun()

    vault = state.get("_fyers_mobile_vault")
    if vault is None:
        with st.form("ccs_home_fyers_passphrase", clear_on_submit=True):
            password = st.text_input("Vault passphrase", type="password",
                                     autocomplete="current-password")
            submitted = st.form_submit_button("Unlock", type="primary",
                                              use_container_width=True)
        st.caption("Use your phone password manager for fingerprint-assisted autofill if available.")
        if submitted:
            try:
                vault = MobileVault.unlock(password)
                state["_fyers_mobile_vault"] = vault
                state.pop("_fyers_access", None)
                state.pop("_fyers_session_note", None)
                oauth.cancel(state.pop("_fyers_local_state", None))
                oauth.cancel(state.pop("ccs_home_copy_state", None))
                for key in ("_fyers_pending_app", "_fyers_pending_secret", "_fyers_oauth_state",
                            "fyers_local_app_id", "fyers_local_app_secret", "ccs_home_manual_state"):
                    state.pop(key, None)
            except VaultError as exc:
                st.error(str(exc))
                return
            access = vault.access()
            if access:
                finish(access, "Unexpired token restored from encrypted mobile vault.")
            st.rerun()
        return

    access = vault.access()
    if access:
        finish(access, "Unexpired token restored from encrypted mobile vault.")
    credentials = vault.credentials()
    local = _local_callback_allowed()
    if state.get("ccs_home_login_error"):
        st.error(state["ccs_home_login_error"])
    st.caption("Choose the exact Redirect URL saved in your FYERS API app. OTP/PIN success alone does not connect CCS.")
    modes = ["local", "website"] if local else ["website"]
    saved_mode = vault.redirect_mode()
    preferred = saved_mode if saved_mode in modes else modes[0]
    mode = st.radio("Registered FYERS redirect", modes, index=modes.index(preferred),
                    format_func=lambda v: "Automatic CCS return" if v == "local" else "FYERS website / manual copy",
                    key="ccs_home_redirect_choice")
    if mode != state.get("ccs_home_active_redirect"):
        reset_fyers_login_attempt(state)
        state["ccs_home_active_redirect"] = mode
    if mode != saved_mode and (local or saved_mode is None):
        try:
            vault.save_redirect_mode(mode)
        except VaultError:
            st.warning("Could not remember redirect preference; this login can still be attempted.")
    from .fyers_readonly import REDIRECT_URI
    target = oauth.CALLBACK if mode == "local" else REDIRECT_URI
    st.caption("Registered Redirect URL must be exactly:")
    st.code(target, language=None)
    st.markdown("[Open FYERS API app settings](https://fyers.in/web/api-dashboard/user-apps)")
    if st.button("Restart authorization · fresh login", key="ccs_home_fyers_restart",
                 use_container_width=True):
        reset_fyers_login_attempt(state)
        st.rerun()
    st.caption("If FYERS shows Oops / URL mismatch or stops after PIN, return here, check the registered URL above, then restart. Do not paste a login-page URL.")
    if mode == "local":
        try:
            pending, url = oauth.prepare(credentials, vault, state.get("_fyers_local_state"))
            state["_fyers_local_state"] = pending
            st.link_button("Authorize FYERS", url, type="primary", use_container_width=True)
            st.caption("Complete OTP and PIN in Chrome. On successful redirect, CCS verifies and saves your token automatically. No URL copying required.")
            if st.button("Check connection after login", key="ccs_home_check_login", use_container_width=True):
                if vault.refresh_access():
                    finish(vault.access(), "FYERS token restored from successful browser return.")
                st.warning("No completed callback yet. Open the returned CCS tab or restart authorization.")
            with st.expander("Login link not opening?"):
                st.code(url, language=None)
                st.caption("Open this login link in a normal Chrome tab on this same device.")
        except FyersDataError as exc:
            st.warning(str(exc))
        return

    manual = state.get("ccs_home_manual_state")
    if not manual:
        manual = new_state()
        state["ccs_home_manual_state"] = manual
    login_url = authorization_url(credentials[0], manual)
    st.link_button("Authorize FYERS", login_url, type="primary", use_container_width=True)
    st.caption("After OTP/PIN, copy the full address from the returned FYERS page in Chrome. It must contain auth_code and state. Keep this CCS tab open.")
    with st.expander("Login link not opening?"):
        st.code(login_url, language=None)
    with st.form("ccs_home_fyers_return", clear_on_submit=True):
        redirected = st.text_input("Paste full FYERS redirect URL", type="password",
                                   autocomplete="off", placeholder="Paste copied authorization URL here")
        connect = st.form_submit_button("Connect FYERS", type="primary",
                                        use_container_width=True)
    if connect:
        if not redirected.strip():
            st.warning("No return URL entered. Use Restart authorization if FYERS did not return a URL.")
            return
        try:
            code = parse_authorization_return(redirected, manual)
            state.pop("ccs_home_manual_state", None)
            access = exchange_code(credentials[0], credentials[1], code)
            if "TCS" not in fetch_cash_quotes(access, ["TCS"]):
                raise FyersDataError("FYERS market-data verification failed. Sign in again.")
            try:
                vault.save_access(access, credentials[1])
                note = "FYERS verified and saved."
            except (VaultError, FyersDataError):
                note = "FYERS verified for this session; secure storage unavailable."
            finish(access, note)
        except (FyersDataError, VaultError) as exc:
            reset_fyers_login_attempt(state)
            state["ccs_home_login_error"] = str(exc) + " A fresh login link is available below."
            st.rerun()


def render_ios_disconnected_home():
    """Local-only empty state; saved rows never become live strategy inputs."""
    from .workspace_ui import load_workspace
    from .broker_control import active_broker, PENDING_KEY
    data = load_workspace() or {}
    saved = data.get("snapshot")
    filters = (saved or {}).get("filters") or data.get("preferences", {}).get("filters") or {}
    from .mobile_refresh_ui import render_saved_summary
    render_saved_summary(saved, filters, status="Cached data · Unlock FYERS to refresh" if saved is not None else "Awaiting first connection")
    with st.container(border=True, key="ccs_ios_connect"):
        if st.session_state.get(PENDING_KEY):
            st.markdown("**Switching connection**")
            st.caption("Waiting for previous requests to finish.")
        else:
            st.markdown("**Connect FYERS**")
            st.caption("Renew your daily session" if active_broker() == "FYERS" else "Select FYERS in Settings")
        if active_broker() == "FYERS" and not st.session_state.get(PENDING_KEY):
            render_home_fyers_unlock()
        else:
            st.button("Connection settings", key="ccs_ios_connect_settings",
                      use_container_width=True, disabled=bool(st.session_state.get(PENDING_KEY)),
                      on_click=lambda: st.session_state.update(ccs_selective_page="⚙ Settings"))
    render_ios_saved_shortlist(saved, disconnected=True, show_all=bool(st.session_state.get("ccs_locked_show_all")))
    if saved and not st.session_state.get("ccs_locked_show_all") and st.button("Show all saved stocks", key="ccs_locked_all", use_container_width=True):
        st.session_state["ccs_locked_show_all"] = True
        st.rerun()


def render_ios_saved_shortlist(saved, *, disconnected=False, strategy_context=None, show_all=False):
    """Use the identical mobile card tree for cached and newly accepted data."""
    st.markdown("### Opportunities")
    if saved is None:
        message = "Connect FYERS to load opportunities" if disconnected else "Waiting for the first complete scan"
        st.markdown(f'<div class="ccs-ios-empty">{message}</div>', unsafe_allow_html=True)
        return
    rows = saved.get("rows", [])
    if not rows:
        st.caption("No opportunities match the accepted filters.")
        return
    from .mobile_refresh_policy import top_symbols
    full_frame = sort_ce5_rows(pd.DataFrame(rows))
    leaders = top_symbols(rows)
    frame = full_frame if show_all else full_frame.loc[full_frame["Stock"].isin(leaders)]
    if show_all:
        st.caption("All saved opportunities · CE bands 0.25% · bullish stocks first within each band")
    else:
        st.caption(f"Top 10 CE + top 10 ATM straddles · {len(frame)} unique stocks · bullish tie-break within 0.25% CE bands")
    if frame.empty:
        st.caption("No ranked premium quotes available.")
        return
    if strategy_context is not None and set(frame["Stock"]).issubset(strategy_context[0]):
        with st.expander("Display options"):
            view = st.radio("Results layout", ["Full table", "Mobile cards"], index=1,
                            key="ccs_unified_home_layout")
        if view == "Full table":
            entries, expiry, snapshot_key, scan_day = strategy_context
            current = _snapshot(connected_fyers())
            if current and current["key"] == snapshot_key and current["scan_day"] == scan_day:
                # Keep the original interactive table, but only by explicit selection.
                _display(frame, strategy_context=strategy_context, forced_view="Full table")
            return
    for _, row in frame.iterrows():
        symbol = str(row["Stock"])
        ident = sha256(symbol.encode()).hexdigest()[:16]
        with st.container(border=True, key=f"ccs_ios_saved_card_{ident}"):
            strike = card_value(row.get("CE strike"), "CE strike")
            if strike != "—":
                strike = f"{float(row['CE strike']):.2f} CE"
            current = _snapshot(connected_fyers()) if strategy_context is not None else None
            if not _card_snapshot_matches(current, strategy_context, symbol):
                current = None
            face = _mobile_card_face(row, symbol, home=True, strike=strike)
            fields = _mobile_card_fields(row.drop(labels=["quote_at"], errors="ignore"), current, symbol)
            stamp = row.get("quote_at") or saved.get("saved_at")
            note = "" if current is not None else "Cached quotes · refresh this stock before using live strategy actions."
            if isinstance(stamp, str):
                quote_time = datetime.fromisoformat(stamp).astimezone(IST).strftime("%d %b %H:%M IST")
                st.caption("Quotes · " + quote_time)
            st.html(card_disclosure(face, fields, tradingview_chart_url(symbol), note))
            _mobile_card_actions(current, strategy_context, symbol, f"saved_{ident}", row, saved.get("expiry") or saved.get("filters",{}).get("expiry"))
    st.download_button("Download shortlist CSV", full_frame.to_csv(index=False), "ccs-shortlist.csv", key="ccs_ios_saved_csv")


def render_selective_home():
    from .workspace_ui import prepare_filters, save_scan_controls, remember_pref, render_historical_shortlist
    if st.session_state.get("ccs_stock_strategy_active"):
        from .stock_strategy_ui import render_stock_strategy
        render_stock_strategy()
        return
    from . import market_session
    if phone_layout() and not market_session.is_refresh_open():
        from .mobile_refresh_ui import render_closed_home
        render_closed_home()
        return
    access = connected_fyers()
    if access:
        st.session_state.pop("ccs_home_fyers_unlock", None)
        st.session_state.pop("ccs_home_manual_state", None)
    if phone_layout() and not access:
        render_ios_disconnected_home()
        return
    if not phone_layout():
        st.markdown("### OTM Covered Call")
        st.caption("Select filters first. Nothing is fetched from FYERS or Yahoo until you apply a scan.")
    if not phone_layout():
        render_historical_shortlist()
    if not access:
        st.info("Connect and select FYERS in Settings to use the data-saving scan.")
        return
    universe = _auto_universe()
    if not universe:
        if phone_layout():
            from .workspace_ui import load_workspace
            from .mobile_refresh_ui import render_saved_summary
            cached = (load_workspace() or {}).get("snapshot")
            render_saved_summary(cached, {}, status="Cached data · Waiting for stock universe")
            with st.container(key="ccs_mobile_results"):
                render_ios_saved_shortlist(cached)
        return
    entries = [item.entry for item in universe]
    expiries = expiry_options(entries)
    if not expiries:
        if phone_layout():
            from .workspace_ui import load_workspace
            from .mobile_refresh_ui import render_saved_summary
            cached = (load_workspace() or {}).get("snapshot")
            render_saved_summary(cached, {}, status="Cached data · Waiting for verified expiry")
            render_ios_saved_shortlist(cached)
        st.warning("No verified NSE expiry is available.")
        return
    snapshot = _snapshot(access)
    default_expiry = snapshot["expiry"] if snapshot and snapshot["expiry"] in expiries else choose_expiry(entries)
    if phone_layout():
        from .workspace_ui import load_workspace, FILTER_KEYS
        from .mobile_refresh_ui import startup_filters
        saved = (load_workspace() or {}).get("snapshot")
        defaults = startup_filters(expiries)
        # Fresh Home sessions always begin with the requested default scan.
        # Saved snapshots are display data, not startup filter instructions.
        if not st.session_state.get("ccs_mobile_defaults_initialized"):
            for field, widget in FILTER_KEYS.items():
                st.session_state[widget] = defaults[field]
            st.session_state["ccs_mobile_defaults_initialized"] = True
        elif st.session_state.get(FILTER_KEYS["expiry"]) not in expiries:
            st.session_state[FILTER_KEYS["expiry"]] = defaults["expiry"]
        default_expiry = defaults["expiry"]
    prepare_filters(expiries)
    if phone_layout():
        # Native, single-column form; no desktop radio groups squeezed into a phone.
        with st.expander("Filters · change scan settings", expanded=False):
            with st.form("selective_scan_filters", border=False):
                expiry = st.selectbox("Option expiry", expiries, key="selective_expiry_choice")
                maximum = st.selectbox("Maximum contract size", list(range(4,11)),
                                       format_func=lambda value: f"Below ₹{value} lakh",
                                       key="selective_contract_choice")
                minimum = st.selectbox("Minimum CE premium (% of CMP)", list(range(9)),
                                       format_func=lambda value: f"Above {value}%" if value else "Any quoted premium",
                                       key="selective_premium_choice")
                r1_filter = st.selectbox("Monthly R1 filter", [R1_ALL, R1_ABOVE],
                                         key="selective_r1_choice")
                st.caption("Call strike ≥ 5% above CMP. Startup refresh is automatic.")
                apply = st.form_submit_button("Apply filters / Start scan", type="primary", use_container_width=True)
    else:
        with st.container():
            with st.form("selective_scan_filters"):
                st.markdown("#### Quick Scan")
                left, right = st.columns(2)
                expiry = left.radio("Option month", expiries,
                                  index=expiries.index(default_expiry), horizontal=True,
                                  key="selective_expiry_choice")
                maximum = right.radio("Contract size below", list(range(4, 11)),
                                   index=(snapshot["maximum"]-4 if snapshot else 3),
                                   format_func=lambda value: f"₹{value}L", horizontal=True,
                                   key="selective_contract_choice")
                premium_choices = list(range(9))
                minimum = left.radio("Minimum CE premium (% of CMP)", premium_choices,
                                   index=(snapshot["minimum"] if snapshot else 2),
                                   format_func=lambda value: f"{value}%" if value else "Any quoted premium",
                                   horizontal=True, key="selective_premium_choice",
                                   help="Independent of strike selection. The CE strike is always at least 5% above CMP.")
                r1_filter = right.radio("Monthly R1 filter", [R1_ALL, R1_ABOVE],
                                     index=int(bool(snapshot and snapshot.get("r1_filter") == R1_ABOVE)),
                                     horizontal=True, key="selective_r1_choice",
                                     help="Above R1 only excludes both below/equal R1 and unknown R1. "
                                          "History is requested only after contract and CE filters.")
                note, action = st.columns([2, 1])
                note.caption("No market-data requests before Start scan.")
                apply = action.form_submit_button("Apply filters / Start scan", type="primary",
                                                 use_container_width=True)
    if phone_layout():
        from .mobile_refresh_ui import render_mobile_refresh
        render_mobile_refresh(access, universe,
                              dict(expiry=expiry, maximum=maximum, minimum=minimum, r1_filter=r1_filter), apply)
        return
    if apply:
        key = _scope(access, [], expiry)
        available = _universe_rows(universe, expiry)
        if (not snapshot or snapshot["key"] != key
                or snapshot.get("scan_day") != datetime.now(IST).date().isoformat()):
            snapshot = new_snapshot(key, expiry, maximum, minimum)
            st.session_state[STATE] = snapshot
        snapshot.update(maximum=maximum, minimum=minimum, r1_filter=r1_filter)
        _ensure_history_day(snapshot, datetime.now(IST).date())
        if not snapshot["cash_at"] and not snapshot["stopped"]:
            try:
                with st.spinner("Loading batched stock CMP…"):
                    snapshot["cash"] = fetch_cash_quotes(access, [item.entry.symbol for item in available])
                snapshot["cash_at"] = _stamp()
            except FyersDataError as exc:
                snapshot["error"] = str(exc)
                snapshot["stopped"] = True
            except Exception:
                snapshot["error"] = "Stock quote request stopped."
                snapshot["stopped"] = True
        if snapshot["cash_at"] and not snapshot["stopped"]:
            snapshot["scan_day"] = datetime.now(IST).date().isoformat()
            snapshot["auto_scan"] = automatic_work_pending(available, snapshot)
            with st.spinner("Checking eligible option chains and shortlisted R1…"):
                run_automatic_batch(access, available, snapshot)
    if not snapshot:
        if phone_layout():
            from .workspace_ui import load_workspace
            data = load_workspace() or {}
            st.markdown(
                '<div class="ccs-ios-summary"><small>OTM COVERED CALL SCANNER</small>'
                '<div class="ccs-ios-count">— <span>opportunities</span></div>'
                '<div class="ccs-ios-progress"></div><small>Ready to scan</small>'
                '<div class="ccs-ios-summarygrid"><div><small>Highest CE premium</small><strong>—</strong></div>'
                f'<div><small>Contract limit</small><strong>₹{int(maximum)} lakh</strong></div></div></div>',
                unsafe_allow_html=True)
            render_ios_saved_shortlist(data.get("snapshot"))
        return
    _ensure_history_day(snapshot, datetime.now(IST).date())
    available = _universe_rows(universe, snapshot["expiry"])
    candidates = contract_candidates(available, snapshot)
    pending = set(candidates["Stock"]) - snapshot["attempted"]
    checked = len(set(candidates["Stock"]) & snapshot["attempted"])
    frame = qualified_rows(available, snapshot)
    if phone_layout():
        best = pd.to_numeric(frame["5%+ OTM CE (%)"], errors="coerce").max()
        best_text = f"{best:.2f}%" if pd.notna(best) else "—"
        ratio = checked / len(candidates) if len(candidates) else 0
        st.markdown(
            '<div class="ccs-ios-summary"><small>OTM COVERED CALL SCANNER</small>'
            f'<div class="ccs-ios-count">{len(frame)} <span>opportunities</span></div>'
            f'<div class="ccs-ios-progress"><i style="width:{ratio:.2%}"></i></div>'
            f'<small>{checked} / {len(candidates)} option chains checked</small>'
            '<div class="ccs-ios-summarygrid">'
            f'<div><small>Highest CE premium</small><strong>{best_text}</strong></div>'
            f'<div><small>Contract limit</small><strong>₹{int(snapshot["maximum"])} lakh</strong></div>'
            '</div></div>', unsafe_allow_html=True)
        with st.expander("Scan statistics"):
            st.write(f'Cash quotes: {len(snapshot["cash"])} · Contract-qualified: {len(candidates)}')
    else:
        a, b, c, d = st.columns(4)
        a.metric("Cash quotes", len(snapshot["cash"]))
        b.metric("Contract-qualified", len(candidates))
        c.metric("Option chains checked", f"{checked} / {len(candidates)}")
        d.metric("Qualifying opportunities", len(frame))
    st.caption(f"Applied: below ₹{snapshot['maximum']} lakh · CE > {snapshot['minimum']}% · {snapshot['expiry']} · {snapshot.get('r1_filter', R1_ALL)} · CMP snapshot {snapshot['cash_at'] or 'not loaded'}")
    if not phone_layout():
        st.progress(checked / len(candidates) if len(candidates) else 0.0,
                    text=f"{checked} of {len(candidates)} option chains checked")
    x, y = st.columns(2)
    work_pending = automatic_work_pending(available, snapshot)
    today = datetime.now(IST).date().isoformat()
    if snapshot.get("scan_day") != today:
        snapshot["auto_scan"] = False
    automatic = bool(snapshot.get("auto_scan"))
    if x.button("Pause automatic scan" if automatic else "Resume automatic scan",
                key="selective_auto_scan",
                disabled=not work_pending or snapshot["stopped"] or not snapshot["cash_at"]
                         or snapshot.get("scan_day") != today):
        snapshot["auto_scan"] = not automatic
        st.rerun()
    if y.button("New scan / refresh all", key="selective_reset"):
        st.session_state.pop(STATE, None)
        st.rerun()
    if snapshot.get("auto_scan") and work_pending:
        _automatic_scan_heartbeat()
    elif work_pending and not snapshot["stopped"]:
        st.caption("Automatic scan paused. Resume to check remaining stocks.")
    elif not snapshot["stopped"]:
        st.success("All eligible option chains and shortlisted R1 histories checked.")
    if snapshot["error"]:
        st.warning(snapshot["error"] + " · Stopped. No automatic retries. Start a new scan manually when appropriate.")
    frame = qualified_rows(available, snapshot)
    title, fit = st.columns([3, 1])
    title.markdown("#### Qualified Opportunities")
    title.caption(f"{len(frame)} qualifying stocks · {len(pending)} eligible option chains not yet checked")
    if fit.button("Auto-fit", key="selective_autofit", use_container_width=True):
        click_autofit(st.session_state)
        remember_pref("autofit",True)
    unknown_r1 = sum(r1_status(cmp, snapshot["levels"].get(symbol)) == "—"
                     for symbol, cmp in zip(premium_rows(available, snapshot)["Stock"],
                                            premium_rows(available, snapshot)["CMP (₹)"]))
    if unknown_r1:
        st.caption(f"{unknown_r1} contract/CE matches have unverified R1; "
                   "above-only mode excludes these until verified.")
    if pending:
        st.caption("Partial scan: more matches may exist in the unscanned stocks. Automatic batches run only on Home while active.")
    if snapshot["options_at"]:
        st.caption("Options requested " + snapshot["options_at"] + " · each stock checked once; cached quotes are not refreshed automatically.")
    save_scan_controls(snapshot,frame, complete=not work_pending and not snapshot['stopped'] and bool(snapshot['cash_at']))
    st.caption("In Full table, click a CE or straddle cell to open Strategy Builder. In Mobile cards, tap a stock card to see details and strategy actions.")
    _display(frame, strategy_context=({item.entry.symbol: item.entry for item in available},
                                     snapshot["expiry"], snapshot["key"], snapshot.get("scan_day")))
    if not frame.empty:
        st.markdown("#### Build strategy")
        a, b, c = st.columns([1.5,1,1])
        chosen = a.selectbox("Stock", frame["Stock"].tolist(), key="ccs_strategy_stock")
        selected_row = frame.loc[frame["Stock"] == chosen].iloc[0]
        entry = next(item.entry for item in available if item.entry.symbol == chosen)
        ce = selected_row["5%+ OTM CE (%)"]
        straddle = selected_row["ATM Straddle Total (₹)"]
        if b.button(f"CE {ce:.2f}% · Build", key="ccs_strategy_from_ce", use_container_width=True):
            from .stock_strategy_ui import launch_strategy
            launch_strategy(chosen, entry, snapshot["expiry"], "Covered call")
        if c.button(f"Straddle ₹{straddle:.2f} · Build" if pd.notna(straddle) else "Straddle · Build",
                    key="ccs_strategy_from_straddle", disabled=pd.isna(straddle), use_container_width=True):
            from .stock_strategy_ui import launch_strategy
            launch_strategy(chosen, entry, snapshot["expiry"], "Short straddle")


def render_selective_market():
    st.markdown("### Market Screener · Shortlisted stocks only")
    access = connected_fyers()
    snapshot = _snapshot(access)
    data = st.session_state.get("fno_universe_data")
    if not snapshot or not data:
        st.info("Run the filtered scan on Home first. This page has made no market-data requests.")
        return
    today = datetime.now(IST).date()
    _ensure_history_day(snapshot, today)
    available = _universe_rows(data[0], snapshot["expiry"])
    frame = qualified_rows(available, snapshot)
    symbols = frame["Stock"].tolist()
    if not symbols:
        st.info("No qualifying stocks yet. Continue the Home scan if needed.")
        return
    st.caption("Uses Home's cached shortlist. Daily history and today's R1 crossing are separate manual requests.")
    selected = st.multiselect("Stocks for additional data (up to 10 per request)",
                              symbols, default=symbols[:HISTORY_BATCH], max_selections=HISTORY_BATCH,
                              key="selective_history_symbols")
    if snapshot["r1_day"] != today.isoformat():
        snapshot["crosses"] = {}
        snapshot["r1_day"] = today.isoformat()
    a, b = st.columns(2)
    if a.button("Load EMA / monthly R1", key="selective_history",
                disabled=not selected or snapshot["stopped"]):
        with st.spinner("Loading only selected daily histories…"):
            load_shortlist_history(access, snapshot, selected, today=today)
    if snapshot["error"]:
        st.warning(snapshot["error"] + " · Stopped; no automatic retry.")
    ready = [s for s in selected if s in snapshot["levels"] and snapshot["levels"][s].monthly_r1 is not None]
    if b.button("Check R1 crossed today", key="selective_r1", disabled=not ready or snapshot["stopped"]):
        with st.spinner("Checking selected stocks' intraday candles…"):
            try:
                for symbol in ready:
                    bars = fetch_r1_intraday_bars(access, symbol, day=today)
                    cross, _ = session_r1_cross(bars, snapshot["levels"][symbol].monthly_r1, today)
                    snapshot["crosses"][symbol] = cross
            except FyersDataError as exc:
                st.warning(str(exc) + " · Stopped; no automatic retry.")
            except Exception:
                st.warning("Intraday scan stopped.")
    frame = qualified_rows(available, snapshot)
    result = frame.rename(columns={"Stock": "Symbol", "CMP (₹)": "Last price (₹)"})
    result = attach_technical_columns(result, snapshot["levels"], stage=4)
    result = result.rename(columns={"Symbol": "Stock", "Last price (₹)": "CMP (₹)"})
    crossed = result[result["Stock"].map(lambda s: snapshot["crosses"].get(s) is not None)].copy()
    if not crossed.empty:
        crossed["R1 crossed at"] = crossed["Stock"].map(lambda s: snapshot["crosses"][s].first_bar_time)
        st.markdown("#### Crossed monthly R1 today")
        st.dataframe(crossed, hide_index=True, use_container_width=True,column_config=financial_column_config(crossed))
    st.caption(f"{len(snapshot['levels'])} daily histories cached · {len(snapshot['crosses'])} intraday checks · no background loading")
    _display(result, market=True)
    st.download_button("Download shortlist CSV", result.to_csv(index=False),
                       file_name="covered_call_shortlist.csv", mime="text/csv")
