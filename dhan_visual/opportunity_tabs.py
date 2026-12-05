"""Explicitly selected opportunity pages; no remote work at import time."""
from datetime import datetime
import json
import os
import tempfile
from .workspace_store import location
import pandas as pd
import streamlit as st
from . import market_session, scan_checkpoint as cp
from .ce_eod_remote import IST
from .fyers_ui import connected_fyers,_scope
from .fyers_readonly import FyersDataError,FyersInsurance,fetch_insurance,resolve_expiry_timestamp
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


def _ready(force=False):
    if not force and not market_session.is_refresh_open():
        return None
    return connected_fyers()


def _cache_path(kind):
    return location().parent / ("opportunity-" + kind + ".json")


def _read_saved(kind):
    try:
        path = _cache_path(kind)
        if path.stat().st_size > (cp.MAX_BYTES if kind == "collar-v1" else 4_000_000):
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("version") != 1 or not isinstance(data.get("rows"), list):
            return None
        return data
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _save_saved(kind, data):
    path = _cache_path(kind)
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(dict(data, version=1), allow_nan=False, separators=(",", ":"))
        if len(payload.encode("utf-8")) > (cp.MAX_BYTES if kind == "collar-v1" else 4_000_000):
            st.warning("Local result cache exceeds size limit; recovery data retained.")
            return False
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
            tmp = f.name
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        return True
    except (OSError, ValueError, TypeError):
        st.warning("Local cache save failed. Previous saved data retained.")
        return False
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


def _closed_notice(access):
    if not market_session.is_refresh_open():
        st.caption("Market closed · showing last saved data. Force Load requests one test scan.")
    if not access:
        st.info("FYERS connection required for new quotes. Saved data remains visible.")
        st.button("Connect FYERS on Home", key="ccs_opportunity_connect",
                  on_click=lambda: st.session_state.update(ccs_selective_page="◎ OTM CE Home"))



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
    rows=state["rows"] if "rows" in state else insurance_rows(state["results"],state["lots"])
    count=state["count"] if "count" in state else len(state["lots"])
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


def _insurance_checkpoint(state, *, force=False):
    writer=state.get("checkpoint_writer")
    if writer is not None:
        payload=dict(expiry=state["expiry"], index=state["index"],
                     count=len(state["lots"]), at=state["at"], epoch=state["epoch"],
                     results={k:cp.pack_record(v) for k,v in state["results"].items()})
        if not writer.save(payload, force=force):
            st.warning("Insurance recovery checkpoint could not be saved.")


@st.fragment(run_every="3s")
def _insurance_progress():
    state=st.session_state.get(INSURANCE_STATE)
    if not state:
        return
    access=_ready(state.get("force",False))
    if st.session_state.get("ccs_selective_page")!=INSURANCE_PAGE:
        return
    if state["running"] and access and state["key"]==(_scope(access,[],state["expiry"]),market_session.session_day()):
        try:
            if not state["epoch"]:
                state["epoch"],_=resolve_expiry_timestamp(access,state["expiry"],probe=state["symbols"][0])
            for _ in range(3):
                if state["index"]>=len(state["symbols"]) or (not state.get("force") and not market_session.is_refresh_open()):
                    state["running"]=False
                    break
                symbol=state["symbols"][state["index"]]
                row=fetch_insurance(access,symbol,state["expiry"],state["epoch"])
                if row:
                    state["results"][symbol]=row
                state["index"]+=1
                state["at"]=scan._stamp()
                _insurance_checkpoint(state)
            if state["index"]>=len(state["symbols"]):
                state["running"]=False
                if state["results"]:
                    if _save_saved("insurance", dict(rows=insurance_rows(state["results"],state["lots"]),
                        count=len(state["lots"]),index=state["index"],expiry=state["expiry"],at=state["at"],error="")):
                        cp.clear("insurance", state.get("checkpoint_id"))
                else:
                    state["error"]="No usable ATM put quotes; previous data retained."
        except FyersDataError as exc:
            state["error"]=str(exc)
            state["running"]=False
        except Exception:
            state["error"]="Insurance scan stopped after unexpected data error."
            state["running"]=False
    elif state["running"]:
        state["running"]=False
    if not state["running"] and state["index"]<len(state["symbols"]):
        _insurance_checkpoint(state, force=True)
    if state["running"]:
        if st.button("Pause scan",key="ccs_insurance_pause"):
            state["running"]=False
            _insurance_checkpoint(state, force=True)
            st.rerun(scope="fragment")
    elif access and state["index"]<len(state["symbols"]) and state["key"]==(_scope(access,[],state["expiry"]),market_session.session_day()):
        if st.button("Resume scan",key="ccs_insurance_resume"):
            state["error"]=""
            state["running"]=True
            st.rerun(scope="fragment")
    saved = _read_saved("insurance")
    if saved and (state["running"] or state["error"] or state["index"]<len(state["symbols"])):
        st.caption(f'New scan: {state["index"]}/{len(state["symbols"])} checked · showing previous saved results')
        if state["error"]:
            st.warning(state["error"])
        _render_insurance_results(saved)
    else:
        _render_insurance_results(state)


def render_insurance():
    ui.trade_head("Cheap Insurance","ATM PE premium ÷ stock CMP × 100 · lowest first")
    st.caption("All NSE F&O stocks for the selected month. No CE, R1 or contract-size filter. LTP is indicative, not an executable buy price.")
    access=connected_fyers()
    saved=st.session_state.get(INSURANCE_STATE)
    cached=_read_saved("insurance")
    opened=market_session.is_refresh_open()
    _closed_notice(access)
    force=st.button("Force Load",key="ccs_insurance_force",disabled=not access,use_container_width=True)
    ongoing=bool(saved and saved.get("running") and saved.get("force"))
    if not access or not (opened or force or ongoing):
        if saved:
            saved["running"]=False
        if cached:
            _render_insurance_results(cached)
        elif saved:
            _render_insurance_results(saved)
        else:
            st.info("No saved insurance scan yet.")
        return
    if _home_job_busy():
        if cached:
            _render_insurance_results(cached)
        elif saved:
            _render_insurance_results(saved)
        return
    universe,expiry=_universe("ccs_insurance_expiry")
    if not universe:
        if cached:
            _render_insurance_results(cached)
        return
    key=(_scope(access,[],expiry),market_session.session_day())
    st.caption("Scan progress is saved every 2 minutes; matching interrupted scans resume automatically.")
    refresh=st.button("Refresh all ATM puts",key="ccs_insurance_refresh",disabled=not opened,use_container_width=True)
    if force or (opened and (refresh or not saved or saved["key"]!=key)):
        lots={i.entry.symbol:i.entry.lots[expiry] for i in scan._universe_rows(universe,expiry)}
        if not lots:
            st.info("No eligible stock contracts.")
            if cached:
                _render_insurance_results(cached)
            return
        saved=dict(key=key,expiry=expiry,lots=lots,symbols=sorted(lots),index=0,results={},epoch=None,running=True,error="",at="",force=force)
        ident=cp.identity(access, market_session.session_day(), {"expiry":expiry}, lots, force=force)
        saved["checkpoint_id"]=ident
        saved["checkpoint_writer"]=cp.Writer("insurance",ident)
        previous=cp.read("insurance",ident)
        if previous and previous.get("expiry")==expiry and previous.get("count")==len(lots):
            try:
                index=previous["index"]
                if type(index) is not int or not 0<=index<len(lots):
                    raise ValueError("Invalid insurance progress")
                results={k:cp.unpack_record(FyersInsurance,v,("strike","underlying_ltp","put_ltp","premium_pct","ask"))
                         for k,v in previous["results"].items()}
                if not set(results)<=set(saved["symbols"][:index]) or any(v.symbol!=k or v.expiry!=expiry for k,v in results.items()):
                    raise ValueError("Invalid insurance quote scope")
                saved.update(index=index, results=results, at=previous["at"], epoch=previous["epoch"])
                st.info(f"Recovered {index}/{len(lots)} previously scanned stocks.")
            except (KeyError,TypeError,ValueError,ArithmeticError,AttributeError):
                pass
        st.session_state[INSURANCE_STATE]=saved
    _insurance_progress()


def render_discounted_futures():
    ui.trade_head("Discounted Futures","Most negative futures basis first")
    st.caption("Existing contract limit: below ₹7 lakh. Only negative basis is displayed. (Futures − CMP) ÷ CMP × 100.")
    access=connected_fyers()
    opened=market_session.is_refresh_open()
    _closed_notice(access)
    force=st.button("Force Load",key="ccs_discount_force",disabled=not access,use_container_width=True)
    state=st.session_state.get(DISCOUNT_STATE)
    cached=_read_saved("futures")
    if state is None and cached:
        state=dict(cached,frame=pd.DataFrame(cached["rows"],columns=cached["columns"]),key=None)
    if access and (opened or force) and not _home_job_busy():
        universe,expiry=_universe("ccs_discount_expiry")
        if universe:
            key=(_scope(access,[],expiry),market_session.session_day())
            refresh=st.button("Refresh discounted futures",key="ccs_discount_refresh",disabled=not opened,use_container_width=True)
            if force or (opened and (refresh or not state or state["key"]!=key)):
                try:
                    with st.spinner("Loading cash and eligible futures quotes…"):
                        frame,total,cash=scan.load_futures_discount(access,universe,expiry)
                    basis=pd.to_numeric(frame["Futures vs CMP (%)"],errors="coerce")
                    if not total or cash!=total or (len(frame) and not basis.notna().all()):
                        raise FyersDataError("Incomplete cash or futures quotes; previous data retained.")
                    frame=frame.loc[basis<0].reset_index(drop=True)
                    candidate=dict(key=key,expiry=expiry,frame=frame,error="",at=scan._stamp(),total=total,cash=cash)
                    _save_saved("futures",dict(expiry=expiry,at=candidate["at"],total=total,cash=cash,
                        error="",rows=json.loads(frame.to_json(orient="records")),columns=list(frame.columns)))
                    state=candidate
                    st.session_state[DISCOUNT_STATE]=state
                except FyersDataError as exc:
                    st.warning(str(exc)+" · Previous data retained.")
                    if state:
                        state["key"]=key
                        st.session_state[DISCOUNT_STATE]=state
                except Exception:
                    st.warning("Futures request stopped. Previous data retained.")
                    if state:
                        state["key"]=key
                        st.session_state[DISCOUNT_STATE]=state
    if not state or state.get("frame") is None:
        st.info("No saved discounted futures scan yet.")
        return
    if state["error"]:
        st.warning(state["error"]+" · Refresh manually to retry.")
    frame=state["frame"]
    st.caption(f"{state['expiry']} · {len(frame)} discounted contracts · {state['at']} · CMP available {state['cash']}/{state['total']} stocks")
    if frame.empty:
        st.info("No priced contracts at a discount.")
        return
    scan._display(frame,futures=True)
    st.download_button("Download discounted futures",frame.to_csv(index=False),file_name="ccs-discounted-futures.csv",key="ccs_discount_csv")
