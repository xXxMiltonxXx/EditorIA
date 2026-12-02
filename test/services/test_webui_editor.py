"""Edit mode in the real WebUI script: entry button, editor view, back."""
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from streamlit.testing.v1 import AppTest

from app.config import config
from app.services import material as _material  # noqa: F401  (loads moviepy first)
from app.services import editor, video, web_media
from app.services import state as sm
from app.utils import utils

ROOT_DIR = Path(__file__).parent.parent.parent
WEBUI_MAIN = ROOT_DIR / "webui" / "Main.py"


@pytest.fixture
def editor_app(tmp_path, monkeypatch):
    tasks_dir = tmp_path / "storage" / "tasks"
    task_dir = tasks_dir / "edit-me"
    task_dir.mkdir(parents=True)
    clip = task_dir / "clip.mp4"
    subprocess.run(
        [video.get_ffmpeg_binary(), "-y", "-v", "error", "-f", "lavfi",
         "-i", "color=c=green:s=180x320:d=3:r=10", "-pix_fmt", "yuv420p", str(clip)],
        check=True,
    )
    (task_dir / "final-1.mp4").write_bytes(clip.read_bytes())
    (task_dir / "script.json").write_text(
        json.dumps({"script": "Hola.", "params": {"video_subject": "café"}}), encoding="utf-8"
    )
    video.save_timeline(
        str(task_dir / "timeline-1.json"),
        [{"source": str(clip), "start": 0, "end": 1.5, "duration": 1.5},
         {"source": str(clip), "start": 1.5, "end": 3, "duration": 1.5}],
    )
    editor.write_srt(str(task_dir / "subtitle.srt"), [{"start": 0, "end": 1.5, "text": "Hola café"}])

    monkeypatch.setattr(utils, "task_dir", lambda *args: str(tasks_dir.joinpath(*args)))
    monkeypatch.setattr(sm.state, "get_all_tasks", lambda *_args, **_kwargs: ([], 0))
    with patch.object(config, "try_save_config", return_value=True):
        app = AppTest.from_file(str(WEBUI_MAIN), default_timeout=60)
        app.run()
        yield app, task_dir


def _button(app, key):
    return next(button for button in app.button if button.key == key)


def test_edit_button_opens_the_editor_and_back_returns(editor_app):
    app, task_dir = editor_app
    _button(app, "monitor_open_editor").click()
    app.run()
    assert not app.exception
    assert app.session_state["editor_task_id"] == "edit-me"
    assert any(button.key == "editor_render" for button in app.button)
    # The live monitor plays small copies of the edited clips, one per clip.
    proxies = list((task_dir / "proxies").glob("*.mp4"))
    assert len(proxies) == 2 and all(path.stat().st_size > 0 for path in proxies)

    # Nothing edited yet: rendering again would only repeat the same video.
    assert _button(app, "editor_render").disabled

    _button(app, "editor_delete").click()
    app.run()
    assert not app.exception
    assert not _button(app, "editor_render").disabled
    saved = json.loads((task_dir / "editor.json").read_text(encoding="utf-8"))
    assert len(saved["clips"]) == 1

    _button(app, "editor_back").click()
    app.run()
    assert "editor_task_id" not in app.session_state
    assert any(button.key == "generate_video_button" for button in app.button)


def test_studio_options_survive_a_trip_to_the_editor(editor_app):
    app, _ = editor_app
    keys = ("subtitle_enabled", "video_motion", "bgm_ducking", "hook_title_enabled")
    with patch.dict(config.ui, {key: True for key in keys}):
        for key in keys:
            app.session_state[f"{key}_checkbox"] = True
        app.run()
        _button(app, "monitor_open_editor").click()
        app.run()
        _button(app, "editor_back").click()
        app.run()
        assert not app.exception
        assert {key: config.ui.get(key) for key in keys} == {key: True for key in keys}
        assert all(app.session_state[f"{key}_checkbox"] for key in keys)


def test_the_editor_inserts_a_commons_clip_and_keeps_its_credit(editor_app):
    app, task_dir = editor_app
    replacement = task_dir / "from-commons.mp4"
    replacement.write_bytes((task_dir / "clip.mp4").read_bytes())
    result = web_media.Result(
        "Castor swimming", "video", ".mp4",
        "https://upload.wikimedia.org/castor.mp4",
        "https://commons.wikimedia.org/wiki/File:Castor", "",
        "Hannu", "Public domain", "", 3.0,
    )
    with (
        patch.object(web_media, "search", return_value=[result]) as search,
        patch.object(web_media, "import_result", return_value=str(replacement)) as download,
    ):
        _button(app, "monitor_open_editor").click().run()
        app.text_input(key="editor_media_edit-me_0_query").set_value("castor nadando")
        _button(app, "editor_media_edit-me_0_search").click().run()
        search.assert_called_once_with("castor nadando", image_only=False)
        download.assert_not_called()
        _button(app, "editor_media_edit-me_0_apply").click().run()
        assert not app.exception
        download.assert_called_once_with(result)

    saved = editor.load_project("edit-me")
    assert saved["clips"][0] == {"source": str(replacement), "start": 0.0, "end": 1.5}
    assert editor.clip_source(saved, saved["clips"][0])["creator"] == {"name": "Hannu"}


def test_generate_needs_a_subject_or_a_script(editor_app):
    app, _ = editor_app
    assert _button(app, "generate_video_button").disabled
    assert _button(app, "auto_generate_script").disabled
    assert _button(app, "auto_generate_terms").disabled
    next(area for area in app.text_area if area.key == "video_subject").set_value("café").run()
    assert not _button(app, "generate_video_button").disabled
    assert not _button(app, "auto_generate_script").disabled
    assert _button(app, "auto_generate_terms").disabled  # still no script
    next(area for area in app.text_area if area.key == "video_script").set_value("El café.").run()
    assert not _button(app, "auto_generate_terms").disabled
