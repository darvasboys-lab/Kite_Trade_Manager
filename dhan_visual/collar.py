"""Read-only collar arithmetic and verified FYERS chain adapter."""
from decimal import Decimal, InvalidOperation

from .fyers_readonly import (
    FyersDataError, MAX_CHAIN_STRIKES, _get, _positive,
    nse_equity_symbol, parse_strategy_chain,
)

D = Decimal


def within_contract_cap(spot, lot, cap_rupees):
    """Inclusive cap, using decimal arithmetic and only valid positive quotes."""
    try:
        price = D(str(spot))
        limit = D(str(cap_rupees))
        return (price.is_finite() and limit.is_finite() and price > 0
                and type(lot) is int and lot > 0 and limit > 0
                and price * lot <= limit)
    except (ValueError, TypeError, ArithmeticError):
        return False


def eligible_contracts(lots, cash, cap_rupees):
    """Determine the option/history request universe before expensive calls."""
    return sorted(symbol for symbol, lot in lots.items()
                  if symbol in cash and within_contract_cap(cash[symbol], lot, cap_rupees))


def trend_for(spot, levels):
    """Soft trend classification; R1 and EMA200 are context, not hard gates."""
    e10, e20, e50 = levels.ema10, levels.ema20, levels.ema50
    if e10 and e20 and e50 and spot > e10 > e20 > e50:
        return "Strong"
    if e20 and e50 and spot > e20 > e50:
        return "Bullish"
    if (e10 and spot > e10) or (e20 and spot > e20) or (
        levels.monthly_r1 and spot > levels.monthly_r1
    ):
        return "Early"
    return None


def collar_combinations(spot, chain, lot):
    """All quoted OTM/ATM puts within 2%, all OTM calls, matched lot."""
    spot = D(str(spot))
    if not spot.is_finite() or spot <= 0 or not isinstance(lot, int) or lot <= 0:
        raise ValueError("Invalid spot or lot")
    def valid_book(row):
        bid, ask = row.get("bid"), row.get("ask")
        return bid is not None and ask is not None and 0 < bid <= ask

    puts = [(k, r) for (k, kind), r in chain.items()
            if kind == "PE" and spot * D("0.98") <= k <= spot and valid_book(r)]
    calls = [(k, r) for (k, kind), r in chain.items()
             if kind == "CE" and k > spot and valid_book(r)]
    result = []
    for pk, p in puts:
        for ck, c in calls:
            pp, cp = p["ask"], c["bid"]
            credit = cp - pp
            floor = pk - spot + credit
            cap = ck - spot + credit
            risk = max(D(0), -floor)
            # Apparent nonnegative floor may indicate stale or inconsistent marks.
            anomaly = floor >= 0
            result.append(dict(
                pe=float(pk), pe_ask=float(pp), pe_bid=float(p["bid"]),
                ce=float(ck), ce_bid=float(cp), ce_ask=float(c["ask"]),
                pe_oi=float(p["oi"]) if p.get("oi") is not None else None,
                ce_oi=float(c["oi"]) if c.get("oi") is not None else None,
                credit=float(credit), financed=float(cp / pp * 100),
                pe_distance=float((spot-pk)/spot*100),
                room=float((ck-spot)/spot*100),
                risk=float(risk/spot*100), reward=float(cap/spot*100),
                loss_rupees=float(risk*lot), profit_rupees=float(cap*lot),
                floor_rupees=float(floor*lot),
                breakeven=float(spot-credit) if pk <= spot-credit <= ck else None,
                rr=float(cap/risk) if risk > 0 and cap > 0 else None,
                net_cost=float((spot-credit)*lot), anomaly=anomaly,
                pe_symbol=p["symbol"], ce_symbol=c["symbol"],
            ))
    return result


def fetch_collar_chain(access, symbol, expiry, epoch, *, get=None):
    if not isinstance(epoch, str) or not epoch.isdigit():
        raise FyersDataError("Invalid collar expiry timestamp.")
    payload = _get(access, "/data/options-chain-v3", {
        "symbol": nse_equity_symbol(symbol), "strikecount": MAX_CHAIN_STRIKES,
        "timestamp": epoch, "greeks": "0",
    }, get=get)
    rows = parse_strategy_chain(payload, symbol, expiry)
    raw = payload["data"]["optionsChain"]
    spots = [_positive(r.get("ltp")) for r in raw if isinstance(r, dict)
             and r.get("symbol") == nse_equity_symbol(symbol)
             and str(r.get("strike_price")) in ("-1", "-1.0")]
    if len(spots) != 1 or spots[0] is None:
        raise FyersDataError("Missing or ambiguous collar underlying quote.")
    return spots[0], rows
