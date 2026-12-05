"""Mobile scan staging. Worker never accesses Streamlit state; saves recovery checkpoints only."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from datetime import datetime
import time

from .ce_eod_remote import IST
from .fyers_readonly import FyersDataError
from . import market_session, scan_checkpoint as cp

POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ccs-refresh")
LOCK = Lock()
CURRENT = None
CURRENT_JOB = None
JOB = "ccs_mobile_refresh_job"



def fetch_cash_batch(access, batch, cancel, check, fetch, report):
    """Retry only temporary transport/5xx failures or missing quotes, once.
    All requests still pass through the shared FYERS rate gate.
    """
    result = {}
    pending = list(batch)
    for attempt in range(2):
        check()
        try:
            result.update(fetch(access, pending))
        except FyersDataError as exc:
            message = str(exc)
            temporary = (message == "FYERS market-data service is unreachable."
                         or message in {f"FYERS market data HTTP {code}."
                                        for code in (500, 502, 503, 504)})
            if not temporary or attempt:
                raise
            report("Temporary connection error · retrying in 5 seconds")
        else:
            pending = [symbol for symbol in batch if symbol not in result]
            if not pending:
                return result
            if attempt:
                break
            report(f"{len(pending)} missing stock prices · retrying only missing symbols")
        if cancel.wait(5):
            check()
        check()
    return result


def collect(access, available, filters, key, cancel, report, *, force=False, checkpoint_id=None):
    from . import selective_scan as s
    from .fyers_readonly import fetch_cash_quotes
    snap = s.new_snapshot(key, filters["expiry"], filters["maximum"],
                          filters["minimum"], filters["r1_filter"])
    today = datetime.now(IST).date()
    snap["scan_day"] = today.isoformat()
    def check():
        if not force and not market_session.is_refresh_open():
            raise FyersDataError("Market closed. Previous data retained.")
        if cancel.is_set() or not access.valid() or datetime.now(IST).date() != today:
            raise FyersDataError("Refresh cancelled or session expired. Previous data retained.")
        if snap["stopped"]:
            raise FyersDataError("Refresh stopped by FYERS. Previous data retained.")
    symbols = list(dict.fromkeys(item.entry.symbol for item in available))
    if not symbols:
        raise FyersDataError("No verified instruments for this expiry.")
    writer = cp.Writer("home", checkpoint_id)
    restored = cp.read("home", checkpoint_id) if checkpoint_id else None
    if restored and cp.restore_home(snap, restored, symbols):
        report(0, f"Resuming saved scan · {len(snap['attempted'])} option chains restored")
    def save(*, force=False):
        if checkpoint_id and not writer.save(cp.pack_home(snap), force=force):
            report(0, "Recovery checkpoint unavailable · scan continuing")
    try:
        return _collect_remaining(access, available, cancel, report, check, snap,
                                  symbols, today, s, fetch_cash_quotes, save)
    finally:
        # Failed requests must not be marked completed; restore uses valid records.
        if snap["cash"] or snap["attempted"] or snap.get("complete"):
            save(force=True)


def _collect_remaining(access, available, cancel, report, check, snap, symbols,
                       today, s, fetch_cash_quotes, save):
    if snap.get("complete") and len(snap["cash"]) == len(symbols) and not s.automatic_work_pending(available,snap):
        check()
        report(100, "Restored completed scan · ready to accept")
        return snap
    snap["complete"] = False
    total_batches = (len(symbols) + 49) // 50
    for i in range(0, len(symbols), 50):
        check()
        batch = [symbol for symbol in symbols[i:i+50] if symbol not in snap["cash"]]
        if not batch:
            continue
        number = i // 50 + 1
        percent = 20 * i // len(symbols)
        report(percent, f"Stock prices: batch {number}/{total_batches} · {len(snap['cash'])}/{len(symbols)} received")
        snap["cash"].update(fetch_cash_batch(
            access, batch, cancel, check, fetch_cash_quotes,
            lambda stage: report(percent, f"Stock prices: batch {number}/{total_batches} · {stage}")))
        save()
        report(20 * len(snap["cash"]) // len(symbols),
               f"Stock prices: {len(snap['cash'])}/{len(symbols)} received")
    check()
    missing = [symbol for symbol in symbols if symbol not in snap["cash"]]
    if missing:
        raise FyersDataError(f"{len(missing)} stock prices unavailable: {', '.join(missing[:8])}. Previous data retained.")
    if not snap["cash_at"]:
        snap["cash_at"] = s._stamp()
    candidates = s.pending_option_symbols(available, snap)
    remaining = len(candidates)
    total = remaining + len(snap["attempted"])
    for start in range(0, remaining, s.BATCH):
        began = time.monotonic()
        for symbol in candidates[start:start+s.BATCH]:
            check()
            if s.next_option_batch(access, available, snap, limit=1, ranked_candidates=(symbol,)) != 1:
                check()
                raise FyersDataError("Option-chain scan incomplete.")
            check()
            # A valid request may have no eligible OTM call; a wholly absent
            # parsed chain cannot be treated as a successful refresh.
            if symbol not in snap["calls"] and symbol not in snap["straddles"]:
                raise FyersDataError("An eligible option chain returned no usable quotes. Previous data retained.")
            snap.setdefault("chain_times", {})[symbol] = datetime.now(IST).isoformat(timespec="seconds")
            save()
            report(20 + 70 * len(snap["attempted"]) // max(1,total),
                   f"Option chains {len(snap['attempted'])}/{total}")
        if start+s.BATCH < remaining:
            if cancel.wait(max(0, s.BATCH_INTERVAL_SECONDS-(time.monotonic()-began))):
                check()
    check()
    names = s.pending_r1_symbols(available, snap)
    total_history = len(names) + len(snap["levels"])
    report(90, "Checking shortlisted technical data")
    for symbol in names:
        check()
        if s.load_shortlist_history(access, snap, [symbol], today=today) != 1:
            check()
            raise FyersDataError("Technical scan incomplete.")
        save()
        report(90 + 9 * len(snap["levels"]) // max(1,total_history),
               f"Technical data {len(snap['levels'])}/{total_history}")
    check()
    if s.automatic_work_pending(available, snap):
        raise FyersDataError("Refresh incomplete.")
    snap["complete"] = True
    snap["completed_at"] = datetime.now(IST).isoformat(timespec="seconds")
    report(100, "All requested stages completed")
    return snap


def start(access, available, filters, key, *, force=False, base_stamp=None):
    """One process-wide worker, no duplicate queued scans."""
    global CURRENT, CURRENT_JOB
    with LOCK:
        if not force and not market_session.is_refresh_open():
            return None
        lots = {item.entry.symbol: getattr(item.entry,"lots",{}).get(filters["expiry"],0) for item in available}
        ident = cp.identity(access, market_session.session_day(), filters, lots, force=force, base=base_stamp)
        if CURRENT is not None and not CURRENT.done():
            if (CURRENT_JOB and CURRENT_JOB["checkpoint_id"] == ident
                    and CURRENT_JOB["key"] == key and not CURRENT_JOB["cancel"].is_set()):
                return CURRENT_JOB
            return None
        cancel = Event()
        job = {"cancel":cancel, "key":key, "filters":dict(filters),
               "progress":(0,"Preparing refresh"), "force":force, "checkpoint_id":ident}
        def report(percent, message):
            job["progress"] = (percent, message)
        job["future"] = POOL.submit(collect, access, list(available), dict(filters),
                                    key, cancel, report, force=force, checkpoint_id=ident)
        CURRENT = job["future"]
        CURRENT_JOB = job
        return job
