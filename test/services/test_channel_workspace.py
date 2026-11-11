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
    classic = higgsfield.image_request("soul:720p", "a dog", "ref-1", "9:16")
    assert classic == {"prompt": "a dog", "aspect_ratio": "9:16", "resolution": "720p", "num_images": 1}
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
        "image_model": "soul:1080p", "video_model": "hailuo-2.3",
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


# --- connecting with whatever was pasted -------------------------------------------------------

KEY_ID = "e1bd9671-0000-4000-8000-123456789abc"
KEY_SECRET = "s3cr3t_VALUE_abcdefghijklmnopqrstuvwxyz"


class _Gate(FakeSession):
    """Accepts one exact ID:SECRET pair, like the real API, and counts the attempts."""

    def __init__(self, status_when_valid=200):
        super().__init__()
        self.status_when_valid = status_when_valid

    def request(self, method, url, headers=None, data=None, timeout=None):
        self.calls.append((method, url, headers, None))
        if headers["Authorization"] != f"Key {KEY_ID}:{KEY_SECRET}":
            return FakeResponse(401, {"detail": "Invalid credentials"})
        if self.status_when_valid != 200:
            return FakeResponse(self.status_when_valid, {"detail": "Insufficient balance"})
        return FakeResponse(200, {"usd": "0.05"})


@pytest.mark.parametrize("pasted_id, pasted_secret", [
    (KEY_ID, KEY_SECRET),
    (f"  {KEY_ID}\n", f'"{KEY_SECRET}" '),                 # spaces, a line break, quotes
    ("", f"{KEY_ID}:{KEY_SECRET}"),                        # the whole key in the secret field
    (f"{KEY_ID}:{KEY_SECRET}", ""),                        # the whole key in the ID field
    (KEY_ID, f"{KEY_ID}:{KEY_SECRET}"),                    # the ID, and the whole key as the secret
    (KEY_SECRET, KEY_ID),                                  # the two fields swapped
    (KEY_ID, f"Authorization: Key {KEY_ID}:{KEY_SECRET}"),  # the header line from the docs
    (f"{KEY_ID}​", KEY_SECRET),                       # an invisible character from the web page
])
def test_keys_connect_however_they_were_pasted(pasted_id, pasted_secret):
    with patch.dict(config.app, {}), patch.object(config, "save_config"), \
            patch.dict(os.environ, {"HF_API_KEY_ID": "", "HF_API_KEY_SECRET": ""}):
        accepted, _note = higgsfield.connect(pasted_id, pasted_secret, _Gate())
        assert accepted is True
        creds = higgsfield.credentials()
        assert (creds.key_id, creds.key_secret) == (KEY_ID, KEY_SECRET)


def test_wrong_keys_are_not_saved_and_the_shape_explains_why():
    with patch.dict(config.app, {"higgsfield_key_id": "", "higgsfield_key_secret": ""}), \
            patch.object(config, "save_config") as save, \
            patch.dict(os.environ, {"HF_API_KEY_ID": "", "HF_API_KEY_SECRET": ""}):
        gate = _Gate()
        other_id = "11111111-2222-4333-8444-555555555555"
        assert higgsfield.connect(KEY_ID, other_id, gate)[0] is False  # an ID pasted as the secret
        assert len(gate.calls) <= 3  # a few tries, never a loop
        save.assert_not_called()
        assert not higgsfield.is_configured()
        shape = higgsfield.describe_keys(KEY_ID, other_id)
        assert shape["secret_is_uuid"] and shape["id_is_uuid"] and not shape["same"]
        assert KEY_ID not in str(shape) and other_id not in str(shape)  # the shape never carries a key
        # The same value in both fields is not even sent.
        assert higgsfield.credential_candidates(KEY_ID, KEY_ID) == []
        assert higgsfield.connect(KEY_ID, KEY_ID, gate)[0] is False


def test_valid_keys_without_balance_are_accepted_with_a_note():
    with patch.dict(config.app, {}), patch.object(config, "save_config"), \
            patch.dict(os.environ, {"HF_API_KEY_ID": "", "HF_API_KEY_SECRET": ""}):
        accepted, note = higgsfield.connect(KEY_ID, KEY_SECRET, _Gate(status_when_valid=403))
        assert accepted is True and "balance" in note
        assert higgsfield.is_configured()
    # A model closed to the account also means the keys themselves were accepted.
    assert higgsfield.check_credentials(higgsfield.Credentials(KEY_ID, KEY_SECRET), _Gate(404)) == (True, "")


def test_keys_are_kept_when_higgsfield_cannot_be_reached():
    down = FakeSession()
    down.request = lambda *a, **k: FakeResponse(503, {})
    with patch.dict(config.app, {}), patch.object(config, "save_config"), \
            patch.dict(os.environ, {"HF_API_KEY_ID": "", "HF_API_KEY_SECRET": ""}):
        accepted, reason = higgsfield.connect(KEY_ID, KEY_SECRET, down)
        assert accepted is None and reason
        assert higgsfield.credentials().key_secret == KEY_SECRET


# --- prices as Higgsfield really answers them ---------------------------------------------------


def test_prices_are_read_from_totals_and_from_rates_per_second():
    total = {"type": "estimate", "credits": "0.090", "usd": "0.006", "discount": None}
    assert higgsfield.price_from(total, {"prompt": "x"}) == pytest.approx(0.006)
    rate = {"type": "description", "pricing_description": (
        "Standard self-serve rates in USD per video second: 720p: $0.0714. "
        "Total price = selected rate × output duration in seconds.")}
    assert higgsfield.price_from(rate, {"duration": 5}) == pytest.approx(0.357)
    assert higgsfield.price_from(rate, {"duration": 10}) == pytest.approx(0.714)
    # Never a guess: several rates, no duration or an unknown answer leave the price unknown.
    two_rates = {"pricing_description": "USD per video second: 720p: $0.05, 1080p: $0.09. Total price = rate × seconds."}
    assert higgsfield.price_from(two_rates, {"duration": 5}) is None
    assert higgsfield.price_from(rate, {}) is None
    assert higgsfield.price_from({"type": "other"}, {"duration": 5}) is None
    assert higgsfield.price_from({"usd": "soon"}, {}) is None

    by_second = FakeSession()
    by_second.request = lambda *a, **k: FakeResponse(200, rate)
    assert client(by_second).quote("kling-video/v3.0/std/image-to-video", {"duration": 5}) == (pytest.approx(0.357), True)
    assert client(by_second).estimate("kling-video/v3.0/std/image-to-video", {"duration": 5}) == pytest.approx(0.357)


def test_small_prices_keep_the_digits_that_matter():
    from webui import story_view

    assert story_view._money(0.006) == "$0.006"   # not "$0.01", and never "$0.00"
    assert story_view._money(0.004) == "$0.004"
    assert story_view._money(0.09) == "$0.09"
    assert story_view._money(0.042) == "$0.042"
    assert story_view._money(0.357) == "$0.36"
    assert story_view._money(2.5) == "$2.50"
    assert story_view._money(0.0002) == "<$0.001"
    assert story_view._price(None) == "≈ ?"


def test_soul_models_ask_for_resolutions_the_api_accepts():
    for key, model in higgsfield.IMAGE_MODELS.items():
        assert higgsfield.image_request(key, "x", None, "9:16")["resolution"] in ("720p", "1080p"), key



# --- splitting a character sheet ----------------------------------------------------------------


def _sheet(rows=(2, 3), background=(255, 255, 255), size=(600, 1000)) -> bytes:
    """A sheet like the ones image models draw: figures in rows on a plain background."""
    import io

    from PIL import Image, ImageDraw

    image = Image.new("RGB", size, background)
    draw = ImageDraw.Draw(image)
    row_height = size[1] // len(rows)
    for row, count in enumerate(rows):
        cell = size[0] // count
        for column in range(count):
            left, top = column * cell + cell // 5, row * row_height + 30
            right, bottom = (column + 1) * cell - cell // 5, (row + 1) * row_height - 30
            draw.ellipse((left + 10, top, right - 10, top + 90), fill=(40, 30, 20))          # head
            draw.rectangle((left, top + 95, right, bottom - 120), fill=(120, 180, 230))      # shirt
            draw.rectangle((left + 8, bottom - 115, right - 8, bottom), fill=(200, 40, 40))  # shorts
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def test_a_sheet_is_split_into_its_figures_in_reading_order():
    import io

    from PIL import Image

    from app.services import character_sheet

    sheet = _sheet()
    boxes = character_sheet.find_figures(sheet)
    assert len(boxes) == 5
    tops = [box[1] for box in boxes]
    assert tops[0] == tops[1] and tops[2] == tops[3] == tops[4] and tops[0] < tops[2]  # two rows
    assert boxes[0][0] < boxes[1][0] and boxes[2][0] < boxes[3][0] < boxes[4][0]      # left to right
    # No cut-out reaches into a neighbour.
    for index, box in enumerate(boxes):
        for other in boxes[index + 1:]:
            overlap_x = min(box[2], other[2]) - max(box[0], other[0])
            overlap_y = min(box[3], other[3]) - max(box[1], other[1])
            assert overlap_x <= 0 or overlap_y <= 0
    cuts = character_sheet.split(sheet)
    assert len(cuts) == 5
    for cut in cuts:
        figure = Image.open(io.BytesIO(cut))
        assert figure.format == "PNG" and figure.width < 600 and figure.height < 1000


def test_ordinary_photos_are_not_taken_for_sheets():
    import io

    import numpy as np
    from PIL import Image

    from app.services import character_sheet

    assert character_sheet.find_figures(_sheet(rows=(1,))) == []  # one figure: nothing to split
    noise = Image.fromarray(np.random.default_rng(3).integers(0, 255, (300, 300, 3), dtype=np.uint8), "RGB")
    buffer = io.BytesIO()
    noise.save(buffer, "PNG")
    assert character_sheet.find_figures(buffer.getvalue()) == []  # a busy background is a photo
    blank = io.BytesIO()
    Image.new("RGB", (200, 200), "white").save(blank, "PNG")
    assert character_sheet.find_figures(blank.getvalue()) == []
    with pytest.raises(characters.CharacterError):
        character_sheet.find_figures(b"not an image")


def test_sides_come_from_the_vision_model_and_are_never_trusted_blindly():
    from app.services import character_sheet

    names = ["1.png", "2.png", "3.png", "4.png", "5.png"]
    reply = ('Here you go:\n```json\n{"1.png": "front", "2.png": "back", "3.png": "left", '
             '"4.png": "front", "5.png": "sideways"}\n```')
    sides = character_sheet.parse_sides(reply, names)
    assert sides == ["front", "back", "left", "front", ""]
    # One photo per side; a second front view takes the full-body slot.
    assert character_sheet.assign(sides) == ["front", "back", "left", "body", ""]
    assert character_sheet.assign(["front", "front", "front"]) == ["front", "body", ""]
    assert character_sheet.assign(["left", "left"], spare="") == ["left", ""]
    assert character_sheet.parse_sides("I cannot see images", names) == [""] * 5
    assert character_sheet.parse_sides('["front"]', names) == [""] * 5

    cuts = character_sheet.split(_sheet())
    with patch.object(llm, "ask_claude_about_images", return_value=reply) as asked:
        assert character_sheet.classify(cuts) == ["front", "back", "left", "body", ""]
    assert sorted(asked.call_args.args[1]) == names  # the model only gets the cut-outs
    # Without Claude the split still works: the user picks the sides.
    with patch.object(llm, "ask_claude_about_images", side_effect=ValueError("not signed in")):
        assert character_sheet.classify(cuts) == [""] * 5


def test_the_sheet_is_replaced_by_its_cut_outs():
    from app.services import character_sheet

    cid = characters.create("Pituzo", "boy")["id"]
    sheet = _sheet()
    characters.add_image(cid, sheet, "front")
    photo = characters.get(cid)["photos"][0]
    cuts = character_sheet.split(sheet)
    sides = ["front", "back", "left", "body", "right"]
    saved = characters.replace_with_cuts(cid, photo, list(zip(cuts, sides)))
    assert photo not in saved["photos"] and len(saved["photos"]) == 5
    assert set(characters.view_paths(saved)) == set(characters.VIEWS)
    # A broken cut-out changes nothing.
    other = characters.create("Lola", "girl")["id"]
    characters.add_image(other, sheet, "")
    original = characters.get(other)["photos"]
    with pytest.raises(characters.CharacterError):
        characters.replace_with_cuts(other, original[0], [(cuts[0], "front"), (b"broken", "back")])
    assert characters.get(other)["photos"] == original
    with pytest.raises(characters.CharacterError):
        characters.replace_with_cuts(other, "missing.png", [(cuts[0], "front")])


def test_changed_photos_ask_for_a_new_training():
    cid = characters.create("Pituzo", "boy")["id"]
    characters.add_image(cid, _picture("PNG"), "front")
    assert not characters.needs_retraining(characters.get(cid))  # never trained
    trained = characters.train(cid, client())
    assert not characters.needs_retraining(trained)
    characters.add_image(cid, _picture("PNG", (50, 70)), "left")
    assert characters.needs_retraining(characters.get(cid))


def test_claude_only_gets_plain_image_names():
    for names in ({"../x.png": b"1"}, {"a b.png": b"1"}, {"x.exe": b"1"}, {}):
        with patch.object(llm, "find_claude_cli", return_value="claude"), pytest.raises(ValueError):
            llm.ask_claude_about_images("what is this", names)
    with patch.object(llm, "find_claude_cli", return_value=""), pytest.raises(ValueError, match="not found"):
        llm.ask_claude_about_images("what is this", {"1.png": b"1"})
