"""Streamlit UI for the local authenticated console."""
import os
import time
import streamlit as st
from . import local_terminal as local

STATUS="ccs_terminal_status"
NONCE="ccs_terminal_frame_nonce"


@st.fragment(run_every="15s")
def terminal_watchdog():
    if os.name!="posix" or not local.enrolled():
        return
    previous=st.session_state.get(STATUS)
    before=local.health()
    current=local.recover() if before=="stopped" else before
    st.session_state[STATUS]=current
    recovered=before=="stopped" and current=="ready"
    changed=previous is not None and previous!=current
    if recovered or changed:
        if recovered or current=="ready":
            st.session_state[NONCE]=time.monotonic_ns()
        if st.session_state.get("ccs_selective_page")=="Terminal":
            st.rerun(scope="app")


def render_terminal():
    from streamlit.components.v1 import iframe
    with st.container(key="ccs_embedded_terminal"):
        st.subheader("Local Terminal")
        current=local.recover() if local.enrolled() else local.health()
        st.session_state[STATUS]=current
        if current=="ready":
            st.success("Local terminal available · password protected")
        else:
            messages={
                "stopped":"Terminal is stopped. Enable automatic recovery below.",
                "not_enrolled":"Automatic recovery needs one-time password setup.",
                "missing":"ttyd is not installed or available on PATH.",
                "unexpected":"Port 7681 responded without the expected authentication. CCS will not replace it.",
                "unreachable":"Local terminal did not respond. Check its process.",
                "failed":"Terminal launch failed. See the private recovery log in Termux.",
                "retry_wait":"Waiting briefly before the next recovery attempt.",
                "starting":"Terminal is starting. The watchdog will check again.",
            }
            st.warning(messages.get(current,"Local terminal unavailable."))
        if st.button("Reconnect terminal" if current=="ready" else "Recover / retry",
                     key="ccs_terminal_reconnect",use_container_width=True):
            st.session_state[NONCE]=time.monotonic_ns()
            st.rerun()
        if local.enrolled():
            st.caption("Automatic recovery enabled · checks every 15 seconds while CCS is open.")
        else:
            st.caption("Automatic recovery not configured. Enroll once from your local shell using the deployment instructions.")
        st.markdown("""<style>
.stApp .st-key-ccs_embedded_terminal {width:100%;min-width:0}
.stApp .st-key-ccs_embedded_terminal iframe {
display:block;width:100%!important;max-width:100%!important;
height:clamp(260px,calc(100dvh - 265px),800px)!important;
border:0;border-radius:10px;background:#101214}
</style>""",unsafe_allow_html=True)
        if current=="ready":
            nonce=st.session_state.get(NONCE,0)
            iframe(local.URL+"?ccs_reconnect="+str(nonce),height=540,scrolling=False)
            st.caption("If Chrome blocks embedded authentication, authenticate once in the local browser and return here. Reconnect reloads the console, not a running shell process.")
        else:
            st.caption("No blank console: recovery status is shown here instead.")
