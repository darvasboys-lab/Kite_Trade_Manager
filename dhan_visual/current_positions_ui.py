"""Current Positions screen and local advisory notification delivery."""
import time
import math
import sqlite3
from datetime import datetime, time as clock_time
import streamlit as st
from . import current_positions as ledger, gmail_trade_ui as gmail, market_session, position_alert_service as service
from .fyers_ui import connected_fyers
from .fyers_readonly import fetch_cash_quotes, FyersDataError
from .stock_strategy import Leg, payoff, payoff_summary
from .ce_eod_remote import IST

PAGE="▥ Manage Trade"
LAST="ccs_position_poll"
QUOTES="ccs_position_quotes"
NATIVE="ccs_position_native"
SETUP="ccs_position_setup_context"
VIEW="ccs_position_view"
SELECTED="ccs_position_selected"


def alert_text(a):
    if a["direction"]=="add":
        return f'{a["symbol"]} · Batch {a["stage"]+1}: review adding {a["qty"]} shares'
    return f'{a["symbol"]} · Downside level {a["stage"]}: review reducing {a["qty"]} shares'


def deliver(a):
    title=alert_text(a)
    body=f'Trigger ₹{a["trigger"]:.2f} · FYERS price ₹{a["spot"]:.2f}. Advisory only.'
    if a.get("coverage_warning"):
        body+=" Reduction may uncover short calls; review exposure first."
    st.toast(title+" — "+body,icon="🔔")


@st.fragment(run_every="60s")
def heartbeat():
    if (not market_session.is_refresh_open() or datetime.now(IST).time()<clock_time(9,15)
            or time.monotonic()-st.session_state.get(LAST,-60)<60):
        return
    access=connected_fyers()
    if not access:
        return
    try:
        job=st.session_state.get("ccs_mobile_refresh_job")
        if job and not job["future"].done():
            return
        with service.guard() as free:
            if not free or service.control()[1]:
                return
            st.session_state[LAST]=time.monotonic()
            prices,alerts=service.monitor_once(access,fetch=fetch_cash_quotes)
            st.session_state[QUOTES]=prices
            for alert in alerts:
                deliver(alert)
    except (FyersDataError,sqlite3.Error,OSError,ValueError):
        st.session_state["ccs_position_poll_error"]=True


@st.fragment(run_every="30s")
def home_shortcut():
    try:
        rows=ledger.positions()
        count=len({r["symbol"] for r in rows if r["qty"]})
        unread=sum(not a["reviewed"] for a in ledger.alerts())
    except (sqlite3.Error,OSError):
        count=unread=0
    vault=st.session_state.get(gmail.VAULT)
    pending=0
    if vault and vault.data.get("account"):
        account=vault.data["account"]
        seen=ledger.reviewed(account)
        pending=sum(account+":"+r["id"] not in seen for r in st.session_state.get(gmail.ROWS,{}).values())
    label=f"Current positions · {count} stocks"
    if pending:
        label+=f" · {pending} Gmail to review"
    if unread:
        label+=f" · {unread} alerts"
    if st.button(label,key="ccs_positions_home",use_container_width=True,
                 on_click=lambda:st.session_state.update(ccs_selective_page=PAGE,ccs_positions_section="Current positions")):
        st.rerun(scope="app")


def open_setup(symbol,cmp=None,strike=None,expiry=None,lot=None):
    st.session_state[SETUP]=dict(symbol=symbol,cmp=cmp,strike=strike,expiry=expiry,lot=lot)
    st.session_state["ccs_selective_page"]=PAGE
    st.session_state["ccs_positions_section"]="Current positions"


def setup_button(symbol,ident,row,expiry=None):
    import math
    def number(key):
        try:
            value=float(row.get(key))
            return value if math.isfinite(value) and value>0 else None
        except (TypeError,ValueError):
            return None
    st.button("Add to Current Positions",key="ccs_add_position_"+ident,use_container_width=True,
              on_click=open_setup,args=(symbol,number("CMP (₹)"),number("CE strike"),expiry,number("Lot size")))


def setup_form(ctx):
    import math
    sym=ctx["symbol"]
    key="ccs_setup_"+sym
    st.subheader(sym+" · Position setup")
    if st.button("Cancel / return to positions",key=key+"_cancel"):
        st.session_state.pop(SETUP,None)
        st.rerun()
    if any(r["symbol"]==sym for r in ledger.positions()) or sym in ledger.plans():
        st.info("This stock already has a ledger or plan. Use its existing position and add confirmed fills below.")
        return
    st.caption("Enter actual completed purchases only. Cached quotes and suggested strikes are reference values, not executions.")
    total=st.number_input("Total planned buying batches (including first)",min_value=2,max_value=20,value=5,step=1,key=key+"_total")
    done=st.number_input("Buying batches already completed",min_value=1,max_value=int(total),value=1,step=1,key=key+"_done")
    entries=[]
    missing=False
    for i in range(int(done)):
        with st.container(border=True):
            st.markdown(f"**Completed batch {i+1}**")
            qty=st.number_input("Shares purchased",min_value=1,value=None,step=1,key=f"{key}_qty_{i}")
            mode=st.radio("Input method",["Execution price","Total invested amount"],horizontal=True,key=f"{key}_mode_{i}")
            if mode=="Execution price":
                price=st.number_input("Actual price per share (₹)",min_value=0.01,value=None,format="%.2f",step=.01,key=f"{key}_price_{i}")
                cost=int(qty)*price if qty is not None and price is not None else None
                if cost is not None:
                    st.caption(f"Invested amount: ₹{cost:,.2f}")
            else:
                cost=st.number_input("Actual invested amount (₹, excluding charges)",min_value=.01,value=None,format="%.2f",step=.01,key=f"{key}_amount_{i}")
                price=cost/int(qty) if qty is not None and cost is not None else None
                if price is not None:
                    st.caption(f"Average price: ₹{price:,.2f}")
            if qty is None or price is None:
                missing=True
            else:
                entries.append((int(qty),float(price)))
    sold=st.radio("Call option already sold?",["No","Yes"],horizontal=True,key=key+"_sold")=="Yes"
    if missing:
        st.caption("Enter the actual quantity and price or amount for each completed batch.")
        return
    held=sum(q for q,p in entries)
    cost=sum(q*p for q,p in entries)
    a,b=st.columns(2)
    a.metric("Shares held",held)
    b.metric("Weighted average",f"₹{cost/held:,.2f}")
    st.caption(f"Invested amount ₹{cost:,.2f} · First batch reference ₹{entries[0][1]:,.2f}")
    call=None
    strike=0.
    if sold:
        expiry=st.text_input("Actual call expiry month (e.g. DEC-26)",value=str(ctx.get("expiry") or ""),key=key+"_expiry").upper().strip()
        strike=st.number_input("Actual sold CE strike (₹)",min_value=.01,value=float(ctx["strike"]) if ctx.get("strike") else None,step=.05,format="%.2f",key=key+"_strike")
        units=st.number_input("Sold CE quantity (units, not lots)",min_value=1,value=max(1,int(ctx.get("lot") or held)),step=1,key=key+"_units")
        premium=st.number_input("Actual premium received per unit (₹)",min_value=.01,value=None,format="%.2f",step=.05,key=key+"_premium")
        if strike is None or premium is None:
            st.caption("Enter the actual sold strike and premium.")
            return
        call=(expiry,strike,int(units),premium)
        target=int(units)
        st.caption(f"Coverage target {target} shares · Remaining to cover {max(0,target-held)} shares · Gross call premium ₹{units*premium:,.2f}")
    else:
        target=st.number_input("Total target shares after all batches",min_value=1,value=max(held,int(math.ceil(held/done*total))),step=1,key=key+"_target")
    remaining=int(total)-int(done)
    st.metric("Batches remaining",remaining)
    if remaining and int(target)>held:
        st.caption(f"Remaining planned shares: {int(target)-held} · Average shares per remaining batch: {(int(target)-held)/remaining:,.2f}")
    mode="fixed"
    if sold and strike*.995>entries[0][1]:
        option=st.radio("Upcoming buy targets",["Fixed percentage steps","Spread to 0.50% below CE strike"],horizontal=False,key=key+"_ladder")
        if option.startswith("Spread"):
            mode="strike"
    step=st.number_input("Price step (%) for reductions and fixed buy targets",min_value=.1,max_value=5.,value=1.,step=.1,format="%.2f",key=key+"_step")
    buy=st.checkbox("Notify for upcoming buying batches",value=True,key=key+"_buy")
    reduce=st.checkbox("Notify when price falls and a batch may be reduced",value=True,key=key+"_reduce")
    if int(target)>=held and remaining and int(target)-held>=remaining:
        plan=dict(anchor=entries[0][1],max_batches=int(total),step=step)
        policy=dict(opening_qty=held,opening_done=int(done),target_qty=int(target),strike=strike,mode=mode)
        for item in ledger.batch_schedule(plan,policy,held):
            trigger=f"₹{item['trigger']:,.2f}" if item["trigger"] is not None else "At/above strike · no buy alert"
            st.caption(f"Batch {item['batch']} · {item['quantity']} shares · {trigger}")
    if sold and ctx.get("strike"):
        st.caption("Selected card strike is a suggestion. Confirm the actual sold strike and premium against Kite.")
    confirmed=st.checkbox("I confirm all opening purchases and any sold call are actual executions, not planned trades.",key=key+"_verified")
    if st.button("Save position and batch plan",key=key+"_save",type="primary",use_container_width=True):
        if not confirmed:
            st.warning("Confirm actual executions before saving.")
            return
        try:
            ledger.setup_position(sym,entries,int(total),int(target),step,buy,reduce,call=call,mode=mode)
            st.session_state.pop(SETUP,None)
            st.session_state["ccs_position_plot_symbol"]=sym
            st.rerun()
        except (ValueError,sqlite3.Error,OSError) as exc:
            st.error(str(exc))


def inputs(key, draft=None):
    draft=draft or {}
    kinds=["Equity","CE","PE","Futures"]
    sym=st.text_input("NSE stock symbol",value=draft.get("symbol",""),key=key+"_symbol").strip().upper()
    kind=st.selectbox("Instrument",kinds,index=kinds.index(draft.get("kind","Equity")),key=key+"_kind")
    expiry=st.text_input("Expiry month (e.g. DEC-26); blank for equity",value=draft.get("expiry",""),key=key+"_expiry").strip().upper()
    strike=st.number_input("Strike (0 for equity/futures)",min_value=0.,value=float(draft.get("strike",0)),step=1.,format="%.2f",key=key+"_strike")
    side=st.radio("Side",["Buy","Sell"],index=int(draft.get("side")=="Sell"),horizontal=True,key=key+"_side")
    qty=st.number_input("Executed quantity (units, not lots)",min_value=1,value=int(draft.get("qty",1)),step=1,key=key+"_qty")
    price=st.number_input("Average execution price (₹ per unit)",min_value=0.01,value=float(draft.get("price",.01)),step=1.,format="%.2f",key=key+"_price")
    return sym,kind,expiry,strike,side,int(qty),price


@st.fragment(run_every="30s")
def review_gmail():
    st.subheader("Detected Gmail trades")
    vault=st.session_state.get(gmail.VAULT)
    if not vault or not vault.data.get("account"):
        st.caption("Connect and unlock Gmail in Settings.")
        return
    account=vault.data["account"]
    seen=ledger.reviewed(account)
    pending=[r for r in st.session_state.get(gmail.ROWS,{}).values() if account+":"+r["id"] not in seen]
    pending.sort(key=lambda r:r["date"])
    if st.button("Scan Gmail now",key="ccs_position_scan_mail"):
        gmail._scan()
        st.rerun()
    if st.session_state.get(gmail.ERROR):
        st.warning(st.session_state[gmail.ERROR])
    st.caption(f"{len(pending)} notifications awaiting review. No notification changes positions without your approval.")
    if not pending:
        return
    row=pending[0]
    mid=row["id"]
    st.caption("Review oldest detected notification first to preserve trade sequence.")
    st.text(row["subject"])
    st.caption(row["date"]+" · "+row["sender"])
    st.text(row["preview"])
    body_key="ccs_review_notification_body"
    cached=st.session_state.get(body_key,{})
    if st.button("Read full email",key="ccs_read_"+mid):
        try:
            cached={"id":account+":"+mid,"text":gmail.gmail.read_notification(vault,mid)}
            st.session_state[body_key]=cached
        except (gmail.gmail.GmailError,OSError,ValueError):
            st.error("Could not load the full notification.")
    full=cached.get("id")==account+":"+mid
    if full:
        st.text(cached["text"])
    draft=ledger.draft_from_text(cached["text"] if full else row["preview"])
    if draft:
        st.success("Execution details detected · review and confirm before merging.")
    else:
        st.caption("No unambiguous execution fields detected. Verify and enter the details manually.")
    st.caption("Verify a completed execution in Kite or the contract note. Enter its exact execution reference and details; order acknowledgements and multi-fill notes are not imported automatically.")
    form_key="ccs_merge_"+mid+("_full" if full else "")
    with st.form(form_key):
        reference=st.text_input("Verified execution reference (date:exchange:trade ID)")
        values=inputs(form_key,draft)
        verified=st.checkbox("I verified this execution, it occurred after the opening baseline and is not already included in positions.")
        if st.form_submit_button("Merge into positions",type="primary",use_container_width=True):
            try:
                if not verified:
                    raise ValueError("Confirm the executed trade first.")
                ledger.merge_email(account,mid,reference,*values)
                st.session_state.pop(body_key,None)
                st.rerun()
            except (ValueError,sqlite3.Error,OSError) as exc:
                st.error(str(exc))
    if st.button("Ignore notification",key="ccs_ignore_"+mid):
        ledger.dismiss(account,mid)
        st.session_state.pop(body_key,None)
        st.rerun()


def plot(rows):
    import plotly.graph_objects as go
    symbols=sorted({r["symbol"] for r in rows})
    preferred=st.session_state.get(SELECTED)
    symbol=st.selectbox("Stock payoff",symbols,index=symbols.index(preferred) if preferred in symbols else 0,key="ccs_position_plot_symbol")
    chosen=[r for r in rows if r["symbol"]==symbol]
    expiries=sorted({r["expiry"] for r in chosen if r["kind"]!="Equity"})
    expiry=st.selectbox("Expiry scenario",expiries,key="ccs_position_plot_expiry") if expiries else ""
    legs=[Leg(r["kind"],"Buy" if r["qty"]>0 else "Sell",r["expiry"],r["strike"],abs(r["qty"]),r["avg"])
          for r in chosen if r["kind"]=="Equity" or r["expiry"]==expiry]
    if not legs:
        return
    references=[l.strike for l in legs if l.strike>0]+[l.price for l in legs if l.kind in ("Equity","Futures")]
    anchor=st.session_state.get(QUOTES,{}).get(symbol) or (max(references) if references else 100.)
    lo=max(0.,min([anchor]+references)*.7)
    hi=max([anchor]+references)*1.3
    points=sorted({lo,hi,anchor,*[l.strike for l in legs if l.strike>0],*[lo+(hi-lo)*i/100 for i in range(101)]})
    fig=go.Figure(go.Scatter(x=points,y=[payoff(legs,x) for x in points],mode="lines",line=dict(color="#268463")))
    fig.data[0].name="Combined payoff"
    fig.data[0].showlegend=True
    equity=[l for l in legs if l.kind=="Equity"]
    if equity and len(equity)<len(legs):
        fig.add_scatter(x=points,y=[payoff(equity,x) for x in points],mode="lines",name="Equity only",line=dict(dash="dash",color="#8793a5"))
    fig.add_hline(y=0,line_dash="dot")
    fig.update_layout(legend=dict(orientation="h"))
    fig.update_layout(template="plotly_dark" if st.session_state.get("ccs_dark_mode") else "plotly_white",height=330,
                      margin=dict(l=8,r=8,t=10,b=10),xaxis_title="Expiry stock price (₹)",yaxis_title="Open-position P&L (₹)")
    fig.update_xaxes(tickformat=",.2f",hoverformat=",.2f")
    fig.update_yaxes(tickformat=",.2f",hoverformat=",.2f")
    fig.update_traces(hovertemplate="Price ₹%{x:,.2f}<br>P&L ₹%{y:,.2f}<extra></extra>")
    st.plotly_chart(fig,use_container_width=True)
    summary=payoff_summary(legs)
    st.caption("Expiry scenario for selected month plus equity; excludes other expiries, realised P&L, charges and settlement. Verify expired contracts manually.")
    a,b=st.columns(2)
    money=lambda v: "Unlimited" if math.isinf(v) else f"₹{v:,.2f}"
    a.metric("Maximum profit",money(summary["max_profit"]))
    b.metric("Maximum loss",money(summary["max_loss"]))
    st.caption("Breakeven: "+(", ".join(f"₹{x:.2f}" for x in summary["breakevens"]) or "None"))
    short=sum(l.units for l in legs if l.kind=="CE" and l.side=="Sell")
    shares=sum(l.units if l.side=="Buy" else -l.units for l in equity)
    if short>max(0,shares):
        st.warning(f"{short-max(0,shares):,} short call units are not covered by equity in this expiry scenario.")


def alert_settings(rows):
    st.subheader("Batch alerts")
    st.caption("Fixed first-batch average. Alerts only; no order placement. New stages wait for confirmed changes to equity quantity. Reducing shares can uncover short calls.")
    symbols=sorted({r["symbol"] for r in rows if r["kind"]=="Equity" and r["qty"]>0})
    if symbols:
        sym=st.selectbox("Stock to monitor",symbols,key="ccs_plan_symbol")
        p=ledger.plans().get(sym,{})
        avg=next(r["avg"] for r in rows if r["symbol"]==sym and r["kind"]=="Equity")
        policy=ledger.policies().get(sym)
        if policy:
            qty=ledger.equity_qty(rows,sym)
            schedule=ledger.batch_schedule(p,policy,qty)
            completed=policy["opening_done"]+sum(item["remaining"]==0 for item in schedule)
            st.caption(f"{completed}/{p['max_batches']} buying batches credited (opening batches retained as history) · {p['max_batches']-completed} remaining · {qty}/{policy['target_qty']} shares")
            for item in schedule:
                if item["remaining"]:
                    trigger=f"₹{item['trigger']:,.2f}" if item["trigger"] is not None else "Strike ceiling reached"
                    st.caption(f"Batch {item['batch']} · {item['remaining']} shares remaining · {trigger}")
            needs_review=ledger.plan_needs_review(sym)
            if needs_review:
                st.warning("Position changed. Review and save the complete batch plan above before enabling alerts.")
            with st.form("ccs_direction_"+sym):
                buy=st.checkbox("Buying alerts",value=bool(policy["buy_alert"]))
                reduce=st.checkbox("Reduction alerts",value=bool(policy["reduce_alert"]))
                if st.form_submit_button("Save notification preferences",disabled=needs_review):
                    try:
                        ledger.set_direction_alerts(sym,buy,reduce)
                        st.success("Notification preferences saved.")
                    except (ValueError,sqlite3.Error,OSError) as exc:
                        st.error(str(exc))
        else:
            with st.form("ccs_plan_"+sym):
                anchor=st.number_input("First batch average (fixed ₹)",min_value=.01,value=float(p.get("anchor",avg)),format="%.2f")
                batch=st.number_input("Shares per batch",min_value=1,value=int(p.get("batch",ledger.equity_qty(rows,sym))))
                maximum=st.number_input("Total planned batches (including first)",min_value=2,max_value=20,value=int(p.get("max_batches",5)))
                step=st.number_input("Price step (%)",min_value=.1,max_value=5.,value=float(p.get("step",1.)),step=.1,format="%.2f")
                enabled=st.checkbox("Enable price alerts",value=bool(p.get("enabled",0)))
                if st.form_submit_button("Save alert plan",use_container_width=True):
                    try:
                        ledger.save_plan(sym,anchor,int(batch),int(maximum),step,enabled)
                        st.success("Alert plan saved.")
                    except (ValueError,sqlite3.Error,OSError) as exc:
                        st.error(str(exc))
        st.caption("Fixed targets use first average +1 step, +2 steps, etc. Strike-based targets use the saved ladder. Reductions use the first average minus successive steps.")
    else:
        st.caption("Add a confirmed equity holding first.")
    st.subheader("Background monitoring")
    import os
    info=service.status()
    if info["running"]:
        st.success("Background monitor active · "+info["state"])
    else:
        st.caption("Background monitor · "+info["state"])
    if info["stamp"]:
        st.caption(info["stamp"]+" · "+info["detail"])
    access=connected_fyers()
    from .fyers_ui import _local_callback_allowed
    local=os.name=="posix" and _local_callback_allowed()
    if st.button("Start background monitoring",key="ccs_background_start",disabled=not local or not access or info["running"],use_container_width=True):
        try:
            service.start(access)
            st.info("Start requested. Check status in a few seconds.")
        except (ValueError,OSError,sqlite3.Error) as exc:
            st.error(str(exc))
    if st.button("Stop background monitoring",key="ccs_background_stop",disabled=not local,use_container_width=True):
        service.request_stop()
        st.info("Stop requested. Any in-flight read finishes before shutdown.")
    if st.button("Refresh monitor status",key="ccs_background_status"):
        st.rerun()
    native_pref=ledger.native_enabled()
    chosen=st.checkbox("Send Android notifications via native Termux bridge",value=native_pref,key=NATIVE)
    if chosen!=native_pref:
        ledger.set_native_enabled(chosen)
    counts=ledger.delivery_counts()
    st.caption(f"Android delivery queue · {counts.get('pending',0)} pending · {counts.get('sent',0)} sent · {counts.get('failed',0)} failed")
    st.caption("Android bridge setup is separate from Debian. Enable Termux:API and keep Termux running; the browser can be closed. Restart monitoring after daily FYERS authorization. No notifications are guaranteed after Android force-stops Termux.")
    st.caption("Price checks approximately every minute during continuous market hours. Background FYERS requests share pacing with the scanner. Gmail synchronization still requires CCS open and unlocked.")
    for a in ledger.alerts():
        with st.container(border=True):
            st.write(alert_text(a))
            st.caption(f'₹{a["trigger"]:.2f} trigger · ₹{a["spot"]:.2f} observed · {a["created"]}')
            if a["direction"]=="reduce":
                st.caption("Check short-call coverage before selling shares.")
            if not a["reviewed"] and st.button("Mark reviewed",key=f'ccs_alert_{a["id"]}'):
                ledger.acknowledge(a["id"])
                st.rerun()


def page_footer(code):
    st.divider()
    st.caption("CCS Terminal  ·  PAGE "+code)


def _choose_stock(rows,key):
    symbols=sorted({r["symbol"] for r in rows})
    preferred=st.session_state.get(SELECTED)
    return st.selectbox("Stock",symbols,index=symbols.index(preferred) if preferred in symbols else 0,key=key)


def _go(view,symbol=None):
    st.session_state[VIEW]=view
    if symbol is not None:
        st.session_state[SELECTED]=symbol
        for key in ("ccs_call_symbol","ccs_history_symbol","ccs_position_plot_symbol"):
            st.session_state.pop(key,None)


def overview(rows):
    if not rows:
        st.caption("No confirmed open positions. Use Add / edit to enter existing holdings.")
    for symbol in sorted({r["symbol"] for r in rows}):
        chosen=[r for r in rows if r["symbol"]==symbol]
        eq=next((r for r in chosen if r["kind"]=="Equity"),None)
        calls=[r for r in chosen if r["kind"]=="CE" and r["qty"]<0]
        qty=eq["qty"] if eq else 0
        short=sum(-r["qty"] for r in calls)
        premium=sum(-r["qty"]*r["avg"] for r in calls)
        with st.container(border=True):
            st.subheader(symbol)
            a,b=st.columns(2)
            a.metric("Shares",f"{qty:,}")
            b.metric("Average",f"₹{eq['avg']:,.2f}" if eq else "—")
            if eq:
                st.caption(f"Open equity cost ₹{qty*eq['avg']:,.2f}")
            for r in calls:
                st.write(f"{r['strike']:,.2f} CE · {r['expiry']} · {-r['qty']:,} units @ ₹{r['avg']:,.2f}")
            if calls:
                st.caption(f"Open CE entry premium ₹{premium:,.2f} · {min(max(qty,0),short):,} covered / {max(0,short-max(qty,0)):,} uncovered units (all open expiries)")
                if qty>0 and qty==short and len({r["expiry"] for r in calls})==1:
                    st.caption(f"Equity cost less open CE entry premium per share: ₹{eq['avg']-premium/qty:,.2f}")
                if short>max(qty,0):
                    st.warning("Partial or uncovered calls: upside loss may be unlimited.")
            else:
                st.caption("No open sold CE")
            p=ledger.plans().get(symbol)
            policy=ledger.policies().get(symbol)
            if p and policy:
                schedule=ledger.batch_schedule(p,policy,qty)
                done=policy["opening_done"]+sum(item["remaining"]==0 for item in schedule)
                st.caption(f"Batches {done}/{p['max_batches']} · {p['max_batches']-done} remaining · Alerts {'on' if p['enabled'] else 'off'}")
            a,b,c=st.columns(3)
            a.button("Edit",key="pos_edit_"+symbol,on_click=_go,args=("Add / edit",symbol),use_container_width=True)
            b.button("Sold CE",key="pos_call_"+symbol,on_click=_go,args=("Sold CE",symbol),use_container_width=True)
            c.button("Payoff",key="pos_payoff_"+symbol,on_click=_go,args=("Payoff",symbol),use_container_width=True)


def edit_entries():
    preferred=st.session_state.get(SELECTED,"")
    st.subheader("Add a confirmed execution")
    with st.form("ccs_manual_fill",clear_on_submit=True):
        values=inputs("manual",{"symbol":preferred,"price":.01})
        confirmed=st.checkbox("Actual executed trade, not a planned order")
        if st.form_submit_button("Save confirmed position",use_container_width=True):
            if not confirmed:
                st.warning("Confirm the actual execution.")
            else:
                try:
                    if values[1]=="CE" and values[4]=="Sell":
                        ledger.record_call(values[0],values[2],values[3],values[5],values[6])
                    else:
                        ledger.add_fill(*values)
                    st.session_state[SELECTED]=values[0]
                    st.rerun()
                except (ValueError,sqlite3.Error,OSError) as exc:
                    st.error(str(exc))
    history=ledger.fills()
    if not history:
        return
    st.subheader("Edit or remove incorrect entries")
    st.caption("Corrections are audited; removal is not a sale. Imported trade IDs stay reserved. Corrections pause affected alerts until reviewed.")
    syms=sorted({r["symbol"] for r in history})
    symbol=st.selectbox("Transaction history stock",syms,index=syms.index(preferred) if preferred in syms else 0,key="ccs_history_symbol")
    entries={r["id"]:r for r in history if r["symbol"]==symbol}
    fill_id=st.selectbox("Execution",list(entries),format_func=lambda i: f"#{i} · {entries[i]['side']} {entries[i]['kind']} · {entries[i]['qty']:,} @ ₹{entries[i]['price']:,.2f} · {entries[i]['expiry']} · {entries[i]['strike']:,.2f}")
    row=entries[fill_id]
    with st.form("ccs_edit_"+str(fill_id)):
        values=inputs("edit_"+str(fill_id),row)
        confirmed=st.checkbox("Confirm this correction to the recorded execution")
        if st.form_submit_button("Save correction"):
            if not confirmed:
                st.warning("Confirm correction first.")
            else:
                try:
                    ledger.correct_fill(fill_id,row,values)
                    st.rerun()
                except (ValueError,sqlite3.Error,OSError) as exc:
                    st.error(str(exc))
    with st.form("ccs_void_"+str(fill_id)):
        confirmed=st.checkbox("This entry is incorrect; remove it from the position calculation")
        if st.form_submit_button("Remove incorrect entry"):
            if not confirmed:
                st.warning("Confirm removal first.")
            else:
                try:
                    ledger.correct_fill(fill_id,row)
                    st.rerun()
                except (ValueError,sqlite3.Error,OSError) as exc:
                    st.error(str(exc))


def manage_calls(rows):
    if not rows:
        st.caption("Add equity in Add / edit first.")
        return
    symbol=_choose_stock(rows,"ccs_call_symbol")
    chosen=[r for r in rows if r["symbol"]==symbol]
    shares=ledger.equity_qty(rows,symbol)
    calls=[r for r in chosen if r["kind"]=="CE" and r["qty"]<0]
    st.caption(f"Confirmed equity: {shares:,} shares · Open short calls: {sum(-r['qty'] for r in calls):,} units")
    if calls:
        with st.expander("Current sold CE quotes"):
            access=connected_fyers()
            if st.button("Fetch current CE prices",disabled=not access or not market_session.is_refresh_open(),key="ccs_call_marks_"+symbol):
                from .fyers_readonly import fetch_strategy_expiries,fetch_strategy_chain
                marks={}
                try:
                    months=sorted({r["expiry"] for r in calls})
                    verified=fetch_strategy_expiries(access,symbol,months)
                    for month in months:
                        if month not in verified:
                            continue
                        chain=fetch_strategy_chain(access,symbol,month,verified[month][0])
                        for r in calls:
                            if r["expiry"]==month:
                                record=chain.get((r["strike"],"CE"),{})
                                marks[(month,r["strike"])]=record.get("ltp")
                    st.session_state["ccs_ce_marks_"+symbol]=(datetime.now(IST).isoformat(timespec="seconds"),marks)
                except (FyersDataError,ValueError,OSError) as exc:
                    st.error(str(exc))
            saved=st.session_state.get("ccs_ce_marks_"+symbol)
            if saved:
                when,marks=saved
                st.caption("FYERS snapshot "+when+" · LTP, not a guaranteed buyback price")
                for r in calls:
                    mark=marks.get((r["expiry"],r["strike"]))
                    st.write(f"{r['expiry']} · {r['strike']:,.2f} CE · "+(f"₹{mark:,.2f}" if mark is not None else "Unavailable"))
            else:
                st.caption("On-demand during refresh hours only. No background option-chain polling.")
    action=st.radio("Call management",["Add sold CE"]+(["Buy back CE","Roll over CE"] if calls else []),horizontal=True,key="ccs_call_action")
    close=None
    old=None
    if action!="Add sold CE":
        idx=st.selectbox("Open short CE",range(len(calls)),format_func=lambda i: f"{calls[i]['expiry']} · {calls[i]['strike']:,.2f} CE · {-calls[i]['qty']:,} units")
        old=calls[idx]
    with st.form("ccs_call_form_"+symbol+action+str(old)):
        if old:
            close_qty=st.number_input("Actual buyback units",min_value=1,max_value=-old["qty"],value=-old["qty"],step=1)
            close_price=st.number_input("Actual buyback premium per unit (₹)",min_value=.01,value=None,step=.05,format="%.2f")
            close=(old["expiry"],old["strike"],int(close_qty),close_price)
        expiry=""
        strike=0.
        units=None
        price=None
        if action!="Buy back CE":
            expiry=st.text_input("Actual expiry month (e.g. DEC-26)").strip().upper()
            strike=st.number_input("Actual sold CE strike (₹)",min_value=.01,value=None,step=.05,format="%.2f")
            lot=st.number_input("Actual contract lot size",min_value=1,value=None,step=1)
            lots=st.number_input("Lots sold",min_value=1,value=1,step=1)
            units=int(lot*lots) if lot else None
            price=st.number_input("Actual premium received per unit (₹)",min_value=.01,value=None,step=.05,format="%.2f")
        confirmed=st.checkbox("I confirm these are actual completed executions")
        if st.form_submit_button("Save confirmed CE execution",use_container_width=True):
            if not confirmed or (close and close[-1] is None) or (action!="Buy back CE" and (units is None or strike is None or price is None)):
                st.warning("Enter and confirm all execution details.")
            else:
                try:
                    ledger.record_call(symbol,expiry,strike,units,price,close=close)
                    st.rerun()
                except (ValueError,sqlite3.Error,OSError) as exc:
                    st.error(str(exc))
    st.caption("Buybacks and rolls preserve realized P&L. Call changes pause the existing batch plan; review Page 04.5.")


def review_batch_plan(rows):
    symbols=sorted({r["symbol"] for r in rows if r["kind"]=="Equity" and r["qty"]>0})
    if not symbols:
        return
    with st.expander("Review / edit complete batch plan"):
        sym=st.selectbox("Plan stock",symbols,key="ccs_revise_symbol")
        p=ledger.plans().get(sym,{})
        policy=ledger.policies().get(sym,{})
        eq=next(r for r in rows if r["symbol"]==sym and r["kind"]=="Equity")
        qty=eq["qty"]
        total=st.number_input("Total planned batches",min_value=2,max_value=20,value=int(p.get("max_batches",5)),key="rev_total_"+sym)
        done=st.number_input("Confirmed completed batches",min_value=1,max_value=int(total),value=min(int(total),int(policy.get("opening_done",1))),key="rev_done_"+sym)
        with st.form("ccs_revise_"+sym):
            target=st.number_input("Target total shares",min_value=qty,value=max(qty,int(policy.get("target_qty",qty+int(total)-int(done)))),step=1)
            anchor=st.number_input("Reviewed first-batch reference (₹)",min_value=.01,value=float(p.get("anchor",eq["avg"])),format="%.2f")
            step=st.number_input("Price step (%)",min_value=.1,max_value=5.,value=float(p.get("step",1.)),format="%.2f")
            strikes=sorted({r["strike"] for r in rows if r["symbol"]==sym and r["kind"]=="CE" and r["qty"]<0})
            strike=st.selectbox("Optional call strike ceiling",[0.]+strikes,format_func=lambda s: f"₹{s:,.2f}" if s else "No call ceiling")
            mode=st.radio("Buy target spacing",["Fixed percentage steps","Spread to 0.50% below strike"])
            buy=st.checkbox("Enable buying alerts",value=False)
            reduce=st.checkbox("Enable reduction alerts",value=False)
            if st.form_submit_button("Save reviewed batch plan"):
                try:
                    ledger.revise_batch_plan(sym,int(total),int(done),int(target),anchor,step,buy,reduce,strike=strike,mode="strike" if mode.startswith("Spread") else "fixed")
                    st.rerun()
                except (ValueError,sqlite3.Error,OSError) as exc:
                    st.error(str(exc))


def render():
    st.header("Current positions")
    if st.session_state.get(SETUP):
        setup_form(st.session_state[SETUP])
        page_footer("04.2")
        return
    rows=[r for r in ledger.positions() if r["qty"]]
    views=["Overview","Add / edit","Sold CE","Payoff","Alerts","Gmail"]
    view=st.radio("Positions section",views,horizontal=True,key=VIEW)
    if view=="Overview":
        overview(rows)
    elif view=="Add / edit":
        edit_entries()
    elif view=="Sold CE":
        manage_calls(rows)
    elif view=="Payoff":
        if rows:
            plot(rows)
        else:
            st.caption("No open positions.")
    elif view=="Alerts":
        review_batch_plan(rows)
        alert_settings(rows)
    else:
        review_gmail()
    page_footer(dict(zip(views,["04.1","04.2","04.3","04.4","04.5","04.6"]))[view])
