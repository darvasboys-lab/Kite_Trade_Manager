"""Lazy, read-only bullish collar opportunity page."""
from datetime import datetime
from decimal import Decimal

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from . import market_session, scan_checkpoint as cp
from . import selective_scan as scan
from . import current_positions_ui as ui
from .fyers_ui import connected_fyers, _scope
from .fyers_readonly import FyersDataError, fetch_daily_levels, resolve_expiry_timestamp, fetch_cash_quotes
from .opportunity_tabs import _universe, _home_job_busy, _read_saved, _save_saved
from .collar import collar_combinations, fetch_collar_chain, trend_for, eligible_contracts, within_contract_cap

COLLAR_PAGE = "Bullish Collar"
STATE = "ccs_collar_scan_v2"
CACHE = "collar-v1"


def _checkpoint(state):
    """Flush after each price batch and each stock, not only every two minutes."""
    payload = {k: state.get(k) for k in (
        "expiry", "cap_rupees", "at", "cash", "cash_index", "stage",
        "index", "count", "rows", "errors", "epoch", "expiry_date", "over_cap")}
    ok = state["checkpoint_writer"].save(payload, force=True)
    state["checkpoint_ok"] = ok
    return ok


def _restore_checkpoint(state, previous):
    """The identity binds day, expiry, entire lot universe and selected cap."""
    if not isinstance(previous, dict):
        return False
    try:
        if previous["expiry"] != state["expiry"] or previous["cap_rupees"] != state["cap_rupees"]:
            return False
        n = previous["cash_index"]
        cash = previous["cash"]
        names = state["all_symbols"]
        if type(n) is not int or not 0 <= n <= len(names) or not isinstance(cash, dict):
            return False
        if not set(cash) <= set(names[:n]):
            return False
        if any(not Decimal(v).is_finite() or Decimal(v) <= 0 for v in cash.values()):
            return False
        stage = previous["stage"]
        if stage not in ("cash", "chain") or (stage == "chain" and n != len(names)):
            return False
        eligible = eligible_contracts(state["lots"], cash, state["cap_rupees"]) if stage == "chain" else []
        index = previous["index"]
        if type(index) is not int or not 0 <= index <= len(eligible) or previous["count"] != len(eligible):
            return False
        rows = previous["rows"]
        if not isinstance(rows,list) or any(not isinstance(row,dict)
                or row.get("symbol") not in eligible[:index]
                or not within_contract_cap(row["spot"], state["lots"][row["symbol"]], state["cap_rupees"])
                for row in rows):
            return False
        if len({row["symbol"] for row in rows}) != len(rows):
            return False
        epoch = previous["epoch"]
        if epoch is not None and (not isinstance(epoch,str) or not epoch.isdigit()):
            return False
        if type(previous["errors"]) is not int or not 0 <= previous["errors"] <= index:
            return False
        if type(previous["over_cap"]) is not int or not 0 <= previous["over_cap"] <= index:
            return False
        state.update({k:previous[k] for k in (
            "at","cash","cash_index","stage","index","count","rows","errors","epoch","expiry_date","over_cap")})
        state["symbols"] = eligible
        state["checkpoint_ok"] = True
        return True
    except (KeyError, ValueError, TypeError, ArithmeticError):
        return False


def _scan_step(state, access):
    """One bounded request batch or one qualified stock per fragment tick."""
    if state["stage"] == "cash":
        names = state["all_symbols"]
        start = state["cash_index"]
        batch = names[start:start+50]
        if batch:
            quotes = fetch_cash_quotes(access, batch)
            for symbol in batch:
                q = quotes.get(symbol)
                if q is not None and q.price.is_finite() and q.price > 0:
                    state["cash"][symbol] = str(q.price)
            state["cash_index"] += len(batch)
        if state["cash_index"] == len(names):
            state["symbols"] = eligible_contracts(state["lots"], state["cash"], state["cap_rupees"])
            state["count"] = len(state["symbols"])
            state["stage"] = "chain"
        state["at"] = scan._stamp()
        _checkpoint(state)
        return
    if state["index"] >= state["count"]:
        return
    symbol = state["symbols"][state["index"]]
    lot = state["lots"][symbol]
    if not state["epoch"]:
        state["epoch"], state["expiry_date"] = resolve_expiry_timestamp(access, state["expiry"], probe=symbol)
    try:
        spot, chain = fetch_collar_chain(access, symbol, state["expiry"], state["epoch"])
        # The stock may have crossed the cap since the initial cash snapshot.
        if not within_contract_cap(spot, lot, state["cap_rupees"]):
            state["over_cap"] += 1
        else:
            levels = fetch_daily_levels(access, symbol)
            trend = trend_for(spot, levels)
            if trend:
                combos = collar_combinations(spot, chain, lot)
                if combos:
                    values = {k: float(getattr(levels,k)) if getattr(levels,k) is not None else None
                              for k in ("ema10","ema20","ema50","ema200")}
                    state["rows"].append(dict(symbol=symbol, spot=float(spot), lot=lot,
                        contract=float(spot*lot), trend=trend, combos=combos,
                        levels_at=levels.asof, r1=float(levels.monthly_r1) if levels.monthly_r1 else None,
                        quote_at=scan._stamp(), **values))
    except FyersDataError as exc:
        msg = str(exc).lower()
        # Transport, auth and rate failures are retryable; do not advance cursor.
        if any(word in msg for word in ("expired","unauthorized","rate limit","unreachable","reconnect","http ","session","unreadable")):
            raise
        state["errors"] += 1
    state["index"] += 1
    state["at"] = scan._stamp()
    _checkpoint(state)


def _fmt(v):
    return "—" if v is None else f"{v:,.2f}"


def _rank(row, mode):
    if mode == "Minimum risk":
        return (-row["risk"], row["reward"])
    if mode == "Maximum profit":
        return (row["reward"], -row["risk"])
    if mode == "Insurance financed":
        return (row["financed"], row["reward"])
    return (row["rr"] if row["rr"] is not None else -1, row["reward"])


def _results(data, cap):
    st.caption(f"{data['expiry']} · {data['at']} IST snapshot · "
               f"{data['index']}/{data['count']} checked · {data.get('errors', 0)} data errors")
    if not data["rows"]:
        st.info("No quoted bullish collars in this snapshot.")
        return
    cols = st.columns(2)
    floor = cols[1].slider("PE distance max (%)", 0.0, 2.0, 2.0, 0.25, key="collar_floor")
    up = cols[0].slider("Minimum CE room (%)", 0.0, 20.0, 0.0, 0.5, key="collar_up")
    fin = cols[1].number_input("Minimum financing (%)", 0.0, 1000.0, 0.0, 5.0, key="collar_fin")
    trend = cols[0].selectbox("Trend", ["All bullish", "Strong", "Bullish", "Early"], key="collar_trend")
    mode = cols[1].selectbox("Sort / select best", ["Risk : reward", "Maximum profit", "Minimum risk", "Insurance financed"], key="collar_sort")
    query = st.text_input("Search stock", key="collar_query").strip().upper()
    matches = []
    for stock in data["rows"]:
        if stock["contract"] > cap or query not in stock["symbol"]:
            continue
        if trend != "All bullish" and stock["trend"] != trend:
            continue
        eligible = [r for r in stock["combos"] if r["pe_distance"] <= floor
                    and r["room"] >= up and r["financed"] >= fin
                    and not r["anomaly"] and r["reward"] > 0]
        if eligible:
            eligible.sort(key=lambda r: _rank(r, mode), reverse=True)
            matches.append((stock, eligible))
    matches.sort(key=lambda item: _rank(item[1][0], mode), reverse=True)
    st.caption(f"{len(matches)} matching stocks · apparent nonnegative floors excluded; verify quotes before use.")
    if not matches:
        return
    if scan.phone_layout():
        page = st.number_input("Results page", 1, max(1, (len(matches)+9)//10), 1, key="collar_page_no")
        for stock, eligible in matches[(page-1)*10:page*10]:
            r = eligible[0]
            with st.container(border=True):
                ui.trade_contract(stock["symbol"] + " · " + stock["trend"],
                                  f"CMP ₹{_fmt(stock['spot'])} · Lot {stock['lot']}",
                                  f"1 : {_fmt(r['rr'])}")
                ui.trade_tiles([
                    ("Buy PE", f"{_fmt(r['pe'])} @ ₹{_fmt(r['pe_ask'])}"),
                    ("Sell CE", f"{_fmt(r['ce'])} @ ₹{_fmt(r['ce_bid'])}"),
                    ("Max loss", f"{_fmt(r['risk'])}%"),
                    ("Max profit", f"{_fmt(r['reward'])}%"),
                    ("Financed", f"{_fmt(r['financed'])}%"),
                    ("CE room", f"{_fmt(r['room'])}%"),
                ])
    else:
        frame = pd.DataFrame([{
            "Stock": s["symbol"], "Trend": s["trend"], "CMP": s["spot"],
            "Lot": s["lot"], "PE": r[0]["pe"], "PE ask": r[0]["pe_ask"],
            "CE": r[0]["ce"], "CE bid": r[0]["ce_bid"],
            "CE room %": r[0]["room"], "Financed %": r[0]["financed"],
            "Loss %": r[0]["risk"], "Profit %": r[0]["reward"], "R:R": r[0]["rr"],
        } for s, r in matches])
        st.dataframe(frame, hide_index=True, use_container_width=True,
                     column_config={k: st.column_config.NumberColumn(k, format="%.2f")
                                    for k in frame.columns if k not in ("Stock", "Trend", "Lot")})
    selected = st.selectbox("View strike ladder and payoff", [s["symbol"] for s, _ in matches], key="collar_detail")
    stock, eligible = next(item for item in matches if item[0]["symbol"] == selected)
    if stock.get("quote_at"):\n        st.caption("Quote captured " + stock["quote_at"])\n    st.caption("Daily EMA 10 / 20 / 50 / 200: " + " / ".join(_fmt(stock[k]) for k in ("ema10","ema20","ema50","ema200"))
               + " · Monthly R1 " + _fmt(stock["r1"]) + " · Daily bars through " + stock["levels_at"])
    # The full valid ladder is available for the selected symbol, independent of
    # optional display filters; anomalous books remain excluded.
    ladder = [r for r in stock["combos"] if not r["anomaly"] and r["reward"] > 0]
    ladder.sort(key=lambda r: _rank(r, mode), reverse=True)
    default = ladder.index(eligible[0])
    r = st.selectbox("PE / CE combination", ladder, index=default,
                     format_func=lambda x: f"{_fmt(x['pe'])} PE / {_fmt(x['ce'])} CE · loss {_fmt(x['risk'])}% · profit {_fmt(x['reward'])}%",
                     key="collar_pair_" + selected)
    st.caption(f"Equity capital ₹{_fmt(stock['contract'])} · Net entry outlay ₹{_fmt(r['net_cost'])} (excludes margin and charges)")
    ui.trade_tiles([("Expiry max loss", f"₹{_fmt(r['loss_rupees'])}"),
                    ("Expiry max profit", f"₹{_fmt(r['profit_rupees'])}"),
                    ("Breakeven", f"₹{_fmt(r['breakeven'])}"),
                    ("Net option credit / share", f"₹{_fmt(r['credit'])}"),
                    ("PE bid / ask", f"{_fmt(r['pe_bid'])} / {_fmt(r['pe_ask'])}"),
                    ("CE bid / ask", f"{_fmt(r['ce_bid'])} / {_fmt(r['ce_ask'])}")])
    p, k, c, q = stock["spot"], r["pe"], r["ce"], stock["lot"]
    x = sorted(set([min(p*.9,k*.95), k, p, c, max(p*1.1,c*1.05)]))
    y = [(v-p+max(k-v,0)-max(v-c,0)+r["credit"])*q for v in x]
    fig = go.Figure(go.Scatter(x=x, y=y, mode="lines", name="Expiry P&L"))
    fig.add_hline(y=0, line_dash="dot")
    fig.add_vline(x=p, line_dash="dash", annotation_text="CMP")
    fig.update_layout(height=330, margin=dict(l=15,r=15,t=25,b=15),
                      xaxis_title="Expiry stock price (₹)", yaxis_title="P&L (₹)")
    st.plotly_chart(fig, use_container_width=True, config={"displayModeBar":False, "scrollZoom":False})
    st.caption("Expiry illustration before charges. Equity must match the option lot; physical settlement and additional broker margin apply. Verify executable quotes, depth and margin with broker; no live margin estimate or order placement.")


@st.fragment(run_every="3s")
def _progress():
    if st.session_state.get("ccs_selective_page") != COLLAR_PAGE:
        return
    state = st.session_state.get(STATE)
    if not state:
        return
    access = connected_fyers()
    active = access and state["key"] == (_scope(access, [], state["expiry"]), market_session.session_day(), state["cap_rupees"])
    allowed = active and (state["force"] or market_session.is_refresh_open())
    if state["running"] and not allowed:
        state["running"] = False
        state["error"] = "Scan paused: market closed or FYERS session changed."
    if state["running"]:
        try:
            _scan_step(state, access)
            if state["stage"] == "chain" and state["index"] == state["count"]:
                state["running"] = False
                if not state["cash"] or (state["count"] and state["errors"] == state["count"]):
                    state["error"] = "No usable quotes returned; previous snapshot retained. Refresh to retry."
                    cp.clear("collar", state["checkpoint_id"])
                else:
                    payload = {k: state[k] for k in ("expiry","cap_rupees","at","index","count","rows","errors")}
                    if _save_saved(CACHE, payload):
                        cp.clear("collar", state["checkpoint_id"])
                        state["published"] = True
                    else:
                        state["error"] = "Snapshot could not be published; checkpoint retained."
        except FyersDataError as exc:
            state["running"] = False
            state["error"] = str(exc)
        except Exception:
            state["running"] = False
            state["error"] = "Unexpected collar scan error; completed checkpoints retained."
    if state["stage"] == "cash":
        total = len(state["all_symbols"])
        st.progress(state["cash_index"]/max(1,total), text=f'{state["cash_index"]}/{total} stock prices checked · filtering contract size first')
    else:
        st.progress(state["index"]/max(1,state["count"]) if state["count"] else 1.0,
                    text=f'{state["index"]}/{state["count"]} eligible contracts scanned')
        st.caption(f'{len(state["cash"])-state["count"]} above cap at screening · {len(state["all_symbols"])-len(state["cash"])} without CMP · {state["over_cap"]} crossed cap later')
    if state.get("checkpoint_ok"):
        st.caption("Recovery saved through " + state["at"] + " · every completed stock")
    elif state["cash_index"] or state["index"]:
        st.warning("Recovery checkpoint could not be saved. Last successful checkpoint retained.")
    if state["running"]:
        if st.button("Pause collar scan", key="collar_pause"):
            state["running"] = False
            _checkpoint(state)
            st.rerun(scope="fragment")
    elif allowed and not state.get("published") and (state["stage"] == "cash" or state["index"] < state["count"] or (state["cash"] and state["errors"] < state["count"])):
        if st.button("Resume collar scan", key="collar_resume"):
            state["error"] = ""
            state["running"] = True
            st.rerun(scope="fragment")
    if state["error"]:
        st.warning(state["error"])
    saved = _read_saved(CACHE)
    if state["rows"] and not state.get("published"):
        st.caption("New partial results · saved as recovery data, not a completed snapshot.")
        _results(state, state["cap_rupees"])
    elif saved:
        st.caption("Last completed snapshot · its original scan cap and quote times apply.")
        _results(saved, state["cap_rupees"])
    elif state.get("published"):
        _results(state, state["cap_rupees"])


def render_collar():
    ui.trade_head("Bullish Collar", "Protected equity · buy PE · sell CE")
    st.caption("Filter by CMP × lot size before any per-stock option-chain or EMA request. PE no more than 2% below CMP.")
    access = connected_fyers()
    opened = market_session.is_refresh_open()
    cached = _read_saved(CACHE)
    state = st.session_state.get(STATE)
    default = float(st.session_state.get("ccs_collar_last_cap", 7.0))
    cap_lakh = st.number_input("Maximum contract size (₹ lakh)", 1.0, 100.0, default, 0.5, key="collar_scan_cap")
    st.session_state["ccs_collar_last_cap"] = cap_lakh
    cap = int(Decimal(str(cap_lakh)) * 100000)
    st.caption(f"Only contracts up to ₹{cap:,.0f} will be scanned. Save after every stock; resume with the same cap and expiry.")
    if not opened:
        st.caption("Market closed · saved snapshot only unless Force Load is selected.")
    if not access:
        st.info("Connect FYERS in Settings for new data.")
    force = st.button("Force Load", key="collar_force", disabled=not access)
    if not access or not (opened or force or (state and state["running"] and state["force"])):
        if state:
            state["running"] = False
        if cached:
            _results(cached, cap)
        elif state and state["rows"]:
            st.caption("Partial recovery data.")
            _results(state, cap)
        else:
            st.info("No saved collar scan yet.")
        return
    if _home_job_busy():
        if cached:
            _results(cached, cap)
        return
    universe, expiry = _universe("collar_expiry")
    if not universe:
        if cached:
            _results(cached, cap)
        return
    key = (_scope(access, [], expiry), market_session.session_day(), cap)
    refresh = st.button("Refresh / resume collar scan", key="collar_refresh", disabled=not opened)
    if force or (opened and (refresh or not state or state["key"] != key)):
        lots = {i.entry.symbol:int(i.entry.lots[expiry]) for i in scan._universe_rows(universe,expiry) if i.entry.lots[expiry] > 0}
        if not lots:
            st.info("No eligible monthly stock lots.")
            return
        ident = cp.identity(access, market_session.session_day(), {"expiry":expiry,"cap_rupees":cap}, lots, force=force)
        state = dict(key=key, expiry=expiry, lots=lots, all_symbols=sorted(lots), symbols=[], count=0,
                     cap_rupees=cap, cash={}, cash_index=0, stage="cash",
                     index=0, rows=[], errors=0, over_cap=0, epoch=None, expiry_date=None,
                     running=True, force=force, error="", at="Pending", checkpoint_id=ident,
                     checkpoint_writer=cp.Writer("collar", ident))
        if _restore_checkpoint(state, cp.read("collar", ident)):
            st.info(f"Recovered {state['cash_index']} stock prices checked and {state['index']}/{state['count']} eligible contracts scanned.")
        st.session_state[STATE] = state
    _progress()
