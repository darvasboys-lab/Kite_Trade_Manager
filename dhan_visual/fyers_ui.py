"""Streamlit FYERS read-only onboarding and shared, bounded screener jobs."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hashlib import sha256
import sys
from queue import Empty, SimpleQueue
from threading import Event

import pandas as pd
import streamlit as st

from .fyers_readonly import (
    FyersAccess, FyersDataError, authorization_url, exchange_code,
    fetch_cash_quotes, fetch_chain, forget_vault, new_state,
    parse_authorization_return, read_access_from_vault, read_app_from_vault,
    resolve_expiry_timestamp, save_access_to_vault, save_app_to_vault,
    validate_app_id, _valid_secret,
)
from .ce_eod_remote import IST
from .broker_control import broker_allowed
from .mobile_fyers_vault import MobileVault, VaultError, exists as mobile_vault_exists
from . import fyers_local_oauth as local_oauth


@st.cache_resource
def _fyers_pool():
    return ThreadPoolExecutor(max_workers=2, thread_name_prefix="fyers-readonly")


def connected_fyers() -> FyersAccess | None:
    if not broker_allowed("FYERS"):
        return None
    access = st.session_state.get("_fyers_access")
    if isinstance(access, FyersAccess) and access.valid():
        return access
    vault = st.session_state.get("_fyers_mobile_vault")
    access = None
    if sys.platform != "win32" and isinstance(vault, MobileVault):
        try:
            access = vault.access() or vault.refresh_access()
        except (VaultError, FyersDataError):
            pass
    if access is None or not access.valid():
        access = read_access_from_vault()
    if access is not None:
        st.session_state["_fyers_access"] = access
    else:
        st.session_state.pop("_fyers_access", None)
    return access


def prepare_saved_login(state, credentials):
    """Prepare a local OAuth request; never contacts FYERS or embeds the secret in a URL."""
    app_id, secret = credentials
    app_id = validate_app_id(app_id)
    secret = _valid_secret(secret)
    state["_fyers_pending_app"] = app_id
    state["_fyers_pending_secret"] = secret
    state["_fyers_oauth_state"] = new_state()


def reset_fyers_login_attempt(state):
    """Cancel only this session's unfinished requests; preserve credentials and access."""
    for key in ("_fyers_local_state", "ccs_home_copy_state"):
        local_oauth.cancel(state.pop(key, None))
    for key in ("ccs_home_manual_state", "_fyers_oauth_state", "_fyers_pending_app",
                "_fyers_pending_secret", "fyers_redirect_return", "ccs_home_login_error",
                "_fyers_callback_error"):
        state.pop(key, None)


def _local_callback_allowed():
    # Never allow a pending credential handoff on a publicly bound server.
    try:
        return (st.get_option("server.address") == "127.0.0.1"
                and st.context.headers.get("Host") == "127.0.0.1:8502")
    except Exception:
        return False


def render_fyers_quick_authorize(credentials, vault=None):
    if not credentials or not _local_callback_allowed() or not broker_allowed("FYERS"):
        return
    st.markdown("#### Quick FYERS renewal")
    st.caption("One-time FYERS dashboard setup: set your non-trading app redirect URL to "
               + local_oauth.CALLBACK + " if FYERS accepts this local address. "
               "After signing in, CCS captures the authorization code and verifies the token automatically.")
    if st.button("Start fresh FYERS login", key="fyers_quick_restart", use_container_width=True):
        reset_fyers_login_attempt(st.session_state)
        st.rerun()
    try:
        state, url = local_oauth.prepare(credentials, vault, st.session_state.get("_fyers_local_state"))
        st.session_state["_fyers_local_state"] = state
        st.link_button("Authorize FYERS · automatic return ↗", url, type="primary", use_container_width=True)
        st.caption("Daily FYERS confirmation may still be required. Keep CCS running; use the returned browser tab.")
    except FyersDataError as exc:
        st.warning(str(exc))


def _render_fyers_return_recovery(message):
    st.session_state["_fyers_callback_error"] = message
    st.error(message)
    st.caption("Start a fresh login in CCS. Your saved credentials are unchanged.")
    if st.button("Return to CCS / log in again", key="fyers_callback_retry",
                 type="primary", use_container_width=True):
        reset_fyers_login_attempt(st.session_state)
        st.session_state["ccs_home_fyers_unlock"] = True
        st.session_state["ccs_selective_page"] = "◎ OTM CE Home" if sys.platform != "win32" else "⚙ Settings"
        st.rerun()


def handle_fyers_local_return():
    if "auth_code" not in st.query_params and "state" not in st.query_params:
        error = st.session_state.get("_fyers_callback_error")
        if error:
            if connected_fyers():
                st.session_state.pop("_fyers_callback_error", None)
            else:
                _render_fyers_return_recovery(error)
        return
    states = st.query_params.get_all("state")
    codes = st.query_params.get_all("auth_code")
    allow = _local_callback_allowed() and broker_allowed("FYERS")
    try:
        copy_url = local_oauth.copy_return_url(states, codes, allow=allow)
    except FyersDataError as exc:
        st.query_params.clear()
        _render_fyers_return_recovery(str(exc))
        return
    if copy_url:
        # Local-only handoff. Never send an authorization code to third-party scripts.
        from html import escape
        from streamlit.components.v1 import html
        st.markdown("## FYERS authorization returned")
        st.caption("Copy the return URL, then switch to your original CCS Home tab and paste it into the authorization bar.")
        html("""<div style="font:16px system-ui;color:#20252c;background:#fff;border-radius:12px;padding:10px">
<button id="copy" type="button" style="width:100%;min-height:56px;border:0;border-radius:12px;background:#174f3d;color:#fff;font:600 18px system-ui;cursor:pointer">Copy authorization URL</button>
<textarea id="value" readonly aria-label="Authorization URL" style="width:100%;box-sizing:border-box;margin-top:10px;padding:8px;background:#f2f3f7;color:#20252c;border:1px solid #cdd3dc;border-radius:8px;font:13px system-ui" rows="3">""" + escape(copy_url) + """</textarea>
<p id="status" role="status" style="font-size:14px;margin:8px 0">Return to the original CCS Home tab after copying.</p>
<script>
const field=document.getElementById('value'),status=document.getElementById('status');
document.getElementById('copy').addEventListener('click',async()=>{
 let ok=false;
 try{await navigator.clipboard.writeText(field.value);ok=true}catch(e){
 field.focus();field.select();field.setSelectionRange(0,field.value.length);
 try{ok=document.execCommand('copy')}catch(e){}
 }
 status.textContent=ok?'Copied. Paste into the CCS Home authorization bar.':'URL selected. Use your phone’s Copy action.';
});
</script></div>""", height=220)
        if st.button("Return to CCS", key="fyers_copy_return_home", use_container_width=True):
            st.query_params.clear()
            st.session_state["ccs_selective_page"] = "◎ OTM CE Home"
            st.rerun()
        st.stop()
    st.query_params.clear()
    try:
        access, vault, secret = local_oauth.consume(
            states, codes, windows_credentials=read_app_from_vault() if sys.platform == "win32" else None,
            allow=_local_callback_allowed() and broker_allowed("FYERS"))
        st.session_state["_fyers_access"] = access
        try:
            if vault is not None:
                st.session_state["_fyers_mobile_vault"] = vault
                vault.save_access(access, secret)
            else:
                save_access_to_vault(access)
            st.session_state["_fyers_session_note"] = "FYERS verified and saved. No token copying required."
        except (FyersDataError, VaultError):
            st.session_state["_fyers_session_note"] = "FYERS verified for this session; secure storage unavailable."
        reset_fyers_login_attempt(st.session_state)
        st.session_state.pop("ccs_home_fyers_unlock", None)
        st.session_state["fno_fyers_select_on_next_run"] = True
        st.session_state["ccs_selective_page"] = "◎ OTM CE Home"
        st.success(st.session_state["_fyers_session_note"])
    except (FyersDataError, VaultError) as exc:
        _render_fyers_return_recovery(str(exc))


def render_fyers_settings():
    st.markdown("### FYERS · read-only market data")
    if not broker_allowed("FYERS"):
        st.caption(
            "FYERS is paused. Select FYERS above as the ONLY active broker "
            "to authenticate. Its saved App ID, Secret and valid token "
            "remain in their existing supported secure vault or browser session."
        )
        return
    st.caption(
        "FYERS supplies market quotes and genuine CE/PE option chains. "
        "Dhan is a separate connection; FYERS cannot place orders from this app. "
        "A non-trading API app requires no static IP. Sign in with FYERS daily "
        "after its 6:30 AM IST access-token expiry."
    )
    st.markdown(
        "[Create a non-trading FYERS app]"
        "(https://fyers.in/web/api-dashboard/user-apps) · "
        "App name: **Covered Call Strategy Builder** · "
        "Manual fallback redirect URL: `https://trade.fyers.in/api-login/redirect-uri/index.html`"
    )
    windows = sys.platform == "win32"
    vault = st.session_state.get("_fyers_mobile_vault") if not windows else None
    existing = read_app_from_vault() if windows else (vault.credentials() if vault else None)
    if not windows:
        if vault:
            st.success("Mobile credential vault unlocked · saved App ID and Secret available.")
        elif mobile_vault_exists():
            st.info("Saved FYERS credentials found. Unlock once in this CCS session.")
            with st.form("fyers_mobile_unlock", clear_on_submit=True):
                password = st.text_input("Vault passphrase", type="password",
                                         autocomplete="current-password")
                unlock = st.form_submit_button("Unlock saved FYERS", type="primary")
            st.caption("You can use your Android password manager to fill this passphrase, with fingerprint/device unlock if supported and enabled.")
            if unlock:
                try:
                    vault = MobileVault.unlock(password)
                    st.session_state["_fyers_mobile_vault"] = vault
                    for key in ("fyers_local_app_id", "fyers_local_app_secret",
                                "_fyers_pending_app", "_fyers_pending_secret", "_fyers_oauth_state"):
                        st.session_state.pop(key, None)
                    st.session_state.pop("_fyers_access", None)
                    st.session_state.pop("_fyers_session_note", None)
                    access = vault.access()
                    if access:
                        st.session_state["_fyers_access"] = access
                        st.session_state["fno_fyers_select_on_next_run"] = True
                        st.session_state["_fyers_session_note"] = "Unexpired token restored from encrypted mobile vault."
                    st.rerun()
                except VaultError as exc:
                    st.error(str(exc))
            if not st.checkbox("Use different credentials for this session instead", key="fyers_mobile_temporary"):
                return
        else:
            st.caption("Save your FYERS App ID and Secret once in an encrypted vault. No Windows credential manager needed.")
    if existing and not connected_fyers():
        render_fyers_quick_authorize(existing, vault)
    if vault:
        if not connected_fyers() and not st.session_state.get("_fyers_oauth_state"):
            prepare_saved_login(st.session_state, vault.credentials())
        st.caption("Saved App ID: " + existing[0] + " · App Secret saved")
    credentials_panel = st.expander("Edit saved App ID / Secret", expanded=False) if vault else st.container()
    with credentials_panel:
        app_id = st.text_input(
            "FYERS App ID (ends in -100)",
            value=existing[0] if existing else "",
            key="fyers_local_app_id", max_chars=50,
        ).strip()
        entered_secret = st.text_input(
            "FYERS App Secret · blank uses your secure saved secret" if (windows or existing) else "FYERS App Secret",
            value="", type="password", key="fyers_local_app_secret",
            help="Stored secrets are never re-sent to the browser. "
                 "Type for first-time setup or replacement; unlock saved credentials when available.",
        )
        app_secret = (entered_secret or
                      (existing[1] if existing and existing[0] == app_id else ""))
    if not windows:
        if vault:
            with st.expander("Manage saved FYERS credentials"):
                if st.button("Update saved App ID / Secret", key="fyers_mobile_update"):
                    try:
                        changed = (validate_app_id(app_id), _valid_secret(app_secret)) != vault.credentials()
                        vault.save_credentials(app_id, app_secret)
                        if changed:
                            from .position_alert_service import stop_if_active
                            stop_if_active()
                            local_oauth.cancel(st.session_state.pop("_fyers_local_state", None))
                            local_oauth.cancel(st.session_state.pop("ccs_home_copy_state", None))
                            for key in ("_fyers_access", "_fyers_pending_app", "_fyers_pending_secret", "_fyers_oauth_state"):
                                st.session_state.pop(key, None)
                        if changed:
                            prepare_saved_login(st.session_state, vault.credentials())
                            st.rerun()
                        st.success("Encrypted credentials saved.")
                    except (VaultError, FyersDataError) as exc:
                        st.error(str(exc))
                if st.checkbox("Confirm remove saved credentials", key="fyers_mobile_delete_confirm"):
                    if st.button("Delete encrypted FYERS vault", key="fyers_mobile_delete"):
                        try:
                            local_oauth.cancel(st.session_state.pop("_fyers_local_state", None))
                            local_oauth.cancel(st.session_state.pop("ccs_home_copy_state", None))
                            from .position_alert_service import stop_if_active
                            stop_if_active()
                            vault.forget()
                            for key in ("_fyers_mobile_vault", "_fyers_access", "_fyers_pending_app",
                                        "_fyers_pending_secret", "_fyers_oauth_state",
                                        "fyers_local_app_id", "fyers_local_app_secret"):
                                st.session_state.pop(key, None)
                            st.rerun()
                        except VaultError as exc:
                            st.error(str(exc))
        elif not mobile_vault_exists():
            with st.expander("Save FYERS credentials on this phone", expanded=True):
                st.caption("Choose a strong passphrase (at least 10 characters). Enter it once after a new CCS session. It is not saved; forgetting it means recreating the vault.")
                with st.form("fyers_mobile_create", clear_on_submit=True):
                    password = st.text_input("Create vault passphrase", type="password", autocomplete="new-password")
                    confirmation = st.text_input("Confirm vault passphrase", type="password", autocomplete="new-password")
                    save = st.form_submit_button("Save encrypted FYERS credentials")
                if save:
                    try:
                        if password != confirmation:
                            raise VaultError("Passphrases do not match.")
                        vault = MobileVault.create(password, app_id, app_secret)
                        st.session_state["_fyers_mobile_vault"] = vault
                        st.session_state.pop("fyers_local_app_secret", None)
                        st.rerun()
                    except (VaultError, FyersDataError) as exc:
                        st.error(str(exc))
    col1, col2 = st.columns([1, 1]) if windows else (st.container(), st.container())
    with col1:
        if windows and st.button("Save in Windows Credential Manager", key="fyers_save_keys",
                     use_container_width=True):
            try:
                save_app_to_vault(app_id, app_secret)
                st.success("FYERS app settings saved securely on this Windows user account.")
            except FyersDataError as exc:
                st.warning(str(exc))
    with col2:
        if not vault and st.button("1 · Begin FYERS login", key="fyers_start_login",
                     type="primary", use_container_width=True):
            try:
                prepare_saved_login(st.session_state, (app_id, app_secret))
            except FyersDataError as exc:
                st.error(str(exc))
    pending_app = st.session_state.get("_fyers_pending_app")
    state = st.session_state.get("_fyers_oauth_state")
    if pending_app and state:
        login_url = authorization_url(pending_app, state)
        if vault:
            st.markdown("#### Renew FYERS session")
        st.link_button(
            "Authorize FYERS ↗" if vault else "2 · Open secure FYERS login (new browser tab)",
            url=login_url,
            use_container_width=True,
        )
        if st.button("Restart authorization", key="fyers_mobile_restart_oauth", use_container_width=True):
            credentials = (pending_app, st.session_state["_fyers_pending_secret"])
            reset_fyers_login_attempt(st.session_state)
            prepare_saved_login(st.session_state, credentials)
            st.rerun()
        with st.expander("Login button not opening? Copy the login link", expanded=not windows):
            st.caption("Use the copy icon, open a new Chrome tab, paste the link and sign in. Keep this CCS tab open.")
            st.code(login_url, language=None)
        st.caption(
            "After signing in to FYERS, copy the FULL address from the "
            "FYERS redirect browser tab (including auth_code and state). "
            "Paste it below in this same CCS tab, not in chat or GitHub."
        )
        redirected = st.text_input(
            "Paste full FYERS redirect URL" if vault else "3 · Paste full FYERS redirect URL",
            type="password", key="fyers_redirect_return", autocomplete="off",
        )
        if st.button("Connect FYERS" if vault else "4 · Connect FYERS market data", key="fyers_finish_login",
                     type="primary", use_container_width=True):
            try:
                code = parse_authorization_return(redirected, state)
                access = exchange_code(
                    pending_app, st.session_state["_fyers_pending_secret"], code,
                )
                st.session_state["_fyers_access"] = access
                st.session_state["fno_fyers_select_on_next_run"] = True
                try:
                    if windows:
                        save_access_to_vault(access)
                        note = "Connected and token stored in Windows Credential Manager."
                    elif vault:
                        vault.save_access(access, st.session_state["_fyers_pending_secret"])
                        note = "Connected and token stored in encrypted mobile vault."
                    else:
                        raise VaultError("Mobile vault is not unlocked.")
                    st.session_state["_fyers_session_note"] = note
                except (FyersDataError, VaultError):
                    st.session_state["_fyers_session_note"] = (
                        "Connected for this browser session only. Secure storage unavailable."
                    )
                for key in (
                    "_fyers_pending_app", "_fyers_pending_secret",
                    "_fyers_oauth_state", "fyers_redirect_return", "fyers_local_app_secret",
                ):
                    st.session_state.pop(key, None)
                st.rerun()
            except FyersDataError as exc:
                st.error(str(exc))
                st.caption("Use Restart authorization above for a new login URL.")
    access = connected_fyers()
    if access:
        st.success(
            "✓ FYERS data-only session connected · token expires "
            f"{access.expires_at.astimezone(IST).strftime('%d %b %Y %I:%M %p')} IST"
        )
        if st.session_state.get("_fyers_session_note"):
            st.caption(st.session_state["_fyers_session_note"])
        if st.button("Test FYERS TCS quote (read-only)", key="fyers_verify_quote"):
            try:
                quotes = fetch_cash_quotes(access, ["TCS"])
                value = quotes.get("TCS")
                if value:
                    st.success(f"FYERS TCS stock quote available · ₹{value.price} · {value.timestamp}")
                else:
                    st.warning("FYERS authorized; TCS stock quote not returned.")
            except FyersDataError as exc:
                st.warning(str(exc))
        disconnect_label = "Disconnect and forget FYERS credentials on this device" if (windows or vault) else "Disconnect this FYERS session"
        if st.button(disconnect_label,
                     key="fyers_remove_connection",
                     help="Stops local FYERS scanning and forgets the saved "
                          "credentials. Existing broker-issued tokens are not revoked."):
            from .position_alert_service import stop_if_active
            stop_if_active()
            refresh = st.session_state.get("ccs_mobile_refresh_job") or {}
            if refresh.get("cancel"):
                refresh["cancel"].set()
            chain = st.session_state.get("fno_fyers_chain_job") or {}
            if chain.get("cancel"):
                chain["cancel"].set()
            technical_job = st.session_state.get("fno_technical_job") or {}
            if st.session_state.get("fno_price_provider") == "FYERS" and technical_job.get("stop"):
                technical_job["stop"].set()
            for key in ("fno_fyers_cash_snapshot", "fno_fyers_chain_snapshot"):
                st.session_state.pop(key, None)
            local_oauth.cancel(st.session_state.pop("_fyers_local_state", None))
            local_oauth.cancel(st.session_state.pop("ccs_home_copy_state", None))
            if windows:
                forget_vault()
            elif vault:
                try:
                    vault.forget()
                except VaultError as exc:
                    st.error(str(exc))
                    return
                st.session_state.pop("_fyers_mobile_vault", None)
            st.session_state.pop("_fyers_access", None)
            st.session_state.pop("_fyers_session_note", None)
            st.session_state.pop("fyers_local_app_id", None)
            st.session_state.pop("fyers_local_app_secret", None)
            st.session_state["fno_fyers_disconnect_next_run"] = True
            st.rerun()
    else:
        st.caption("FYERS not connected yet. NSE EOD remains available as the fallback.")


def _scope(access: FyersAccess, symbols: list[str], expiry: str = "") -> str:
    value = "|".join(sorted(set(symbols)))
    return sha256((access.app_id + ":" + access.token + ":" + expiry
                   + ":" + value).encode()).hexdigest()


def _start_fyers_quotes(access: FyersAccess, symbols: list[str], *, force=False) -> str:
    key = _scope(access, symbols)
    job = st.session_state.get("fno_fyers_cash_job")
    if job and not job["future"].done():
        return key
    cached = st.session_state.get("fno_fyers_cash_snapshot") or {}
    if (not force and cached.get("key") == key and
            (datetime.now(timezone.utc) - cached["at"]).total_seconds() < 300):
        return key
    st.session_state["fno_fyers_cash_job"] = {
        "key": key,
        "future": _fyers_pool().submit(fetch_cash_quotes, access, list(symbols)),
    }
    return key


@st.fragment(run_every="3s")
def _fyers_quotes_heartbeat():
    job = st.session_state.get("fno_fyers_cash_job")
    if not job or not job["future"].done():
        return
    try:
        quotes = job["future"].result()
        st.session_state["fno_fyers_cash_snapshot"] = {
            "key": job["key"], "quotes": quotes,
            "at": datetime.now(timezone.utc),
            "error": "",
        }
    except FyersDataError as exc:
        st.session_state["fno_fyers_cash_snapshot"] = {
            "key": job["key"], "quotes": {},
            "at": datetime.now(timezone.utc),
            "error": str(exc),
        }
    except Exception:
        st.session_state["fno_fyers_cash_snapshot"] = {
            "key": job["key"], "quotes": {},
            "at": datetime.now(timezone.utc),
            "error": "Unexpected FYERS cash-data error.",
        }
    st.session_state.pop("fno_fyers_cash_job", None)
    st.rerun(scope="app")


def fyers_cash_prices(symbols: list[str], *, force=False) -> dict:
    access = connected_fyers()
    if not access:
        return {}
    key = _start_fyers_quotes(access, symbols, force=force)
    _fyers_quotes_heartbeat()
    snap = st.session_state.get("fno_fyers_cash_snapshot") or {}
    if snap.get("key") == key:
        if snap.get("error"):
            st.caption("FYERS stock quotes: " + snap["error"])
        return snap.get("quotes") or {}
    if st.session_state.get("fno_fyers_cash_job"):
        st.caption("FYERS cash quotes · loading automatically…")
    return {}


def _fyers_chain_worker(access: FyersAccess, symbols: list[str],
                        expiry: str, updates: SimpleQueue, cancel: Event):
    found, failed, count = {}, {}, 0
    try:
        expiry_epoch, expiry_day = resolve_expiry_timestamp(
            access, expiry, probe=symbols[0],
        )
        updates.put({"expiry_date": expiry_day})
    except FyersDataError as exc:
        updates.put({"fatal": str(exc), "complete": True})
        return
    for sym in symbols:
        if cancel.is_set():
            updates.put({"complete": True, "cancelled": True})
            return
        try:
            call, straddle = fetch_chain(access, sym, expiry, expiry_epoch)
            entry = {"symbol": sym, "call": call, "straddle": straddle}
            updates.put(entry)
        except FyersDataError as exc:
            count += 1
            if count <= 3:
                updates.put({"error": f"{sym}: {exc}"})
            if "limit" in str(exc).lower() or "unauthorized" in str(exc).lower() or "expired" in str(exc).lower():
                updates.put({"fatal": str(exc), "complete": True})
                return
        except Exception:
            count += 1
        finally:
            updates.put({"step": 1})
    updates.put({"complete": True})


def _start_fyers_chain(access: FyersAccess, symbols: list[str],
                       expiry: str, *, force=False) -> str:
    key = _scope(access, symbols, expiry)
    job = st.session_state.get("fno_fyers_chain_job")
    if job and not job["future"].done():
        if force and job["key"] != key:
            job["cancel"].set()
        return key
    previous = st.session_state.get("fno_fyers_chain_snapshot") or {}
    if previous.get("key") == key and not force:
        return key
    updates, cancel = SimpleQueue(), Event()
    future = _fyers_pool().submit(
        _fyers_chain_worker, access, list(symbols), expiry, updates, cancel,
    )
    st.session_state["fno_fyers_chain_job"] = {
        "key": key, "future": future, "updates": updates, "cancel": cancel,
    }
    st.session_state["fno_fyers_chain_snapshot"] = {
        "key": key, "expiry": expiry, "symbols": tuple(symbols),
        "calls": {}, "straddles": {}, "total": len(symbols),
        "processed": 0, "errors": [], "complete": False, "expiry_date": "",
    }
    return key


@st.fragment(run_every="3s")
def _fyers_chain_heartbeat():
    job = st.session_state.get("fno_fyers_chain_job")
    if not job:
        return
    snap = st.session_state.get("fno_fyers_chain_snapshot") or {}
    if job["key"] != snap.get("key"):
        return
    updated = False
    queue = job["updates"]
    while not queue.empty():
        event = queue.get_nowait()
        updated = True
        if "step" in event:
            snap["processed"] += event["step"]
        if "symbol" in event:
            if event["call"] is not None:
                snap["calls"][event["symbol"]] = event["call"]
            if event["straddle"] is not None:
                snap["straddles"][event["symbol"]] = event["straddle"]
        if "error" in event and len(snap["errors"]) < 3:
            snap["errors"].append(event["error"])
        if "fatal" in event:
            snap["errors"].append(event["fatal"])
        if "expiry_date" in event:
            snap["expiry_date"] = event["expiry_date"]
        if "complete" in event:
            snap["complete"] = True
    if job["future"].done():
        snap["complete"] = True
        try:
            job["future"].result()
        except Exception:
            if len(snap["errors"]) < 3:
                snap["errors"].append("FYERS option chain worker stopped unexpectedly.")
        st.session_state.pop("fno_fyers_chain_job", None)
        updated = True
    if updated:
        st.rerun(scope="app")


def fyers_chain_calls(available, expiry: str, *, force=False,
                      page="home") -> dict:
    access = connected_fyers()
    if not access:
        return {}
    symbols = sorted({x.entry.symbol for x in available if expiry in x.entry.lots})
    if not symbols:
        return {}
    key = _start_fyers_chain(access, symbols, expiry, force=force)
    _fyers_chain_heartbeat()
    snap = st.session_state.get("fno_fyers_chain_snapshot") or {}
    if snap.get("key") != key:
        st.caption("FYERS option chain · waiting for previous scan to stop…")
        return {}
    st.caption(
        f"FYERS stock option chain · {snap['processed']}/{snap['total']} checked · "
        f"{len(snap['calls'])} genuine +5% CE premiums · "
        f"{len(snap['straddles'])} ATM straddles · "
        f"{'complete' if snap['complete'] else 'scanning'}"
    )
    if snap.get("errors"):
        with st.expander("FYERS scan diagnostics", expanded=False):
            for error in snap["errors"]:
                st.caption(error)
    if st.button("↻ Refresh FYERS option chains", key=f"fyers_chain_refresh_{page}",
                 disabled=bool(st.session_state.get("fno_fyers_chain_job"))):
        _start_fyers_chain(access, symbols, expiry, force=True)
        st.rerun()
    if st.session_state.get("fno_fyers_chain_job"):
        if st.button("■ Stop FYERS scan", key=f"fyers_chain_stop_{page}"):
            st.session_state["fno_fyers_chain_job"]["cancel"].set()
    return snap.get("calls") or {}


def render_fyers_straddles(available, expiry: str):
    if not broker_allowed("FYERS"):
        st.caption("FYERS not selected. Choose FYERS as active broker to see its options.")
        return
    snap = st.session_state.get("fno_fyers_chain_snapshot") or {}
    stocks = {x.entry.symbol: x.entry.lots.get(expiry) for x in available}
    access = connected_fyers()
    symbols = sorted(sym for sym, lot in stocks.items() if lot)
    matching = bool(
        access and symbols and snap.get("expiry") == expiry
        and snap.get("key") == _scope(access, symbols, expiry)
    )
    # Do not reuse a previously authorized token's option prices, and do not
    # display stale strike rows from a different expiry or stock universe.
    values = (snap.get("straddles") or {}) if matching else {}
    rows = []
    for ticker, x in values.items():
        if ticker not in stocks or not stocks[ticker]:
            continue
        rows.append({
            "Stock": ticker, "ATM strike (₹)": float(x.strike),
            "Cash LTP (₹)": float(x.underlying_ltp),
            "CE LTP (₹)": float(x.call_ltp), "PE LTP (₹)": float(x.put_ltp),
            "Straddle (%)": float(x.premium_pct),
            "CE+PE (₹)": float(x.call_ltp + x.put_ltp),
            "Gross/lot (₹)": float((x.call_ltp + x.put_ltp) * stocks[ticker]),
        })
    st.markdown("#### FYERS ATM straddles · same-snapshot CE + PE")
    if rows:
        frame = pd.DataFrame(rows).sort_values("Straddle (%)", ascending=False)
        from .table_layout import financial_column_config
        st.dataframe(frame, hide_index=True, use_container_width=True,
                     column_config=financial_column_config(frame),height=min(470, 48 + len(frame) * 37))
    else:
        st.caption("Waiting for a real, matching FYERS CE+PE strike. No synthetic premiums.")
    st.caption("FYERS LTP may be stale outside market hours; not executable quotes.")
