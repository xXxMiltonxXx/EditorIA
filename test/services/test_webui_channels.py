"""The channel workspace in the real WebUI script: a sidebar, one section at a time."""
import json
import os
import time
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from streamlit.testing.v1 import AppTest

from app.config import config
from app.services import channels, characters, higgsfield, llm, story, web_media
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
        for section in ("episode", "queue", "stories", "characters", "bible", "places", "sources", "memory", "connections"):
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
        assert image.value == "Soul V2 · 1080p — ≈ $0.09 per image · with the trained Soul ID"
        # The models that draw from the real photos, with no training, say so.
        assert any(o.startswith("Marketing Studio · 1k") and o.endswith("with the character's photos")
                   for o in image.options)
        scenes = story.scene_count_for(30)
        oneshot = _button(app, "story_oneshot")
        assert not oneshot.disabled and f"${0.09 * scenes:.2f}" in oneshot.label
        # Animating adds the clips of the chosen video model; unavailable models are not offered.
        next(t for t in app.toggle if t.key == "story_animated").set_value(True).run()
        video = next(s for s in app.selectbox if s.label == "Video model")
        assert video.value == "Kling 3.0 Standard · 720p — ≈ $0.40 per clip"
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


def test_storyboard_can_import_a_commons_image_without_higgsfield(tmp_path):
    channel = channels.create("Naturaleza")
    photo = tmp_path / "from-commons.png"
    Image.new("RGB", (64, 64)).save(photo)
    scene = {"id": "s1", "narration": "Un castor.", "visual": "Beaver in water",
             "characters": [], "image": "", "video": ""}
    story.save({"id": "story-commons", "title": "Castor", "channel_id": channel["id"], "scenes": [scene]})
    result = web_media.Result(
        "Beaver in water", "image", ".png", "https://upload.wikimedia.org/castor.png",
        "https://commons.wikimedia.org/wiki/File:Castor", "", "Hannu", "CC0", "",
    )
    with (
        patch.object(config, "try_save_config", return_value=True),
        patch.dict(config.app, NO_KEYS), patch.dict(os.environ, NO_ENV),
        patch.object(web_media, "search", return_value=[result]) as find,
        patch.object(web_media, "import_result", return_value=str(photo)),
    ):
        app = _open_workspace(active_channel=channel["id"], workspace_section="stories")
        _button(app, "open-story-story-commons").click().run()
        _button(app, "story_media_story-commons_s1_search").click().run()
        find.assert_called_once_with("Beaver in water", image_only=False)
        _button(app, "story_media_story-commons_s1_apply").click().run()
        assert not app.exception
        assert not _button(app, "render-story-commons").disabled

    saved = story.get("story-commons")["scenes"][0]
    assert saved["image"] == str(photo)
    assert saved["media_source"]["creator"]["name"] == "Hannu"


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



def test_nothing_is_charged_without_a_price_and_a_confirmation():
    import time

    from test.services.test_channel_workspace import _picture, _sheet

    channel = channels.create("Pituzo")
    hero = characters.create("Pituzo", "boy", channel_id=channel["id"])
    characters.add_image(hero["id"], _picture("PNG"), "front")
    scene = {"id": "s1", "narration": "Hola.", "visual": "A boy", "characters": [], "image": "", "video": ""}
    story.save({"id": "priced-story", "title": "Con precio", "channel_id": channel["id"], "scenes": [scene]})
    # Its own key ending: prices are cached per connected key.
    connected = dict(NO_KEYS, higgsfield_key_id="kid-00004321", higgsfield_key_secret="secret")
    quotes = {"higgsfield-ai/soul/v2/standard": (0.006, True), "kling-video/v3.0/std/image-to-video": (0.357, True)}
    with patch.object(config, "try_save_config", return_value=True), \
            patch.object(config, "save_config", return_value=None), \
            patch.dict(config.app, connected), patch.dict(os.environ, NO_ENV), \
            patch.object(higgsfield.Client, "quote", lambda self, endpoint, payload: quotes.get(endpoint, (0.2, True))), \
            patch.object(higgsfield.Client, "estimate", return_value=0.006), \
            patch.object(characters, "train") as train:
        app = _open_workspace(workspace_section="characters")
        confirm = _button(app, f"train-{hero['id']}")
        # Training says what it costs, and opening the page never starts it.
        assert "$2.50" in confirm.label and not confirm.disabled
        written = " ".join(str(element.value) for element in app.markdown)
        assert "charged separately" in written and "$2.50" in written
        train.assert_not_called()
        confirm.click().run()
        for _ in range(50):
            if train.called:
                break
            time.sleep(0.1)
        train.assert_called_once_with(hero["id"])

        # A sheet of views is flagged before paying to train with it.
        characters.add_image(hero["id"], _sheet(), "left")
        app.run()
        assert any("Split it first" in str(warning.value) for warning in app.warning)

        # Single-scene buttons carry their price too.
        app.session_state["story_id"] = "priced-story"
        _go(app, "stories")
        assert "$0.006" in _button(app, "draw-s1").label
        assert "$0.36" in _button(app, "anim-s1").label



def test_a_character_can_be_edited_and_saving_is_idempotent():
    from test.services.test_channel_workspace import _picture

    channel = channels.create("Pituzo")
    hero = characters.create("Pituzo", "boy with a yellow shirt", "3D cartoon", channel_id=channel["id"])
    characters.add_image(hero["id"], _picture("PNG"), "front")
    cid = hero["id"]
    with patch.object(config, "try_save_config", return_value=True), \
            patch.object(config, "save_config", return_value=None), \
            patch.dict(config.app, NO_KEYS), patch.dict(os.environ, NO_ENV):
        app = _open_workspace(workspace_section="characters")
        save = _button(app, f"character-save-{cid}")
        assert save.disabled  # nothing changed yet
        description = next(a for a in app.text_area if a.key == f"character-edit-{cid}-description")
        assert description.value == "boy with a yellow shirt"
        description.set_value("8-year-old boy, straight black hair, light blue t-shirt, red shorts").run()
        next(r for r in app.radio if r.key == f"character-edit-{cid}-kind").set_value("Real person").run()
        save = _button(app, f"character-save-{cid}")
        assert not save.disabled
        save.click().run()
        assert not app.exception
        saved = characters.get(cid)
        assert saved["description"].startswith("8-year-old boy, straight black hair")
        assert saved["kind"] == "person" and saved["name"] == "Pituzo"
        assert saved["photos"] and not characters.needs_retraining(saved)  # the text is free: no new training
        assert _button(app, f"character-save-{cid}").disabled  # saved: nothing left to save

        # A character cannot lose its name.
        next(i for i in app.text_input if i.key == f"character-edit-{cid}-name").set_value("   ").run()
        _button(app, f"character-save-{cid}").click().run()
        assert characters.get(cid)["name"] == "Pituzo"
        assert any("needs a name" in str(error.value) for error in app.error)



def test_a_story_can_change_its_model_and_shape_from_the_storyboard():
    channel = channels.create("Pituzo")
    scene = {"id": "s1", "narration": "Hola.", "visual": "A boy", "characters": [], "image": "", "video": ""}
    story.save({"id": "tunable", "title": "Ajustable", "channel_id": channel["id"], "aspect": "9:16",
                "scenes": [scene]})
    # Its own key ending: prices are cached per connected key.
    connected = dict(NO_KEYS, higgsfield_key_id="kid-00007777", higgsfield_key_secret="secret")
    quotes = {"higgsfield-ai/soul/v2/standard": (0.006, True), "z-image/turbo": (0.015, True)}
    with patch.object(config, "try_save_config", return_value=True), \
            patch.object(config, "save_config", return_value=None), \
            patch.dict(config.app, connected), patch.dict(os.environ, NO_ENV), \
            patch.object(higgsfield.Client, "quote", lambda self, endpoint, payload: quotes.get(endpoint, (0.3, True))), \
            patch.object(higgsfield.Client, "estimate", return_value=0.015):
        app = _open_workspace(workspace_section="stories", story_id="tunable")
        assert "$0.006" in _button(app, "draw-s1").label  # the default model
        image = next(s for s in app.selectbox if s.label == "Image model" and "Soul V2 · 1080p" in str(s.value))
        assert len(image.options) >= 15  # the whole catalog, not two or three
        image.set_value(next(o for o in image.options if o.startswith("Z-Image Turbo · 2k"))).run()
        assert not app.exception
        assert story.get("tunable")["image_model"] == "z-image-turbo:2k"
        assert "$0.015" in _button(app, "draw-s1").label  # the price follows the model
        shape = next(s for s in app.selectbox if s.label == "Video shape")
        shape.set_value("Horizontal 16:9 (YouTube)").run()
        assert story.get("tunable")["aspect"] == "16:9"


def _wait_for(job_key):
    from webui import jobs

    deadline = time.time() + 10
    while jobs.job(job_key).get("state") == "running" and time.time() < deadline:
        time.sleep(0.05)
    assert jobs.job(job_key).get("error") is None, jobs.job(job_key).get("error")


def _scene_box(app, kind, scene_id):
    return next(a for a in app.text_area if str(a.key).startswith(f"{kind}-{scene_id}-"))


def test_the_storyboard_rewrites_the_pictures_and_shows_what_is_sent():
    from webui import jobs

    channel = channels.create("Pituzo")
    channels.update(channel["id"], rules="Sin violencia.")
    hero = characters.create("Pituzo", "A boy of about 8 years old, slim build.", channel_id=channel["id"])
    scene = {"id": "r1", "narration": "Pituzo ve el pastel.", "visual": "Close-up of Pituzo's eyes",
             "characters": [hero["id"]], "image": "", "video": ""}
    story.save({"id": "rewritable", "title": "El plan", "channel_id": channel["id"], "aspect": "9:16",
                "style": "3D", "characters": [hero["id"]], "scenes": [scene]})
    reply = json.dumps({"wardrobe": [{"name": "Pituzo", "tag": "the boy", "outfit": "red pyjamas"}],
                        "scenes": [{"visual": "Medium shot of {Pituzo} staring at a cake", "people": 1,
                                    "characters": ["Pituzo"]}]})
    jobs.forget("rewrite-rewritable")
    with patch.object(config, "try_save_config", return_value=True), \
            patch.object(config, "save_config", return_value=None), \
            patch.dict(config.app, NO_KEYS), patch.dict(os.environ, NO_ENV), \
            patch.object(llm, "_generate_response", return_value=reply):
        app = _open_workspace(workspace_section="stories", story_id="rewritable")
        assert not app.exception
        sent = "\n".join(str(block.value) for block in app.code)
        assert "the boy of about 8 years old's eyes" in sent and "Pituzo" not in sent
        # What of the channel goes to the writer is said next to the button.
        assert any("bible (1 of 4 fields) · Places: 0 · Sources: 0 · Earlier episodes: 0" in c.value for c in app.caption)
        old_key = _scene_box(app, "vis", "r1").key
        _button(app, "rewrite-btn-rewritable").click().run()
        _wait_for("rewrite-rewritable")
        app.run()
        assert not app.exception
        # The scene gets a NEW box: the browser keeps showing the old text in a box with the same key,
        # and that old text was then saved back over the rewritten one.
        box = _scene_box(app, "vis", "r1")
        assert box.key != old_key and box.value == "Medium shot of {Pituzo} staring at a cake"
        assert story.get("rewritable")["scenes"][0]["visual"] == "Medium shot of {Pituzo} staring at a cake"
        sent = "\n".join(str(block.value) for block in app.code)
        assert "Medium shot of the 8-year-old boy staring at a cake. The 8-year-old boy: a boy of about" in sent
        # It says it finished, until dismissed.
        assert any("rewrote what is drawn in every scene (1)" in s.value for s in app.success)
        _button(app, "rewrite-seen-rewritable").click().run()
        assert not any("rewrote what is drawn" in s.value for s in app.success)


def test_the_storyboard_rewrites_the_whole_story_and_warns_about_drawn_scenes():
    from webui import jobs

    channel = channels.create("Pituzo")
    hero = characters.create("Pituzo", "A boy of about 8 years old.", channel_id=channel["id"])
    scene = {"id": "w1", "narration": "Pituzo ve el pastel.", "visual": "Pituzo's eyes", "characters": [hero["id"]],
             "image": "drawn.png", "video": ""}
    story.save({"id": "whole-ui", "title": "El plan", "premise": "Pituzo quiere pastel", "channel_id": channel["id"],
                "aspect": "9:16", "style": "3D", "seconds": 15, "characters": [hero["id"]], "scenes": [scene]})
    reply = json.dumps({"title": "El último trozo", "summary": "Comparte.",
                        "wardrobe": [{"name": "Pituzo", "tag": "the boy", "outfit": "red pyjamas"}],
                        "scenes": [{"narration": "Solo queda un trozo.", "people": 1, "characters": ["Pituzo"],
                                    "visual": "Medium shot of {Pituzo} staring at a cake"},
                                   {"narration": "Lo comparte.", "people": 1, "characters": ["Pituzo"],
                                    "visual": "Medium shot of {Pituzo} cutting the cake in two"}]})
    jobs.forget("rewrite-whole-ui")
    with patch.object(config, "try_save_config", return_value=True), \
            patch.object(config, "save_config", return_value=None), \
            patch.dict(config.app, NO_KEYS), patch.dict(os.environ, NO_ENV), \
            patch.object(llm, "_generate_response", return_value=reply):
        app = _open_workspace(workspace_section="stories", story_id="whole-ui")
        assert not app.exception
        # A drawn scene is left behind by a whole rewrite: said before the button.
        assert any("already have a picture or clip (1)" in w.value for w in app.warning)
        _button(app, "rewrite-all-whole-ui").click().run()
        _wait_for("rewrite-whole-ui")
        app.run()
        assert not app.exception
        written = story.get("whole-ui")
        assert written["title"] == "El último trozo" and len(written["scenes"]) == 2
        narrations = sorted(a.value for a in app.text_area if str(a.key).startswith("nar-"))
        assert narrations == ["Lo comparte.", "Solo queda un trozo."]
        assert any("wrote the story again. Scenes: 2" in s.value for s in app.success)
    jobs.forget("rewrite-whole-ui")


def test_only_write_writes_the_story_from_its_background_job():
    from webui import jobs

    channel = channels.create("Pituzo")
    hero = characters.create("Pituzo", "A boy of about 8 years old.", channel_id=channel["id"])
    reply = json.dumps({"title": "El mapa", "summary": "Pituzo encuentra un mapa.",
                        "wardrobe": [{"name": "Pituzo", "tag": "the boy", "outfit": "red pyjamas"}],
                        "scenes": [{"narration": "Pituzo encuentra un mapa.", "people": 1, "characters": ["Pituzo"],
                                    "visual": "Medium shot of {Pituzo} holding an old map"}]})
    jobs.forget("write")
    with patch.object(config, "try_save_config", return_value=True), \
            patch.object(config, "save_config", return_value=None), \
            patch.dict(config.app, NO_KEYS), patch.dict(os.environ, NO_ENV), \
            patch.object(llm, "_generate_response", return_value=reply):
        app = _open_workspace()
        next(a for a in app.text_area if a.key == "story_premise").set_value("Pituzo finds a map").run()
        _button(app, "story_write").click().run()
        deadline = time.time() + 10
        while jobs.job("write").get("state") == "running" and time.time() < deadline:
            time.sleep(0.05)
        # The job runs in a thread, where the page's session (its language included) does not exist.
        assert jobs.job("write").get("error") is None, jobs.job("write").get("error")
        assert jobs.job("write")["state"] == "done"
        written = story.get(jobs.job("write")["result"])
        assert written["title"] == "El mapa" and written["scenes"][0]["characters"] == [hero["id"]]
    jobs.forget("write")


def test_the_storyboard_animates_every_scene_with_its_price_and_says_what_the_video_uses():
    from webui import jobs

    channel = channels.create("Pituzo")

    def scene(key, words):
        return {"id": key, "narration": " ".join(["palabra"] * words), "visual": "A boy", "characters": [],
                "image": f"{key}.png", "video": ""}

    story.save({"id": "animable", "title": "Animable", "channel_id": channel["id"], "aspect": "9:16",
                "scenes": [scene("m1", 10), scene("m2", 24)]})
    # Its own key ending: prices are cached per connected key.
    connected = dict(NO_KEYS, higgsfield_key_id="kid-00009191", higgsfield_key_secret="secret")
    quotes = {"higgsfield-ai/soul/v2/standard": (0.006, True), "kling-video/v3.0/std/image-to-video": (0.357, True)}
    calls = []

    def fake_prepare(story_id, animated=False, progress=None, client=None, retries=1, on_scene=None, **more):
        calls.append(("prepare", animated))
        return story.get(story_id)

    def fake_complete(story_id, params, animated=False, progress=None, client=None, retries=1, on_scene=None,
                      **more):
        calls.append(("complete", animated))
        progress(0.7, "voice")
        return "task-9"

    for key in ("scenes-animable", "render-animable"):
        jobs.forget(key)
    with patch.object(config, "try_save_config", return_value=True), \
            patch.object(config, "save_config", return_value=None), \
            patch.dict(config.app, connected), patch.dict(os.environ, NO_ENV), \
            patch.object(higgsfield.Client, "quote", lambda self, endpoint, payload: quotes.get(endpoint, (0.2, True))), \
            patch.object(higgsfield.Client, "estimate",
                         lambda self, endpoint, payload: 0.357 * payload.get("duration", 5) / 5), \
            patch.object(story, "prepare", side_effect=fake_prepare), \
            patch.object(story, "complete", side_effect=fake_complete):
        app = _open_workspace(workspace_section="stories", story_id="animable")
        assert not app.exception
        captions = " ".join(c.value for c in app.caption)
        assert "Pictures: 2 of 2 · Animated scenes: 0 of 2" in captions
        assert "No scene is animated" in captions  # what "Make video" would do right now
        # Nothing left to draw: the same place offers to draw everything again, with its price.
        assert "draw-all-animable" not in _keys(app)
        assert "$0.012" in _button(app, "redraw-all-animable").label
        assert _button(app, "render-animable").label == "Make the video"
        # One clip of 4 seconds and one of 8: the real total, on the button that pays.
        confirm = _button(app, "animate-all-animable")
        assert "$0.86" in confirm.label
        assert any("2 scenes, 12 seconds in all" in m.value and "$0.86" in m.value for m in app.markdown)
        assert calls == []  # opening the page never starts it
        confirm.click().run()
        _wait_for("render-animable")
        assert calls == [("complete", True)]  # animate, then the video, as the box says
        assert story.get("animable")["animated"] is True
        # Without "make the video when it finishes" it only animates.
        app.run()
        next(c for c in app.checkbox if c.key == "animate-video-animable").set_value(False).run()
        _button(app, "animate-all-animable").click().run()
        _wait_for("scenes-animable")
        assert calls == [("complete", True), ("prepare", True)]
        # The transition of the final video is chosen with the rest of the story's settings.
        app.run()
        cut = next(s for s in app.selectbox if s.label == "Transition between scenes")
        assert cut.value == "Soft blend"
        cut.set_value("Slide").run()
        assert story.get("animable")["transition"] == "SlideIn"
    for key in ("scenes-animable", "render-animable"):
        jobs.forget(key)


def test_a_spoken_story_shows_who_speaks_and_only_makes_the_video_from_clips():
    from webui import jobs

    channel = channels.create("Pituzo")
    hero = characters.create("Pituzo", "A boy of about 6 years old.", channel_id=channel["id"])

    def scene(key, speaker, line, clip=""):
        return {"id": key, "narration": line, "speaker": speaker, "delivery": "shy", "visual": f"Close-up of {{{speaker}}}",
                "characters": [hero["id"]] if speaker == "Pituzo" else [], "image": f"{key}.png", "video": clip,
                "people": 1}

    story.save({"id": "hablada", "title": "Hablada", "channel_id": channel["id"], "aspect": "9:16", "language": "es",
                "speech": "characters", "characters": [hero["id"]], "video_model": "kling-2.5-std",
                "wardrobe": [{"name": "Pituzo", "tag": "the boy", "outfit": "pyjamas", "voice": "a small boy's voice"}],
                "extras": [{"name": "Mamá", "tag": "the mother", "description": "woman", "voice": "a warm voice"}],
                "scenes": [scene("h1", "Mamá", "¿Quién fue?"), scene("h2", "Pituzo", "Yo, mamá.")]})
    connected = dict(NO_KEYS, higgsfield_key_id="kid-00005151", higgsfield_key_secret="secret")
    quotes = {"higgsfield-ai/soul/v2/standard": (0.006, True), "kling-video/v3.0/std/image-to-video": (0.357, True)}
    rendered = []
    jobs.forget("render-hablada")
    with patch.object(config, "try_save_config", return_value=True), \
            patch.object(config, "save_config", return_value=None), \
            patch.dict(config.app, connected), patch.dict(os.environ, NO_ENV), \
            patch.object(higgsfield.Client, "quote", lambda self, endpoint, payload: quotes.get(endpoint, (0.2, True))), \
            patch.object(higgsfield.Client, "estimate",
                         lambda self, endpoint, payload: 0.0714 * payload.get("duration", 5)), \
            patch.object(story, "render", side_effect=lambda story_id, params, progress=None: rendered.append(story_id) or "t"), \
            patch.object(story, "complete", side_effect=AssertionError("this button must never pay")):
        app = _open_workspace(workspace_section="stories", story_id="hablada")
        assert not app.exception
        assert any("Spoken story: there is no narrator" in i.value for i in app.info)
        assert any("Voices: Pituzo (a small boy's voice); Mamá (a warm voice)" in c.value for c in app.caption)
        # Each scene says who speaks and what; the clip prompt that carries the line can be read.
        who = next(s for s in app.selectbox if str(s.key).startswith("spk-h1-"))
        assert who.value == "Mamá" and who.options == ["Pituzo", "Mamá"]
        assert any(a.label == "What they say" for a in app.text_area)
        assert any('The mother says in Spanish, in a warm voice, shy: "¿Quién fue?"' in str(c.value)
                   for c in app.code)
        # Only models with sound are offered, and the one the story really uses is shown (not the silent one).
        video = next(s for s in app.selectbox if s.label == "Video model")
        assert str(video.value).startswith("Kling 3.0 Standard") and not any("Kling 2.5" in o for o in video.options)
        # No clip yet: the video cannot be made, and the reason is next to the button.
        assert _button(app, "render-hablada").disabled
        assert any("2 scenes still need animating" in c.value for c in app.caption)
        assert "$0.57" in _button(app, "animate-all-hablada").label  # 4 s + 4 s with sound, the real total
        who.set_value("Pituzo").run()
        assert story.get("hablada")["scenes"][0]["speaker"] == "Pituzo"
        assert not any("already has a clip" in w.value for w in app.warning)  # no clip yet: nothing to lose
        # With every clip there, the button only joins them: nothing is drawn or animated behind it.
        current = story.get("hablada")
        for item in current["scenes"]:
            item["video"] = f"{item['id']}.mp4"
        story.save(current)
        app.run()
        button = _button(app, "render-hablada")
        assert not button.disabled and button.label == "Make the video"
        # Drawing a scene again would leave its paid clip behind: the button says so and asks again.
        assert sum(1 for w in app.warning if "already has a clip" in w.value and "$0.36" in w.value) == 2
        assert _button(app, "draw-h1").label.startswith("Yes, draw it again")
        button.click().run()
        _wait_for("render-hablada")
        assert rendered == ["hablada"]
    jobs.forget("render-hablada")


def test_a_new_episode_can_be_asked_with_the_characters_talking():
    from webui import jobs

    channel = channels.create("Pituzo")
    characters.create("Pituzo", "A boy of about 6 years old.", channel_id=channel["id"])
    reply = json.dumps({"title": "El espejo", "summary": "s",
                        "wardrobe": [{"name": "Pituzo", "tag": "the boy", "outfit": "pyjamas", "voice": "a small boy's voice"}],
                        "scenes": [{"speaker": "Pituzo", "line": "Mamá, mira.", "delivery": "proud",
                                    "visual": "Close-up of {Pituzo}", "people": 1, "characters": ["Pituzo"]}]})
    prompts = []

    def model(prompt, app_config=None):
        prompts.append(prompt)
        return reply

    jobs.forget("write")
    with patch.object(config, "try_save_config", return_value=True), \
            patch.object(config, "save_config", return_value=None), \
            patch.dict(config.app, NO_KEYS), patch.dict(os.environ, NO_ENV), \
            patch.object(llm, "_generate_response", side_effect=model):
        app = _open_workspace()
        next(a for a in app.text_area if a.key == "story_premise").set_value("Pituzo pinta el espejo").run()
        teller = next(r for r in app.radio if r.key == "story_speech")
        assert teller.value == "A narrator (voice-over)"  # as before unless chosen
        teller.set_value("The characters talk").run()
        assert not app.exception
        assert "story_animated" not in {t.key for t in app.toggle}  # every scene is animated: nothing to choose
        assert any("every scene is animated" in c.value for c in app.caption)
        _button(app, "story_write").click().run()
        _wait_for("write")
        written = story.get(jobs.job("write")["result"])
        assert "There is NO narrator" in prompts[0]
        assert story.speaks(written) and written["scenes"][0]["speaker"] == "Pituzo" and written["animated"] is True
    jobs.forget("write")


def test_the_storyboard_says_how_the_characters_are_kept_and_lets_the_cast_change():
    channel = channels.create("Pituzo")
    hero = characters.create("Pituzo", "A boy of about 6 years old.", channel_id=channel["id"])
    mother = characters.create("Mamá", "A woman of about 35 years old.", channel_id=channel["id"])
    from test.services.test_channel_workspace import _picture

    for view in ("front", "body"):
        characters.add_image(hero["id"], _picture("PNG"), view)
    scene = {"id": "p1", "narration": "Hola.", "visual": "Medium shot of {Pituzo} and {Mamá}", "people": 2,
             "characters": [hero["id"]], "image": "", "video": ""}
    story.save({"id": "con-fotos", "title": "Con fotos", "channel_id": channel["id"], "aspect": "9:16",
                "characters": [hero["id"]], "image_model": "marketing-studio:1k", "scenes": [scene],
                "wardrobe": [{"name": "Pituzo", "tag": "the boy", "outfit": "red t-shirt"}]})
    with patch.object(config, "try_save_config", return_value=True), \
            patch.object(config, "save_config", return_value=None), \
            patch.dict(config.app, NO_KEYS), patch.dict(os.environ, NO_ENV):
        app = _open_workspace(workspace_section="stories", story_id="con-fotos")
        assert not app.exception
        captions = " ".join(c.value for c in app.caption)
        assert "This model draws from the real photos, with no training. Sent: Pituzo (2 photos)." in captions
        assert "Reference photos that travel with this scene: Pituzo (2 photos)." in captions
        assert any("Reference images 1 and 2 show the 6-year-old boy" in str(c.value) for c in app.code)
        # The mother joins the story: she has no photos yet, and the storyboard says what that means.
        cast = next(m for m in app.multiselect if m.label == "Characters of this story")
        assert cast.value == [hero["id"]]
        cast.set_value([hero["id"], mother["id"]]).run()
        assert story.get("con-fotos")["characters"] == [hero["id"], mother["id"]]
        assert any("No photos, no likeness: Mamá." in c.value for c in app.caption)
        # With Soul the storyboard explains the other way of keeping a character, and where to change it.
        story.update_settings("con-fotos", image_model="soul-v2:1080p")
        app.run()
        assert any("uses the trained Soul ID" in c.value and "with the character's photos" in c.value
                   for c in app.caption)


def test_the_storyboard_shows_picture_clip_and_finished_video_and_what_is_outdated(tmp_path):
    from app.utils import utils
    from webui import story_view

    channel = channels.create("Pituzo")
    folder = os.path.join(utils.library_dir("stories"), "con-archivos", "scenes")
    os.makedirs(folder, exist_ok=True)
    from test.services.test_channel_workspace import _picture, _test_clip

    picture = os.path.join(folder, "m1-1.png")
    with open(picture, "wb") as handle:
        handle.write(_picture("PNG"))
    clip = _test_clip(os.path.join(folder, "m1-1.mp4"), 2, 440)
    task = tmp_path / "tasks" / "story-con-archivos-1"
    os.makedirs(task)
    final = _test_clip(task / "final-1.mp4", 2, 440)

    def scene(key, model, image, video=""):
        return {"id": key, "narration": "Hola.", "visual": "A boy", "characters": [], "image": image, "video": video,
                "image_model": model}

    story.save({"id": "con-archivos", "title": "Con archivos", "channel_id": channel["id"], "aspect": "9:16",
                "image_model": "marketing-studio:1k", "task_id": "story-con-archivos-1",
                "scenes": [scene("m1", "soul-v2:1080p", picture, clip), scene("m2", "marketing-studio:1k", picture)]})
    connected = dict(NO_KEYS, higgsfield_key_id="kid-00006262", higgsfield_key_secret="secret")
    quotes = {"marketing-studio/image": (0.06, True)}
    opened = []
    with patch.object(config, "try_save_config", return_value=True), \
            patch.object(config, "save_config", return_value=None), \
            patch.dict(config.app, connected), patch.dict(os.environ, NO_ENV), \
            patch.object(higgsfield.Client, "quote", lambda self, endpoint, payload: quotes.get(endpoint, (0.3, True))), \
            patch.object(higgsfield.Client, "estimate", return_value=0.3), \
            patch.object(utils, "task_dir", side_effect=lambda sub="": str(tmp_path / "tasks" / sub)), \
            patch.object(story_view, "_open_folder", side_effect=opened.append), \
            patch.object(story, "redraw") as redraw:
        app = _open_workspace(workspace_section="stories", story_id="con-archivos")
        assert not app.exception
        captions = " ".join(c.value for c in app.caption)
        # A scene with both shows both, each named, with its file: the clip no longer hides the picture.
        assert [tab.label for tab in app.tabs if tab.label in ("Clip", "Picture")] == ["Clip", "Picture"]
        assert "Clip · 2 s · with sound · m1-1.mp4" in captions
        assert "Picture · 40 × 60 · Soul V2 · 1080p · m1-1.png" in captions
        assert "The scenes' pictures and clips are in" in captions and "con-archivos" in captions
        # The finished video plays here and says where its file is.
        assert any(str(block.value).endswith("final-1.mp4") for block in app.code)
        assert "Finished video · 2 seconds" in captions
        _button(app, "open-final-con-archivos").click().run()
        assert opened and opened[-1].endswith("story-con-archivos-1")
        # The model was changed after scene 1 was drawn: the storyboard says so instead of looking unchanged.
        assert any("1 of 2 scenes are still drawn with the previous model" in w.value for w in app.warning)
        assert "Drawn with another model. The story's model is now Marketing Studio · 1k" in captions
        # And it can redraw only that one, with its price, instead of paying for all of them again.
        only = _button(app, "redraw-outdated-con-archivos")
        assert only.label == "Only the 1 from the previous model · ≈ $0.06"
        only.click().run()
        _wait_for("scenes-con-archivos")
        assert redraw.call_args.kwargs["only"] == ["m1"]
    assert final  # the file made for the test was only read
