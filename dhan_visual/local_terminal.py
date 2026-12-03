"""Loopback-only ttyd recovery for CCS on Linux/Termux.

No remote shell API, no password logging, and no killing unmanaged processes.
The user explicitly enrolls their existing ttyd password once.
"""
import http.client
import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import time

HOST="127.0.0.1"
PORT=7681
ROOT=Path(__file__).resolve().parent.parent
STATE=Path.home()/".config"/"ccs-terminal"
PASSWORD=STATE/"password"
LOG=STATE/"ttyd.log"
LOCK=STATE/"recovery.lock"
URL=f"http://{HOST}:{PORT}/"


def health():
    conn=http.client.HTTPConnection(HOST,PORT,timeout=1.0)
    try:
        conn.request("GET","/")
        response=conn.getresponse()
        # ttyd is configured with Basic Auth; unauthenticated 200 is not safe.
        if response.status==401 and "basic" in (response.getheader("WWW-Authenticate") or "").lower():
            return "ready"
        return "unexpected"
    except ConnectionRefusedError:
        return "stopped"
    except (OSError,http.client.HTTPException):
        return "unreachable"
    finally:
        conn.close()


def _private_password():
    try:
        directory=STATE.stat()
        if directory.st_uid!=os.getuid() or stat.S_IMODE(directory.st_mode)&0o077 or STATE.is_symlink():
            return None
        fd=os.open(PASSWORD,os.O_RDONLY|os.O_NOFOLLOW)
        with os.fdopen(fd,"r",encoding="utf-8") as f:
            info=os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or stat.S_IMODE(info.st_mode)&0o077:
                return None
            value=f.read(1025).rstrip("\n")
        if not value or len(value)>1024 or any(c in value for c in ("\r","\n","\x00")):
            return None
        return value
    except (OSError,UnicodeError,AttributeError):
        return None


def enrolled():
    return os.name=="posix" and _private_password() is not None


def recover():
    """Start ttyd only when loopback refuses connection; never kill a service."""
    current=health()
    if current!="stopped":
        return current
    if os.name!="posix" or not shutil.which("ttyd"):
        return "missing"
    password=_private_password()
    if password is None:
        return "not_enrolled"
    try:
        import fcntl
        with LOCK.open("a+") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            current=health()
            if current!="stopped":
                return current
            # Prevent repeated failed launches on successive UI reruns.
            lock.seek(0)
            try:
                previous=float(lock.read())
            except ValueError:
                previous=0.
            now=time.monotonic()
            if 0<=now-previous<15:
                return "retry_wait"
            lock.seek(0)
            lock.truncate()
            lock.write(str(now))
            lock.flush()
            with LOG.open("ab") as log:
                proc=subprocess.Popen(
                    ["ttyd","-i",HOST,"-p",str(PORT),"-W","-O",
                     "-c","ccs:"+password,"-w",str(ROOT),"bash"],
                    stdin=subprocess.DEVNULL,stdout=log,stderr=log,
                    start_new_session=True,close_fds=True)
            for _ in range(10):
                time.sleep(.2)
                current=health()
                if current=="ready":
                    return current
                if proc.poll() is not None:
                    return "failed"
            return "starting"
    except BlockingIOError:
        return "starting"
    except (OSError,ValueError):
        return "failed"
