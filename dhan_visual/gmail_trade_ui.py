"""Streamlit UI for local Gmail consent and Zerodha notification review."""
import os
import time
import streamlit as st
from . import gmail_trade_scan as gmail
from .fyers_ui import _local_callback_allowed
from .mobile_fyers_vault import VaultError

VAULT="ccs_gmail_vault"
LINK="ccs_gmail_link"
ROWS="ccs_gmail_candidates"
LAST="ccs_gmail_last_scan"
ERROR="ccs_gmail_error"
MORE="ccs_gmail_more"
SEEN="ccs_gmail_seen"


def handle_return():
    states=st.query_params.get_all("state")
    if not any(s.startswith("ccs-gmail-") for s in states):
        return
    codes=st.query_params.get_all("code")
    st.query_params.clear()
    if not _local_callback_allowed() or len(states)!=1 or len(codes)!=1:
        st.error("Gmail authorization cancelled or invalid. Return to Settings and try again.")
        st.stop()
    try:
        gmail.consume(states[0],codes[0])
        st.success("Gmail connected. Return to your original CCS tab.")
    except (gmail.GmailError,VaultError,OSError):
        st.error("Gmail authorization could not be completed. Return to Settings and reconnect.")
    st.stop()


def _clear_scan():
    for key in (ROWS,LAST,ERROR,MORE,SEEN,"ccs_review_notification_body"):
        st.session_state.pop(key,None)


def _scan():
    vault=st.session_state.get(VAULT)
    if not vault or not vault.data.get("refresh_token") or vault.data.get("cutoff") is None:
        return
    state=st.session_state
    state[LAST]=time.monotonic()
    try:
        old=state.get(ROWS,{})
        checked=set(state.get(SEEN,()))
        rows,more=gmail.scan(vault,checked,limit=20,checked_ids=checked)
        state[SEEN]=checked
        state[ROWS]={**old,**{r["id"]:r for r in rows}}
        state[MORE]=more
        state.pop(ERROR,None)
    except (gmail.GmailError,VaultError,OSError,ValueError,TypeError,KeyError):
        state[ERROR]="Gmail scan failed. Previous candidates retained; reconnect if consent expired."


@st.fragment(run_every="120s")
def scan_heartbeat():
    if not _local_callback_allowed():
        return
    if time.monotonic()-st.session_state.get(LAST,-120)>=120:
        _scan()


def settings():
    st.subheader("Gmail trade sync")
    st.caption("Connect Google directly to this CCS installation. Gmail permission is read-only but covers the mailbox; CCS searches only Zerodha/Kite trade-related notifications. Nothing is sent or deleted.")
    if not _local_callback_allowed() or os.name!="posix":
        st.info("Gmail linking currently requires local CCS at http://127.0.0.1:8502/ on Linux/Termux.")
        return
    state=st.session_state
    vault=state.get(VAULT)
    if not vault:
        with st.form("ccs_gmail_unlock",clear_on_submit=True):
            existing=gmail.location().exists()
            if not existing:
                st.markdown("Create a Google Cloud OAuth **Web application** client, enable Gmail API, and register the exact redirect URI below.")
                st.code(gmail.REDIRECT)
                st.markdown("[Google Cloud credentials](https://console.cloud.google.com/apis/credentials)")
                config=st.file_uploader("OAuth client JSON",type=["json"],key="ccs_gmail_json")
            password=st.text_input("Gmail vault passphrase",type="password",help="At least 10 characters. Stored only as an encryption key.")
            if st.form_submit_button("Unlock Gmail vault" if existing else "Save Gmail configuration",use_container_width=True):
                try:
                    if existing:
                        vault=gmail.Vault.unlock(password)
                    elif config is not None and config.size<=65536:
                        vault=gmail.Vault.create(password,gmail.client_config(config.getvalue()))
                    else:
                        raise gmail.GmailError("Upload a valid OAuth client JSON.")
                    state[VAULT]=vault
                    st.rerun()
                except (gmail.GmailError,VaultError,OSError) as exc:
                    st.error(str(exc) if isinstance(exc,(gmail.GmailError,VaultError)) else "Private Gmail storage failed.")
        return
    if vault.data.get("account"):
        st.success("Connected · "+vault.data["account"])
        state.pop(LINK,None)
        if vault.data.get("cutoff") is None:
            st.info("Complete manual opening positions before enabling future notification scanning.")
            if st.button("Confirm opening positions entered · start scanning now",key="ccs_gmail_cutoff",use_container_width=True):
                try:
                    vault.replace({**vault.data,"cutoff":int(time.time())})
                    _clear_scan()
                    st.rerun()
                except (gmail.GmailError,VaultError,OSError):
                    st.error("Could not save the scan start.")
        else:
            from datetime import datetime,timezone
            from .ce_eod_remote import IST
            stamp=datetime.fromtimestamp(vault.data["cutoff"],timezone.utc).astimezone(IST)
            st.caption("Scan start · "+stamp.strftime("%d %b %Y %H:%M:%S IST"))
        if st.button("Disconnect Gmail locally",key="ccs_gmail_disconnect"):
            try:
                gmail.cancel(vault)
                vault.disconnect()
                _clear_scan()
                state.pop(LINK,None)
                st.rerun()
            except (gmail.GmailError,VaultError,OSError):
                st.error("Could not disconnect. Unlock again.")
        st.caption("To revoke Google's permission as well, use Google Account → Third-party connections.")
    else:
        if st.button("Prepare Gmail authorization",key="ccs_gmail_prepare",use_container_width=True):
            try:
                state[LINK]=gmail.prepare(vault)
            except gmail.GmailError as exc:
                st.error(str(exc))
        if state.get(LINK):
            st.link_button("Connect Gmail",state[LINK],use_container_width=True)
            st.caption("Complete Google consent in your browser, then return to this tab.")
    if st.button("Lock Gmail vault",key="ccs_gmail_lock"):
        gmail.cancel(vault)
        state.pop(VAULT,None)
        state.pop(LINK,None)
        _clear_scan()
        st.rerun()


def render_notifications():
    st.subheader("Zerodha notifications")
    vault=st.session_state.get(VAULT)
    if not vault or not vault.data.get("refresh_token"):
        st.caption("Connect or unlock Gmail in Settings.")
        return
    if vault.data.get("cutoff") is None:
        st.caption("Confirm the opening-position baseline in Settings to start scanning.")
        return
    st.caption("Automatic read-only scan every two minutes while CCS is open and Gmail is unlocked. Notifications are candidates, not confirmed fills.")
    if st.button("Scan Gmail now",key="ccs_gmail_scan",use_container_width=True):
        _scan()
    if st.session_state.get(ERROR):
        st.warning(st.session_state[ERROR])
    if st.session_state.get(MORE):
        st.caption("More notifications remain; subsequent scans continue through unseen messages.")
    rows=list(st.session_state.get(ROWS,{}).values())
    if rows:
        import pandas as pd
        st.dataframe(pd.DataFrame(rows).drop(columns=["id"]),hide_index=True,use_container_width=True)
    else:
        st.caption("No matching notifications in this session yet.")
    st.caption("Automatic position changes are disabled until executed-trade email formats and deduplication are verified.")
