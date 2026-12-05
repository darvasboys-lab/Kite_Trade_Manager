"""Atomic, bounded JSON checkpoints for resumable read-only market scans.

Only public quote data and hashed scan identities are stored. Never pickle,
persist credentials, or replace the user-accepted workspace snapshot.
"""
from dataclasses import asdict
from decimal import Decimal
from hashlib import sha256
import json
import os
import tempfile
import time
from threading import RLock

from .workspace_store import location

INTERVAL = 120
MAX_BYTES = 64_000_000
LOCK = RLock()
KINDS = {"home", "collar", "insurance"}


def identity(access, day, filters, lots, *, force=False, base=None):
    # App ID, not the daily token, allows a renewed session to resume.
    scope = [str(access.app_id), day, filters, sorted(lots.items()), bool(force), base]
    return sha256(json.dumps(scope, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def path(kind):
    if kind not in KINDS:
        raise ValueError("Unknown checkpoint kind")
    return location().parent / ("scan-checkpoint-" + kind + ".json")


def read(kind, ident):
    try:
        with LOCK:
            p = path(kind)
            if p.stat().st_size > MAX_BYTES:
                return None
            raw = json.loads(p.read_text(encoding="utf-8"))
        if raw["version"] != 1 or raw["identity"] != ident:
            return None
        if not isinstance(raw["data"], dict):
            return None
        return raw["data"]
    except (OSError, ValueError, TypeError, KeyError):
        return None


def write(kind, ident, data):
    temp = None
    try:
        payload = json.dumps(dict(version=1, identity=ident, data=data),
                             allow_nan=False, separators=(",", ":"))
        if len(payload.encode("utf-8")) > MAX_BYTES:
            return False
        with LOCK:
            p = path(kind)
            p.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                             dir=p.parent, delete=False) as handle:
                temp = handle.name
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, p)
        return True
    except (OSError, ValueError, TypeError):
        return False
    finally:
        if temp:
            try:
                os.unlink(temp)
            except OSError:
                pass


def clear(kind, ident):
    with LOCK:
        if read(kind, ident) is not None:
            try:
                path(kind).unlink()
            except OSError:
                pass


def pack_record(record):
    return {k: str(v) if isinstance(v, Decimal) else v for k, v in asdict(record).items()}


def unpack_record(cls, data, decimal_fields):
    # Explicit type reconstruction, never dynamic imports or arbitrary objects.
    values = dict(data)
    for key in decimal_fields:
        if values.get(key) is not None:
            value = Decimal(values[key])
            if not value.is_finite():
                raise ValueError("Invalid checkpoint quote")
            values[key] = value
    return cls(**values)


def pack_home(snap):
    return dict(
        cash={k: pack_record(v) for k, v in snap["cash"].items()},
        calls={k: pack_record(v) for k, v in snap["calls"].items()},
        straddles={k: pack_record(v) for k, v in snap["straddles"].items()},
        levels={k: pack_record(v) for k, v in snap["levels"].items()},
        cash_at=snap["cash_at"], options_at=snap["options_at"],
        epoch=snap["epoch"], levels_day=snap["levels_day"],
        complete=bool(snap.get("complete")), completed_at=snap.get("completed_at"),
        chain_times=snap.get("chain_times", {}),
    )


def restore_home(snap, data, symbols):
    from .screener import Quote
    from .fyers_readonly import FyersCall, FyersStraddle
    from .technical_indicators import TechnicalLevels
    try:
        allowed = set(symbols)
        records = {}
        for field, cls, decimals in (
            ("cash", Quote, ("price",)),
            ("calls", FyersCall, ("strike","underlying_ltp","call_ltp","premium_pct","bid","ask")),
            ("straddles", FyersStraddle, ("strike","underlying_ltp","call_ltp","put_ltp","premium_pct","call_bid","put_bid")),
            ("levels", TechnicalLevels, ("ema10","ema20","ema50","ema200","monthly_r1","last_daily_close")),
        ):
            raw = data[field]
            if not isinstance(raw, dict) or not set(raw) <= allowed:
                return False
            records[field] = {k: unpack_record(cls, v, decimals) for k, v in raw.items()}
        for field in ("calls", "straddles"):
            if any(v.symbol != k or v.expiry != snap["expiry"] for k,v in records[field].items()):
                return False
        epoch = data.get("epoch")
        if epoch is not None and (not isinstance(epoch,str) or not epoch.isdigit()):
            return False
        complete = data.get("complete") is True
        completed_at = data.get("completed_at")
        if complete:
            from datetime import datetime
            if datetime.fromisoformat(completed_at).date().isoformat() != snap["scan_day"]:
                return False
        from datetime import datetime
        chain_times = data.get("chain_times", {})
        if not isinstance(chain_times,dict) or not set(chain_times) <= allowed:
            return False
        if any(datetime.fromisoformat(v).tzinfo is None for v in chain_times.values()):
            return False
        snap.update(records, chain_times=chain_times, attempted=set(records["calls"]) | set(records["straddles"]),
                    history_attempted=set(records["levels"]), epoch=epoch,
                    cash_at=data["cash_at"], options_at=data["options_at"],
                    levels_day=data["levels_day"], complete=complete, completed_at=completed_at)
        return True
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
        return False


class Writer:
    """Save first useful progress, every 120 seconds, and at stop/completion."""
    def __init__(self, kind, ident):
        self.kind, self.ident = kind, ident
        self.last = None

    def save(self, data, *, force=False):
        if not self.ident:
            return False
        now = time.monotonic()
        if not force and self.last is not None and now-self.last < INTERVAL:
            return True
        if write(self.kind, self.ident, data):
            self.last = now
            return True
        return False
