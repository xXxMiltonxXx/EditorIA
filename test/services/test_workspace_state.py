"""A browser reload keeps the view and the drafts (new session, same URL)."""
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from app.config import config
from app.services import channels
from app.services import material as _material  # noqa: F401  (loads moviepy first)

WEBUI_MAIN = Path(__file__).parent.parent.parent / "webui" / "Main.py"
STORIES = ":material/live_tv: Channels: stories & characters"


def _app(query: dict | None = None) -> AppTest:
    app = AppTest.from_file(str(WEBUI_MAIN), default_timeout=60)
    app.session_state["ui_language"] = "en"
    for key, value in (query or {}).items():
        app.query_params[key] = value
    return app


def test_reload_returns_to_stories_with_the_premise():
    channels.create("Pituzo")  # stories are written inside a channel
    with patch.object(config, "try_save_config", return_value=True):
        first = _app()
        first.run()
        first.session_state["app_mode_pick"] = STORIES
        first.run()
        next(a for a in first.text_area if a.key == "story_premise").set_value("A cat finds a map").run()
        assert first.query_params.get("mode") == "stories"

        # Reload: a brand new session that only keeps the URL.
        second = _app({key: value for key, value in first.query_params.items()})
        second.run()
        assert not second.exception
        assert any(button.key == "story_write" for button in second.button)  # stories view
        assert next(a for a in second.text_area if a.key == "story_premise").value == "A cat finds a map"


def test_reload_keeps_the_studio_topic():
    with patch.object(config, "try_save_config", return_value=True):
        first = _app()
        first.run()
        next(a for a in first.text_area if a.key == "video_subject").set_value("La ola de frío").run()
        second = _app({"ws": first.query_params["ws"]})  # reload keeps the URL
        second.run()
        assert next(a for a in second.text_area if a.key == "video_subject").value == "La ola de frío"
        assert "mode" not in second.query_params  # the studio keeps a clean URL


def test_a_fresh_visit_starts_clean_and_tabs_do_not_mix():
    with patch.object(config, "try_save_config", return_value=True):
        first = _app()
        first.run()
        next(a for a in first.text_area if a.key == "video_subject").set_value("Draft of tab one").run()
        # Opening the app again without the tab's URL is a new, empty workspace.
        other = _app()
        other.run()
        assert next(a for a in other.text_area if a.key == "video_subject").value == ""
        assert other.query_params["ws"] != first.query_params["ws"]
