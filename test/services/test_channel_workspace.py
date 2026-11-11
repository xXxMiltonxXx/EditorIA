"""A channel as one set: characters with sides, places, video sources, safe keys, one-click episode."""
from __future__ import annotations

import json
import os
from unittest.mock import patch

import pytest

from app.config import config
from app.models.schema import VideoParams
from app.services import channels, characters, higgsfield, llm, story
from app.utils import secret_store
from test.services.test_story_mode import FakeResponse, FakeSession, client

STORY_REPLY = json.dumps({
    "title": "Pituzo y los picarones",
    "hook_title": "El plan perfecto",
    "summary": "Pituzo roba un picaron y la miel lo delata.",
    "locations": [{"name": "Kitchen", "description": "small yellow kitchen, wooden table"}],
    "scenes": [
        {"narration": "Pituzo huele los picarones.", "visual": "Pituzo sniffing the air", "location": "Kitchen",
         "characters": ["Pituzo"]},
        {"narration": "La miel lo delata.", "visual": "honey footprints on the floor", "location": "Kitchen",
         "characters": []},
    ],
})


# --- keys -------------------------------------------------------------------------------------


def test_saved_keys_are_encrypted_and_still_work():
    with patch.dict(config.app, {}), patch.object(config, "save_config") as save, \
            patch.dict(os.environ, {"HF_API_KEY_ID": "", "HF_API_KEY_SECRET": ""}):
        higgsfield.save_credentials(" key-id-12345678 ", "very-secret-value")
        save.assert_called_once()
        stored = (config.app["higgsfield_key_id"], config.app["higgsfield_key_secret"])
        creds = higgsfield.credentials()
        assert (creds.key_id, creds.key_secret) == ("key-id-12345678", "very-secret-value")
        assert higgsfield.key_hint() == "••••5678"
        assert "very-secret-value" not in repr(creds)
        if secret_store.available():
            # Nothing readable is left in what goes to config.toml.
            assert all(value.startswith(secret_store.PREFIX) for value in stored)
            assert "very-secret-value" not in "".join(stored) and "key-id-12345678" not in "".join(stored)
            assert higgsfield.keys_encrypted()
        higgsfield.forget_credentials()
        assert not higgsfield.is_configured()


def test_plain_keys_from_an_older_version_get_encrypted():
    with patch.dict(config.app, {"higgsfield_key_id": "old-id-0001", "higgsfield_key_secret": "old-secret"}), \
            patch.object(config, "save_config") as save:
        changed = higgsfield.protect_saved_credentials()
        assert changed == secret_store.available()
        assert higgsfield.credentials().key_secret == "old-secret"
        if changed:
            save.assert_called_once()
            assert config.app["higgsfield_key_secret"] != "old-secret"
            assert not higgsfield.protect_saved_credentials()  # already protected: nothing to do


def test_a_key_encrypted_elsewhere_is_not_usable_and_does_not_crash():
    with patch.dict(config.app, {"higgsfield_key_id": "dpapi:bm90LXJlYWw=", "higgsfield_key_secret": "dpapi:bm90LXJlYWw="}), \
            patch.dict(os.environ, {"HF_API_KEY_ID": "", "HF_API_KEY_SECRET": ""}):
        assert not higgsfield.is_configured()


def test_keys_are_checked_before_saving():
    accepted, _ = higgsfield.check_credentials(higgsfield.Credentials("kid", "ksecret"), FakeSession())
    assert accepted is True
    rejected = FakeSession()
    rejected.request = lambda *a, **k: FakeResponse(401, {"detail": "invalid"})
    accepted, reason = higgsfield.check_credentials(higgsfield.Credentials("kid", "bad"), rejected)
    assert accepted is False and "API key" in reason and "bad" not in reason
    with pytest.raises(higgsfield.HiggsfieldError):
        higgsfield.save_credentials("id with space", "secret")


# --- characters -------------------------------------------------------------------------------


def test_a_character_has_one_photo_per_side():
    character = characters.create("Pituzo", "brown dachshund", channel_id="canal-1", kind="person")
    cid = character["id"]
    assert (character["channel_id"], character["kind"]) == ("canal-1", "person")
    characters.add_photo(cid, "extra.png", b"extra")
    characters.add_photo(cid, "front.jpg", b"front-1", "front")
    characters.add_photo(cid, "front2.jpg", b"front-2", "front")  # replaces the first front photo
    characters.add_photo(cid, "left.jpg", b"left", "left")
    saved = characters.get(cid)
    sides = characters.view_paths(saved)
    assert set(sides) == {"front", "left"}
    assert open(sides["front"], "rb").read() == b"front-2"
    assert len(saved["photos"]) == 3  # extra + front + left; the old front is gone
    # Training sends the tagged sides first.
    assert characters.training_order(saved)[:2] == [sides["front"], sides["left"]]
    characters.remove_photo(cid, os.path.basename(sides["left"]))
    assert set(characters.view_paths(characters.get(cid))) == {"front"}
    with pytest.raises(characters.CharacterError):
        characters.add_photo(cid, "x.jpg", b"x", "underneath")
    assert [item["id"] for item in characters.list_characters("canal-1")] == [cid]
    assert characters.list_characters("another") == []


def test_the_first_channel_takes_in_what_had_no_channel():
    orphan = characters.create("Lola", "girl with braids")
    old_story = story.save({"id": "old-story", "title": "Antes", "scenes": []})
    channel = channels.create("Pituzo")
    assert channels.adopt_orphans(channel["id"]) == (1, 1)
    assert characters.get(orphan["id"])["channel_id"] == channel["id"]
    assert story.get(old_story["id"])["channel_id"] == channel["id"]
    assert channels.orphans() == ([], [])
    # A deleted channel leaves its characters without channel, not deleted.
    channels.delete(channel["id"])
    assert [item["id"] for item in channels.orphans()[0]] == [orphan["id"]]


# --- knowledge --------------------------------------------------------------------------------


def test_places_reach_the_writer_and_every_scene_set_there():
    channel = channels.create("Pituzo")
    channels.add_place(channel["id"], "Kitchen of Grandma Rosa", "yellow kitchen, blue tiles, morning light")
    with pytest.raises(channels.ChannelError):
        channels.add_place(channel["id"], "kitchen of grandma rosa", "duplicate")
    assert "Kitchen of Grandma Rosa: yellow kitchen" in channels.context(channel["id"], "picarones")
    draft = {"channel_id": channel["id"], "style": "3D", "locations": [{"name": "Garden", "description": "green garden"}],
             "scenes": []}
    by_name = {"location": "Garden", "visual": "Pituzo digging", "characters": []}
    by_text = {"location": "", "visual": "Pituzo in the Kitchen of Grandma Rosa", "characters": []}
    assert "Setting: Garden, green garden" in story.scene_prompt(draft, by_name)
    assert "blue tiles" in story.scene_prompt(draft, by_text)
    assert "Setting" not in story.scene_prompt(draft, {"location": "", "visual": "a street", "characters": []})


def test_a_video_becomes_a_source_and_an_episode():
    channel = channels.create("Pituzo")
    progress = []
    with patch.object(channels, "transcribe", return_value="Pituzo encuentra un mapa y lo sigue hasta el parque.") as heard, \
            patch.object(llm, "_generate_response", return_value="Pituzo sigue un mapa hasta el parque."):
        document = channels.add_video(channel["id"], "episodio-3.mp4", b"video-bytes",
                                      progress=lambda value, message="": progress.append(value))
    assert not os.path.exists(heard.call_args.args[0])  # the video itself is not kept
    saved = channels.get(channel["id"])
    assert (document["kind"], saved["documents"][0]["name"]) == ("video", "episodio-3.mp4")
    assert saved["episodes"][0]["summary"] == "Pituzo sigue un mapa hasta el parque."
    assert "mapa" in channels.context(channel["id"], "Pituzo y el mapa")
    assert progress[-1] == 1.0
    with pytest.raises(channels.ChannelError):
        channels.add_video(channel["id"], "notes.exe", b"x")
    with patch.object(channels, "transcribe", return_value="   "), pytest.raises(channels.ChannelError):
        channels.add_video(channel["id"], "silent.mp4", b"x")


# --- the one-click episode ----------------------------------------------------------------------


def _fake_download(url, target):
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "wb") as handle:
        handle.write(b"image")
    return target


def test_one_click_writes_draws_and_renders():
    channel = channels.create("Pituzo")
    hero = characters.create("Pituzo", "brown dachshund", channel_id=channel["id"])
    seen, written = [], []
    with patch.object(llm, "_generate_response", return_value=STORY_REPLY), \
            patch.object(higgsfield, "download", side_effect=_fake_download), \
            patch.object(story, "render", return_value="task-1") as render:
        result = story.produce(
            "Pituzo quiere picarones", [hero["id"]], 15, "es", "3D cartoon", VideoParams(video_subject="x"),
            channel_id=channel["id"], client=client(),
            progress=lambda value, message="": seen.append(value), on_written=written.append,
        )
    made = story.get(result["story_id"])
    assert result["task_id"] == "task-1" and written == [made["id"]]
    assert all(scene["image"] for scene in made["scenes"])
    assert made["locations"][0]["name"] == "Kitchen" and made["scenes"][0]["location"] == "Kitchen"
    render.assert_called_once()
    assert seen == sorted(seen)  # progress only moves forward
    # The channel remembers the episode for the next one.
    assert channels.get(channel["id"])["episodes"][-1]["ref"] == made["id"]


def test_finishing_an_episode_only_draws_what_is_missing():
    draft = story.save({
        "id": "half-done", "title": "t", "style": "", "aspect": "9:16", "characters": [],
        "scenes": [
            {"id": "a", "narration": "uno", "visual": "x", "characters": [], "image": "already.png", "video": ""},
            {"id": "b", "narration": "dos", "visual": "y", "characters": [], "image": "", "video": ""},
        ],
    })
    session = FakeSession()
    with patch.object(higgsfield, "download", side_effect=_fake_download), \
            patch.object(story, "render", return_value="task-2"):
        assert story.complete(draft["id"], VideoParams(video_subject="x"), client=client(session)) == "task-2"
    submitted = [call for call in session.calls if call[0] == "POST" and call[1].endswith(higgsfield.SOUL_ENDPOINT)]
    assert len(submitted) == 1  # only scene "b" was paid for
    assert story.get(draft["id"])["scenes"][0]["image"] == "already.png"


def test_a_failed_scene_stops_the_episode_and_says_which():
    draft = story.save({
        "id": "will-fail", "title": "t", "style": "", "aspect": "9:16", "characters": [],
        "scenes": [{"id": "a", "narration": "uno", "visual": "x", "characters": [], "image": "", "video": ""}],
    })
    broke = FakeSession()
    broke.request = lambda *a, **k: FakeResponse(402, {"detail": "low balance"})
    with patch.object(story, "render") as render, pytest.raises(story.StoryError, match="scene 1"):
        story.complete(draft["id"], VideoParams(video_subject="x"), client=client(broke))
    render.assert_not_called()
    assert "balance" in story.get(draft["id"])["scenes"][0]["error"]


def test_the_price_of_a_new_episode_is_known_before_writing():
    scenes = story.scene_count_for(30)
    assert story.estimate_new(30, client()) == pytest.approx(0.05 * scenes)
    assert story.estimate_new(30, client(), animated=True) == pytest.approx((0.05 + 0.40) * scenes)


# --- the model catalog --------------------------------------------------------------------------


def test_each_model_gets_the_request_it_expects():
    soul_v2 = higgsfield.image_request("soul-v2:720p", "a dog", "ref-1", "9:16")
    assert (soul_v2["resolution"], soul_v2["custom_reference_id"], soul_v2["batch_size"]) == ("720p", "ref-1", 1)
    classic = higgsfield.image_request("soul:4K", "a dog", "ref-1", "9:16")
    assert classic == {"prompt": "a dog", "aspect_ratio": "9:16", "resolution": "4K", "num_images": 1}
    # An unknown choice falls back to the default model instead of failing.
    assert higgsfield.image_model("nope").key == higgsfield.DEFAULT_IMAGE_MODEL
    # A clip is the shortest length the model accepts that still covers the scene.
    assert higgsfield.video_request("kling-3-std", "u", "p", 4.2)["duration"] == 5
    assert higgsfield.video_request("kling-3-std", "u", "p", 4.2)["sound"] == "off"
    assert higgsfield.video_request("kling-2.5-std", "u", "p", 4.2)["duration"] == 5
    assert higgsfield.video_request("kling-2.5-std", "u", "p", 7)["duration"] == 10
    assert higgsfield.video_request("hailuo-2.3", "u", "p", 4.2)["duration"] == 6
    assert higgsfield.video_request("hailuo-2.3", "u", "p", 30)["duration"] == 10
    assert "sound" not in higgsfield.video_request("hailuo-2.3", "u", "p", 5)


def test_a_story_is_drawn_and_priced_with_its_own_models():
    session = FakeSession()
    draft = story.save({
        "id": "own-models", "title": "t", "style": "", "aspect": "9:16", "characters": [],
        "image_model": "soul:2K", "video_model": "hailuo-2.3",
        "scenes": [{"id": "a", "narration": "uno dos tres", "visual": "x", "characters": [], "image": "", "video": ""}],
    })
    price = story.estimate(draft, client(session), animate=True)
    asked = [call[1] for call in session.calls]
    assert asked == ["https://api.higgsfield.ai/estimate/higgsfield-ai/soul/standard",
                     "https://api.higgsfield.ai/estimate/minimax/hailuo-2.3/standard/image-to-video"]
    assert price["total"] == pytest.approx(0.40 + 0.40)
    with patch.object(higgsfield, "download", side_effect=_fake_download):
        story.generate_image(draft["id"], "a", client(session))
    assert any(call[0] == "POST" and call[1].endswith("/higgsfield-ai/soul/standard") for call in session.calls)


def test_a_model_closed_to_the_account_is_reported_not_guessed():
    closed = FakeSession()
    closed.request = lambda *a, **k: FakeResponse(404, {"detail": "not found"})
    assert client(closed).quote("kling-video/v3.0/pro/image-to-video", {}) == (None, False)
    down = FakeSession()
    down.request = lambda *a, **k: FakeResponse(503, {})
    assert client(down).quote("higgsfield-ai/soul/v2/standard", {}) == (None, True)
    assert client().quote(higgsfield.SOUL_ENDPOINT, {"prompt": "x"}) == (0.05, True)


# --- pasting images ----------------------------------------------------------------------------


def _picture(fmt: str, size=(40, 60), mode="RGB") -> bytes:
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new(mode, size, (200, 120, 40) if mode == "RGB" else (200, 120, 40, 128)).save(buffer, fmt)
    return buffer.getvalue()


def test_a_pasted_image_is_checked_and_saved_on_its_side():
    character = characters.create("Pituzo", "dog")
    cid = character["id"]
    png = _picture("PNG")
    characters.add_image(cid, png, "front")
    saved = characters.get(cid)
    assert open(characters.view_paths(saved)["front"], "rb").read() == png  # PNG is kept as it is
    assert characters.view_paths(saved)["front"].endswith(".png")
    characters.add_image(cid, _picture("JPEG"), "left")
    assert characters.view_paths(characters.get(cid))["left"].endswith(".jpg")
    # Other picture formats are saved as PNG, with their transparency.
    characters.add_image(cid, _picture("BMP"), "right")
    right = characters.view_paths(characters.get(cid))["right"]
    assert right.endswith(".png") and open(right, "rb").read(8) == b"\x89PNG\r\n\x1a\n"
    characters.add_image(cid, _picture("GIF", mode="RGB"), "")  # no side: an extra reference
    assert len(characters.get(cid)["photos"]) == 4
    # A second picture for a side replaces the first.
    characters.add_image(cid, _picture("PNG", (80, 80)), "front")
    assert len(characters.get(cid)["photos"]) == 4


def test_anything_that_is_not_an_image_is_refused():
    cid = characters.create("Pituzo", "dog")["id"]
    for bad in (b"", b"not an image at all", b"\x89PNG\r\n\x1a\n" + b"broken", b"<svg onload=alert(1)></svg>"):
        with pytest.raises(characters.CharacterError):
            characters.add_image(cid, bad, "front")
    with pytest.raises(characters.CharacterError, match="too large"):
        characters.add_image(cid, b"0" * (characters.MAX_IMAGE_BYTES + 1), "front")
    assert characters.get(cid)["photos"] == []  # nothing was saved


def test_pasting_saves_the_first_on_the_side_and_reports_the_rest():
    import base64

    from webui import photo_paste

    cid = characters.create("Pituzo", "dog")["id"]
    encode = lambda raw: {"name": "x.png", "type": "image/png", "data": base64.b64encode(raw).decode()}  # noqa: E731
    items = [encode(_picture("PNG")), encode(_picture("PNG", (50, 50))), {"data": "***not base64***"}, "junk", {}]
    saved, problem = photo_paste.save_pasted(cid, items, "back")
    assert saved == 2 and problem
    character = characters.get(cid)
    assert set(characters.view_paths(character)) == {"back"} and len(character["photos"]) == 2
    assert photo_paste.save_pasted(cid, "not a list", "front")[0] == 0
    assert photo_paste.save_pasted(cid, [{"data": "A" * (photo_paste._MAX_BASE64 + 1)}], "front")[0] == 0
