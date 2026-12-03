"""Pure display helpers for existing CCS result snapshots."""
import math
from html import escape
import pandas as pd


def card_pages(count: int) -> int:
    return max(1, (count + 7) // 8)


def card_value(value, column: str) -> str:
    if pd.isna(value):
        return "—"
    if isinstance(value, str):
        return value
    try:
        n = float(value)
        if not math.isfinite(n):
            return "—"
    except (TypeError, ValueError, OverflowError):
        return str(value)
    if "(%)" in column:
        return f"{n:.2f}%"
    if "(₹)" in column:
        return f"₹{n:,.2f}"
    if column == "Lot size":
        return f"{n:,.0f}"
    return f"{n:,.2f}"



def sort_ce5_rows(frame: pd.DataFrame) -> pd.DataFrame:
    """Premium bands first, then bullish score, exact premium and symbol."""
    from .ce_ranking import ce_rank_key
    if frame.empty:
        return frame.copy().reset_index(drop=True)
    rows = frame.to_dict(orient="records")
    order = sorted(range(len(rows)), key=lambda i: ce_rank_key(rows[i]))
    return frame.iloc[order].reset_index(drop=True)


def is_phone_user_agent(user_agent: str) -> bool:
    """Phone browsers including Android Chrome, iPhone and mobile WebViews."""
    agent = (user_agent or "").lower()
    return any(marker in agent for marker in ("android", "iphone", "ipod", "windows phone", "mobile"))


def phone_layout() -> bool:
    """No extra dependency, network request or device fingerprint persistence."""
    import streamlit as st
    try:
        return is_phone_user_agent(st.context.headers.get("User-Agent", ""))
    except (AttributeError, RuntimeError):
        return False


def card_disclosure(summary_html: str, fields, chart_url: str, note: str = "") -> str:
    """Native browser disclosure: trusted summary markup, escaped data fields.

    No script, navigation, iframe, widget event or market-data request is needed
    to open or close a card. Interactive strategy controls follow the disclosure.
    """
    values = "".join(
        f'<div><span>{escape(str(label))}</span><strong>{escape(str(value))}</strong></div>'
        for label, value in fields
    )
    caption = f'<p>{escape(note)}</p>' if note else ""
    return (
        '<details class="ccs-card-disclosure"><summary>'
        + summary_html + '</summary><div class="ccs-card-detail-body">'
        + values + caption
        + f'<a href="{escape(chart_url, quote=True)}" target="_blank" rel="noopener noreferrer">'
        + 'TradingView chart ↗</a></div></details>'
    )
