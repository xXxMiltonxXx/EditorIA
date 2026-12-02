"""The farm on a server: a password in front of the admin screen, and settings that come from the environment."""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest
from streamlit.testing.v1 import AppTest

from app import farm_hub, server_boot
from app.config import config
from app.services import farm
from test.services.test_webui_channels import NO_ENV, NO_KEYS, WEBUI_MAIN
from webui import admin_gate

SERVER = {"MPT_ADMIN_PASSWORD": "correct horse battery", "MPT_REQUIRE_PASSWORD": "1"}


@pytest.fixture(autouse=True)
def fresh_gate():
    admin_gate._fails.clear()
    with patch("webui.admin_gate._pause"):  # a wrong try costs a second: not in the tests (and never time.sleep itself)
        yield
    admin_gate._fails.clear()


def _env(extra):
    """The settings of a server, with the app's own configuration kept apart (as the other screen tests do): without
    it the first run of the whole studio reaches for services that are not there and takes minutes."""
    from contextlib import ExitStack

    stack = ExitStack()
    stack.enter_context(patch.dict(os.environ, extra))
    stack.enter_context(patch.dict(os.environ, NO_ENV))
    stack.enter_context(patch.dict(config.app, NO_KEYS))
    stack.enter_context(patch.object(config, "try_save_config", return_value=True))
    stack.enter_context(patch.object(config, "save_config", return_value=None))
    return stack


def _open():
    app = AppTest.from_file(str(WEBUI_MAIN), default_timeout=120)
    app.session_state["ui_language"] = "en"
    app.run()
    return app


def _login(app, text):
    next(i for i in app.text_input if "assword" in i.label).set_value(text)
    next(b for b in app.button if b.label.startswith("Entrar")).click()
    app.run()


def test_on_a_personal_computer_there_is_no_password_and_nothing_changes():
    with _env({k: "" for k in SERVER}):
        assert admin_gate.required() is False
        app = _open()
        assert not app.exception and not any("assword" in i.label for i in app.text_input)


def test_the_screen_draws_nothing_until_the_password_is_right():
    with _env(SERVER):
        app = _open()
        assert any("assword" in i.label for i in app.text_input)
        assert not [b for b in app.button if b.key and str(b.key).startswith("nav-")]  # the workspace is not even drawn
        _login(app, "wrong")
        assert any("Wrong password" in e.value for e in app.error) and not app.exception
        assert any("assword" in i.label for i in app.text_input)
        _login(app, "correct horse battery")
        assert not app.exception and not any("assword" in i.label for i in app.text_input)  # in: the screen goes on


def test_wrong_guesses_are_blocked_for_everyone_for_a_minute():
    with _env(SERVER):
        app = _open()
        for _ in range(admin_gate._MAX_FAILS):
            _login(app, "nope")
        _login(app, "correct horse battery")  # even the right one waits: a script cannot guess one after another
        assert any("Too many tries" in e.value for e in app.error) and any("assword" in i.label for i in app.text_input)
        admin_gate._fails.clear()
        _login(app, "correct horse battery")
        assert not any("assword" in i.label for i in app.text_input)


def test_a_server_without_a_password_refuses_to_open_the_screen():
    with _env({"MPT_REQUIRE_PASSWORD": "1", "MPT_ADMIN_PASSWORD": ""}):
        app = _open()
        assert any("MPT_ADMIN_PASSWORD" in e.value for e in app.error)
        assert not any("assword" in i.label for i in app.text_input)  # no door to open: it is shut
    assert admin_gate.check("a", "a") and not admin_gate.check("a", "b")


def test_the_server_takes_its_settings_from_the_environment_and_clears_what_the_last_run_left():
    hub = os.path.join(farm._root(), "hub.json")
    open(hub, "w").write('{"pid": 1, "beat": 9999999999}')
    open(os.path.join(farm._root(), "hub.stop"), "w").write("stop")
    done = server_boot.apply({"RAILWAY_PUBLIC_DOMAIN": "farm.up.example.app", "MPT_NOTIFY_URL": "https://ntfy.sh/x",
                              "MPT_TELEGRAM_TOKEN": "1:ab", "MPT_TELEGRAM_CHAT": "42", "MPT_ADMIN_PASSWORD": "pw"})
    rules = farm.settings()
    assert rules["public_url"] == "https://farm.up.example.app" and rules["tunnel"] == "none" and rules["port"] == 8765
    assert rules["notify_url"] == "https://ntfy.sh/x" and rules["notify_telegram_chat"] == "42"
    assert not os.path.exists(hub) and not os.path.exists(os.path.join(farm._root(), "hub.stop"))
    assert not any("WARNING" in line for line in done)
    # An address set by hand wins over the host's own, and a missing password is called out loudly.
    done = server_boot.apply({"MPT_PUBLIC_URL": "https://granja.example.com", "RAILWAY_PUBLIC_DOMAIN": "other.app"})
    assert farm.public_url() == "https://granja.example.com" and any("WARNING: no MPT_ADMIN_PASSWORD" in line for line in done)
    with patch.dict(os.environ, {"MPT_REQUIRE_PASSWORD": "1", "MPT_ADMIN_PASSWORD": ""}):
        assert server_boot.main() == 1  # the container does not start open
    with patch.dict(os.environ, {"MPT_REQUIRE_PASSWORD": "1", "MPT_ADMIN_PASSWORD": "pw"}):
        assert server_boot.main() == 0


def test_the_router_keeps_host_and_websocket_headers_in_one_place():
    """nginx stops inheriting proxy_set_header from the server level as soon as a location sets one of its own. That
    once dropped Host on the screen's location: Streamlit then refused every websocket (403) and the page never drew."""
    import re
    from pathlib import Path

    text = (Path(__file__).resolve().parents[2] / "docker" / "nginx.conf.template").read_text(encoding="utf-8")
    for body in re.findall(r"location[^{]*\{([^}]*)\}", text):
        assert "proxy_set_header" not in body, "a location that sets its own headers loses Host: set them on the server"
    server = re.split(r"\n\s+location\s", text.split("server {", 1)[1], maxsplit=1)[0]
    for header in ("Host", "Upgrade", "Connection", "X-Forwarded-Proto"):
        assert f"proxy_set_header {header} " in server


def test_the_screen_does_not_offer_to_switch_a_supervised_hub_on_or_off():
    from test.services.test_webui_channels import WORKSPACE

    with patch.dict(os.environ, {"MPT_SERVER": "1", "MPT_REQUIRE_PASSWORD": "", "MPT_ADMIN_PASSWORD": ""}), \
            patch.dict(os.environ, NO_ENV), patch.dict(__import__("app.config", fromlist=["config"]).config.app, NO_KEYS), \
            patch.object(farm_hub, "status", return_value={"alive": True, "port": 8765, "notes": {}}):
        assert farm_hub.managed() is True
        from app.services import channels

        channels.create("Pituzo")
        app = AppTest.from_file(str(WEBUI_MAIN), default_timeout=60)
        app.session_state["ui_language"] = "en"
        app.session_state["workspace_section"] = "farm"
        app.run()
        app.session_state["app_mode_pick"] = WORKSPACE
        app.run()
        assert not app.exception
        assert "farm_power" not in {b.key for b in app.button}  # nothing to switch: the server does it
        assert any("always on" in c.value for c in app.caption)
