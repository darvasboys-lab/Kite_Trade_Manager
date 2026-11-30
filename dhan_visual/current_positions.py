"""Local confirmed-position ledger and advisory price ladders. No order APIs."""
import sqlite3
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
    return _fold(con.execute("SELECT * FROM fills ORDER BY id"))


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
            history=con.execute("SELECT * FROM alerts WHERE symbol=? AND revision=? AND direction=? ORDER BY stage DESC",
                                (sym,p["revision"],direction)).fetchall()
            previous=history[0] if history else None
            if previous and (qty<previous["before_qty"]+previous["qty"] if direction=="add"
                             else qty>previous["before_qty"]-previous["qty"]):
                continue
            if direction=="add":
                stage=max(1,qty//batch, (previous["stage"]+1 if previous else 1))
                if stage>=p["max_batches"] or qty+batch>p["max_batches"]*batch:
                    continue
                trigger=p["anchor"]*(1+stage*p["step"]/100)
                if spot+1e-9<trigger:
                    continue
                amount=batch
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
