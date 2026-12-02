"""
A password for the admin screen, for when it runs on a server anyone can reach.

On a personal computer nothing changes: with no password set, the screen opens as always. On a server, set
``MPT_ADMIN_PASSWORD`` (and ``MPT_REQUIRE_PASSWORD=1``, which makes a missing password a hard stop instead of an open
door). Nothing of the screen is drawn until the password is right. Wrong tries are slowed down and then blocked for a
minute, for the whole server, so a script cannot guess one after another.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import threading
import time

import streamlit as st

_WINDOW = 60.0
_MAX_FAILS = 5
_fails: list[float] = []
_lock = threading.Lock()


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def _blocked() -> bool:
    now = time.time()
    with _lock:
        _fails[:] = [stamp for stamp in _fails if now - stamp < _WINDOW]
        return len(_fails) >= _MAX_FAILS


def _pause(seconds: float) -> None:
    time.sleep(seconds)


def _failed() -> None:
    with _lock:
        _fails.append(time.time())
    _pause(1.0)  # every wrong try costs a second


def check(candidate: str, expected: str) -> bool:
    return hmac.compare_digest(_digest(candidate), _digest(expected))


def required() -> bool:
    return bool(os.environ.get("MPT_ADMIN_PASSWORD", "")) or os.environ.get("MPT_REQUIRE_PASSWORD") == "1"


def require_login() -> None:
    """Stops the page here unless the visitor is in. Call it first thing, before drawing anything."""
    if not required() or st.session_state.get("_admin_ok"):
        return
    password = os.environ.get("MPT_ADMIN_PASSWORD", "")
    if not password:
        st.error("Este servidor exige contraseña pero no tiene ninguna: define MPT_ADMIN_PASSWORD. / "
                 "This server requires a password but has none: set MPT_ADMIN_PASSWORD.")
        st.stop()
    st.markdown("### Granja de clips")
    with st.form("admin_login"):
        typed = st.text_input("Contraseña / Password", type="password")
        sent = st.form_submit_button("Entrar / Enter", type="primary")
    if sent:
        if _blocked():
            st.error("Demasiados intentos. Espera un minuto. / Too many tries. Wait a minute.")
        elif check(typed, password):
            st.session_state["_admin_ok"] = True
            st.rerun()
        else:
            _failed()
            st.error("Contraseña incorrecta. / Wrong password.")
    st.stop()
