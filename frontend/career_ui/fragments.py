"""Session-only read snapshots for controls inside one page's fragments."""
import hashlib

import streamlit as st


def fragment_data(name, load, *, refresh=False, revision=None):
    """Reuse reads during local edits; page reloads, identities and mutations invalidate them.

    Authentication still happens on the backend for every request. This is never
    a process-wide cache and never stores failed reads.
    """
    user = st.session_state.get("auth_user") or {}
    token = st.session_state.get("access_token") or ""
    owner = (user.get("id", user.get("username")), hashlib.sha256(token.encode()).hexdigest())
    scope = (owner, st.session_state.get("ui_page_revision", 0), revision)
    key = "ui_fragment_data_" + name
    cached = st.session_state.get(key)
    if refresh or cached is None or cached["scope"] != scope:
        value = load()
        cached = {"scope": scope, "value": value}
        st.session_state[key] = cached
    return cached["value"]


def invalidate_fragment_data(name):
    st.session_state.pop("ui_fragment_data_" + name, None)
