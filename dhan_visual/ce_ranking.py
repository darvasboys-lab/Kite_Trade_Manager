"""CE premium band ranking: premium remains primary; trend breaks near ties."""
from math import ceil, isfinite

CE = "5%+ OTM CE (%)"
ATM = "Straddle (%)"
EMA_COLUMNS = ("EMA 20", "EMA 10", "EMA 50", "EMA 200")


def number(value):
    if isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if isfinite(n) and n >= 0 else None


def trend_score(row):
    """One point per verified bullish condition; no credit for missing data."""
    cmp = number(row.get("CMP (₹)"))
    r1 = number(row.get("Monthly R1"))
    if cmp is not None and cmp > 0 and r1 is not None and r1 > 0:
        above_r1 = cmp > r1
    else:
        status = row.get("> R1")
        above_r1 = isinstance(status, str) and status in ("✅ Yes", "Yes")
    score = int(above_r1)
    if cmp is not None and cmp > 0:
        for column in EMA_COLUMNS:
            level = number(row.get(column))
            score += int(level is not None and level > 0 and cmp > level)
    return score


def ce_rank_key(row):
    premium = number(row.get(CE))
    if premium is None:
        return (1, 0, 0, 0, str(row["Stock"]))
    # Right-closed bands: (3.75, 4.00], (3.50, 3.75], etc.
    return (0, -ceil(premium * 4), -trend_score(row), -premium, str(row["Stock"]))


def rank_ce(rows):
    return sorted(rows, key=ce_rank_key)
