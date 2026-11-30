#!/usr/bin/env python3
"""Native Termux notification bridge. Stdlib only; no FYERS/Gmail credentials."""
import argparse
from contextlib import closing
import datetime
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time

MAX_AGE=900
RETRY=30


def message(row):
    if row["direction"]=="add":
        title=f'{row["symbol"]} · Review adding batch {row["stage"]+1}'
    else:
        title=f'{row["symbol"]} · Review lightening batch {row["stage"]}'
    body=f'{row["qty"]} shares · Trigger ₹{row["trigger"]:.2f} · Observed ₹{row["spot"]:.2f}. Advisory only.'
    if row["warning"]:
        body+=" Reducing shares may uncover short calls."
    return title,body


def dispatch(path,command,*,now=None,send=subprocess.run):
    now=time.time() if now is None else now
    if not Path(path).is_file():
        return "Waiting for CCS position database"
    with closing(sqlite3.connect(path,timeout=10)) as con, con:
        con.row_factory=sqlite3.Row
        try:
            con.execute("BEGIN IMMEDIATE")
            # Stable Android IDs make an uncertain retry replace, not multiply, the notification.
            opt=con.execute("SELECT value FROM settings WHERE key='native_notifications'").fetchone()
            if not opt or opt[0]!="1":
                con.execute("UPDATE alert_delivery SET state='cancelled' WHERE state='pending'")
                return "Android delivery disabled"
            rows=con.execute("""SELECT a.*,d.warning,d.attempts FROM alert_delivery d
                JOIN alerts a ON a.id=d.alert_id WHERE d.state='pending' AND d.next_at<=?
                ORDER BY a.id LIMIT 10""",(now,)).fetchall()
            for row in rows:
                age=now-datetime.datetime.fromisoformat(row["created"]).timestamp()
                if age>MAX_AGE or age< -60 or row["reviewed"]:
                    con.execute("UPDATE alert_delivery SET state='expired' WHERE alert_id=?",(row["id"],))
                    continue
                if row["attempts"]>=5:
                    con.execute("UPDATE alert_delivery SET state='failed' WHERE alert_id=?",(row["id"],))
                    continue
                # Record retry before the external side effect; release DB before Android IPC.
                con.execute("UPDATE alert_delivery SET attempts=attempts+1,next_at=? WHERE alert_id=?",
                            (now+RETRY,row["id"]))
                con.commit()
                title,body=message(row)
                try:
                    send([command,"--id",str(100000+row["id"]),"--title",title,"--content",body],
                         timeout=8,check=True,capture_output=True)
                except (OSError,subprocess.SubprocessError):
                    return "Delivery failed; will retry"
                con.execute("UPDATE alert_delivery SET state='sent' WHERE alert_id=?",(row["id"],))
                return "Notification sent"
            return "Waiting for alerts"
        except sqlite3.OperationalError:
            return "Waiting for CCS schema or database"


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db",required=True,type=Path)
    parser.add_argument("--once",action="store_true")
    parser.add_argument("--stop",action="store_true")
    args=parser.parse_args()
    marker=args.db.with_suffix(".android.stop")
    if args.stop:
        marker.parent.mkdir(parents=True,exist_ok=True)
        marker.touch(mode=0o600)
        print("Android bridge stop requested.")
        return
    command=shutil.which("termux-notification")
    if not command:
        parser.error("Install termux-api in native Termux, not Debian.")
    import fcntl
    lock=args.db.with_suffix(".android.lock")
    lock.parent.mkdir(parents=True,exist_ok=True)
    fd=os.open(lock,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        try:
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            print("CCS Android bridge already running.")
            return
        marker.unlink(missing_ok=True)
        last=None
        while not marker.exists():
            state=dispatch(args.db,command)
            if state!=last:
                print(state,flush=True)
                last=state
            if args.once:
                return
            time.sleep(5)
    finally:
        os.close(fd)


if __name__=="__main__":
    main()
