"""Local confirmed-position ledger and advisory price ladders. No order APIs."""
import sqlite3
import json
import math
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from .workspace_store import location as workspace_location
from .stock_strategy import Leg

SYMBOL=re.compile(r"[A-Z0-9][A-Z0-9&._-]{0,39}")
MONTH=re.compile(r"(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)-[0-9]{2}")


def location():
    return workspace_location().with_name("positions.sqlite3")


@contextmanager
def db(path=None):
    path=Path(path or location())
    path.parent.mkdir(parents=True,exist_ok=True)
    con=sqlite3.connect(path,timeout=10)
    con.row_factory=sqlite3.Row
    try:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS fills(id INTEGER PRIMARY KEY, symbol TEXT NOT NULL,
          kind TEXT NOT NULL, expiry TEXT NOT NULL, strike REAL NOT NULL, side TEXT NOT NULL,
          qty INTEGER NOT NULL, price REAL NOT NULL, source TEXT NOT NULL,
          reference TEXT UNIQUE, message TEXT, created TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS fill_corrections(id INTEGER PRIMARY KEY, fill_id INTEGER NOT NULL,
          action TEXT NOT NULL, before_json TEXT NOT NULL, after_json TEXT, created TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS voided_fills(fill_id INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS reviewed(message TEXT PRIMARY KEY, status TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS plans(symbol TEXT PRIMARY KEY, anchor REAL NOT NULL,
          batch INTEGER NOT NULL, max_batches INTEGER NOT NULL, step REAL NOT NULL,
          enabled INTEGER NOT NULL, revision INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS alerts(id INTEGER PRIMARY KEY, symbol TEXT NOT NULL,
          revision INTEGER NOT NULL, direction TEXT NOT NULL, stage INTEGER NOT NULL,
          trigger REAL NOT NULL, spot REAL NOT NULL, qty INTEGER NOT NULL,
          before_qty INTEGER NOT NULL, created TEXT NOT NULL, reviewed INTEGER NOT NULL DEFAULT 0,
          UNIQUE(symbol,revision,direction,stage));
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS batch_policy(symbol TEXT PRIMARY KEY,
          opening_qty INTEGER NOT NULL, opening_done INTEGER NOT NULL, target_qty INTEGER NOT NULL,
          strike REAL NOT NULL, mode TEXT NOT NULL, buy_alert INTEGER NOT NULL, reduce_alert INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS alert_delivery(alert_id INTEGER PRIMARY KEY,
          state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0,
          warning INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS monitor_status(id INTEGER PRIMARY KEY CHECK(id=1),
          state TEXT NOT NULL, stamp TEXT NOT NULL, detail TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS monitor_control(id INTEGER PRIMARY KEY CHECK(id=1),
          generation INTEGER NOT NULL, enabled INTEGER NOT NULL);
        """)
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def valid_fill(symbol,kind,expiry,strike,side,qty,price):
    symbol=symbol.strip().upper()
    if not SYMBOL.fullmatch(symbol) or type(qty) is not int or not 0<qty<=100000000:
        raise ValueError("Enter a valid stock symbol and positive quantity.")
    if kind=="Equity":
        expiry,strike="",0.
    elif not MONTH.fullmatch(expiry):
        raise ValueError("Use a valid expiry month, e.g. DEC-26.")
    elif kind=="Futures":
        strike=0.
    if not math.isfinite(price) or price<=0 or price>1e9:
        raise ValueError("Enter a positive execution price.")
    leg=Leg(kind,side,expiry,float(strike),qty,float(price))
    return symbol,leg


def _fold(rows):
    positions={}
    for r in rows:
        key=(r["symbol"],r["kind"],r["expiry"],r["strike"])
        qty,avg,real=positions.get(key,(0,0.,0.))
        delta=r["qty"] if r["side"]=="Buy" else -r["qty"]
        price=r["price"]
        if qty==0 or qty*delta>0:
            avg=(abs(qty)*avg+abs(delta)*price)/(abs(qty)+abs(delta))
        else:
            closed=min(abs(qty),abs(delta))
            real+=closed*(price-avg)*(1 if qty>0 else -1)
            if abs(delta)>abs(qty):
                avg=price
            elif abs(delta)==abs(qty):
                avg=0.
        positions[key]=(qty+delta,avg,real)
    return [dict(symbol=k[0],kind=k[1],expiry=k[2],strike=k[3],qty=v[0],avg=v[1],realized=v[2])
            for k,v in positions.items()]


def _positions(con):
    return _fold(con.execute("SELECT * FROM fills WHERE id NOT IN (SELECT fill_id FROM voided_fills) ORDER BY id"))


def positions(path=None):
    with db(path) as con:
        return _positions(con)


def _insert(con,symbol,leg,source,reference,message):
    con.execute("INSERT INTO fills(symbol,kind,expiry,strike,side,qty,price,source,reference,message,created) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (symbol,leg.kind,leg.expiry,leg.strike,leg.side,leg.units,leg.price,source,reference,message,stamp()))


def add_fill(symbol,kind,expiry,strike,side,qty,price,*,path=None):
    symbol,leg=valid_fill(symbol,kind,expiry,strike,side,qty,price)
    with db(path) as con:
        con.execute("BEGIN IMMEDIATE")
        _insert(con,symbol,leg,"Manual",None,None)


def merge_email(account,message,reference,symbol,kind,expiry,strike,side,qty,price,*,path=None):
    """One manually confirmed execution per message; reject duplicate execution references."""
    if not account or not message or not re.fullmatch(r"[A-Za-z0-9._:/-]{4,100}",reference):
        raise ValueError("Enter the verified broker execution reference (trade ID, not order ID).")
    symbol,leg=valid_fill(symbol,kind,expiry,strike,side,qty,price)
    with db(path) as con:
        con.execute("BEGIN IMMEDIATE")
        bound=con.execute("SELECT value FROM settings WHERE key='gmail_account'").fetchone()
        if bound and bound[0]!=account:
            raise ValueError("This position ledger is bound to another Gmail account.")
        con.execute("INSERT OR IGNORE INTO settings VALUES('gmail_account',?)",(account,))
        key=account+":"+message
        if con.execute("SELECT 1 FROM reviewed WHERE message=?",(key,)).fetchone():
            raise ValueError("This notification has already been reviewed.")
        try:
            _insert(con,symbol,leg,"Gmail confirmed",reference.upper(),key)
            con.execute("INSERT INTO reviewed VALUES(?,?)",(key,"merged"))
        except sqlite3.IntegrityError:
            raise ValueError("This execution reference already exists.") from None


def reviewed(account,path=None):
    with db(path) as con:
        return {r["message"] for r in con.execute("SELECT message FROM reviewed") if r["message"].startswith(account+":")}


def dismiss(account,message,path=None):
    with db(path) as con:
        con.execute("INSERT OR IGNORE INTO reviewed VALUES(?,?)",(account+":"+message,"ignored"))


def save_plan(symbol,anchor,batch,max_batches,step,enabled,path=None):
    if not SYMBOL.fullmatch(symbol) or not math.isfinite(anchor) or anchor<=0 or type(batch) is not int or batch<=0 or not 2<=max_batches<=20 or not math.isfinite(step) or not 0.1<=step<=5 or step*(max_batches-1)>=100:
        raise ValueError("Invalid batch alert settings.")
    with db(path) as con:
        con.execute("BEGIN IMMEDIATE")
        if con.execute("SELECT 1 FROM settings WHERE key=?",("review_plan:"+symbol,)).fetchone():
            raise ValueError("Review and save the full batch plan before enabling alerts.")
        if con.execute("SELECT 1 FROM batch_policy WHERE symbol=?",(symbol,)).fetchone():
            raise ValueError("This stock uses a configured batch ladder. Change its directional alerts in Current Positions.")
        old=con.execute("SELECT * FROM plans WHERE symbol=?",(symbol,)).fetchone()
        vals=(anchor,batch,max_batches,step)
        revision=1 if old is None else old["revision"]+int(vals!=tuple(old[k] for k in ("anchor","batch","max_batches","step")))
        con.execute("INSERT OR REPLACE INTO plans VALUES(?,?,?,?,?,?,?)",(symbol,*vals,int(enabled),revision))


def plans(path=None):
    with db(path) as con:
        return {r["symbol"]:dict(r) for r in con.execute("SELECT * FROM plans")}


def equity_qty(rows,symbol):
    return sum(r["qty"] for r in rows if r["symbol"]==symbol and r["kind"]=="Equity")


def coverage_warning(rows,symbol,qty_after):
    short=sum(-r["qty"] for r in rows if r["symbol"]==symbol and r["kind"]=="CE" and r["qty"]<0)
    return short>max(0,qty_after)


def evaluate(prices,path=None,*,monitor_generation=None):
    """One next add or reduction per symbol. Advance only after confirmed quantity changes."""
    output=[]
    with db(path) as con:
        con.execute("BEGIN IMMEDIATE")
        if monitor_generation is not None:
            control=con.execute("SELECT generation,enabled FROM monitor_control WHERE id=1").fetchone()
            if not control or tuple(control)!=(monitor_generation,1):
                return []
        rows=_positions(con)
        for p in con.execute("SELECT * FROM plans WHERE enabled=1").fetchall():
            sym=p["symbol"]
            spot=prices.get(sym)
            if spot is None or not math.isfinite(spot) or spot<=0:
                continue
            qty=equity_qty(rows,sym)
            batch=p["batch"]
            if qty<=0:
                continue
            # Fixed first-batch anchor. Do not re-anchor to the running average.
            direction="add" if spot>=p["anchor"] else "reduce"
            policy=con.execute("SELECT * FROM batch_policy WHERE symbol=?",(sym,)).fetchone()
            if policy and not policy["buy_alert" if direction=="add" else "reduce_alert"]:
                continue
            history=con.execute("SELECT * FROM alerts WHERE symbol=? AND revision=? AND direction=? ORDER BY stage DESC",
                                (sym,p["revision"],direction)).fetchall()
            previous=history[0] if history else None
            if previous and (qty<previous["before_qty"]+previous["qty"] if direction=="add"
                             else qty>previous["before_qty"]-previous["qty"]):
                continue
            if direction=="add":
                if policy:
                    if policy["strike"]>0:
                        matching=sum(-r["qty"] for r in rows if r["symbol"]==sym and r["kind"]=="CE"
                                     and r["qty"]<0 and r["strike"]==policy["strike"])
                        if matching!=policy["target_qty"]:
                            continue  # Sold-call coverage changed; no stale planned additions.
                    schedule=batch_schedule(dict(p),dict(policy),qty)
                    pending=[item for item in schedule if item["remaining"]>0]
                    if not pending:
                        continue
                    item=pending[0]
                    stage=item["batch"]-1
                    trigger=item["trigger"]
                    amount=item["remaining"]
                    if trigger is None or (previous and stage<=previous["stage"]):
                        continue
                    if policy["strike"]>0 and spot>=policy["strike"]:
                        continue
                else:
                    stage=max(1,qty//batch, (previous["stage"]+1 if previous else 1))
                    if stage>=p["max_batches"] or qty+batch>p["max_batches"]*batch:
                        continue
                    trigger=p["anchor"]*(1+stage*p["step"]/100)
                    amount=batch
                if spot+1e-9<trigger:
                    continue
            else:
                stage=previous["stage"]+1 if previous else 1
                if stage>p["max_batches"] or p["anchor"]*(1-stage*p["step"]/100)<=0:
                    continue
                trigger=p["anchor"]*(1-stage*p["step"]/100)
                if spot-1e-9>trigger:
                    continue
                amount=min(batch,qty)
            cur=con.execute("INSERT OR IGNORE INTO alerts(symbol,revision,direction,stage,trigger,spot,qty,before_qty,created) VALUES(?,?,?,?,?,?,?,?,?)",
                        (sym,p["revision"],direction,stage,trigger,spot,amount,qty,stamp()))
            if cur.rowcount:
                alert=dict(con.execute("SELECT * FROM alerts WHERE id=?",(cur.lastrowid,)).fetchone())
                alert["coverage_warning"]=coverage_warning(rows,sym,qty-amount) if direction=="reduce" else False
                enabled=con.execute("SELECT value FROM settings WHERE key='native_notifications'").fetchone()
                if enabled and enabled[0]=="1":
                    con.execute("INSERT INTO alert_delivery(alert_id,state,warning) VALUES(?,'pending',?)",
                                (alert["id"],int(alert["coverage_warning"])))
                output.append(alert)
    return output


def alerts(path=None):
    with db(path) as con:
        return [dict(r) for r in con.execute("SELECT * FROM alerts ORDER BY id DESC LIMIT 100")]


def acknowledge(alert_id,path=None):
    with db(path) as con:
        con.execute("UPDATE alerts SET reviewed=1 WHERE id=?",(alert_id,))


def native_enabled(path=None):
    with db(path) as con:
        row=con.execute("SELECT value FROM settings WHERE key='native_notifications'").fetchone()
        return bool(row and row[0]=="1")


def set_native_enabled(enabled,path=None):
    with db(path) as con:
        con.execute("INSERT OR REPLACE INTO settings VALUES('native_notifications',?)",("1" if enabled else "0",))
        if not enabled:
            con.execute("UPDATE alert_delivery SET state='cancelled' WHERE state='pending'")


def draft_from_text(text):
    """Conservative draft from explicit, unique execution labels. Never auto-merge."""
    if not isinstance(text,str) or len(text)>12000:
        return None
    def field(label,pattern):
        matches=re.findall(r"(?im)(?:^|[;\n])\s*"+label+r"\s*:\s*("+pattern+r")\s*(?=$|[;\n])",text)
        return matches[0].strip() if len(matches)==1 else None
    symbol=field(r"(?:NSE )?Symbol",r"[A-Z0-9&._-]{1,40}")
    kind=field("Instrument",r"Equity|Futures|CE|PE")
    side=field("Side",r"Buy|Sell")
    qty=field("Executed quantity",r"[0-9]+")
    price=field(r"(?:Average )?execution price",r"(?:₹\s*)?[0-9]+(?:\.[0-9]+)?")
    if not all((symbol,kind,side,qty,price)):
        return None
    kind={"equity":"Equity","futures":"Futures","ce":"CE","pe":"PE"}[kind.lower()]
    expiry=field("Expiry",r"[A-Z]{3}-[0-9]{2}") if kind!="Equity" else ""
    strike=field("Strike",r"[0-9]+(?:\.[0-9]+)?") if kind in ("CE","PE") else "0"
    if expiry is None or strike is None:
        return None
    try:
        symbol,leg=valid_fill(symbol,kind,expiry.upper(),float(strike),side.title(),int(qty),float(price.replace("₹","").strip()))
    except (ValueError,TypeError):
        return None
    return dict(symbol=symbol,kind=leg.kind,expiry=leg.expiry,strike=leg.strike,
                side=leg.side,qty=leg.units,price=leg.price)


def delivery_counts(path=None):
    with db(path) as con:
        return {r[0]:r[1] for r in con.execute("SELECT state,COUNT(*) FROM alert_delivery GROUP BY state")}


def policies(path=None):
    with db(path) as con:
        return {r["symbol"]:dict(r) for r in con.execute("SELECT * FROM batch_policy")}


def batch_schedule(plan,policy,qty):
    """Equal-share target ladder, with a smaller last batch when needed.

    Initial completed batches are historical evidence, not hypothetical orders.
    Future fill progress uses confirmed net share quantity; a partial fill
    leaves only the unfilled remainder. Do not re-anchor on average changes.
    """
    total=plan["max_batches"]
    done=policy["opening_done"]
    initial=policy["opening_qty"]
    target=policy["target_qty"]
    anchor=plan["anchor"]
    strike=policy["strike"]
    remaining_batches=total-done
    result=[]
    if not remaining_batches:
        return result
    gap=target-initial
    # Integer cumulative allocation avoids overbuying and rounding drift.
    prior=initial
    for i in range(1,remaining_batches+1):
        cumulative=initial+(gap*i+remaining_batches-1)//remaining_batches
        if policy["mode"]=="strike":
            ceiling=strike*.995
            trigger=anchor+(ceiling-anchor)*(done+i-1)/(total-1)
        else:
            trigger=anchor*(1+(done+i-1)*plan["step"]/100)
        if trigger<=anchor or (strike>0 and trigger>=strike):
            trigger=None
        result.append(dict(batch=done+i,quantity=cumulative-prior,
                           remaining=max(0,cumulative-max(prior,qty)),trigger=trigger,
                           cumulative=cumulative))
        prior=cumulative
    return result


def setup_position(symbol,batches,total,target_qty,step,buy_alert,reduce_alert,
                   *,call=None,mode="fixed",path=None):
    """Atomically seed real opening fills and one advisory plan. No order API."""
    if not isinstance(batches,(list,tuple)) or not 1<=len(batches)<=total<=20 or total<2:
        raise ValueError("Choose 2–20 planned batches and at least one confirmed purchase.")
    if type(target_qty) is not int or not 0<target_qty<=100000000:
        raise ValueError("Enter a positive total target share quantity.")
    if not math.isfinite(step) or not .1<=step<=5 or step*(total-1)>=100:
        raise ValueError("Invalid percentage step.")
    legs=[]
    for qty,price in batches:
        symbol,leg=valid_fill(symbol,"Equity","",0,"Buy",qty,price)
        legs.append(leg)
    initial=sum(l.units for l in legs)
    if target_qty<initial or (total==len(legs) and target_qty!=initial) or (
            total>len(legs) and target_qty-initial<total-len(legs)):
        raise ValueError("Target shares must cover all completed batches and at least one share for each remaining batch.")
    strike=0.
    if call is not None:
        expiry,strike,qty,premium=call
        _,leg=valid_fill(symbol,"CE",expiry,strike,"Sell",qty,premium)
        legs.append(leg)
        strike=float(strike)
        if target_qty!=qty:
            raise ValueError("For this covered-call plan, target shares must equal sold-call units.")
    anchor=legs[0].price
    if mode not in ("fixed","strike") or (mode=="strike" and (not strike or strike*.995<=anchor)):
        raise ValueError("Strike-based targets require a call strike sufficiently above the first average.")
    plan=dict(anchor=anchor,batch=max(1,math.ceil((target_qty-initial)/max(1,total-len(batches)))),
              max_batches=total,step=step)
    policy=dict(opening_qty=initial,opening_done=len(batches),target_qty=target_qty,strike=strike,mode=mode,
                buy_alert=int(bool(buy_alert)),reduce_alert=int(bool(reduce_alert)))
    with db(path) as con:
        con.execute("BEGIN IMMEDIATE")
        if con.execute("SELECT 1 FROM fills WHERE symbol=? LIMIT 1",(symbol,)).fetchone() or con.execute(
                "SELECT 1 FROM plans WHERE symbol=?",(symbol,)).fetchone():
            raise ValueError("This stock already has a position history or plan. Use the existing ledger instead.")
        for leg in legs:
            _insert(con,symbol,leg,"Manual opening batch",None,None)
        con.execute("INSERT INTO plans VALUES(?,?,?,?,?,?,?)",
                    (symbol,anchor,plan["batch"],total,step,int(bool(buy_alert or reduce_alert)),1))
        con.execute("INSERT INTO batch_policy VALUES(?,?,?,?,?,?,?,?)",
                    (symbol,initial,len(batches),target_qty,strike,mode,int(bool(buy_alert)),int(bool(reduce_alert))))


def set_direction_alerts(symbol,buy,reduce,path=None):
    with db(path) as con:
        con.execute("BEGIN IMMEDIATE")
        if (buy or reduce) and con.execute("SELECT 1 FROM settings WHERE key=?",("review_plan:"+symbol,)).fetchone():
            raise ValueError("Review and save the full batch plan before enabling alerts.")
        con.execute("UPDATE batch_policy SET buy_alert=?,reduce_alert=? WHERE symbol=?",(int(bool(buy)),int(bool(reduce)),symbol))
        con.execute("UPDATE plans SET enabled=? WHERE symbol=?",(int(bool(buy or reduce)),symbol))
        for direction,enabled in (("add",buy),("reduce",reduce)):
            if not enabled:
                con.execute("UPDATE alert_delivery SET state='cancelled' WHERE state='pending' AND alert_id IN (SELECT id FROM alerts WHERE symbol=? AND direction=?)",(symbol,direction))


def fills(symbol=None,path=None):
    """Active execution history; voids remain in the audit trail and reserve Gmail IDs."""
    with db(path) as con:
        sql="SELECT * FROM fills WHERE id NOT IN (SELECT fill_id FROM voided_fills)"
        args=()
        if symbol is not None:
            sql+=" AND symbol=?"
            args=(symbol,)
        return [dict(r) for r in con.execute(sql+" ORDER BY id",args)]


def _invalidate_plan(con,symbol):
    # Corrections and call changes can invalidate opening batches or strike ceilings.
    # Preserve history, but require an explicit review before sending further advice.
    if con.execute("SELECT 1 FROM plans WHERE symbol=?",(symbol,)).fetchone():
        con.execute("INSERT OR REPLACE INTO settings VALUES(?,?)",("review_plan:"+symbol,"1"))
    con.execute("UPDATE plans SET enabled=0,revision=revision+1 WHERE symbol=?",(symbol,))
    con.execute("UPDATE batch_policy SET buy_alert=0,reduce_alert=0 WHERE symbol=?",(symbol,))
    con.execute("UPDATE alert_delivery SET state='cancelled' WHERE state='pending' AND alert_id IN (SELECT id FROM alerts WHERE symbol=?)",(symbol,))


def correct_fill(fill_id,expected,values=None,*,path=None):
    """Correct/void a record, never simulate a closing trade or release a Gmail reference."""
    with db(path) as con:
        con.execute("BEGIN IMMEDIATE")
        row=con.execute("SELECT * FROM fills WHERE id=? AND id NOT IN (SELECT fill_id FROM voided_fills)",(fill_id,)).fetchone()
        if row is None or dict(row)!=expected:
            raise ValueError("Entry changed or was removed. Reload before editing.")
        old=dict(row)
        after=None
        if values is None:
            con.execute("INSERT INTO voided_fills VALUES(?)",(fill_id,))
        else:
            symbol,leg=valid_fill(*values)
            after=dict(old,symbol=symbol,kind=leg.kind,expiry=leg.expiry,strike=leg.strike,
                       side=leg.side,qty=leg.units,price=leg.price)
            con.execute("UPDATE fills SET symbol=?,kind=?,expiry=?,strike=?,side=?,qty=?,price=? WHERE id=?",
                        (symbol,leg.kind,leg.expiry,leg.strike,leg.side,leg.units,leg.price,fill_id))
        con.execute("INSERT INTO fill_corrections(fill_id,action,before_json,after_json,created) VALUES(?,?,?,?,?)",
                    (fill_id,"void" if after is None else "edit",json.dumps(old),json.dumps(after),stamp()))
        for symbol in {old["symbol"],after["symbol"] if after else old["symbol"]}:
            _invalidate_plan(con,symbol)


def record_call(symbol,expiry,strike,qty,premium,*,close=None,path=None):
    """Record a real sell, buyback, or atomic roll; no broker mutation."""
    with db(path) as con:
        con.execute("BEGIN IMMEDIATE")
        if close is not None:
            old_expiry,old_strike,old_qty,old_price=close
            symbol,leg=valid_fill(symbol,"CE",old_expiry,old_strike,"Buy",old_qty,old_price)
            available=sum(-r["qty"] for r in _positions(con) if r["symbol"]==symbol and r["kind"]=="CE"
                          and r["expiry"]==old_expiry and r["strike"]==old_strike and r["qty"]<0)
            if old_qty>available:
                raise ValueError("Buyback exceeds the confirmed open short quantity.")
            _insert(con,symbol,leg,"Manual CE buyback",None,None)
        if qty is not None:
            symbol,leg=valid_fill(symbol,"CE",expiry,strike,"Sell",qty,premium)
            _insert(con,symbol,leg,"Manual CE sale",None,None)
        elif close is None:
            raise ValueError("Enter a confirmed call execution.")
        _invalidate_plan(con,symbol)


def revise_batch_plan(symbol,total,done,target,anchor,step,buy,reduce,*,strike=0.,mode="fixed",path=None):
    """Explicitly rebase a reviewed advisory ladder on confirmed shares."""
    if not 2<=total<=20 or not 1<=done<=total or not math.isfinite(anchor) or anchor<=0 or not .1<=step<=5 or step*(total-1)>=100:
        raise ValueError("Invalid batch settings.")
    with db(path) as con:
        con.execute("BEGIN IMMEDIATE")
        rows=_positions(con)
        qty=equity_qty(rows,symbol)
        if qty<=0 or target<qty or (done==total and target!=qty) or (done<total and target-qty<total-done):
            raise ValueError("Target must accommodate confirmed shares and remaining batches.")
        if strike:
            matching=sum(-r["qty"] for r in rows if r["symbol"]==symbol and r["kind"]=="CE" and r["qty"]<0 and r["strike"]==strike)
            if matching!=target:
                raise ValueError("Selected call strike must cover the target share quantity.")
        if mode not in ("fixed","strike") or (mode=="strike" and (not strike or strike*.995<=anchor)):
            raise ValueError("Strike ladder requires a ceiling above the reviewed first-batch reference.")
        _invalidate_plan(con,symbol)
        con.execute("DELETE FROM settings WHERE key=?",("review_plan:"+symbol,))
        old=con.execute("SELECT revision FROM plans WHERE symbol=?",(symbol,)).fetchone()
        revision=old[0] if old else 1
        batch=max(1,math.ceil((target-qty)/max(1,total-done)))
        con.execute("INSERT OR REPLACE INTO plans VALUES(?,?,?,?,?,?,?)",(symbol,anchor,batch,total,step,int(bool(buy or reduce)),revision))
        con.execute("INSERT OR REPLACE INTO batch_policy VALUES(?,?,?,?,?,?,?,?)",(symbol,qty,done,target,strike,mode,int(bool(buy)),int(bool(reduce))))


def plan_needs_review(symbol,path=None):
    with db(path) as con:
        return bool(con.execute("SELECT 1 FROM settings WHERE key=?",("review_plan:"+symbol,)).fetchone())
