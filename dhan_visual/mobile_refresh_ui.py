"""Mobile-only refresh and atomic publication of complete scans."""
from datetime import datetime
import json
from html import escape
import time
import pandas as pd
import streamlit as st
from .ce_eod_remote import IST
from .mobile_refresh import JOB, start
from . import market_session, scan_checkpoint as cp
from .ce_ranking import rank_ce
from .mobile_refresh_policy import refresh_targets, merge_refresh
from .workspace_ui import load_workspace, save_change
from .fyers_ui import connected_fyers, _scope

AUTO = "ccs_mobile_auto_started"
ERROR = "ccs_mobile_refresh_error"


def payload_for(snapshot, frame):
    if not snapshot.get("complete") or snapshot.get("stopped"):
        raise ValueError("Cannot publish an incomplete snapshot.")
    rows = json.loads(frame.to_json(orient="records"))
    for row in rows:
        symbol = row["Stock"]
        row["quote_at"] = snapshot.get("chain_times", {}).get(symbol, snapshot["completed_at"])
        call = snapshot["calls"].get(symbol)
        atm = snapshot["straddles"].get(symbol)
        levels = snapshot["levels"].get(symbol)
        if call is not None:
            row.update({"CE strike":float(call.strike),"CE premium (₹)":float(call.call_ltp)})
        if atm is not None:
            row.update({"ATM strike":float(atm.strike),"ATM CE premium (₹)":float(atm.call_ltp),
                        "ATM PE premium (₹)":float(atm.put_ltp)})
        if levels is not None:
            for label, attr in (("EMA 200","ema200"),("EMA 50","ema50"),
                                ("EMA 20","ema20"),("EMA 10","ema10"),("Monthly R1","monthly_r1")):
                val = getattr(levels,attr,None)
                if val is not None:
                    row[label] = float(val)
    return dict(saved_at=snapshot["completed_at"], full_scan_at=snapshot["completed_at"],
                refresh_kind="full", complete=True,
                filters={k:snapshot[k] for k in ("maximum","minimum","expiry","r1_filter")},
                rows=rank_ce(rows))



def startup_filters(expiries):
    """Defaults for each new mobile Home session, independent of the cache."""
    if not expiries:
        raise ValueError("No verified expiry is available.")
    return dict(expiry=expiries[0], maximum=7, minimum=0,
                r1_filter="Include all stocks")


def should_auto_start(previous_scope, token_scope, job, apply=False):
    return market_session.is_refresh_open() and not job and (apply or previous_scope != token_scope)


def daily_auto_scope(access):
    return (_scope(access, [], ""), market_session.session_day())


def render_saved_summary(shown, filters, *, status=None, progress=None, elapsed=None, metadata=()):
    """One summary for locked, loading and connected Home."""
    rows = (shown or {}).get("rows", [])
    vals = [r.get("5%+ OTM CE (%)") for r in rows]
    vals = [v for v in vals if isinstance(v, (int, float))]
    best = f"{max(vals):.2f}%" if vals else "—"
    maximum = (shown or {}).get("filters", filters).get("maximum", 7)
    count = str(len(rows)) if shown is not None else "—"
    ratio = "100%" if shown and shown.get("complete") else "0%"
    if status is None:
        status = "Last accepted scan" if shown and shown.get("complete") else "Saved / awaiting verified scan"
    if progress is not None:
        progress = max(0, min(100, int(progress)))
        ratio = f"{progress}%"
        status = f"{progress}% · {status}"
    elapsed_html = (f'<small class="ccs-ios-refresh-elapsed">Elapsed: {elapsed // 60}m {elapsed % 60:02d}s</small>'
                    if elapsed is not None else "")
    meta_html = ('<div class="ccs-ios-summary-meta">' + "".join(
        f'<div class="{"ccs-ios-saved-stamp" if i == 0 else "ccs-ios-refresh-note"}">{escape(str(line))}</div>'
        for i, line in enumerate(metadata)) + "</div>") if metadata else ""
    st.markdown(
        '<div class="ccs-ios-summary-wrap"><div class="ccs-ios-summary"><small>OTM COVERED CALL SCANNER</small>'
        f'<div class="ccs-ios-count">{count} <span>opportunities</span></div>'
        f'<div class="ccs-ios-progress"><i style="width:{ratio}"></i></div>'
        f'<small class="ccs-ios-refresh-status">{escape(status)}</small>{elapsed_html}'
        '<div class="ccs-ios-summarygrid">'
        f'<div><small>Highest CE premium</small><strong>{best}</strong></div>'
        f'<div><small>Contract limit</small><strong>₹{int(maximum)} lakh</strong></div></div></div>'
        + meta_html + "</div>",
        unsafe_allow_html=True)


def publish_candidate(candidate, universe, *, initial=False):
    from .selective_scan import STATE, _universe_rows, qualified_rows
    available = _universe_rows(universe, candidate["expiry"])
    targets = candidate.get("refresh_targets")
    if targets is not None:
        available = [item for item in available if item.entry.symbol in targets]
    frame = qualified_rows(available, candidate)
    payload = payload_for(candidate, frame)
    def publish(data):
        if initial and data.get("snapshot") is not None:
            raise ValueError("Initial snapshot already exists.")
        data["snapshot"] = (merge_refresh(data.get("snapshot"), payload, targets, candidate.get("base_stamp"))
                            if targets is not None else payload)
        if data["remember"]:
            data["preferences"]["filters"] = payload["filters"]
    if not save_change(publish):
        return False
    st.session_state[STATE] = candidate
    job = st.session_state.get(JOB) or {}
    if job.get("checkpoint_id"):
        cp.clear("home", job["checkpoint_id"])
    st.session_state.pop(JOB, None)
    st.session_state.pop(ERROR, None)
    return True


def begin(access, universe, filters, *, force_full=False, show_all=False, force=False):
    from .selective_scan import _universe_rows
    if not force and not market_session.is_refresh_open():
        return
    old = st.session_state.get(JOB)
    if old:
        st.session_state[ERROR] = "Finish, accept or discard the current refresh first."
        return
    saved = (load_workspace() or {}).get("snapshot")
    available = _universe_rows(universe, filters["expiry"])
    targets = refresh_targets(saved, filters, market_session.session_day(), force_full=force_full)
    # A full refresh interrupted after an accepted morning scan must resume
    # before the normal top-stock refresh policy narrows its universe.
    if targets is not None:
        lots = {item.entry.symbol:item.entry.lots[filters["expiry"]] for item in available}
        full_id = cp.identity(access, market_session.session_day(), filters, lots,
                              force=force, base=(saved or {}).get("saved_at"))
        if cp.read("home",full_id) is not None:
            targets = None
    if targets is not None:
        selected = [item for item in available if item.entry.symbol in targets]
        if set(item.entry.symbol for item in selected) != set(targets):
            targets = None
        else:
            available = selected
    job = start(access, available, filters, _scope(access, [], filters["expiry"]), force=force, base_stamp=(saved or {}).get("saved_at"))
    if job is None:
        st.session_state[ERROR] = "Another refresh is running. Retry when it finishes."
        return
    job.setdefault("started_at", time.monotonic())
    job["refresh_targets"] = targets
    job["base_stamp"] = (saved or {}).get("saved_at")
    job["show_all"] = show_all
    st.session_state[JOB] = job
    st.session_state.pop(ERROR,None)


def refresh_panel(universe, shown, filters):
    job = st.session_state.get(JOB)
    if not market_session.is_refresh_open() and not (job and job.get("force")):
        st.rerun(scope="app")
        return
    if not job:
        render_saved_summary(shown, filters)
        if st.session_state.get(ERROR):
            st.warning(st.session_state[ERROR])
        return
    access = connected_fyers()
    future = job["future"]
    if not access or job["key"] != _scope(access, [], job["filters"]["expiry"]):
        job["cancel"].set()
        render_saved_summary(shown, filters, status="Stopping previous refresh")
        if future.done():
            st.session_state.pop(JOB,None)
            st.session_state.pop(AUTO,None)
            st.rerun(scope="app")
        return
    if not future.done():
        st.caption("Recovery checkpoint every 2 minutes · completed requests are reusable on reconnect.")
        percent, stage = job["progress"]
        elapsed = max(0, int(time.monotonic() - job.get("started_at", time.monotonic())))
        scope = f"Top {len(job['refresh_targets'])} stocks" if job.get("refresh_targets") is not None else "Full scan"
        render_saved_summary(shown, filters, status=f"{scope} · {stage}", progress=min(percent, 99), elapsed=elapsed)
        if st.button("Pause refresh", key="ccs_cancel_refresh"):
            job["cancel"].set()
        return
    try:
        candidate = future.result()
        if job["cancel"].is_set() or not candidate.get("complete") or candidate.get("stopped"):
            raise ValueError("Refresh cancelled")
        if candidate["scan_day"] != datetime.now(IST).date().isoformat():
            raise ValueError("Refresh expired")
    except Exception as exc:
        from .fyers_readonly import FyersDataError
        msg = str(exc) if isinstance(exc,FyersDataError) else "Refresh incomplete or cancelled."
        st.session_state[ERROR] = msg + " Last saved results and recovery checkpoint kept. Tap Retry refresh to resume matching scan."
        st.session_state.pop(JOB,None)
        st.rerun(scope="app")
        return
    # Leave the fast polling fragment as soon as a candidate is ready.
    if not job.get("ready_shown"):
        job["ready_shown"] = True
        st.rerun(scope="app")
        return
    # Every completed scan, including the first, awaits explicit acceptance.
    candidate["refresh_targets"] = job.get("refresh_targets")
    candidate["base_stamp"] = job.get("base_stamp")
    render_saved_summary(shown, filters, status="Fresh data ready · tap Update now", progress=100)
    with st.container(key="ccs_refresh_ready", border=True):
        st.markdown("**✓ Fresh data available**")
        st.caption("100% · " + ("Selected leaders refreshed; other quotes retain their saved times." if job.get("refresh_targets") is not None else "Full scan finished.") + " Tap Update now to accept.")
        if st.button("Update now", key="ccs_apply_refresh", type="primary", use_container_width=True):
            if publish_candidate(candidate, universe):
                st.session_state["ccs_show_all_results"] = bool(job.get("show_all"))
                st.rerun(scope="app")
        if st.button("Keep old data", key="ccs_discard_refresh"):
            if job.get("checkpoint_id"):
                cp.clear("home", job["checkpoint_id"])
            st.session_state.pop(JOB,None)
            st.rerun(scope="app")


@st.fragment(run_every="2s")
def _poll_refresh_panel(universe, shown, filters):
    refresh_panel(universe, shown, filters)


def render_mobile_refresh(access, universe, filters, apply):
    from .selective_scan import (_snapshot, _universe_rows, qualified_rows,
                                 render_ios_saved_shortlist)
    data = load_workspace() or {}
    saved = data.get("snapshot")
    active = _snapshot(access)
    if active and not active.get("complete"):
        active = None
    # Once per exchange day and authorization; closed hours never consume this marker.
    token_scope = daily_auto_scope(access)
    if should_auto_start(st.session_state.get(AUTO), token_scope, st.session_state.get(JOB), apply):
        st.session_state[AUTO] = token_scope
        begin(access, universe, filters, force_full=apply)
    elif apply and st.session_state.get(JOB):
        st.session_state[ERROR] = "Finish, accept or discard the current refresh first."
    shown = saved
    if active:
        available = [item for item in _universe_rows(universe,active["expiry"])
                     if item.entry.symbol in active["cash"]]
        frame = qualified_rows(available,active)
    with st.container(key="ccs_mobile_refresh_panel"):
        job = st.session_state.get(JOB)
        if job and not job["future"].done():
            _poll_refresh_panel(universe, shown, filters)
        else:
            refresh_panel(universe, shown, filters)
            _open_market_clock()
    with st.container(key="ccs_mobile_results"):
        if shown:
            timestamp = datetime.fromisoformat(shown["saved_at"]).astimezone(IST)
            label = "Accepted snapshot" if active else "Cached data"
            if shown.get("refresh_kind") == "top":
                label += " · top stocks refreshed; others cached"
            if not shown.get("complete"):
                label += " · previous scan completeness unverified"
            st.caption(f"{label} · {timestamp:%d %b %H:%M IST} · {shown['filters']['expiry']}")
            cutoff = shown["filters"]["minimum"]
            premium_label = f"CE premium > {cutoff}%" if cutoff else "Any quoted CE premium"
            st.caption(f"Strike ≥ 5% above CMP · {premium_label} · contract < ₹{shown['filters']['maximum']}L")
            if active:
                st.caption(f"{len(active['cash'])} stock prices loaded · {len(active['attempted'])} option chains checked · {len(frame)} matches")
        job = st.session_state.get(JOB)
        targets = refresh_targets(saved, filters, market_session.session_day())
        refresh_label = "Refresh all (first scan today)" if targets is None else f"Refresh top stocks ({len(targets)})"
        if market_session.is_refresh_open() and not job and st.button("Retry refresh" if st.session_state.get(ERROR) else refresh_label, key="ccs_mobile_refresh", use_container_width=True):
            st.session_state[AUTO] = token_scope
            st.session_state["ccs_show_all_results"] = False
            begin(access,universe,filters)
            st.rerun()
        if not job and st.button("Force Load", key="ccs_home_force_open", use_container_width=True):
            st.session_state[AUTO] = token_scope
            begin(access, universe, filters, force_full=True, show_all=True, force=True)
            st.rerun()
        context = (({item.entry.symbol:item.entry for item in available},
                    active["expiry"],active["key"],active["scan_day"]) if active else None)
        render_ios_saved_shortlist(shown, strategy_context=context,
                                   show_all=bool(st.session_state.get("ccs_show_all_results")))
        if market_session.is_refresh_open() and not job and st.button("Load all · full refresh", key="ccs_load_all", use_container_width=True):
            st.session_state[AUTO] = token_scope
            begin(access, universe, filters, force_full=True, show_all=True)
            st.rerun()


def stop_closed_refresh(state):
    """Cancel unaccepted work without modifying the persisted snapshot."""
    job = state.get(JOB)
    if job and job.get("force"):
        return
    job = state.pop(JOB, None)
    if job:
        job["cancel"].set()
    if job:
        state.pop(ERROR, None)


@st.fragment(run_every="30s")
def _open_market_clock():
    # No redraw or broker access while waiting for the market close.
    if not market_session.is_refresh_open():
        st.rerun(scope="app")


@st.fragment(run_every="30s")
def _closed_market_clock():
    # Local time check only. Re-enter the ordinary Home path at the next open.
    if market_session.is_refresh_open():
        st.rerun(scope="app")


def render_closed_home():
    from .selective_scan import render_ios_saved_shortlist, _auto_universe, render_home_fyers_unlock
    from .screener import expiry_options
    stop_closed_refresh(st.session_state)
    saved = (load_workspace() or {}).get("snapshot")
    if saved:
        timestamp = datetime.fromisoformat(saved["saved_at"]).astimezone(IST)
        stamp = f"Last saved · {timestamp:%d %b %Y %H:%M IST} · {saved['filters']['expiry']}"
    else:
        stamp = "No saved scan yet. Force Load can request a test scan."
    access = connected_fyers()
    job = st.session_state.get(JOB)
    if job and job.get("force"):
        universe = st.session_state.get("ccs_force_home_universe") or _auto_universe()
        filters = job["filters"]
        if job["future"].done():
            refresh_panel(universe, saved, filters)
        else:
            _poll_refresh_panel(universe, saved, filters)
    else:
        render_saved_summary(saved, {}, status=market_session.CLOSED_MESSAGE,
                             metadata=(stamp, "Automatic refresh paused"))
        if st.session_state.get(ERROR):
            st.warning(st.session_state[ERROR])
        if st.button("Force Load", key="ccs_home_force_closed", disabled=not access, use_container_width=True):
            universe = _auto_universe()
            expiries = expiry_options([item.entry for item in universe]) if universe else []
            if not expiries:
                st.warning("No verified stock universe or expiry. Last saved data retained.")
            else:
                filters = dict((saved or {}).get("filters") or startup_filters(expiries))
                if filters["expiry"] not in expiries:
                    filters["expiry"] = expiries[0]
                st.session_state["ccs_force_home_universe"] = universe
                begin(access, universe, filters, force_full=True, show_all=True, force=True)
                st.rerun()
        if not access:
            from .broker_control import broker_allowed
            if broker_allowed("FYERS"):
                render_home_fyers_unlock()
            else:
                st.caption("Select FYERS in Settings to enable Force Load.")
    with st.container(key="ccs_mobile_results"):
        render_ios_saved_shortlist(saved, show_all=bool(st.session_state.get("ccs_closed_show_all") or st.session_state.get("ccs_show_all_results")))
        if saved and not st.session_state.get("ccs_closed_show_all") and st.button("Show all saved stocks", key="ccs_closed_all", use_container_width=True):
            st.session_state["ccs_closed_show_all"] = True
            st.rerun()
    _closed_market_clock()
