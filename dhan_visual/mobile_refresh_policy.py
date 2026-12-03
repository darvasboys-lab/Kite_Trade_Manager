"""Pure policy for daily full scans and deduplicated intraday leader refreshes."""
from datetime import datetime
from math import isfinite
from .ce_eod_remote import IST

from .ce_ranking import CE, ATM, rank_ce


def leaders(rows, column, count=10):
    valid = [r for r in rows if type(r.get(column)) in (int, float)
             and isfinite(r[column]) and r[column] >= 0]
    if column == CE:
        return rank_ce(valid)[:count]
    return sorted(valid, key=lambda r: (-r[column], r["Stock"]))[:count]


def top_symbols(rows):
    return list(dict.fromkeys(r["Stock"] for column in (CE, ATM)
                             for r in leaders(rows, column)))


def refresh_targets(saved, filters, day, *, force_full=False):
    """None means full universe; never mark an incomplete/legacy scan as today's full scan."""
    if force_full or not saved or not saved.get("complete") or saved.get("filters") != filters:
        return None
    stamp = saved.get("full_scan_at")
    if not stamp:
        return None
    try:
        if datetime.fromisoformat(stamp).astimezone(IST).date().isoformat() != day:
            return None
    except (TypeError, ValueError):
        return None
    return top_symbols(saved["rows"]) or None


def merge_refresh(saved, fresh, targets, base_stamp):
    """Publish only requested rows; preserve untouched quote times and full-scan identity."""
    if (not saved or not saved.get("complete") or saved.get("saved_at") != base_stamp
            or saved.get("filters") != fresh["filters"] or not saved.get("full_scan_at")):
        raise ValueError("Saved scan changed during quick refresh. Run Load all.")
    requested = set(targets)
    if not requested or any(r["Stock"] not in requested for r in fresh["rows"]):
        raise ValueError("Quick refresh scope mismatch.")
    retained = [dict(r, quote_at=r.get("quote_at", saved["saved_at"]))
                for r in saved["rows"] if r["Stock"] not in requested]
    return dict(fresh, full_scan_at=saved["full_scan_at"], refresh_kind="top",
                rows=rank_ce(retained + fresh["rows"]))
