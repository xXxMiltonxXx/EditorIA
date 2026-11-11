"""The channel workspace in the real WebUI script: a sidebar, one section at a time."""
import os
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from app.config import config
from app.services import channels, characters, higgsfield, story
from app.services import material as _material  # noqa: F401  (loads moviepy first)

WEBUI_MAIN = Path(__file__).parent.parent.parent / "webui" / "Main.py"
WORKSPACE = ":material/live_tv: Channels: stories & characters"
NO_KEYS = {"higgsfield_key_id": "", "higgsfield_key_secret": "", "llm_provider": "ollama", "writer_llm_provider": ""}
NO_ENV = {"HF_API_KEY_ID": "", "HF_API_KEY_SECRET": ""}


def _button(app, key):
    return next(button for button in app.button if button.key == key)


def _keys(app):
    return {button.key for button in app.button}


def _go(app, section):
    _button(app, f"nav-{section}").click().run()
    assert not app.exception
    return app


def _open_workspace(**state):
    app = AppTest.from_file(str(WEBUI_MAIN), default_timeout=60)
    app.session_state["ui_language"] = "en"
    for key, value in state.items():
        app.session_state[key] = value
    app.run()
    app.session_state["app_mode_pick"] = WORKSPACE
    app.run()
    assert not app.exception
    return app


def test_the_first_channel_starts_everything_and_takes_in_old_work():
    old = characters.create("Pituzo", "brown dachshund")  # made before channels existed
    with patch.object(config, "try_save_config", return_value=True), \
            patch.object(config, "save_config", return_value=None), \
            patch.dict(config.app, NO_KEYS), patch.dict(os.environ, NO_ENV):
        app = _open_workspace()
        # No channel yet: no sections, only the invitation to create one.
        assert not any(key.startswith("nav-") for key in _keys(app) if key)
        next(i for i in app.text_input if i.label == "New channel").set_value("Las aventuras de Pituzo")
        next(b for b in app.button if b.label == "Create channel").click().run()
        assert not app.exception
        channel = channels.list_channels()[0]
        assert characters.get(old["id"])["channel_id"] == channel["id"]  # adopted

        # The sidebar lists every part of the channel; the main area shows one: the new episode.
        for section in ("episode", "stories", "characters", "bible", "places", "sources", "memory", "connections"):
            assert f"nav-{section}" in _keys(app)
        assert _button(app, "nav-characters").label.endswith("1")  # the adopted character is counted
        assert _button(app, "story_write").disabled  # no idea yet
        assert _button(app, "story_oneshot").disabled  # no idea and no connection
        assert "channel_save" not in _keys(app)  # the bible is another section
        # The cast starts with every character of the channel.
        assert next(m for m in app.multiselect if m.key == "story_cast").value == [old["id"]]
        next(a for a in app.text_area if a.key == "story_premise").set_value("Pituzo finds a map").run()
        assert not _button(app, "story_write").disabled
        assert _button(app, "story_oneshot").disabled  # still needs Higgsfield

        _go(app, "bible")
        assert "story_write" not in _keys(app)  # one section at a time
        assert _button(app, "channel_save").disabled  # nothing changed
        next(a for a in app.text_area if a.key == f"bible-{channel['id']}-rules").set_value("Pituzo never talks").run()
        _button(app, "channel_save").click().run()
        assert channels.get(channel["id"])["rules"] == "Pituzo never talks"
        assert _button(app, "channel_save").disabled  # saved: idempotent
        assert (app.query_params.get("mode"), app.query_params.get("section")) == ("stories", "bible")

        # The idea typed before is still there when coming back.
        _go(app, "episode")
        assert next(a for a in app.text_area if a.key == "story_premise").value == "Pituzo finds a map"
        assert "section" not in app.query_params  # the first section keeps the URL short

        # Back in the stock-video studio the channel is already selected.
        app.session_state["app_mode_pick"] = ":material/movie: Stock videos"
        app.run()
        assert not app.exception
        assert next(s for s in app.selectbox if s.key == "studio_channel_pick").value == "Las aventuras de Pituzo"


def test_keys_stay_hidden_and_models_show_their_price():
    channels.create("Pituzo")
    secret = "sk-very-secret-value-9999"
    quotes = {
        "higgsfield-ai/soul/v2/standard": (0.09, True), "higgsfield-ai/soul/standard": (0.05, True),
        "kling-video/v3.0/std/image-to-video": (0.40, True), "kling-video/v3.0/pro/image-to-video": (None, False),
    }
    with patch.object(config, "try_save_config", return_value=True), \
            patch.object(config, "save_config", return_value=None), \
            patch.dict(config.app, NO_KEYS), patch.dict(os.environ, NO_ENV), \
            patch.dict(config.ui, {"story_image_model": "", "story_video_model": ""}), \
            patch.object(higgsfield, "check_credentials", return_value=(True, "")), \
            patch.object(higgsfield.Client, "quote", lambda self, endpoint, payload: quotes.get(endpoint, (0.6, True))):
        app = _open_workspace(workspace_section="connections")
        key_id = next(i for i in app.text_input if i.label == "API Key ID")
        key_secret = next(i for i in app.text_input if i.label == "API Key Secret")
        assert (key_id.value, key_secret.value) == ("", "")
        key_id.set_value("key-id-12345678")
        key_secret.set_value(secret)
        next(b for b in app.button if b.label == "Save keys").click().run()
        assert not app.exception
        assert higgsfield.is_configured()
        # Connected: only a hint of the ID is shown, and every field is empty again.
        page = " ".join(str(element.value) for element in app.markdown) + " ".join(
            str(element.value) for element in app.text_input)
        assert "••••5678" in page
        assert secret not in page and "key-id-12345678" not in page
        assert all(i.value == "" for i in app.text_input if i.label.startswith("API Key"))
        # The price list tells what each model costs this account, and which ones it cannot use.
        assert "Soul V2 · 1080p" in page and "≈ $0.09 per image" in page
        assert "not available for your account" in page

        _go(app, "episode")
        next(a for a in app.text_area if a.key == "story_premise").set_value("Pituzo finds a map").run()
        image = next(s for s in app.selectbox if s.label == "Image model")
        assert image.value == "Soul V2 · 1080p — ≈ $0.09 per image"
        scenes = story.scene_count_for(30)
        oneshot = _button(app, "story_oneshot")
        assert not oneshot.disabled and f"${0.09 * scenes:.2f}" in oneshot.label
        # Animating adds the clips of the chosen video model; unavailable models are not offered.
        next(t for t in app.toggle if t.key == "story_animated").set_value(True).run()
        video = next(s for s in app.selectbox if s.label == "Video model")
        assert video.value == "Kling 3.0 Standard — ≈ $0.40 per clip"
        assert all("Kling 3.0 Pro" not in option for option in video.options)
        assert f"${(0.09 + 0.40) * scenes:.2f}" in _button(app, "story_oneshot").label
        # A cheaper image model changes the price before any click.
        next(s for s in app.selectbox if s.label == "Image model").set_value(
            "Soul · 1080p — ≈ $0.05 per image · no fixed character").run()
        assert f"${(0.05 + 0.40) * scenes:.2f}" in _button(app, "story_oneshot").label
        assert config.ui["story_image_model"] == "soul:1080p"


def test_stories_list_opens_a_storyboard_and_hides_other_channels():
    first, second = channels.create("Uno"), channels.create("Dos")
    scene = {"id": "s1", "narration": "Hola.", "visual": "A dog", "characters": [], "image": "", "video": ""}
    story.save({"id": "story-of-uno", "title": "De Uno", "channel_id": first["id"], "scenes": [dict(scene)]})
    story.save({"id": "story-of-dos", "title": "Solo de Dos", "channel_id": second["id"], "scenes": [dict(scene)]})
    with patch.object(config, "try_save_config", return_value=True), \
            patch.object(config, "save_config", return_value=None), \
            patch.dict(config.app, NO_KEYS), patch.dict(os.environ, NO_ENV):
        # A story of another channel left open in the tab is not shown.
        app = _open_workspace(active_channel=first["id"], story_id="story-of-dos", workspace_section="stories")
        assert "story_id" not in app.session_state
        assert "open-story-story-of-uno" in _keys(app) and "open-story-story-of-dos" not in _keys(app)
        _button(app, "open-story-story-of-uno").click().run()
        assert not app.exception
        assert app.query_params.get("story") == "story-of-uno"
        # Drawing costs money: without a connection the storyboard cannot draw or finish.
        assert _button(app, "draw-all-story-of-uno").disabled
        assert _button(app, "render-story-of-uno").disabled
        _button(app, "story_back").click().run()
        assert "open-story-story-of-uno" in _keys(app)


def test_rejected_keys_explain_what_was_pasted_without_showing_it():
    channels.create("Pituzo")
    pasted_id, pasted_secret = "e1bd9671-0000-4000-8000-123456789abc", "11111111-2222-4333-8444-555555555555"
    with patch.object(config, "try_save_config", return_value=True), \
            patch.object(config, "save_config", return_value=None), \
            patch.dict(config.app, NO_KEYS), patch.dict(os.environ, NO_ENV), \
            patch.object(higgsfield, "check_credentials", return_value=(False, "Invalid credentials")):
        app = _open_workspace(workspace_section="connections")
        next(i for i in app.text_input if i.label == "API Key ID").set_value(pasted_id)
        next(i for i in app.text_input if i.label == "API Key Secret").set_value(pasted_secret)
        next(b for b in app.button if b.label == "Save keys").click().run()
        assert not app.exception
        assert not higgsfield.is_configured()  # nothing was saved
        message = " ".join(str(error.value) for error in app.error)
        assert "did not accept these keys" in message
        assert "looks like an ID" in message  # an ID was pasted where the secret goes
        assert "an ID of 36 characters and a secret of 36 characters" in message
        # Nothing the app writes on the page repeats the keys (the browser also empties the fields).
        written = message + " ".join(str(element.value) for element in app.markdown) + " ".join(
            str(element.value) for element in app.caption)
        assert pasted_id not in written and pasted_secret not in written


def test_signing_in_to_claude_refreshes_the_page_by_itself():
    from app.services import llm
    from webui import channels_view

    channels.create("Pituzo")
    answer = {"installed": True, "logged_in": False, "method": "", "cli": "claude"}
    writer = dict(NO_KEYS, writer_llm_provider="claude_code")
    with patch.object(config, "try_save_config", return_value=True), \
            patch.object(config, "save_config", return_value=None), \
            patch.dict(config.app, writer), patch.dict(os.environ, NO_ENV), \
            patch.object(llm, "claude_auth_status", side_effect=lambda *_a, **_k: dict(answer)), \
            patch.object(llm, "open_claude_login", return_value=True) as opened:
        channels_view._forget_claude_status()
        app = _open_workspace(workspace_section="connections")
        captions = lambda: " ".join(str(c.value) for c in app.caption)  # noqa: E731
        assert "Waiting for you to sign in" not in captions()
        _button(app, "writer_login").click().run()
        assert not app.exception
        opened.assert_called_once()
        # The page now waits on its own instead of asking for a reload.
        assert "Waiting for you to sign in" in captions()
        assert app.session_state["writer_login_waiting"]

        # The user finishes in the other window: the next look sees it and the page shows it.
        answer["logged_in"] = True
        assert channels_view._claude_status("", wait=True, max_age=0)["logged_in"]
        app.run()
        assert not app.exception
        assert any("Claude connected" in str(s.value) for s in app.success)
        assert "writer_login_waiting" not in app.session_state
        assert "writer_login" not in _keys(app)
        channels_view._forget_claude_status()



def test_a_sheet_photo_offers_to_be_split_and_training_explains_itself():
    from test.services.test_channel_workspace import _sheet

    channel = channels.create("Pituzo")
    hero = characters.create("Pituzo", "boy", channel_id=channel["id"])
    characters.add_image(hero["id"], _sheet(), "front")
    with patch.object(config, "try_save_config", return_value=True), \
            patch.object(config, "save_config", return_value=None), \
            patch.dict(config.app, NO_KEYS), patch.dict(os.environ, NO_ENV):
        app = _open_workspace(workspace_section="characters")
        split = _button(app, f"sheet-split-{hero['id']}")
        assert not split.disabled and "5" in split.label  # the five views were found
        train = _button(app, f"train-{hero['id']}")
        assert train.disabled and "Connect Higgsfield" in train.help  # the real reason, not "add a photo"

    # While Higgsfield trains, the button says so instead of asking for photos that are already there.
    saved = characters.get(hero["id"])
    saved.update(status=characters.STATUS_TRAINING, reference_id="ref-1")
    characters._save(saved)
    with patch.object(config, "try_save_config", return_value=True), \
            patch.object(config, "save_config", return_value=None), \
            patch.dict(config.app, dict(NO_KEYS, higgsfield_key_id="kid-12345678", higgsfield_key_secret="secret")), \
            patch.dict(os.environ, NO_ENV), \
            patch.object(higgsfield.Client, "quote", return_value=(0.01, True)), \
            patch.object(higgsfield.Client, "estimate", return_value=0.01), \
            patch.object(characters, "refresh", side_effect=lambda cid, client=None: characters.get(cid)):
        app = _open_workspace(workspace_section="characters")
        train = _button(app, f"train-{hero['id']}")
        assert train.disabled and "is training it" in train.help
        assert any("is training it" in str(caption.value) for caption in app.caption)  # and the page keeps watching
