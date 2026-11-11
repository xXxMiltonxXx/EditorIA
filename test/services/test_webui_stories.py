"""Stories mode in the real WebUI script."""
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from app.config import config
from app.services import material as _material  # noqa: F401  (loads moviepy first)

WEBUI_MAIN = Path(__file__).parent.parent.parent / "webui" / "Main.py"


def test_stories_mode_opens_and_paid_actions_need_a_connection():
    with patch.object(config, "try_save_config", return_value=True), \
            patch.dict(config.app, {"higgsfield_key_id": "", "higgsfield_key_secret": ""}):
        app = AppTest.from_file(str(WEBUI_MAIN), default_timeout=60)
        app.session_state["ui_language"] = "en"
        app.run()
        app.session_state["app_mode_pick"] = "📖 Stories & characters"
        app.run()
        assert not app.exception
        write = next(button for button in app.button if button.key == "story_write")
        assert write.disabled  # no premise yet
        next(area for area in app.text_area if area.key == "story_premise").set_value("A cat finds a map").run()
        assert not next(button for button in app.button if button.key == "story_write").disabled
        # Studio widgets are not drawn while the stories workspace is open.
        assert all(button.key != "generate_video_button" for button in app.button)
