"""Independent read-only FYERS alert worker; access token only in process memory."""
import argparse
from contextlib import contextmanager
from datetime import datetime, time as clock_time
import getpass
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from . import current_positions as ledger, market_session
from .ce_eod_remote import IST
from .fyers_readonly import FyersAccess, FyersDataError, fetch_cash_quotes, validate_app_id

INTERVAL=60


@contextmanager
def guard(path=None):
    """Nonblocking lifetime lock, shared by UI polling and independent worker."""
    if os.name!="posix":
        yield True
        return
    import fcntl
    p=Path(path or ledger.location()).with_suffix(".monitor.lock")
    p.parent.mkdir(parents=True,exist_ok=True)
    fd=os.open(p,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
    locked=False
    try:
        try:
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            locked=True
        except BlockingIOError:
            pass
        yield locked
    finally:
        os.close(fd)


def control(path=None):
    with ledger.db(path) as con:
        row=con.execute("SELECT generation,enabled FROM monitor_control WHERE id=1").fetchone()
        return tuple(row) if row else (0,0)


def enable(path=None):
    with ledger.db(path) as con:
        con.execute("BEGIN IMMEDIATE")
        row=con.execute("SELECT generation FROM monitor_control WHERE id=1").fetchone()
        gen=(row[0] if row else 0)+1
        con.execute("INSERT OR REPLACE INTO monitor_control VALUES(1,?,1)",(gen,))
        return gen


def request_stop(path=None):
    with ledger.db(path) as con:
        con.execute("UPDATE monitor_control SET enabled=0 WHERE id=1")


def stop_if_active():
    if os.name=="posix" and ledger.location().exists():
        request_stop()


def background_busy():
    if os.name!="posix" or not ledger.location().exists():
        return False
    with guard() as free:
        return not free


def report(state,detail="",path=None):
    with ledger.db(path) as con:
        con.execute("INSERT OR REPLACE INTO monitor_status VALUES(1,?,?,?)",
                    (state,ledger.stamp(),detail))


def status(path=None):
    with ledger.db(path) as con:
        row=con.execute("SELECT state,stamp,detail FROM monitor_status WHERE id=1").fetchone()
    with guard(path) as free:
        running=not free
    result=dict(row) if row else dict(state="Not started",stamp="",detail="")
    result["running"]=running and bool(control(path)[1])
    if not running and result["state"] in ("Starting","Monitoring","Market closed","Quote check failed"):
        result["state"]="Not running · restart required"
    return result


def open_for_alerts(now=None):
    now=now or datetime.now(IST)
    return market_session.is_refresh_open(now) and now.astimezone(IST).time()>=clock_time(9,15)


def monitor_once(access,*,path=None,fetch=fetch_cash_quotes,allowed=lambda:True,generation=None):
    if not allowed() or not open_for_alerts() or not access.valid():
        return {},[]
    rows=ledger.positions(path)
    symbols=sorted(s for s,p in ledger.plans(path).items() if p["enabled"] and ledger.equity_qty(rows,s)>0)
    if not symbols:
        return {},[]
    quotes=fetch(access,symbols)
    if not allowed() or not open_for_alerts() or not access.valid():
        return {},[]
    prices={s:float(q.price) for s,q in quotes.items() if s in symbols}
    return prices,ledger.evaluate(prices,path,monitor_generation=generation)


def run(access,gen=None,path=None):
    with guard(path) as acquired:
        if not acquired:
            return False
        if gen is None:
            gen=enable(path)
        allowed=lambda: control(path)==(gen,1)
        if not allowed():
            return False
        report("Starting","Read-only FYERS session",path)
        final="Stopped"
        try:
            while allowed():
                if not access.valid():
                    final="FYERS login expired"
                    break
                delay=INTERVAL
                if not open_for_alerts():
                    report("Market closed","Waiting for continuous NSE trading",path)
                else:
                    try:
                        prices,alerts=monitor_once(access,path=path,allowed=allowed,generation=gen)
                        report("Monitoring",f"{len(prices)} prices checked; {len(alerts)} new alerts",path)
                    except FyersDataError as exc:
                        if "expired" in str(exc).lower() or "unauthorized" in str(exc).lower():
                            final="FYERS login expired"
                            break
                        report("Quote check failed","Will retry; no alerts generated from missing prices",path)
                        delay=180 if "429" in str(exc) else INTERVAL
                for _ in range(delay//2):
                    if not allowed() or not access.valid():
                        break
                    time.sleep(2)
        except KeyboardInterrupt:
            pass
        finally:
            with ledger.db(path) as con:
                con.execute("UPDATE monitor_control SET enabled=0 WHERE id=1 AND generation=?",(gen,))
            report(final,"Authorize FYERS again and restart if expired",path)
        return True


def start(access):
    """Hand current verified session to detached process via private anonymous pipe."""
    if os.name!="posix" or not access or not access.valid():
        raise ValueError("An active FYERS session on Linux/Termux is required.")
    with guard() as acquired:
        if not acquired:
            raise ValueError("A price monitor is already active. Stop it first.")
        gen=enable()
        report("Starting","Waiting for background process")
    payload=json.dumps(dict(app_id=access.app_id,token=access.token,expiry=access.expires_at.isoformat(),gen=gen)).encode()
    try:
        proc=subprocess.Popen([sys.executable,"-m","dhan_visual.position_alert_service","pipe"],
                              stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                              cwd=str(Path(__file__).resolve().parents[1]),start_new_session=True)
        proc.stdin.write(payload)
        proc.stdin.close()
    except OSError:
        request_stop()
        report("Start failed","Unable to launch local worker")
        raise ValueError("Could not start background monitor.") from None


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=["run","pipe","stop","status"])
    args=parser.parse_args()
    if args.action=="stop":
        request_stop()
        print("Stop requested.")
        return
    if args.action=="status":
        print(json.dumps(status(),ensure_ascii=False))
        return
    if os.name!="posix":
        parser.error("Background service requires Linux/Termux.")
    try:
        if args.action=="pipe":
            p=json.loads(sys.stdin.buffer.read(16384))
            access=FyersAccess(validate_app_id(p["app_id"]),p["token"],datetime.fromisoformat(p["expiry"]))
            run(access,int(p["gen"]))
        else:
            from .mobile_fyers_vault import MobileVault
            vault=MobileVault.unlock(getpass.getpass("FYERS vault passphrase: "))
            access=vault.access()
            del vault
            if not access:
                print("FYERS token expired. Authorize CCS first.")
                return
            if not run(access):
                print("A monitor is already running.")
    except (ValueError, OSError, sqlite3.Error, KeyError, TypeError):
        print("CCS monitor could not start or continue. Check local status and FYERS authorization.",file=sys.stderr)
        sys.exit(1)


if __name__=="__main__":
    main()
