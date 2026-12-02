"""Current Positions screen and local advisory notification delivery."""
import time
import math
import json
import os
import tempfile
from html import escape
import sqlite3
from datetime import datetime, time as clock_time, timedelta, date
import streamlit as st
from . import current_positions as ledger, gmail_trade_ui as gmail, market_session, position_alert_service as service
from .fyers_ui import connected_fyers
from .fyers_readonly import fetch_cash_quotes, FyersDataError
from .stock_strategy import Leg, payoff, payoff_summary
from .ce_eod_remote import IST

PAGE="▥ Manage Trade"
LAST="ccs_position_poll"
QUOTES="ccs_position_quotes"
PAYOFF_QUOTES="ccs_payoff_quotes"
PAYOFF_ATTEMPTS="ccs_payoff_quote_attempts"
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
            stamp=datetime.now(IST).isoformat(timespec="seconds")
            cached=dict(st.session_state.get(PAYOFF_QUOTES,{}))
            cached.update({symbol:(float(price),stamp) for symbol,price in prices.items()
                           if math.isfinite(float(price)) and float(price)>0})
            st.session_state[PAYOFF_QUOTES]=cached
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
    label=f"**Current positions**  ·  {count} {'stock' if count==1 else 'stocks'}"
    if pending:
        label+=f" · {pending} Gmail to review"
    if unread:
        label+=f" · {unread} alerts"
    if st.button(label,key="ccs_positions_home",use_container_width=True,icon=":material/account_balance_wallet:",
                 on_click=lambda:st.session_state.update({ "ccs_selective_page":PAGE, "ccs_positions_section":"Current positions", VIEW:"Payoff" })):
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
            st.session_state[VIEW]="Payoff"
            st.session_state[SELECTED]=sym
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


def payoff_quote(symbol, *, force=False):
    """FYERS first; indicative Yahoo fallback for the selected stock only."""
    from .screener import fetch_yahoo_quotes

    cached=dict(st.session_state.get(PAYOFF_QUOTES,{}))
    attempts=dict(st.session_state.get(PAYOFF_ATTEMPTS,{}))
    record=cached.get(symbol)
    now=datetime.now(IST)
    open_now=service.open_for_alerts(now)
    access=connected_fyers() if open_now else None
    job=st.session_state.get("ccs_mobile_refresh_job")
    busy=bool(job and job.get("future") and not job["future"].done())

    def quote_time(stamp):
        try:
            parsed=datetime.fromisoformat(stamp)
            return parsed.astimezone(IST) if parsed.tzinfo else parsed.replace(tzinfo=IST)
        except (ValueError,TypeError):
            return None

    def candidate(quote,source):
        try:
            price=float(quote.price)
            stamp=quote_time(quote.timestamp)
            if math.isfinite(price) and price>0 and stamp and stamp<=datetime.now(IST):
                return (price,quote.timestamp,source)
        except (AttributeError,ValueError,TypeError,OverflowError):
            pass
        return None

    def age_of(item):
        stamp=quote_time(item[1]) if item else None
        return (datetime.now(IST)-stamp).total_seconds() if stamp else float("inf")

    # The selected stock may not be in the Home shortlist. Restore its own
    # timestamped quote from a local, non-secret cache before any network call.
    from .workspace_store import location
    cache_dir=location().parent/"payoff-quotes"
    cache_path=cache_dir/(symbol+".json") if symbol and all(c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789&._-" for c in symbol) and symbol not in (".","..") else None
    if not record and cache_path is not None:
        try:
            raw=json.loads(cache_path.read_text(encoding="utf-8"))
            price=float(raw["price"])
            stamp=quote_time(raw["timestamp"])
            source=raw["source"]
            if math.isfinite(price) and price>0 and stamp and stamp<=now and isinstance(source,str):
                record=(price,raw["timestamp"],source)
                cached[symbol]=record
                st.session_state[PAYOFF_QUOTES]=cached
        except (OSError,ValueError,TypeError,KeyError,OverflowError):
            pass
    if not record:
        from .workspace_ui import load_workspace
        saved=(load_workspace() or {}).get("snapshot") or {}
        for row in saved.get("rows",[]):
            if row.get("Stock")!=symbol:
                continue
            try:
                price=float(row.get("CMP (₹)"))
                stamp=row.get("quote_at") or saved.get("saved_at")
                if math.isfinite(price) and price>0 and quote_time(stamp) and quote_time(stamp)<=now:
                    record=(price,stamp,"Saved screener")
                    cached[symbol]=record
                    st.session_state[PAYOFF_QUOTES]=cached
                    break
            except (ValueError,TypeError,OverflowError):
                pass
    age=age_of(record)
    source=record[2] if record and len(record)>2 else "FYERS"
    first_missing=not record and symbol not in attempts
    if (not busy and (force or first_missing or (open_now and (age>=60 or source!="FYERS")))
            and (force or time.monotonic()-attempts.get(symbol,-1e9)>=60)):
        attempts[symbol]=time.monotonic()
        st.session_state[PAYOFF_ATTEMPTS]=attempts
        fresh=None
        if access and access.valid():
            try:
                quote=fetch_cash_quotes(access,[symbol]).get(symbol)
                fresh=candidate(quote,"FYERS")
            except (FyersDataError,OSError,ValueError,TypeError):
                pass
        if fresh and age_of(fresh)<120:
            record=fresh
        else:
            choices=[item for item in (record,fresh) if item and quote_time(item[1])]
            try:
                quotes,_=fetch_yahoo_quotes([symbol],batch_size=1)
                quote=quotes.get(symbol)
                fallback=candidate(quote,quote.source) if quote else None
                if fallback:
                    choices.append(fallback)
            except (ImportError,OSError,ValueError,TypeError,RuntimeError):
                pass
            if choices:
                record=max(choices,key=lambda item:quote_time(item[1]))
        if record:
            cached[symbol]=record
            st.session_state[PAYOFF_QUOTES]=cached
            if cache_path is not None:
                tmp=None
                try:
                    cache_dir.mkdir(parents=True,exist_ok=True)
                    with tempfile.NamedTemporaryFile(mode="w",encoding="utf-8",dir=cache_dir,delete=False) as f:
                        tmp=f.name
                        json.dump(dict(price=record[0],timestamp=record[1],source=record[2]),f,allow_nan=False)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp,cache_path)
                    tmp=None
                except (OSError,ValueError,TypeError):
                    pass
                finally:
                    if tmp:
                        try:
                            os.unlink(tmp)
                        except OSError:
                            pass

    if not record:
        return None,"CMP unavailable"
    source=record[2] if len(record)>2 else "FYERS"
    age=age_of(record)
    if source=="FYERS" and open_now and 0<=age<120:
        label="CMP"
    elif source.startswith("Yahoo") and "daily" not in source and open_now and 0<=age<1800:
        label="Indicative CMP"
    else:
        label="Last CMP"
    stamp=quote_time(record[1])
    shown=stamp.strftime("%d %b %H:%M IST") if stamp else "Time unavailable"
    return record[0],f"{label} ₹{record[0]:,.2f} · {source} · {shown}"


# Zero net dividend yield and fixed illustrative annual risk-free rate.
# IV is calibrated to each verified option LTP, not an invented default.
_T0_RATE=.065

def _t0_option(kind,spot,strike,years,vol):
    if years<=0:
        return max(spot-strike,0.) if kind=="CE" else max(strike-spot,0.)
    discount=math.exp(-_T0_RATE*years)
    if spot<=0:
        return 0. if kind=="CE" else strike*discount
    if vol<=0:
        return max(spot-strike*discount,0.) if kind=="CE" else max(strike*discount-spot,0.)
    width=vol*math.sqrt(years)
    d1=(math.log(spot/strike)+(_T0_RATE+.5*vol*vol)*years)/width
    d2=d1-width
    cdf=lambda x: .5*math.erfc(-x/math.sqrt(2.))
    if kind=="CE":
        return max(0.,spot*cdf(d1)-strike*discount*cdf(d2))
    return max(0.,strike*discount*cdf(-d2)-spot*cdf(-d1))


def _t0_iv(kind,spot,strike,years,mark):
    if not all(math.isfinite(v) and v>0 for v in (spot,strike,years,mark)):
        raise ValueError("Invalid option quote")
    low,high=0.,5.
    floor=_t0_option(kind,spot,strike,years,low)
    ceiling=_t0_option(kind,spot,strike,years,high)
    if mark<floor-1e-7 or mark>ceiling+1e-7:
        raise ValueError("Option mark outside model bounds")
    for _ in range(64):
        mid=(low+high)/2
        if _t0_option(kind,spot,strike,years,mid)<mark:
            low=mid
        else:
            high=mid
    return (low+high)/2


def _t0_years(expiry_at,when):
    return max(0.,(expiry_at-when).total_seconds()/(365.25*86400.))


def _t0_snapshot(symbol,expiry,legs):
    from .fyers_readonly import fetch_strategy_expiries,fetch_strategy_chain,fetch_strategy_quotes
    need=tuple(sorted({(l.strike,l.kind) for l in legs if l.kind in ("CE","PE")}))
    futures=any(l.kind=="Futures" for l in legs)
    key=(symbol,expiry,need,futures)
    cache=dict(st.session_state.get("ccs_t0_snapshots",{}))
    attempts=dict(st.session_state.get("ccs_t0_attempts",{}))
    saved=cache.get(key)
    now=datetime.now(IST)
    if not market_session.is_refresh_open() or not service.open_for_alerts(now):
        return saved
    access=connected_fyers()
    job=st.session_state.get("ccs_mobile_refresh_job")
    if not access or not access.valid() or (job and job.get("future") and not job["future"].done()):
        return saved
    if time.monotonic()-attempts.get(key,-1e9)<120:
        return saved
    attempts[key]=time.monotonic()
    st.session_state["ccs_t0_attempts"]=attempts
    try:
        epoch,day=fetch_strategy_expiries(access,symbol,[expiry])[expiry]
        expiry_at=datetime.combine(date.fromisoformat(day),clock_time(15,30),tzinfo=IST)
        chain=fetch_strategy_chain(access,symbol,expiry,epoch) if need else {}
        quotes=fetch_strategy_quotes(access,symbol,[expiry] if futures else [])
        spot=float(quotes["SPOT"].price)
        stamp=datetime.now(IST)
        years=_t0_years(expiry_at,stamp)
        if not math.isfinite(spot) or spot<=0 or years<=0:
            raise ValueError("No valid unexpired pricing snapshot")
        marks={}
        vols={}
        for strike,kind in need:
            mark=float(chain[(strike,kind)]["ltp"])
            vols[(strike,kind)]=_t0_iv(kind,spot,strike,years,mark)
            marks[(strike,kind)]=mark
        future_mark=float(quotes[expiry].price) if futures else None
        if futures and (not math.isfinite(future_mark) or future_mark<=0):
            raise ValueError("Missing futures quote")
        saved=dict(spot=spot,stamp=stamp,expiry_at=expiry_at,marks=marks,vols=vols,
                   future_mark=future_mark)
        cache[key]=saved
        st.session_state["ccs_t0_snapshots"]=cache
    except (FyersDataError,OSError,ValueError,TypeError,KeyError,OverflowError):
        pass
    return saved


def _t0_assumed_snapshot(expiry,legs,spot,now,vol=.30):
    """Scenario-only fallback, not a quote or mark-to-market observation."""
    try:
        month=datetime.strptime(expiry,"%b-%y").date().replace(day=1)
        next_month=(month.replace(day=28)+timedelta(days=4)).replace(day=1)
        last=next_month-timedelta(days=1)
        # Approximate monthly expiry; exchange holidays can move it.
        day=last-timedelta(days=(last.weekday()-1)%7)
        expiry_at=datetime.combine(day,clock_time(15,30),tzinfo=IST)
        if expiry_at<=now:
            return None
        years=_t0_years(expiry_at,now)
        return dict(spot=spot,stamp=now,expiry_at=expiry_at,
                    vols={(l.strike,l.kind):vol for l in legs if l.kind in ("CE","PE")},
                    future_mark=spot*math.exp(_T0_RATE*years),
                    assumed=True)
    except (ValueError,TypeError,OverflowError):
        return None


def _t0_value(legs,spot,snapshot,when):
    years=_t0_years(snapshot["expiry_at"],when)
    initial=_t0_years(snapshot["expiry_at"],snapshot["stamp"])
    result=0.
    for leg in legs:
        if leg.kind in ("CE","PE"):
            value=_t0_option(leg.kind,spot,leg.strike,years,snapshot["vols"][(leg.strike,leg.kind)])
        elif leg.kind=="Futures":
            # Observed futures basis decays to zero at expiry.
            value=spot*math.exp(math.log(snapshot["future_mark"]/snapshot["spot"])*years/initial)
        else:
            value=spot
        result+=(1 if leg.side=="Buy" else -1)*leg.units*(value-leg.price)
    return result


def _t0_mark(legs,snapshot):
    result=0.
    for leg in legs:
        value=(snapshot["marks"][(leg.strike,leg.kind)] if leg.kind in ("CE","PE")
               else snapshot["future_mark"] if leg.kind=="Futures" else snapshot["spot"])
        result+=(1 if leg.side=="Buy" else -1)*leg.units*(value-leg.price)
    return result


@st.fragment(run_every="60s")
def plot(rows):
    import plotly.graph_objects as go
    symbols=sorted({r["symbol"] for r in rows})
    preferred=st.session_state.get(SELECTED)
    with st.container(key="ccs_payoff_selectors"):
        stock_col,expiry_col=st.columns([1.3,1],gap="small")
        symbol=stock_col.selectbox("Stock position",symbols,index=symbols.index(preferred) if preferred in symbols else 0,key="ccs_position_plot_symbol")
        chosen=[r for r in rows if r["symbol"]==symbol]
        expiries=sorted({r["expiry"] for r in chosen if r["kind"]!="Equity"})
        expiry=expiry_col.selectbox("Expiry",expiries,key="ccs_position_plot_expiry") if expiries else ""
        if not expiries:
            expiry_col.caption("Equity only")
    legs=[Leg(r["kind"],"Buy" if r["qty"]>0 else "Sell",r["expiry"],r["strike"],abs(r["qty"]),r["avg"])
          for r in chosen if r["kind"]=="Equity" or r["expiry"]==expiry]
    if not legs:
        return
    references=[l.strike for l in legs if l.strike>0]+[l.price for l in legs if l.kind in ("Equity","Futures")]
    # Settings remain local until the user requests a refresh.
    with st.expander("Chart settings / refresh",expanded=False):
        retry=st.button("Refresh selected stock price",key="ccs_payoff_refresh_price",use_container_width=True)
        manual=st.number_input("Manual reference price (₹) · 0 = automatic",min_value=0.,value=0.,step=.01,format="%.2f",key=f"ccs_manual_cmp_{symbol}")
        assumed_iv=st.number_input("Fallback annual volatility (%)",min_value=5.,max_value=150.,value=30.,step=5.,format="%.2f",key="ccs_t0_assumed_iv")
        show_equity=st.checkbox("Equity-only line",value=False,key="ccs_payoff_equity_line")
    cmp,cmp_caption=payoff_quote(symbol,force=retry)
    snapshot=_t0_snapshot(symbol,expiry,legs) if expiry else None
    now=datetime.now(IST)
    if snapshot and snapshot["expiry_at"]<=now:
        snapshot=None
    if cmp is None and snapshot:
        cmp=snapshot["spot"]
        cmp_caption="Last CMP · FYERS snapshot · "+snapshot["stamp"].strftime("%d %b %H:%M IST")
    anchor=cmp if cmp is not None else (float(manual) if manual>0 else (max(references) if references else 100.))
    anchor=max(.01,anchor)
    market_snapshot=snapshot
    if not snapshot and expiry:
        snapshot=_t0_assumed_snapshot(expiry,legs,anchor,now,float(assumed_iv)/100.)
    assumed=bool(snapshot and snapshot.get("assumed"))
    summary=payoff_summary(legs)
    roots=summary["breakevens"]
    dark=bool(st.session_state.get("ccs_dark_mode"))
    ink="#ffffff" if dark else "#111827"
    muted="#e2e8f0" if dark else "#374151"
    panel="#1e293b" if dark else "#ffffff"
    grid="#435167" if dark else "#d2d8e0"
    green="#55e6ab" if dark else "#006b40"
    purple="#d2b8ff" if dark else "#5926b8"
    blue="#9ac5ff" if dark else "#174da8"
    red="#ff9ba7" if dark else "#a51d2d"
    money=lambda v: "Unlimited" if math.isinf(v) else f"₹{v:,.2f}"
    cmp_text=money(cmp) if cmp is not None else "Unavailable"
    expiry_cmp=payoff(legs,cmp) if cmp is not None else None
    mtm=_t0_mark(legs,market_snapshot) if market_snapshot else (expiry_cmp if not expiry and cmp is not None else None)
    mtm_stale=not market_session.is_refresh_open() or (market_snapshot is not None and (now-market_snapshot["stamp"]).total_seconds()>180) or (not expiry and not cmp_caption.startswith("CMP "))
    def metric(label,value,color=None):
        size=" ccs-payoff-long" if len(str(value))>13 else ""
        if len(str(value))>19:
            size+=" ccs-payoff-extra-long"
        tone=f' style="color:{color}!important"' if color else ""
        return f'<div class="ccs-payoff-cell"><small>{escape(label)}</small><b class="ccs-payoff-value{size}"{tone}>{escape(str(value))}</b></div>'
    def pnl_color(value):
        return green if value is not None and value>=0 else red if value is not None else ink
    st.markdown('<div class="ccs-payoff-metrics">'+metric("Market price",cmp_text)+metric("Expiry P&L at CMP",money(expiry_cmp) if expiry_cmp is not None else "Unavailable",pnl_color(expiry_cmp))+'</div>',unsafe_allow_html=True)
    st.caption(cmp_caption if cmp is not None else "No verified CMP · chart uses a reference price; no current-price marker.")
    st.markdown('<div class="ccs-payoff-metrics">'+metric("Last marked P&L" if mtm_stale else "Marked P&L",money(mtm) if mtm is not None else "Unavailable",pnl_color(mtm))+metric("Max expiry profit",money(summary["max_profit"]),green)+'</div>',unsafe_allow_html=True)
    if market_snapshot:
        st.caption("FYERS marks · "+market_snapshot["stamp"].strftime("%d %b %H:%M IST")+" · before costs")
    with st.container(key="ccs_payoff_controls"):
        mode_col,zoom_col=st.columns([1.7,1],gap="small")
        mode=mode_col.radio("Payoff view",["Expiry","T+0","Both"],horizontal=True,key="ccs_payoff_mode",label_visibility="collapsed")
        chart_view=zoom_col.selectbox("Chart zoom",["10%","20%","Fit"],index=2,key="ccs_position_payoff_zoom_v5",format_func=lambda v:"Fit" if v=="Fit" else "±"+v,label_visibility="collapsed")
    if chart_view=="Fit":
        bounds=[anchor]+references+[r for r in roots if math.isfinite(r) and r>0]
        lo=max(0.,min(bounds)*.7)
        hi=max(bounds)*1.3
    else:
        fraction=.10 if chart_view=="10%" else .20
        lo=anchor*(1-fraction)
        hi=anchor*(1+fraction)
    points=sorted({lo,hi,anchor,*[r for r in roots if lo<=r<=hi],
                   *[l.strike for l in legs if lo<=l.strike<=hi and l.strike>0],
                   *[lo+(hi-lo)*i/160 for i in range(161)]})
    equity=[l for l in legs if l.kind=="Equity"]
    show_eq=bool(show_equity and equity and len(equity)<len(legs))
    expiry_values=[payoff(legs,x) for x in points]
    fig=go.Figure()
    if mode in ("Expiry","Both"):
        # Zero crossings are included in points, so profit/loss shading is exact.
        for positive,color,fill in ((True,green,"rgba(22,163,108,0.13)"),(False,red,"rgba(220,70,87,0.12)")):
            fig.add_scatter(x=points,y=[max(v,0) if positive else min(v,0) for v in expiry_values],
                            mode="lines",line=dict(width=0),fill="tozeroy",fillcolor=fill,hoverinfo="skip",name="Area")
            fig.add_scatter(x=points,y=[v if (v>=0 if positive else v<=0) else None for v in expiry_values],
                            mode="lines",line=dict(color=color,width=3),name="Expiry")
    has_model=bool(snapshot) or not expiry
    target=now
    today_values=None
    if snapshot:
        today_values=[_t0_value(legs,x,snapshot,now) for x in points]
    elif not expiry:
        today_values=expiry_values
    if today_values is not None and mode in ("T+0","Both"):
        fig.add_scatter(x=points,y=today_values,mode="lines",name="T+0 approx" if assumed else "T+0 estimate",line=dict(color=purple,width=3,dash="dash" if assumed else "solid"))
    elif mode=="T+0":
        st.caption("T+0 unavailable · select Expiry to view the payoff.")
    if show_eq:
        fig.add_scatter(x=points,y=[payoff(equity,x) for x in points],mode="lines",name="Equity only",line=dict(dash="dash",color=muted,width=1.5))
    if snapshot and mode in ("T+0","Both"):
        max_days=max(0,(snapshot["expiry_at"].date()-now.date()).days)
        if max_days:
            with st.expander("Target-date estimate",expanded=False):
                day=st.slider("Days from today",0,max_days,0,key=f"ccs_t0_target_{symbol}_{expiry}_{now.date()}")
            target=min(snapshot["expiry_at"],now+timedelta(days=day))
            if day==max_days:
                target=snapshot["expiry_at"]
            if day:
                fig.add_scatter(x=points,y=[_t0_value(legs,x,snapshot,target) for x in points],mode="lines",name=target.strftime("%d %b"),line=dict(color=blue,width=2,dash="dot"))
                st.caption("Target date: "+target.strftime("%d %b %Y"))
    fig.add_hline(y=0,line_dash="dot",line_color=ink,line_width=1.8)
    for root in roots:
        if lo<=root<=hi:
            fig.add_vline(x=root,line_dash="dot",line_color=muted,line_width=1)
    if cmp is not None:
        fig.add_vline(x=cmp,line_dash="dash",line_width=2,line_color=blue)
        label="CMP" if cmp_caption.startswith("CMP ") else "Last CMP" if cmp_caption.startswith("Last CMP") else "Indicative CMP"
        fig.add_annotation(x=cmp,y=1,xref="x",yref="paper",text=f"<b>{label} ₹{cmp:,.2f}</b>",
                           showarrow=False,yanchor="bottom",font=dict(color=panel,size=10),
                           bgcolor=blue,borderpad=4)
        marker_values=[]
        if mode in ("Expiry","Both"):
            marker_values.append(("Expiry at CMP",expiry_cmp))
        if mode in ("T+0","Both") and has_model:
            marker_values.append(("T+0 at CMP",_t0_value(legs,cmp,snapshot,now) if snapshot else expiry_cmp))
        for name,value in marker_values:
            fig.add_scatter(x=[cmp],y=[value],mode="markers",name=name,
                            marker=dict(color=blue,size=12,line=dict(color=panel,width=2)))
    fig.update_layout(template="none",height=365,autosize=True,dragmode=False,clickmode="event+select",
                      paper_bgcolor=panel,plot_bgcolor=panel,font=dict(color=ink,size=12),
                      margin=dict(l=52,r=12,t=36,b=52,autoexpand=False),
                      xaxis_title="<b>Stock price (₹)</b>",showlegend=False,
                      hovermode="closest",hoverdistance=12,
                      hoverlabel=dict(bgcolor=panel,bordercolor=muted,font=dict(color=ink,size=11)))
    fig.update_xaxes(tickformat=",.2f",hoverformat=",.2f",fixedrange=True,range=[lo,hi],
                     nticks=4,automargin=False,tickfont=dict(color=ink,size=10),
                     title_font=dict(color=ink,size=13),showgrid=False,zeroline=False,
                     showline=True,linecolor=ink,linewidth=2,ticks="outside",tickcolor=ink,tickwidth=2,
                     ticklabeloverflow="hide past div")
    fig.update_yaxes(tickformat=".3s",hoverformat=",.2f",fixedrange=True,
                     ticklabelposition="outside",ticklabeloverflow="hide past div",
                     nticks=5,automargin=False,tickfont=dict(color=ink,size=10),
                     showline=True,linecolor=ink,linewidth=2,tickcolor=ink,tickwidth=2,
                     showgrid=True,gridcolor=grid,gridwidth=1,zeroline=False)
    fig.update_traces(hovertemplate="₹%{x:,.2f}<br>P&L ₹%{y:,.2f}<extra>%{fullData.name}</extra>")
    with st.container(key="ccs_position_payoff_chart"):
        legend=f'<span style="color:{green};font-weight:700">━ Profit</span> <span style="color:{red};font-weight:700">━ Loss</span>' if mode in ("Expiry","Both") else ""
        if cmp is not None:
            legend+=f' <span style="color:{blue};font-weight:700">┆ CMP</span>'
        if has_model and mode in ("T+0","Both"):
            legend+=f' <span style="color:{purple};font-weight:700">{"┄ T+0 approx" if assumed else "━ T+0 today"}</span>'
        if show_eq:
            legend+=f' <span style="color:{muted};font-weight:700">┄ Equity</span>'
        if snapshot and target>now:
            legend+=f' <span style="color:{blue};font-weight:700">┄ Target date</span>'
        st.markdown(f'<div class="ccs-pos-legend">{legend}</div>',unsafe_allow_html=True)
        scenario_key=f"ccs_scenario_{symbol}_{expiry}"
        event=st.plotly_chart(fig,use_container_width=True,theme=None,key=f"ccs_position_payoff_plot_{symbol}_{expiry}_{mode}",
                        on_select="rerun",selection_mode="points",
                        config={"displayModeBar":False,"responsive":True,"scrollZoom":False,
                                "doubleClick":False,"showTips":False,"editable":False})
        selection=event.get("selection",{}).get("points",[]) if event else []
        selected=selection[-1].get("x") if selection else None
        signature=(symbol,expiry,mode,selected)
        if selected is not None and signature!=st.session_state.get("ccs_payoff_last_selection"):
            if isinstance(selected,(int,float)) and math.isfinite(selected) and selected>=0:
                st.session_state[scenario_key]=round(float(selected),2)
        st.session_state["ccs_payoff_last_selection"]=signature
        st.caption("P&L (₹) · tap a curve point to test its price")
        if manual>0 and scenario_key not in st.session_state:
            st.session_state[scenario_key]=float(manual)
        scenario=st.number_input("Scenario stock price (₹)",min_value=0.,value=float(anchor),step=.01,format="%.2f",key=scenario_key)
        t0=(_t0_value(legs,scenario,snapshot,now) if snapshot else payoff(legs,scenario) if not expiry else None)
        expiry_scenario=payoff(legs,scenario)
        st.markdown('<div class="ccs-payoff-metrics">'+metric("T+0 approx" if assumed else "T+0 estimate",money(t0) if t0 is not None else "Unavailable",pnl_color(t0))+metric("Expiry P&L",money(expiry_scenario),pnl_color(expiry_scenario))+'</div>',unsafe_allow_html=True)
        if snapshot and target>now:
            st.caption("Target-date estimate: "+money(_t0_value(legs,scenario,snapshot,target)))
    if market_snapshot:
        stale=(now-market_snapshot["stamp"]).total_seconds()>180 or not market_session.is_refresh_open()
        st.caption(("Cached" if stale else "Retrieved")+" FYERS snapshot spot ₹"+f'{snapshot["spot"]:,.2f}'+" · LTPs, not guaranteed executable prices.")
        st.caption("T+0 uses per-strike implied volatility from FYERS LTPs; assumes fixed IV, 6.50% annual rate, zero dividends and observed futures basis decay. Estimates exclude costs.")
    elif assumed:
        st.caption("Approximation only: assumed IV and expiry, 6.50% rate, zero dividends. Actual option quotes unavailable; this is not observed current profit.")
    elif expiry:
        st.info("T+0 cannot be estimated for an expired or unrecognised expiry month. Check the recorded contract.")
    elif cmp is not None:
        st.caption("Equity-only T+0 equals expiry P&L at each scenario price.")
    breakevens=[]
    for i,root in enumerate(roots):
        distance=f" · {(root/cmp-1)*100:+.2f}%" if cmp else ""
        breakevens.append(metric(f"Breakeven {i+1}"+distance,money(root)))
    if not breakevens:
        breakevens.append(metric("Breakeven","None"))
    breakevens.append(metric("Max expiry loss",money(summary["max_loss"]),red))
    st.markdown('<div class="ccs-payoff-metrics">'+"".join(breakevens)+'</div>',unsafe_allow_html=True)
    st.caption("Selected expiry plus equity only; excludes other expiries, realised P&L, charges and settlement.")
    short=sum(l.units for l in legs if l.kind=="CE" and l.side=="Sell")
    shares=sum(l.units if l.side=="Buy" else -l.units for l in equity)
    if short>max(0,shares):
        st.warning(f"{short-max(0,shares):,} short call units are not covered by equity in this expiry scenario.")
    plans=ledger.plans()
    policies=ledger.policies()
    p,policy=plans.get(symbol),policies.get(symbol)
    if p and policy:
        total=int(p["max_batches"])
        schedule=ledger.batch_schedule(p,policy,shares)
        done=int(policy["opening_done"]+sum(item["remaining"]==0 for item in schedule))
        bars="".join('<span class="ccs-pos-batch-done"></span>' if i<done else '<span></span>' for i in range(min(total,50)))
        st.markdown(f'<div class="ccs-pos-hero"><div class="ccs-pos-kicker">Batch progress · {done}/{total}</div><div class="ccs-pos-batches">{bars}</div><div class="ccs-pos-kicker">{max(0,total-done)} remaining · Alerts {"on" if p["enabled"] else "off"}</div></div>',unsafe_allow_html=True)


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


def trade_style():
    dark=bool(st.session_state.get("ccs_dark_mode"))
    palette=("#101722","#1e293b","#ffffff","#e2e8f0","#526176","#55e6ab") if dark else ("#f1f3f5","#ffffff","#111827","#374151","#cbd5e1","#006b40")
    bg,panel,ink,secondary,border,accent=palette
    st.markdown(f"""<style>.st-key-ccs_positions_workspace{{--pos-bg:{bg};--pos-panel:{panel};--pos-ink:{ink};--pos-secondary:{secondary};--pos-border:{border};--pos-accent:{accent};--text:{ink};--muted:{secondary};--surface:{panel};--surface2:{panel};--border:{border};--accent:{accent};--tint:{bg};color:{ink}!important;}}</style>""",unsafe_allow_html=True)
    st.markdown("""<style>
.st-key-ccs_positions_workspace :is(p,small,label,strong,h1,h2,h3,h4,h5,h6){color:var(--pos-ink)!important;opacity:1!important;text-shadow:none!important;-webkit-text-fill-color:currentColor!important}
.st-key-ccs_positions_workspace [data-testid="stBaseButton-primary"]{background:var(--pos-accent)!important;color:var(--pos-bg)!important}
.st-key-ccs_positions_workspace [data-testid="stBaseButton-primary"] :is(p,span){color:var(--pos-bg)!important;-webkit-text-fill-color:currentColor!important}
.st-key-ccs_positions_workspace .ccs-pos-legend span{opacity:1!important;-webkit-text-fill-color:currentColor!important}
.st-key-ccs_positions_workspace [role="radiogroup"] label{background:var(--pos-panel)!important;border-color:var(--pos-border)!important}
.st-key-ccs_positions_workspace [role="radiogroup"] label:has(input:checked){border-color:var(--pos-accent)!important;box-shadow:inset 0 0 0 1px var(--pos-accent)}
.st-key-ccs_positions_workspace [data-baseweb="select"] :is(span,div){color:var(--pos-ink)!important}
.st-key-ccs_positions_workspace :is([data-testid="stCaptionContainer"] p,.ccs-trade-head small,.ccs-trade-tile small,.ccs-trade-contract small,.ccs-trade-footer){color:var(--pos-secondary)!important;opacity:1!important}
.st-key-ccs_positions_workspace [data-baseweb="select"]{color:var(--pos-ink)!important}
.st-key-ccs_positions_workspace :is(input,textarea,[data-baseweb="select"]>div){color:var(--pos-ink)!important;background:var(--pos-panel)!important;-webkit-text-fill-color:var(--pos-ink)!important}
.st-key-ccs_positions_workspace button:not([data-testid="stBaseButton-primary"]){color:var(--pos-ink)!important}
.st-key-ccs_positions_workspace button:not([data-testid="stBaseButton-primary"]) p{color:var(--pos-ink)!important}
.ccs-pos-hero{background:var(--pos-panel);border:1px solid var(--pos-border);border-radius:16px;padding:15px;margin:4px 0;color:var(--pos-ink)!important}
.ccs-pos-kicker{font-size:12px;font-weight:600;color:var(--pos-secondary)!important;line-height:1.5}
.ccs-pos-price{font-size:32px;font-weight:750;letter-spacing:-1px;color:var(--pos-ink)!important;margin:5px 0}
.ccs-pos-legend{display:flex;justify-content:center;align-items:center;gap:12px;flex-wrap:wrap;font-size:12px;padding:8px 0}
.ccs-pos-batches{display:flex;gap:5px;margin:12px 0}.ccs-pos-batches span{flex:1;height:7px;border-radius:6px;background:var(--pos-border)}.ccs-pos-batches .ccs-pos-batch-done{background:var(--pos-accent)}
.ccs-trade-head{padding:14px 15px;border:1px solid var(--border);border-radius:16px;background:var(--surface);margin:2px 0 8px}
.ccs-trade-head h3{font-size:21px!important;line-height:1.2;margin:2px 0 5px!important;color:var(--text)!important}
.ccs-trade-head small,.ccs-trade-sub{font-size:12px;color:var(--muted);line-height:1.4}
.ccs-trade-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;margin:8px 0}
.ccs-trade-tile{min-width:0;padding:10px 11px;border:1px solid var(--border);border-radius:12px;background:var(--surface2)}
.ccs-trade-tile small{display:block;font-size:11px;color:var(--muted);line-height:1.3}
.ccs-trade-tile strong{display:block;margin-top:3px;font-size:clamp(15px,4vw,20px);line-height:1.3;color:var(--text);font-weight:680;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
.ccs-trade-contract{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:8px;align-items:center;padding:10px 0;border-top:1px solid var(--border);color:var(--text)}
.ccs-trade-contract b{font-size:15px;overflow-wrap:anywhere}.ccs-trade-contract small{display:block;font-size:11px;color:var(--muted)}
.ccs-trade-contract strong{font-size:14px;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
.ccs-trade-progress{height:5px;background:var(--border);border-radius:5px;overflow:hidden;margin:8px 0 4px}
.ccs-trade-progress span{display:block;height:100%;background:var(--accent);border-radius:5px}
.ccs-trade-footer{display:flex;justify-content:space-between;gap:8px;align-items:center;border-top:1px solid var(--border);padding:12px 2px 6px;margin-top:16px;color:var(--muted);font-size:11px;letter-spacing:.15px}
.st-key-ccs_position_view [role="radiogroup"],.st-key-ccs_positions_section [role="radiogroup"],.st-key-ccs_call_action [role="radiogroup"],.st-key-ccs_edit_mode [role="radiogroup"]{display:grid!important;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px!important}
.st-key-ccs_positions_section [role="radiogroup"]{grid-template-columns:repeat(2,minmax(0,1fr))}
:is(.st-key-ccs_position_view,.st-key-ccs_positions_section,.st-key-ccs_call_action,.st-key-ccs_edit_mode) [role="radiogroup"]>label{min-width:0;min-height:40px;border:1px solid var(--border);border-radius:10px;padding:7px 5px!important;background:var(--surface2);justify-content:center;margin:0!important}
:is(.st-key-ccs_position_view,.st-key-ccs_positions_section,.st-key-ccs_call_action,.st-key-ccs_edit_mode) [role="radiogroup"]>label:has(input:checked){border-color:var(--accent);background:var(--tint)}
:is(.st-key-ccs_position_view,.st-key-ccs_positions_section,.st-key-ccs_call_action,.st-key-ccs_edit_mode) [role="radiogroup"]>label p{font-size:12px!important;line-height:1.3;overflow-wrap:anywhere}
[class*="st-key-ccs_trade_actions_"] [data-testid="stHorizontalBlock"]{display:grid!important;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px!important}
[class*="st-key-ccs_trade_actions_"] [data-testid="stColumn"]{width:100%!important;min-width:0!important}
[class*="st-key-ccs_trade_actions_"] button{min-height:40px!important;padding:5px 3px!important}
[class*="st-key-ccs_trade_actions_"] button p{font-size:12px!important;white-space:normal!important}
@media(max-width:760px){
.stApp .block-container:has(.st-key-ccs_position_payoff_chart){box-sizing:border-box!important;width:100%!important;max-width:100%!important;padding-inline:8px!important;margin-inline:auto!important;min-width:0!important}
.stApp .st-key-ccs_position_payoff_chart{box-sizing:border-box!important;width:100%!important;max-width:100%!important;margin-inline:auto!important;min-width:0!important;align-self:center!important}
.stApp .st-key-ccs_position_payoff_chart [data-testid="stPlotlyChart"]{box-sizing:border-box!important;width:100%!important;max-width:100%!important;min-width:0!important;margin-inline:auto!important}
.stApp .st-key-ccs_position_payoff_chart [data-testid="stVerticalBlock"]{min-width:0!important;max-width:100%!important}
}
/* Graph-first layout: same-width cells, short labels and compact typography. */
.ccs-payoff-metrics{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px;margin:3px 0}
.ccs-payoff-cell{min-width:0;background:var(--pos-panel);border:1px solid var(--pos-border);border-radius:12px;padding:9px}
.ccs-payoff-cell small{display:block;font-size:clamp(9px,2.7vw,12px);font-weight:600;line-height:1.25;color:var(--pos-secondary)!important;min-height:1.25em;overflow-wrap:normal}
.ccs-payoff-value{display:block;white-space:nowrap;font-size:clamp(12px,4vw,20px);font-variant-numeric:tabular-nums;letter-spacing:-.035em;line-height:1.25;margin-top:4px;font-weight:750;color:var(--pos-ink)}
.ccs-payoff-value.ccs-payoff-long{font-size:clamp(10px,3vw,16px)}
.ccs-payoff-value.ccs-payoff-extra-long{font-size:clamp(8px,2.4vw,13px);letter-spacing:-.045em}
.ccs-payoff-cell small{min-height:2.5em;display:flex;align-items:center}
@media(min-width:400px){.ccs-payoff-cell small{min-height:1.25em}}
@media(max-width:360px){.ccs-payoff-cell{padding:7px 6px}.ccs-payoff-value{font-size:clamp(11px,3.8vw,15px)}.ccs-payoff-value.ccs-payoff-long{font-size:10px}.ccs-payoff-value.ccs-payoff-extra-long{font-size:8px}}
.st-key-ccs_payoff_selectors [data-testid="stHorizontalBlock"],.st-key-ccs_payoff_controls [data-testid="stHorizontalBlock"]{display:grid!important;grid-template-columns:minmax(0,1.3fr) minmax(0,1fr);gap:6px!important}
.st-key-ccs_payoff_controls [data-testid="stHorizontalBlock"]{grid-template-columns:minmax(0,1.8fr) minmax(0,1fr)}
:is(.st-key-ccs_payoff_selectors,.st-key-ccs_payoff_controls) [data-testid="stColumn"]{width:100%!important;min-width:0!important}
.st-key-ccs_payoff_controls [role="radiogroup"]{display:flex!important;flex-wrap:nowrap!important;gap:3px!important}
.st-key-ccs_payoff_controls [role="radiogroup"] label{min-width:0!important;padding:4px 2px!important;margin:0!important;flex:1;justify-content:center}
.st-key-ccs_payoff_controls [role="radiogroup"] label p{font-size:clamp(9px,2.6vw,12px)!important;white-space:nowrap!important}
.st-key-ccs_position_view [role="radiogroup"]>label p{font-size:clamp(10px,2.8vw,12px)!important;white-space:nowrap!important;overflow-wrap:normal!important}
@media(max-width:640px){.ccs-trade-head{padding:12px}.ccs-trade-grid{gap:6px}.ccs-trade-tile{padding:9px}.ccs-trade-contract{grid-template-columns:minmax(0,1fr) minmax(0,.65fr)}}
</style>""",unsafe_allow_html=True)


def trade_head(title,subtitle):
    st.markdown(f'<div class="ccs-trade-head"><h3>{escape(title)}</h3><small>{escape(subtitle)}</small></div>',unsafe_allow_html=True)


def trade_tiles(items):
    cells="".join(f'<div class="ccs-trade-tile"><small>{escape(str(label))}</small><strong>{escape(str(value))}</strong></div>' for label,value in items)
    st.markdown(f'<div class="ccs-trade-grid">{cells}</div>',unsafe_allow_html=True)


def trade_contract(title,detail,value):
    st.markdown(f'<div class="ccs-trade-contract"><div><b>{escape(title)}</b><small>{escape(detail)}</small></div><strong>{escape(value)}</strong></div>',unsafe_allow_html=True)


def page_footer(code):
    st.markdown(f'<div class="ccs-trade-footer"><span>CCS Terminal</span><span>PAGE {escape(code)}</span></div>',unsafe_allow_html=True)


def _choose_stock(rows,key):
    symbols=sorted({r["symbol"] for r in rows})
    preferred=st.session_state.get(SELECTED)
    return st.selectbox("Stock",symbols,index=symbols.index(preferred) if preferred in symbols else 0,key=key)


def _go(view,symbol=None):
    st.session_state[VIEW]=view
    if view=="Add / edit":
        st.session_state["ccs_edit_mode"]="Edit trade" if symbol is not None else "Add trade"
        st.session_state.pop("manual_symbol",None)
    if symbol is not None:
        st.session_state[SELECTED]=symbol
        for key in ("ccs_call_symbol","ccs_history_symbol","ccs_position_plot_symbol"):
            st.session_state.pop(key,None)


def overview(rows):
    symbols=sorted({r["symbol"] for r in rows})
    trade_head("Current positions","Confirmed holdings · local ledger")
    equity_cost=sum(r["qty"]*r["avg"] for r in rows if r["kind"]=="Equity" and r["qty"]>0)
    ce_credit=sum(-r["qty"]*r["avg"] for r in rows if r["kind"]=="CE" and r["qty"]<0)
    trade_tiles([("Stocks",len(symbols)),("Open short CE legs",sum(r["kind"]=="CE" and r["qty"]<0 for r in rows)),("Equity cost",f"₹{equity_cost:,.2f}"),("Open CE premium",f"₹{ce_credit:,.2f}")])
    st.button("＋ Add position / equity batch",key="pos_add_top",on_click=_go,args=("Add / edit",),type="primary",use_container_width=True)
    if not rows:
        st.caption("No confirmed open positions. Add an existing holding to get started.")
    query=st.text_input("Find position",placeholder="Search stock symbol",key="ccs_position_search").strip().upper() if len(symbols)>1 else ""
    plans=ledger.plans()
    policies=ledger.policies()
    for symbol in symbols:
        if query and query not in symbol:
            continue
        chosen=[r for r in rows if r["symbol"]==symbol]
        eq=next((r for r in chosen if r["kind"]=="Equity"),None)
        calls=[r for r in chosen if r["kind"]=="CE" and r["qty"]<0]
        qty=eq["qty"] if eq else 0
        short=sum(-r["qty"] for r in calls)
        premium=sum(-r["qty"]*r["avg"] for r in calls)
        with st.container(border=True):
            st.subheader(symbol)
            trade_tiles([("Shares held",f"{qty:,}"),("Average price",f"₹{eq['avg']:,.2f}" if eq else "—"),("Equity cost",f"₹{qty*eq['avg']:,.2f}" if eq else "—"),("CE premium",f"₹{premium:,.2f}")])
            for r in calls:
                trade_contract(f"{r['strike']:,.2f} CE",f"{r['expiry']} · {-r['qty']:,} units",f"₹{r['avg']:,.2f}")
            if calls:
                st.caption(f"Open CE entry premium ₹{premium:,.2f} · {min(max(qty,0),short):,} covered / {max(0,short-max(qty,0)):,} uncovered units (all open expiries)")
                if qty>0 and qty==short and len({r["expiry"] for r in calls})==1:
                    st.caption(f"Equity cost less open CE entry premium per share: ₹{eq['avg']-premium/qty:,.2f}")
                if short>max(qty,0):
                    st.warning("Partial or uncovered calls: upside loss may be unlimited.")
            else:
                st.caption("No open sold CE")
            p=plans.get(symbol)
            policy=policies.get(symbol)
            if p and policy:
                schedule=ledger.batch_schedule(p,policy,qty)
                done=policy["opening_done"]+sum(item["remaining"]==0 for item in schedule)
                percent=min(100,max(0,100*done/p["max_batches"]))
                st.markdown(f'<div class="ccs-trade-progress"><span style="width:{percent:.2f}%"></span></div>',unsafe_allow_html=True)
                st.caption(f"Batches {done}/{p['max_batches']} · {p['max_batches']-done} remaining · Alerts {'on' if p['enabled'] else 'off'}")
            with st.container(key="ccs_trade_actions_"+symbol.replace(".","_").replace("&","_")):
                a,b,c=st.columns(3)
                a.button("Edit",key="pos_edit_"+symbol,on_click=_go,args=("Add / edit",symbol),use_container_width=True)
                b.button("Sold CE",key="pos_call_"+symbol,on_click=_go,args=("Sold CE",symbol),use_container_width=True)
                c.button("Payoff",key="pos_payoff_"+symbol,on_click=_go,args=("Payoff",symbol),use_container_width=True,type="primary")


def edit_entries():
    preferred=st.session_state.get(SELECTED,"")
    trade_head("Position editor","Add confirmed trades or correct recorded entries. No broker orders.")
    history=ledger.fills()
    modes=["Add trade"]+(["Edit trade","Remove entry"] if history else [])
    if st.session_state.get("ccs_edit_mode") not in modes:
        st.session_state["ccs_edit_mode"]="Add trade"
    mode=st.radio("Action",modes,horizontal=True,key="ccs_edit_mode",label_visibility="collapsed")
    if mode=="Add trade":
        _add_trade(preferred)
        return
    st.subheader("Select recorded execution")
    _edit_trade(history,preferred,mode)


def _editor_kind(key,draft=None):
    draft=draft or {}
    kinds=["Equity","CE","PE","Futures"]
    return st.selectbox("Instrument",kinds,index=kinds.index(draft.get("kind","Equity")),key=key+"_instrument")


def _editor_fields(key,kind,draft=None):
    draft=draft or {}
    symbol=st.text_input("NSE stock symbol",value=draft.get("symbol",""),key=key+"_symbol").strip().upper()
    side=st.radio("Execution side",["Buy","Sell"],index=int(draft.get("side")=="Sell"),horizontal=True,key=key+"_side")
    expiry=""
    strike=0.
    if kind!="Equity":
        expiry=st.text_input("Expiry month (e.g. DEC-26)",value=draft.get("expiry",""),key=key+"_expiry").strip().upper()
    if kind in ("CE","PE"):
        strike=st.number_input("Strike (₹)",min_value=.01,value=float(draft["strike"]) if draft.get("strike",0)>0 else None,step=.05,format="%.2f",key=key+"_strike")
    qty=st.number_input("Executed shares / units",min_value=1,value=int(draft["qty"]) if draft.get("qty") else None,step=1,key=key+"_qty")
    price=st.number_input("Execution price per unit (₹)",min_value=.01,value=float(draft["price"]) if draft.get("price") else None,step=.05,format="%.2f",key=key+"_price")
    return symbol,kind,expiry,strike,side,qty,price


def _editor_complete(values):
    return values[3] is not None and values[5] is not None and values[6] is not None


def _add_trade(preferred):
    kind=_editor_kind("manual")
    with st.form("ccs_manual_fill_"+kind,clear_on_submit=True):
        values=_editor_fields("manual",kind,{"symbol":preferred})
        confirmed=st.checkbox("Actual executed trade, not a planned order")
        if st.form_submit_button("Save confirmed position",use_container_width=True,type="primary"):
            if not confirmed or not _editor_complete(values):
                st.warning("Enter all required details and confirm the actual execution.")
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


def _edit_trade(history,preferred,mode):
    st.caption("Choose the original entry; changes are applied to the local ledger only.")
    st.caption("Corrections are audited; removal is not a sale. Imported trade IDs stay reserved. Corrections pause affected alerts until reviewed.")
    syms=sorted({r["symbol"] for r in history})
    symbol=st.selectbox("Transaction history stock",syms,index=syms.index(preferred) if preferred in syms else 0,key="ccs_history_symbol")
    entries={r["id"]:r for r in history if r["symbol"]==symbol}
    fill_id=st.selectbox("Execution",list(entries),format_func=lambda i: f"#{i} · {entries[i]['side']} {entries[i]['kind']} · {entries[i]['qty']:,} @ ₹{entries[i]['price']:,.2f} · {entries[i]['expiry']} · {entries[i]['strike']:,.2f}")
    row=entries[fill_id]
    trade_contract(f"{row['side']} {row['kind']}",f"Execution #{fill_id} · {row['source']}",f"₹{row['price']:,.2f}")
    if mode=="Edit trade":
        key="edit_"+str(fill_id)
        kind=_editor_kind(key,row)
        with st.form("ccs_edit_"+str(fill_id)+"_"+kind):
            values=_editor_fields(key,kind,row)
            confirmed=st.checkbox("Confirm this correction to the recorded execution")
            if st.form_submit_button("Save correction",use_container_width=True,type="primary"):
                if not confirmed or not _editor_complete(values):
                    st.warning("Complete the execution details and confirm the correction.")
                else:
                    try:
                        ledger.correct_fill(fill_id,row,values)
                        st.rerun()
                    except (ValueError,sqlite3.Error,OSError) as exc:
                        st.error(str(exc))
    else:
        with st.form("ccs_void_"+str(fill_id)):
            confirmed=st.checkbox("This entry is incorrect; remove it from the position calculation")
            if st.form_submit_button("Remove incorrect entry",use_container_width=True):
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
    trade_head("Sold calls",symbol+" · Confirm actual CE executions")
    short=sum(-r["qty"] for r in calls)
    trade_tiles([("Equity shares",f"{shares:,}"),("Short CE units",f"{short:,}"),("Covered units",f"{min(max(shares,0),short):,}"),("Uncovered units",f"{max(0,short-max(shares,0)):,}")])
    for r in calls:
        trade_contract(f"{r['strike']:,.2f} CE",f"{r['expiry']} · {-r['qty']:,} units",f"₹{r['avg']:,.2f}")
    if short>max(shares,0):
        st.warning("Short call exposure exceeds confirmed shares.")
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
    actions=["Add sold CE"]+(["Buy back CE","Roll over CE"] if calls else [])
    if st.session_state.get("ccs_call_action") not in actions:
        st.session_state["ccs_call_action"]="Add sold CE"
    action=st.radio("Call management",actions,horizontal=True,key="ccs_call_action",label_visibility="collapsed")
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
        if st.form_submit_button("Save confirmed CE execution",use_container_width=True,type="primary"):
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
    with st.container(key="ccs_positions_workspace"):
        _render_workspace()


def _render_workspace():
    if st.session_state.get(SETUP):
        setup_form(st.session_state[SETUP])
        page_footer("04.2")
        return
    rows=[r for r in ledger.positions() if r["qty"]]
    views=["Payoff","Overview","Add / edit","Sold CE","Alerts","Gmail"]
    if st.session_state.get(VIEW) not in views:
        st.session_state[VIEW]="Payoff"
    if st.session_state[VIEW]!="Payoff":
        trade_head("Current positions","Confirmed positions · Read-only quotes")
    view=st.radio("Positions section",views,horizontal=True,key=VIEW,label_visibility="collapsed",format_func=lambda v: {"Alerts":"Batches","Add / edit":"+ Add / edit"}.get(v,v))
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
    page_footer({"Overview":"04.1","Add / edit":"04.2","Sold CE":"04.3","Payoff":"04.4","Alerts":"04.5","Gmail":"04.6"}[view])
