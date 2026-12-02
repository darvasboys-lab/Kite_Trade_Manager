"""Explicitly selected opportunity pages; no remote work at import time."""
from datetime import datetime
import pandas as pd
import streamlit as st
from . import market_session
from .ce_eod_remote import IST
from .fyers_ui import connected_fyers,_scope
from .fyers_readonly import FyersDataError,fetch_insurance,resolve_expiry_timestamp
from .screener import choose_expiry,expiry_options
from . import selective_scan as scan
from . import current_positions_ui as ui

INSURANCE_PAGE="Cheap Insurance"
FUTURES_PAGE="Discounted Futures"
INSURANCE_STATE="ccs_insurance_scan_v1"
DISCOUNT_STATE="ccs_discount_tab_v1"


def insurance_rows(results,lots):
    ordered=sorted(results.values(),key=lambda r:(r.premium_pct,r.symbol))
    return [{"Stock":r.symbol,"CMP (₹)":float(r.underlying_ltp),"ATM PE strike":float(r.strike),
             "PE premium (₹)":float(r.put_ltp),"Insurance (%)":float(r.premium_pct),
             "Lot size":lots[r.symbol],"Premium / lot (₹)":float(r.put_ltp*lots[r.symbol])}
            for r in ordered]


def _ready():
    if not market_session.is_refresh_open():
        return None
    return connected_fyers()


def _home_job_busy():
    # Do not overlap the existing background Home refresh.
    job=st.session_state.get("ccs_mobile_refresh_job")
    if job and not job["future"].done():
        st.warning("Home refresh is active. Pause it to start this scan.")
        if st.button("Pause Home refresh",key="ccs_opportunity_pause_home"):
            job["cancel"].set()
            st.rerun()
        return True
    return False


def _universe(expiry_key):
    universe=scan._auto_universe()
    if not universe:
        st.info("NSE stock universe unavailable.")
        return None,None
    entries=[i.entry for i in universe]
    expiries=expiry_options(entries)
    if not expiries:
        st.info("No verified monthly expiries.")
        return None,None
    default=choose_expiry(entries,datetime.now(IST))
    expiry=st.selectbox("Monthly expiry",expiries,index=expiries.index(default),key=expiry_key)
    return universe,expiry


def _render_insurance_results(state):
    rows=insurance_rows(state["results"],state["lots"])
    count=len(state["lots"])
    attempted=state["index"]
    st.progress(min(1,attempted/max(1,count)),text=f"{attempted}/{count} stocks checked · {len(rows)} valid ATM puts")
    if state["at"]:
        st.caption("Last scan update "+state["at"]+" · "+state["expiry"])
    if state["error"]:
        st.warning(state["error"]+" · Partial results retained.")
    elif attempted==count:
        st.caption(f"Scan complete · {count-len(rows)} unavailable or ambiguous quotes.")
    if not rows:
        return
    query=st.text_input("Search stock",placeholder="NSE symbol",key="ccs_insurance_search").strip().upper()
    frame=pd.DataFrame(rows)
    if query:
        frame=frame[frame["Stock"].str.contains(query,regex=False)]
    if scan.phone_layout():
        # All results remain available, with paging to keep mobile rendering light.
        page_count=max(1,(len(frame)+19)//20)
        page=st.number_input("Results page",min_value=1,max_value=page_count,value=1,step=1,key="ccs_insurance_result_page")
        for rank,(_,row) in enumerate(frame.iloc[(page-1)*20:page*20].iterrows(),start=(page-1)*20+1):
            with st.container(border=True):
                ui.trade_contract(f"{rank}. {row['Stock']} · {row['ATM PE strike']:,.2f} PE","ATM put · "+state["expiry"],f"{row['Insurance (%)']:.2f}%")
                ui.trade_tiles([("CMP",f"₹{row['CMP (₹)']:,.2f}"),("PE premium",f"₹{row['PE premium (₹)']:,.2f}"),("Lot size",f"{row['Lot size']:,}"),("Premium per lot",f"₹{row['Premium / lot (₹)']:,.2f}")])
    else:
        st.dataframe(frame,hide_index=True,use_container_width=True,column_config={
            k:st.column_config.NumberColumn(k,format="%.2f%%" if k=="Insurance (%)" else "₹%.2f")
            for k in ("CMP (₹)","ATM PE strike","PE premium (₹)","Insurance (%)","Premium / lot (₹)")})
    st.download_button("Download all results",pd.DataFrame(rows).to_csv(index=False),file_name="ccs-cheap-insurance.csv",key="ccs_insurance_csv")


@st.fragment(run_every="3s")
def _insurance_progress():
    state=st.session_state.get(INSURANCE_STATE)
    if not state:
        return
    access=_ready()
    if st.session_state.get("ccs_selective_page")!=INSURANCE_PAGE:
        return
    if state["running"] and access and state["key"]==(_scope(access,[],state["expiry"]),market_session.session_day()):
        try:
            if not state["epoch"]:
                state["epoch"],_=resolve_expiry_timestamp(access,state["expiry"],probe=state["symbols"][0])
            for _ in range(3):
                if state["index"]>=len(state["symbols"]) or not market_session.is_refresh_open():
                    state["running"]=False
                    break
                symbol=state["symbols"][state["index"]]
                row=fetch_insurance(access,symbol,state["expiry"],state["epoch"])
                if row:
                    state["results"][symbol]=row
                state["index"]+=1
                state["at"]=scan._stamp()
            if state["index"]>=len(state["symbols"]):
                state["running"]=False
        except FyersDataError as exc:
            state["error"]=str(exc)
            state["running"]=False
        except Exception:
            state["error"]="Insurance scan stopped after unexpected data error."
            state["running"]=False
    elif state["running"]:
        state["running"]=False
    if state["running"]:
        if st.button("Pause scan",key="ccs_insurance_pause"):
            state["running"]=False
            st.rerun(scope="fragment")
    elif access and state["index"]<len(state["symbols"]) and state["key"]==(_scope(access,[],state["expiry"]),market_session.session_day()):
        if st.button("Resume scan",key="ccs_insurance_resume"):
            state["error"]=""
            state["running"]=True
            st.rerun(scope="fragment")
    _render_insurance_results(state)


def render_insurance():
    ui.trade_head("Cheap Insurance","ATM PE premium ÷ stock CMP × 100 · lowest first")
    st.caption("All NSE F&O stocks for the selected month. No CE, R1 or contract-size filter. LTP is indicative, not an executable buy price.")
    access=_ready()
    saved=st.session_state.get(INSURANCE_STATE)
    if not access:
        st.info("Market closed or FYERS disconnected. No new quotes requested.")
        if saved:
            _render_insurance_results(saved)
        return
    if _home_job_busy():
        if saved:
            _render_insurance_results(saved)
        return
    universe,expiry=_universe("ccs_insurance_expiry")
    if not universe:
        return
    key=(_scope(access,[],expiry),market_session.session_day())
    refresh=st.button("Refresh all ATM puts",key="ccs_insurance_refresh",use_container_width=True)
    if refresh or not saved or saved["key"]!=key:
        lots={i.entry.symbol:i.entry.lots[expiry] for i in scan._universe_rows(universe,expiry)}
        if not lots:
            st.info("No eligible stock contracts.")
            return
        saved=dict(key=key,expiry=expiry,lots=lots,symbols=sorted(lots),index=0,results={},epoch=None,running=True,error="",at="")
        st.session_state[INSURANCE_STATE]=saved
    _insurance_progress()


def render_discounted_futures():
    ui.trade_head("Discounted Futures","Most negative futures basis first")
    st.caption("Existing contract limit: below ₹7 lakh. Only negative basis is displayed. (Futures − CMP) ÷ CMP × 100.")
    access=_ready()
    state=st.session_state.get(DISCOUNT_STATE)
    if access and not _home_job_busy():
        universe,expiry=_universe("ccs_discount_expiry")
        if universe:
            key=(_scope(access,[],expiry),market_session.session_day())
            refresh=st.button("Refresh discounted futures",key="ccs_discount_refresh",use_container_width=True)
            if refresh or not state or state["key"]!=key:
                state=dict(key=key,expiry=expiry,frame=None,error="",at="")
                try:
                    with st.spinner("Loading cash and eligible futures quotes…"):
                        frame,total,cash=scan.load_futures_discount(access,universe,expiry)
                    basis=pd.to_numeric(frame["Futures vs CMP (%)"],errors="coerce")
                    state.update(frame=frame.loc[basis<0].reset_index(drop=True),total=total,cash=cash,at=scan._stamp())
                except FyersDataError as exc:
                    state["error"]=str(exc)
                except Exception:
                    state["error"]="Futures request stopped."
                st.session_state[DISCOUNT_STATE]=state
    elif not access:
        st.info("Market closed or FYERS disconnected. No new quotes requested.")
    if not state:
        return
    if state["error"]:
        st.warning(state["error"]+" · Refresh manually to retry.")
    if state["frame"] is None:
        return
    frame=state["frame"]
    st.caption(f"{state['expiry']} · {len(frame)} discounted contracts · {state['at']} · CMP available {state['cash']}/{state['total']} stocks")
    if frame.empty:
        st.info("No priced contracts at a discount.")
        return
    scan._display(frame,futures=True)
    st.download_button("Download discounted futures",frame.to_csv(index=False),file_name="ccs-discounted-futures.csv",key="ccs_discount_csv")
