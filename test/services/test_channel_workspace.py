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
    assert classic == {"prompt": "a dog", "aspect_ratio": "9:16", "resolution": "720p", "batch_size": 1}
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
        if "soul" in key:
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



# --- the lasting look and the outfit of each episode ----------------------------------------------


def test_the_look_is_described_from_the_photos_without_clothes():
    cid = characters.create("Pituzo", "old text", kind="person")["id"]
    with pytest.raises(characters.CharacterError, match="photo"):
        characters.describe(cid)  # nothing to look at yet
    characters.add_image(cid, _picture("PNG", (2000, 1500)), "front")
    characters.add_image(cid, _picture("PNG"), "left")
    reply = '  "8-year-old boy, short straight black hair,\n warm tan skin, round face"  '
    with patch.object(llm, "ask_claude_about_images", return_value=reply) as asked:
        text = characters.describe(cid)
    assert text == "8-year-old boy, short straight black hair, warm tan skin, round face"
    prompt, images = asked.call_args.args[0], asked.call_args.args[1]
    assert "Do NOT mention clothes" in prompt and "a real person" in prompt and "Do not name" in prompt
    assert sorted(images) == ["1.jpg", "2.jpg"]
    # Photos travel reduced, never at full size.
    import io

    from PIL import Image

    assert max(Image.open(io.BytesIO(images["1.jpg"])).size) <= 1024
    assert characters.get(cid)["description"] == "old text"  # a proposal: nothing is saved by itself
    with patch.object(llm, "ask_claude_about_images", side_effect=ValueError("not signed in")), \
            pytest.raises(characters.CharacterError, match="not signed in"):
        characters.describe(cid)


def test_each_episode_has_its_own_outfit_in_every_scene():
    hero = characters.create("Pituzo", "8-year-old boy, short black hair")
    reply = json.dumps({
        "title": "Pituzo y la lluvia", "summary": "Llueve.",
        "wardrobe": [{"name": "Pituzo", "outfit": "green raincoat, yellow rubber boots"}, {"name": "", "outfit": "x"}],
        "scenes": [
            {"narration": "Llueve.", "visual": "Pituzo looks at the rain", "characters": ["Pituzo"]},
            {"narration": "Salta.", "visual": "Pituzo jumps in a puddle", "characters": ["Pituzo"]},
            {"narration": "Sale el sol.", "visual": "Empty street, sun", "characters": []},
        ],
    })
    prompts = []

    def model(prompt, app_config=None):
        prompts.append(prompt)
        return reply

    with patch.object(llm, "_generate_response", side_effect=model):
        written = story.write("Pituzo bajo la lluvia", [hero["id"]], 15, "es")
    assert '"wardrobe"' in prompts[0] and "ONE set of clothes for this episode" in prompts[0]
    assert written["wardrobe"] == [{"name": "Pituzo", "tag": "", "outfit": "green raincoat, yellow rubber boots"}]
    first, second, empty = (story.scene_prompt(written, scene) for scene in written["scenes"])
    for prompt in (first, second):  # the same clothes in every scene of the episode
        assert "8-year-old boy, short black hair, wearing green raincoat, yellow rubber boots" in prompt
        assert "Pituzo" not in prompt  # a name means nothing to the image model
    assert "wearing" not in empty
    # A story written before wardrobes existed still draws: just the lasting look.
    old = dict(written, wardrobe=None)
    assert "wearing" not in story.scene_prompt(old, written["scenes"][0])


# --- the full model catalog and the settings of a story ------------------------------------------


def test_every_catalog_entry_builds_a_request_its_endpoint_accepts():
    assert len(higgsfield.IMAGE_MODELS) >= 15 and len(higgsfield.VIDEO_MODELS) >= 25
    assert higgsfield.DEFAULT_IMAGE_MODEL in higgsfield.IMAGE_MODELS
    assert higgsfield.DEFAULT_VIDEO_MODEL in higgsfield.VIDEO_MODELS
    for key, model in higgsfield.IMAGE_MODELS.items():
        payload = higgsfield.image_request(key, "a boy", "ref-1", "16:9")
        assert payload["prompt"] == "a boy" and payload["aspect_ratio"] == "16:9", key
        # Only the Soul family the character was trained for gets the character reference.
        assert ("custom_reference_id" in payload) == (model.family == higgsfield.SOUL_MODEL_VERSION), key
        assert not model.endpoint.startswith("/") and " " not in model.endpoint, key
    for key, model in higgsfield.VIDEO_MODELS.items():
        payload = higgsfield.video_request(key, "https://x/y.png", "motion", 4.2, "9:16")
        assert payload["image_url"] and payload["duration"] in model.durations and payload["duration"] >= 5, key
        assert payload.get("generate_audio") is not True and payload.get("sound") != "on", key  # the app adds the sound
    # Old keys saved in stories and settings keep working.
    for old in ("soul-v2:1080p", "soul-v2:720p", "soul:1080p", "kling-3-std", "kling-3-pro", "kling-2.5-std", "hailuo-2.3"):
        assert old in higgsfield.IMAGE_MODELS or old in higgsfield.VIDEO_MODELS, old
    # A model that must be told the shape gets the nearest one it supports.
    assert higgsfield.video_request("ltx-2.5-pro:1080p", "u", "p", 5, "9:16")["aspect_ratio"] == "9:16"
    assert higgsfield.video_request("ltx-2.5-pro:1080p", "u", "p", 5, "1:1")["aspect_ratio"] == "16:9"
    assert higgsfield.video_request("ltx-2.5-pro:1080p", "u", "p", 5, "9:16")["duration"] == 6
    assert "aspect_ratio" not in higgsfield.video_request("kling-3-std", "u", "p", 5, "9:16")
    assert higgsfield.image_request("ideogram-4:turbo", "x", None, "1:1")["rendering_speed"] == "TURBO"


def test_a_rate_per_second_is_read_for_the_resolution_asked():
    text = {"type": "description", "pricing_description": (
        "Standard self-serve rates in USD per video second: 480p: $0.0375; 720p: $0.0750; 1080p: $0.1500. "
        "Total price = selected rate × output duration in seconds.")}
    assert higgsfield.price_from(text, {"duration": 5, "resolution": "720p"}) == pytest.approx(0.375)
    assert higgsfield.price_from(text, {"duration": 5, "resolution": "1080p"}) == pytest.approx(0.75)
    assert higgsfield.price_from(text, {"duration": 5}) is None                      # which rate? not guessed
    assert higgsfield.price_from(text, {"duration": 5, "resolution": "8k"}) is None


def test_drawing_again_is_a_new_request_even_without_a_seed():
    session = FakeSession()
    api = client(session)
    payload = higgsfield.image_request("ideogram-4:default", "a dog", None, "9:16")
    api.submit("ideogram/v4.0", payload)
    api.submit("ideogram/v4.0", payload)            # a double click: the same request
    api.submit("ideogram/v4.0", payload, nonce="7")  # "draw again": a new one
    keys = [call[2]["Idempotency-Key"] for call in session.calls]
    assert keys[0] == keys[1] != keys[2]
    draft = {"style": "", "aspect": "9:16", "image_model": "ideogram-4:default", "scenes": []}
    scene = {"id": "a", "visual": "x", "narration": "y", "characters": []}
    assert "seed" not in story.image_payload(draft, scene, variation=7)   # this model has no seed
    assert story.image_payload(dict(draft, image_model="soul-v2:1080p"), scene, variation=7)["seed"] == 7


def test_a_story_changes_its_shape_models_and_style():
    draft = story.save({"id": "settings-story", "title": "t", "style": "3D", "aspect": "9:16", "characters": [],
                        "scenes": [{"id": "a", "narration": "uno", "visual": "x", "characters": [], "image": "", "video": ""}]})
    changed = story.update_settings(draft["id"], aspect="16:9", image_model="z-image-turbo:2k",
                                    video_model="wan-3:720p", style="  watercolor  ", animated=True)
    assert (changed["aspect"], changed["image_model"], changed["video_model"]) == ("16:9", "z-image-turbo:2k", "wan-3:720p")
    assert changed["style"] == "watercolor" and changed["animated"] is True
    # Unknown values are ignored instead of breaking the story.
    same = story.update_settings(draft["id"], aspect="5:7", image_model="nope", video_model="nope")
    assert (same["aspect"], same["image_model"], same["video_model"]) == ("16:9", "z-image-turbo:2k", "wan-3:720p")
    scene = same["scenes"][0]
    assert story.image_payload(same, scene)["aspect_ratio"] == "16:9"
    assert story.image_payload(same, scene)["resolution"] == "2k"
    clip = story.video_payload(same, scene, "https://x/y.png")
    assert clip["resolution"] == "720p" and clip["generate_audio"] is False
    session = FakeSession()
    with patch.object(higgsfield, "download", side_effect=_fake_download):
        drawn = story.generate_image(draft["id"], "a", client(session))
    assert any(call[1].endswith("/z-image/turbo") for call in session.calls if call[0] == "POST")
    assert drawn["scenes"][0]["image_model"] == "z-image-turbo:2k"  # what drew it is remembered


def test_the_storyboard_knows_which_scene_is_being_drawn():
    import threading

    from webui import jobs, story_view

    release = threading.Event()
    started = threading.Event()

    def work(report):
        jobs.note("scenes-live-story", scene_id="s2")
        started.set()
        release.wait(5)

    def single(report):
        release.wait(5)

    try:
        assert jobs.start_job("scenes-live-story", "draw", work)
        assert jobs.start_job("scenes-live-story-s5-v", "animate", single)
        assert jobs.start_job("scenes-other-story", "draw", single)
        started.wait(5)
        assert story_view._scenes_in_progress("live-story") == {"s2", "s5"}
        assert story_view._scenes_in_progress("nobody") == set()
    finally:
        release.set()


# --- what the image model is told ----------------------------------------------------------------


def _story_with(hero, **fields):
    scene = {"id": "s1", "narration": "Pituzo mira el pastel.", "characters": [hero["id"]], "image": "", "video": "",
             "visual": "Medium shot of {Pituzo} reaching for a cake, {Pituzo}'s tongue out", "people": 1,
             "location": "Kitchen"}
    draft = {"id": "prompt-story", "title": "El plan", "style": "3D cartoon, warm light.", "aspect": "9:16",
             "characters": [hero["id"]], "scenes": [scene],
             "wardrobe": [{"name": "Pituzo", "tag": "the boy", "outfit": "red pyjamas"}],
             "locations": [{"name": "Kitchen", "description": "small yellow kitchen"}]}
    draft.update(fields)
    return draft


def test_the_image_model_is_told_who_is_who_never_a_name():
    hero = characters.create("Pituzo", "A boy of about 8 years old, slim build, short black hair.")
    draft = _story_with(hero)
    prompt = story.scene_prompt(draft, draft["scenes"][0])
    assert prompt == (
        "Medium shot of the 8-year-old boy reaching for a cake, the 8-year-old boy's tongue out. "
        "The 8-year-old boy: a boy of about 8 years old, slim build, short black hair, wearing red pyjamas. "
        "The 8-year-old boy is a small child, clearly 8 years old: short, small body, round childlike face, head no higher than an adult's chest, never a teenager. "
        "Setting: Kitchen, small yellow kitchen. Only the 8-year-old boy in the frame, shown once, nobody else. "
        "Style: 3D cartoon, warm light. No text, letters or watermarks.")
    # The clip is asked to move what the picture shows, with the same words.
    motion = story.video_payload(draft, draft["scenes"][0], "https://x/y.png")["prompt"]
    assert motion.startswith("Medium shot of the 8-year-old boy reaching") and "Pituzo" not in motion


def test_extras_and_several_people_keep_their_own_tag():
    hero = characters.create("Pituzo", "A boy with a slim build.")
    twin = characters.create("Tito", "A boy with a round face.")
    draft = _story_with(hero, characters=[hero["id"], twin["id"]], extras=[
        {"name": "Lola", "tag": "the girl", "description": "girl with long black braids, red dress"}])
    draft["wardrobe"].append({"name": "Tito", "tag": "the boy", "outfit": "blue overalls"})  # the same tag by mistake
    scene = dict(draft["scenes"][0], visual="Wide shot of {Pituzo} and Tito running from {Lola}", people=3,
                 characters=[hero["id"]])  # the writer forgot to list Tito
    prompt = story.scene_prompt(draft, scene)
    assert "Wide shot of the boy and the other boy running from the girl." in prompt
    assert "The other boy: a boy with a round face, wearing blue overalls." in prompt
    assert "The girl: girl with long black braids, red dress." in prompt
    assert "Only the boy, the other boy and the girl in the frame, each shown once, nobody else." in prompt
    # Alone in the frame, an animal is named by its tag: "one person" would add somebody.
    dog = dict(draft, extras=[{"name": "Canelo", "tag": "the brown dog", "description": "brown dog, red bandana"}])
    asleep = dict(scene, visual="Ground level shot of {Canelo} asleep on a pile of socks", people=1, characters=[])
    alone = story.scene_prompt(dog, asleep)
    assert "Only the brown dog in the frame, shown once, nobody else." in alone and "person" not in alone
    # A count that does not match who is known is still said, as a number.
    assert "Exactly 4 characters in the frame, each shown once." in story.scene_prompt(draft, dict(scene, people=4))
    # Lola is described only in the scenes she is in.
    assert "braids" not in story.scene_prompt(draft, draft["scenes"][0])
    empty = dict(scene, visual="An empty street at dawn", characters=[], people=0)
    assert "No people in the frame" in story.scene_prompt(draft, empty)


def test_a_story_written_before_tags_still_reads_well():
    hero = characters.create("Pituzo", "A boy of about 8 years old, slim build, short black hair.")
    old = {"id": "old-story", "style": "3D", "characters": [hero["id"]], "scenes": []}
    scene = {"id": "a", "visual": "Close-up of Pituzo's eyes on the cake", "characters": [hero["id"]]}
    prompt = story.scene_prompt(old, scene)
    assert prompt.startswith("Close-up of the boy of about 8 years old's eyes on the cake. "
                             "The boy of about 8 years old: slim build, short black hair. "
                             "The boy of about 8 years old is a small child, clearly 8 years old: short, small body, round childlike face, head no higher than an adult's chest, never a teenager. "
                             "Only the boy of about 8 years old in the frame, shown once")
    # A picture typed by hand loses the writer's count: nobody knows how many are in it now.
    saved = story.save(dict(old, title="t", scenes=[dict(scene, narration="x", people=1, image="", video="")]))
    changed = story.update_scene(saved["id"], "a", visual="{Pituzo} and his dog on the beach")
    assert changed["scenes"][0]["people"] is None
    assert "in the frame" not in story.scene_prompt(changed, changed["scenes"][0])


def test_the_writer_is_told_how_to_write_for_an_image_model():
    hero = characters.create("Pituzo", "A boy of about 8 years old.")
    reply = json.dumps({
        "title": "El pastel", "summary": "Pituzo quiere pastel.",
        "wardrobe": [{"name": "Pituzo", "tag": "the boy", "outfit": "red pyjamas"}],
        "extras": [{"name": "Lola", "tag": "the girl", "description": "10-year-old girl"}],
        "scenes": [{"narration": "Pituzo ve el pastel.", "visual": "Medium shot of {Pituzo} staring at a cake",
                    "people": "1", "characters": ["Pituzo"]},
                   {"narration": "Fin.", "visual": "An empty plate", "people": 0, "characters": []}],
    })
    prompts = []

    def model(prompt, app_config=None):
        prompts.append(prompt)
        return reply

    with patch.object(llm, "_generate_response", side_effect=model):
        written = story.write("Pituzo y el pastel", [hero["id"]], 15, "es", "3D cartoon")
    asked = prompts[0]
    for rule in ("NEVER write a character's name as plain text", "{Name}", '"people"', '"tag"',
                 "knows NOTHING about the story", "30 to 60 words"):
        assert rule in asked, rule
    assert [scene["people"] for scene in written["scenes"]] == [1, 0]
    assert written["wardrobe"][0]["tag"] == "the boy" and written["extras"][0]["tag"] == "the girl"
    assert "the 6-year-old boy" in asked  # the rule: a child's tag says the age
    assert "Medium shot of the 8-year-old boy staring at a cake. The 8-year-old boy: a boy of about 8 years old, " \
        "wearing red pyjamas." \
        in story.scene_prompt(written, written["scenes"][0])


def test_an_old_story_gets_its_pictures_rewritten_and_keeps_its_narration():
    hero = characters.create("Pituzo", "A boy of about 8 years old, slim build.")
    saved = story.save({
        "id": "rewrite-story", "title": "El plan de Pituzo", "premise": "Pituzo quiere pastel", "style": "3D",
        "aspect": "9:16", "language": "es", "seconds": 20, "characters": [hero["id"]],
        "scenes": [
            {"id": "a", "narration": "Pituzo ve el pastel.", "visual": "Close-up of Pituzo's eyes", "characters": [hero["id"]],
             "image": "old.png", "video": ""},
            {"id": "b", "narration": "Se lo come.", "visual": "Pituzo eats", "characters": [], "image": "", "video": ""},
        ]})
    good = json.dumps({
        "wardrobe": [{"name": "Pituzo", "tag": "the boy", "outfit": "red pyjamas"}],
        "locations": [{"name": "Kitchen", "description": "yellow kitchen"}],
        "scenes": [{"visual": "Medium shot of {Pituzo} staring at a cake", "people": 1, "location": "Kitchen",
                    "characters": ["Pituzo"]},
                   {"visual": "Medium shot of {Pituzo} eating cake with both hands", "people": 1,
                    "location": "Kitchen", "characters": ["Pituzo"]}]})
    short = json.dumps({"scenes": [{"visual": "only one"}]})
    prompts, replies = [], [short, good]

    def model(prompt, app_config=None):
        prompts.append(prompt)
        return replies.pop(0)

    with patch.object(llm, "_generate_response", side_effect=model):
        rewritten = story.rewrite_visuals(saved["id"])
    assert len(prompts) == 2  # a reply with the wrong number of scenes is asked again
    assert "1. Pituzo ve el pastel." in prompts[0] and "Keep every narration exactly" in prompts[0]
    assert "{Name}" in prompts[0] and "- Pituzo" in prompts[0]
    assert [scene["narration"] for scene in rewritten["scenes"]] == ["Pituzo ve el pastel.", "Se lo come."]
    assert rewritten["scenes"][0]["image"] == "old.png"  # drawn pictures stay until they are drawn again
    assert rewritten["scenes"][1]["characters"] == [hero["id"]] and rewritten["rewritten_at"]
    assert story.scene_prompt(rewritten, rewritten["scenes"][1]).startswith(
        "Medium shot of the 8-year-old boy eating cake with both hands. The 8-year-old boy: a boy of about "
        "8 years old, slim build, wearing red pyjamas. The 8-year-old boy is a small child, clearly 8 years old: short, small body, round childlike face, head no higher than an adult's chest, never a teenager. "
        "Setting: Kitchen, yellow kitchen. Only the 8-year-old boy in the frame, shown once")
    with patch.object(llm, "_generate_response", return_value=short), pytest.raises(story.StoryError):
        story.rewrite_visuals(saved["id"])
    assert story.get(saved["id"])["scenes"][0]["visual"] == "Medium shot of {Pituzo} staring at a cake"


def _channel_story(story_id="world-story"):
    channel = channels.create("Las aventuras de Pituzo")
    channels.update(channel["id"], rules="Cada episodio termina con una enseñanza.",
                    notes="Lola lleva trenzas negras y un vestido rojo.")
    channels.add_place(channel["id"], "Casa azul", "blue two-storey house in Barranco, wooden balcony")
    hero = characters.create("Pituzo", "A boy of about 8 years old, slim build.", channel_id=channel["id"])
    saved = story.save({
        "id": story_id, "title": "El plan de Pituzo", "premise": "Pituzo quiere el último trozo de pastel",
        "style": "3D", "aspect": "9:16", "language": "es", "seconds": 20, "channel_id": channel["id"],
        "characters": [hero["id"]], "image_model": "soul-v2:1080p", "task_id": "old-video",
        "scenes": [
            {"id": "a", "narration": "Pituzo ve el pastel.", "visual": "Pituzo's eyes", "characters": [hero["id"]],
             "image": "old.png", "video": ""},
            {"id": "b", "narration": "Se lo come.", "visual": "Pituzo eats", "characters": [], "image": "", "video": ""},
        ]})
    channels.add_episode(channel["id"], saved["title"], "Pituzo se come el pastel.", "story", saved["id"])
    channels.add_episode(channel["id"], "Pituzo y la lluvia", "Pituzo salta en los charcos.", "story", "another")
    return channel, hero, saved


def test_rewriting_the_pictures_uses_what_the_channel_knows():
    channel, hero, saved = _channel_story()
    reply = json.dumps({"scenes": [{"visual": "Medium shot of {Pituzo} staring at a cake", "people": 1},
                                   {"visual": "Medium shot of {Pituzo} eating cake", "people": 1}]})
    prompts, stages = [], []

    def model(prompt, app_config=None):
        prompts.append(prompt)
        return reply

    with patch.object(llm, "_generate_response", side_effect=model):
        story.rewrite_visuals(saved["id"], progress=lambda value, stage="": stages.append(stage))
    asked = prompts[0]
    # The bible, the places and the other episodes travel with the request, like when a story is written.
    for known in ("Cada episodio termina con una enseñanza.", "trenzas negras y un vestido rojo",
                  "Casa azul: blue two-storey house", "Pituzo y la lluvia"):
        assert known in asked, known
    assert "Pituzo se come el pastel." not in asked  # not its own entry in the memory: it is not a past episode
    assert "this section wins" in asked and "keep that look exactly" in asked
    assert asked.index("## Channel material") < asked.index("## Output format")
    assert stages == ["reading", "writing", "saving"]


def test_the_whole_story_is_written_again_in_its_place():
    channel, hero, saved = _channel_story("whole-story")
    reply = json.dumps({
        "title": "Pituzo y el último trozo", "hook_title": "Solo quedaba uno", "summary": "Pituzo aprende a compartir.",
        "wardrobe": [{"name": "Pituzo", "tag": "the boy", "outfit": "red pyjamas"}],
        "extras": [{"name": "Lola", "tag": "the girl", "description": "9-year-old girl, black braids, red dress"}],
        "scenes": [
            {"narration": "Solo queda un trozo.", "visual": "Medium shot of {Pituzo} staring at a cake", "people": 1,
             "characters": ["Pituzo"]},
            {"narration": "Lola también lo quiere.", "visual": "Two-shot of {Pituzo} and {Lola}", "people": 2,
             "characters": ["Pituzo"]},
            {"narration": "Lo parten en dos.", "visual": "Close shot of {Pituzo} cutting the cake", "people": 1,
             "characters": ["Pituzo"]},
        ]})
    prompts = []

    def model(prompt, app_config=None):
        prompts.append(prompt)
        return reply

    with patch.object(llm, "_generate_response", side_effect=model):
        rewritten = story.rewrite_story(saved["id"])
    asked = prompts[0]
    assert "Pituzo quiere el último trozo de pastel" in asked           # the same idea
    assert "## First draft of this story" in asked and "1. Pituzo ve el pastel." in asked
    assert "Casa azul: blue two-storey house" in asked and "Cada episodio termina con una enseñanza." in asked
    # The same story, in its place: id, channel, cast and models stay; the scenes are new.
    assert rewritten["id"] == saved["id"] and rewritten["channel_id"] == channel["id"]
    assert rewritten["characters"] == [hero["id"]] and rewritten["image_model"] == "soul-v2:1080p"
    assert rewritten["title"] == "Pituzo y el último trozo" and rewritten["hook_title"] == "Solo quedaba uno"
    assert [scene["narration"] for scene in rewritten["scenes"]] == [
        "Solo queda un trozo.", "Lola también lo quiere.", "Lo parten en dos."]
    assert all(not scene["image"] and scene["id"] not in ("a", "b") for scene in rewritten["scenes"])
    assert rewritten["task_id"] == "" and rewritten["rewritten_at"]
    # The channel's memory follows the new version instead of keeping two.
    episodes = [e for e in channels.get(channel["id"])["episodes"] if e["ref"] == saved["id"]]
    assert len(episodes) == 1 and episodes[0]["title"] == "Pituzo y el último trozo"
    assert episodes[0]["summary"] == "Pituzo aprende a compartir."
    # A reply that cannot be used leaves the story as it was.
    with patch.object(llm, "_generate_response", return_value="no json"), pytest.raises(story.StoryError):
        story.rewrite_story(saved["id"])
    assert story.get(saved["id"])["title"] == "Pituzo y el último trozo"


# --- the age of a child, animating every scene and the final video ---------------------------------


def test_a_child_keeps_its_age_in_every_picture():
    hero = characters.create("Pituzo", "A boy of about 6 years old, slim build, short black hair.")
    draft = _story_with(hero)
    prompt = story.scene_prompt(draft, draft["scenes"][0])
    # The age is in the sentence that describes the action, not only in the description after it.
    assert prompt.startswith("Medium shot of the 6-year-old boy reaching for a cake, the 6-year-old boy's tongue out.")
    assert "The 6-year-old boy is a small child, clearly 6 years old: short, small body" in prompt
    # Changing the age in the character is enough: the next picture is asked with the new one.
    characters.update(hero["id"], description="A boy of about 9 years old, slim build.")
    assert "the 9-year-old boy" in story.scene_prompt(draft, draft["scenes"][0])
    # Ages are read as people write them; an adult gets no child sentence, a tag with an age is kept.
    assert [story._age(text) for text in ("6-year-old girl", "niño de 8 años", "a tall man", "about 35 years old")] \
        == [6, 8, None, 35]
    assert story._aged_tag("the grandmother", 70) == "the grandmother"
    assert story._aged_tag("the 5-year-old girl", 6) == "the 5-year-old girl"
    adult = characters.create("Rosa", "A woman of about 70 years old, grey hair.")
    grown = _story_with(hero, characters=[adult["id"]], wardrobe=[{"name": "Rosa", "tag": "the grandmother", "outfit": ""}])
    alone = dict(grown["scenes"][0], visual="Medium shot of {Rosa} cooking", characters=[adult["id"]])
    assert "small child" not in story.scene_prompt(grown, alone)


def _three_scenes(story_id="to-animate"):
    def scene(key, words, image="", clip=""):
        return {"id": key, "narration": " ".join(["palabra"] * words), "visual": "x", "characters": [],
                "image": image, "video": clip}

    return story.save({"id": story_id, "title": "t", "style": "", "aspect": "9:16", "characters": [],
                       "scenes": [scene("a", 10, "a.png", "a.mp4"), scene("b", 14, "b.png"), scene("c", 24)]})


def test_animating_everything_only_does_what_is_missing_and_says_which_scene():
    draft = _three_scenes()
    done, told = [], []

    def draw(story_id, scene_id, client, retries):
        done.append(("draw", scene_id))
        current = story.get(story_id)
        story._scene(current, scene_id)["image"] = f"{scene_id}.png"
        story.save(current)

    def animate(story_id, scene_id, client=None):
        done.append(("animate", scene_id))
        current = story.get(story_id)
        story._scene(current, scene_id)["video"] = f"{scene_id}.mp4"
        return story.save(current)

    with patch.object(story, "_draw_with_retry", side_effect=draw), patch.object(story, "animate", side_effect=animate):
        after = story.prepare(draft["id"], animated=True, on_scene=told.append)
    assert done == [("animate", "b"), ("draw", "c"), ("animate", "c")]  # "a" was complete: nothing paid for it
    # The storyboard is told which scene, again when its animation starts, and that nothing is left at the end.
    assert told == ["b", "c", "c", ""]
    assert all(scene["image"] and scene["video"] for scene in after["scenes"])
    # Without animation only the missing picture is drawn; a failure still clears the scene being worked on.
    again = _three_scenes("to-draw")
    done.clear()
    told.clear()
    with patch.object(story, "_draw_with_retry", side_effect=story.StoryError("no balance")), \
            patch.object(story, "animate") as never, pytest.raises(story.StoryError, match="scene 3"):
        story.prepare(again["id"], animated=False, on_scene=told.append)
    never.assert_not_called()
    assert told == ["c", ""]


def test_a_clip_is_as_short_as_its_narration_allows_and_the_price_adds_up():
    draft = _three_scenes("to-price")
    lengths = [story.video_payload(draft, scene, "https://x/y.png")["duration"] for scene in draft["scenes"]]
    # 4, 5.6 and 9.6 seconds of narration: each clip is slowed down a little instead of paying for every second.
    assert lengths == [4, 5, 8]
    asked = []

    class Prices:
        def estimate(self, endpoint, payload):
            asked.append(payload["duration"])
            return round(0.0714 * payload["duration"], 4)

    cost = story.animation_cost(draft, Prices())
    assert cost == {"clips": 2, "seconds": 13, "total": 0.928}  # the scene that has a clip is not counted
    assert asked == [5, 8]  # one free question per length, not one per scene
    same = dict(draft, scenes=[dict(scene, video="") for scene in draft["scenes"]] * 2)
    asked.clear()
    assert story.animation_cost(same, Prices())["clips"] == 6 and asked == [4, 5, 8]

    class Unknown:
        def estimate(self, endpoint, payload):
            return None

    assert story.animation_cost(draft, Unknown())["total"] is None  # never a made-up price


def test_a_short_clip_is_stretched_to_cover_its_narration(tmp_path):
    import subprocess

    from app.services import video
    from app.utils import utils

    source, target = str(tmp_path / "clip.mp4"), str(tmp_path / "fitted.mp4")
    subprocess.run([utils.get_ffmpeg_binary(), "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=c=blue:s=180x320:r=24:d=1", "-pix_fmt", "yuv420p", source], check=True, timeout=120)
    assert story.fit_clip(source, 0.9, target) == source  # long enough: used as it is
    fitted = story.fit_clip(source, 2.2, target)
    assert fitted == target
    clip = video._open_video_clip_quietly(fitted)
    try:
        assert clip.duration >= 2.2  # slowed down and its last frame held: the next scene starts on time
    finally:
        video.close_clip(clip)
    assert story.fit_clip(str(tmp_path / "missing.mp4"), 3, target) == str(tmp_path / "missing.mp4")


def test_a_story_chooses_the_transition_between_its_scenes():
    draft = _three_scenes("to-cut")
    assert story.transition_of(draft) == "Crossfade"  # a soft blend unless another is chosen
    assert story.transition_of(story.update_settings(draft["id"], transition="SlideIn")) == "SlideIn"
    assert story.transition_of(story.update_settings(draft["id"], transition="")) == ""  # a plain cut
    assert story.transition_of(story.update_settings(draft["id"], transition="Wobble")) == ""  # unknown: ignored


def test_every_scene_is_drawn_again_when_the_character_changed():
    draft = _three_scenes("to-redraw")
    drawn, told = [], []

    def draw(story_id, scene_id, client=None, regenerate=False):
        drawn.append((scene_id, regenerate))
        if scene_id == "c" and len(drawn) > 3:
            raise story.StoryError("no balance")
        return story.get(story_id)

    with patch.object(story, "generate_image", side_effect=draw):
        story.redraw(draft["id"], on_scene=told.append)
        assert drawn == [("a", True), ("b", True), ("c", True)]  # all of them, each as a new picture
        assert told == ["a", "b", "c", ""]
        told.clear()
        with pytest.raises(story.StoryError, match="scene 3"):
            story.redraw(draft["id"], on_scene=told.append)
    assert told[-1] == "" and "balance" in story.get(draft["id"])["scenes"][2]["error"]


# --- stories whose characters talk ----------------------------------------------------------------

SPOKEN_REPLY = json.dumps({
    "title": "El corazón del espejo", "hook_title": "¿Qué hiciste?", "summary": "Pituzo ensucia el espejo por amor.",
    "wardrobe": [{"name": "Pituzo", "tag": "the boy", "outfit": "yellow pyjamas",
                  "voice": "a small boy's high-pitched, shy voice"}],
    "extras": [{"name": "Mamá", "tag": "the mother", "description": "36-year-old woman, blue bathrobe",
                "voice": "a warm, firm woman's voice"}],
    "scenes": [
        {"speaker": "Mamá", "line": "¿Quién llenó mi espejo de pasta?", "delivery": "annoyed, hands on hips",
         "visual": "Medium shot of {Mamá} facing the camera in a bathroom doorway", "people": 1, "characters": []},
        {"speaker": "Pituzo", "line": 'Dice "te amo", mamá.', "delivery": "shy",
         "visual": "Close-up of {Pituzo} looking up at the camera", "people": 1, "characters": ["Pituzo"]},
        {"speaker": "", "line": "", "visual": "An empty bathroom"},
    ],
})


def _spoken_story():
    hero = characters.create("Pituzo", "A boy of about 6 years old, slim build.")
    prompts = []

    def model(prompt, app_config=None):
        prompts.append(prompt)
        return SPOKEN_REPLY

    with patch.object(llm, "_generate_response", side_effect=model):
        written = story.write("Pituzo pinta el espejo con pasta de dientes", [hero["id"]], 30, "es-ES",
                              "Cinematic realistic photo", speech="characters", video_model="kling-2.5-std")
    return hero, written, prompts[0]


def test_a_story_can_be_told_by_its_characters_talking():
    hero, written, asked = _spoken_story()
    # The writer is asked for a sketch in shots with one spoken line each, not for a narration.
    for rule in ("There is NO narrator", "exactly 5 shots", "ONE character speaks ONE line", '"speaker"', '"line"',
                 '"voice"', '"delivery"', "NEVER write a character's name as plain text", "- Pituzo"):
        assert rule in asked, rule
    assert "Narration: about" not in asked
    # Spanish lines are asked without Spain-only slang, whatever region the language setting names.
    assert "neutral Latin American Spanish (no Spain-only words" in asked and "neutral Latin American accent" in asked
    assert "Latin American" not in story.build_prompt("x", [], 30, "en-US", "3D", speech="characters")
    assert story.speaks(written) and written["speech"] == "characters"
    # A shot without a line is dropped; the others keep who speaks and how.
    assert [(scene["speaker"], scene["narration"], scene["delivery"]) for scene in written["scenes"]] == [
        ("Mamá", "¿Quién llenó mi espejo de pasta?", "annoyed, hands on hips"), ("Pituzo", 'Dice "te amo", mamá.', "shy")]
    assert written["wardrobe"][0]["voice"] == "a small boy's high-pitched, shy voice"
    assert written["extras"][0]["voice"] == "a warm, firm woman's voice"
    # A narrated story is asked for and kept as before: no speech fields appear in it.
    assert story.speaks({"speech": "narrator"}) is False and story.speaks({}) is False
    assert "NO narrator" not in story.build_prompt("x", [], 30, "es", "3D")


def test_the_clip_of_a_spoken_scene_carries_the_line_the_voice_and_the_sound():
    hero, written, _ = _spoken_story()
    mother, boy = written["scenes"]
    # The chosen model has no sound: a spoken story falls back to one that can voice the clip.
    assert not higgsfield.video_model("kling-2.5-std").sound and story.clip_model(written).key == "kling-3-std"
    payload = story.video_payload(written, mother, "https://x/y.png")
    assert payload["sound"] == "on" and payload["duration"] == 5  # 6 words: about 2.6 s of speech plus a breath
    assert payload["prompt"] == (
        "Medium shot of the mother facing the camera in a bathroom doorway. "
        'The mother says in Spanish, in a warm, firm woman\'s voice, annoyed, hands on hips: '
        '"¿Quién llenó mi espejo de pasta?". '
        "Only the mother speaks, clearly, with the lips moving with the words; nobody else talks. "
        "No narrator, no music, no subtitles or text on screen. Natural acting and motion; every face stays the same.")
    spoken = story.video_payload(written, boy, "https://x/y.png")["prompt"]
    # The child keeps its age in the clip too, and quotes inside a line cannot break the request.
    assert "The 6-year-old boy says in Spanish, in a small boy's high-pitched, shy voice, shy: " \
           "\"Dice 'te amo', mamá.\"" in spoken
    # A voice written in the character wins: it is the same in every episode.
    characters.update(hero["id"], voice="a tiny boy's raspy, giggly voice")
    assert "in a tiny boy's raspy, giggly voice" in story.video_payload(written, boy, "https://x/y.png")["prompt"]
    # The models that can speak turn their sound on; the others cannot be made to.
    assert higgsfield.video_request("seedance-2:720p", "u", "p", 5, sound=True)["generate_audio"] is True
    assert higgsfield.video_request("seedance-2:720p", "u", "p", 5)["generate_audio"] is False
    assert "sound" not in higgsfield.video_request("kling-2.5-std", "u", "p", 5, sound=True)
    assert {"kling-3-std", "wan-3:720p", "pixverse-v6:720p"} <= {
        key for key, model in higgsfield.VIDEO_MODELS.items() if model.sound}
    # Who speaks can be corrected by hand.
    fixed = story.update_scene(written["id"], mother["id"], speaker="Pituzo")
    assert "The 6-year-old boy says" in story.spoken_prompt(fixed, fixed["scenes"][0])
    # The price of animating counts each clip at its spoken length.
    asked = []

    class Prices:
        def estimate(self, endpoint, payload):
            asked.append((endpoint, payload["duration"], payload["sound"]))
            return 0.0714 * payload["duration"]

    cost = story.animation_cost(written, Prices())
    assert cost["clips"] == 2 and cost["seconds"] == 9 and asked[0] == ("kling-video/v3.0/std/image-to-video", 5, "on")


def _test_clip(path, seconds, tone=0, size="320x568"):
    import subprocess

    from app.utils import utils

    command = [utils.get_ffmpeg_binary(), "-y", "-loglevel", "error", "-f", "lavfi", "-i",
               f"testsrc=s={size}:r=24:d={seconds}"]
    if tone:
        command += ["-f", "lavfi", "-i", f"sine=frequency={tone}:duration={seconds - 0.5}"]
    subprocess.run(command + ["-pix_fmt", "yuv420p", str(path)], check=True, timeout=120)
    return str(path)


def test_talking_clips_are_joined_with_their_own_voices(tmp_path):
    clips = [_test_clip(tmp_path / "a.mp4", 2, 440), _test_clip(tmp_path / "b.mp4", 3, 0, "640x360"),
             _test_clip(tmp_path / "c.mp4", 2, 660)]
    assert story.clip_info(clips[0]) == (2.0, True) and story.clip_info(clips[1]) == (3.0, False)
    # A plain cut: one after the other, the silent clip gets silence, nothing drifts.
    cut = str(tmp_path / "cut.mp4")
    assert story.join_clips(clips, cut, (360, 640), "") == [(0.0, 2.0), (2.0, 5.0), (5.0, 7.0)]
    seconds, sound = story.clip_info(cut)
    assert abs(seconds - 7.0) < 0.15 and sound
    # A soft blend overlaps each join, so the video is shorter and each shot starts mid-blend.
    blended = str(tmp_path / "blend.mp4")
    spans = story.join_clips(clips, blended, (360, 640), "Crossfade")
    assert spans == [(0.0, 1.8), (1.8, 4.4), (4.4, 6.2)]
    seconds, sound = story.clip_info(blended)
    assert abs(seconds - 6.2) < 0.15 and sound
    # The subtitles are the lines, each while its shot is on screen; a shot without a line has none.
    draft = {"scenes": [{"narration": "Mamá, mira."}, {"narration": ""}, {"narration": "No fui yo."}]}
    assert story.spoken_subtitles(draft, spans) == (
        "1\n00:00:00,100 --> 00:00:01,650\nMamá, mira.\n\n2\n00:00:04,500 --> 00:00:06,050\nNo fui yo.\n")
    with pytest.raises(story.StoryError):
        story.join_clips([str(tmp_path / "missing.mp4")], cut, (360, 640))


def test_a_spoken_video_needs_every_scene_animated_and_never_makes_a_narration(tmp_path):
    from app.services import task as tm
    from app.services import video
    from app.utils import utils

    hero, written, _ = _spoken_story()
    params = VideoParams(video_subject="x")
    with pytest.raises(story.StoryError, match="animate these scenes first"):
        story.render(written["id"], params)
    current = story.get(written["id"])
    for number, scene in enumerate(current["scenes"]):
        scene["video"] = _test_clip(tmp_path / f"{number}.mp4", 2, 440 + 100 * number)
    story.save(current)
    made = {}

    def final(video_path, audio_path, subtitle_path, output_file, params, **kwargs):
        made.update(video=video_path, audio=audio_path, subtitles=subtitle_path, transition=params.video_transition_mode)
        with open(output_file, "wb") as handle:
            handle.write(b"video")
        return True

    with patch.object(video, "generate_video", side_effect=final), \
            patch.object(tm, "generate_audio", side_effect=AssertionError("a spoken story has no narrator")), \
            patch.object(utils, "task_dir", side_effect=lambda task_id="": os.path.join(str(tmp_path), "task")):
        os.makedirs(tmp_path / "task", exist_ok=True)
        task_id = story.render(written["id"], params)
    assert story.get(written["id"])["task_id"] == task_id
    seconds, sound = story.clip_info(made["video"])
    assert sound and abs(seconds - 3.6) < 0.2  # two clips of 2 s blended over 0.4 s, voices kept
    assert story.clip_info(made["audio"])[1]  # the voices, taken from the clips, are the video's voice track
    subtitles = open(made["subtitles"], encoding="utf-8").read()
    assert "¿Quién llenó mi espejo de pasta?" in subtitles and 'Dice "te amo", mamá.' in subtitles
    # Finishing a spoken story always animates: its scenes cannot stay as pictures.
    with patch.object(story, "prepare") as prepare, patch.object(story, "render", return_value="t"):
        story.complete(written["id"], params, animated=False)
    assert prepare.call_args.args[1] is True


def test_a_narrated_story_can_be_rewritten_as_dialogue():
    channel, hero, saved = _channel_story("to-dialogue")
    prompts = []

    def model(prompt, app_config=None):
        prompts.append(prompt)
        return SPOKEN_REPLY

    with patch.object(llm, "_generate_response", side_effect=model):
        rewritten = story.rewrite_story(saved["id"], speech="characters")
        assert "There is NO narrator" in prompts[0] and "## First draft of this story" in prompts[0]
        assert story.speaks(rewritten) and rewritten["scenes"][0]["speaker"] == "Mamá"
        again = story.rewrite_story(saved["id"])  # no choice given: it stays as it is told now
        assert "There is NO narrator" in prompts[1] and story.speaks(again)


# --- drawing from the character's real photos, with no training -------------------------------------


def _hero_with_photos(name="Pituzo", description="A boy of about 6 years old, slim build."):
    hero = characters.create(name, description)
    for view in ("left", "front", "body"):
        characters.add_image(hero["id"], _picture("PNG"), view)
    return characters.get(hero["id"])


def test_some_image_models_draw_from_reference_photos():
    urls = [f"https://cdn.test/{number}.png" for number in range(1, 13)]
    marketing = higgsfield.image_request("marketing-studio:1k", "a boy", "ref-1", "9:16", image_urls=urls)
    assert marketing["image_urls"] == urls and marketing["enhance_prompt"] is False
    assert (marketing["resolution"], marketing["quality"]) == ("1k", "medium")
    assert "custom_reference_id" not in marketing  # photos, not a trained character
    # Never more photos than the model takes; a model with a separate endpoint for photos goes there.
    qwen = higgsfield.image_request("qwen-image-3:1k", "a boy", None, "9:16", image_urls=urls)
    assert qwen["image_urls"] == urls[:3] and qwen["prompt_extend"] is False and qwen["enable_thinking"] is False
    model = higgsfield.image_model("qwen-image-3:1k")
    assert model.endpoint_for(True) == "alibaba/qwen-image-3/edit"
    assert model.endpoint_for(False) == "alibaba/qwen-image-3/text-to-image"
    assert "prompt_extend" not in higgsfield.image_request("qwen-image-3:1k", "a street", None, "9:16")
    assert len(higgsfield.image_request("grok-image-2:1k", "a boy", None, "9:16", image_urls=urls)["image_urls"]) == 10
    # Soul keeps a character through its training and ignores photos.
    soul = higgsfield.image_request("soul-v2:1080p", "a boy", "ref-1", "9:16", image_urls=urls)
    assert "image_urls" not in soul and soul["custom_reference_id"] == "ref-1"
    assert higgsfield.image_model("soul-v2:1080p").endpoint_for(True) == "higgsfield-ai/soul/v2/standard"
    # A long prompt (who is who in the photos) is not cut short for the models that read it.
    long_prompt = "x" * 3500
    assert len(higgsfield.image_request("marketing-studio:1k", long_prompt, None, "9:16")["prompt"]) == 3500
    assert len(higgsfield.image_request("soul-v2:1080p", long_prompt, None, "9:16")["prompt"]) == 2000


def test_a_characters_photos_are_uploaded_once_and_reused():
    hero = _hero_with_photos()
    # The face from the front first, then the whole body, then the sides.
    views = {os.path.basename(path): view for view, path in characters.view_paths(hero).items()}
    assert [views[os.path.basename(path)] for path in characters.reference_photos(hero, 3)] == ["front", "body", "left"]
    assert len(characters.reference_photos(hero, 2)) == 2 and characters.reference_photos(hero, 0) == []
    uploaded = []

    class Storage:
        def upload(self, path):
            uploaded.append(os.path.basename(path))
            return f"https://cdn.test/{len(uploaded)}/{os.path.basename(path)}"

    first = characters.reference_urls(hero["id"], Storage(), 2)
    again = characters.reference_urls(hero["id"], Storage(), 2)
    assert first == again and len(uploaded) == 2  # the second scene of a story uploads nothing
    assert len(characters.reference_urls(hero["id"], Storage(), 3)) == 3 and len(uploaded) == 3
    # An old link is not trusted for ever: after some hours the photo is uploaded again.
    stale = characters.get(hero["id"])
    for item in stale["photo_urls"].values():
        item["at"] -= 13 * 3600
    characters._save(stale)
    assert characters.reference_urls(hero["id"], Storage(), 1) != first[:1] and len(uploaded) == 4


def test_a_scene_is_drawn_from_the_photos_of_who_is_in_it():
    hero = _hero_with_photos()
    mother = _hero_with_photos("Mamá", "A woman of about 35 years old, long black hair.")
    bare = characters.create("Tito", "A boy with a round face.")  # no photos: only his description
    draft = story.save({
        "id": "from-photos", "title": "t", "style": "Realistic photo", "aspect": "9:16",
        "image_model": "marketing-studio:1k", "characters": [hero["id"], mother["id"], bare["id"]],
        "wardrobe": [{"name": "Pituzo", "tag": "the boy", "outfit": "red t-shirt"},
                     {"name": "Mamá", "tag": "the mother", "outfit": "blue blouse"},
                     {"name": "Tito", "tag": "the cousin", "outfit": "green t-shirt"}],
        "scenes": [
            {"id": "a", "narration": "x", "visual": "Medium shot of {Mamá} and {Pituzo} and {Tito} in a kitchen",
             "characters": [hero["id"], mother["id"], bare["id"]], "people": 3, "image": "", "video": ""},
            {"id": "b", "narration": "y", "visual": "An empty kitchen", "characters": [], "people": 0,
             "image": "", "video": ""},
        ]})
    scene = draft["scenes"][0]
    references = story.scene_references(draft, scene)
    assert [(item["name"], item["tag"], len(item["photos"])) for item in references] == [
        ("Pituzo", "the 6-year-old boy", 2), ("Mamá", "the mother", 2)]
    prompt = story.scene_prompt(draft, scene)
    # Right after the action, the model is told who is who in the photos and what to keep from them.
    assert prompt.startswith(
        "Medium shot of the mother and the 6-year-old boy and the cousin in a kitchen. "
        "Reference images 1 and 2 show the 6-year-old boy; images 3 and 4 show the mother. "
        "Keep each one exactly as in the reference: the same face, the same age, the same height and body "
        "proportions. Do not copy the reference's background or pose. The 6-year-old boy: a boy of about 6")
    assert "head no higher than an adult's waist" in prompt  # a child of 6 next to an adult
    session = FakeSession()
    with patch.object(higgsfield, "download", side_effect=_fake_download):
        story.generate_image(draft["id"], "a", client(session))
        story.generate_image(draft["id"], "b", client(session))
    posts = [call for call in session.calls if call[0] == "POST" and call[1].endswith("/marketing-studio/image")]
    with_people, empty = posts[0][3], posts[1][3]
    assert len(with_people["image_urls"]) == 4 and "custom_reference_id" not in with_people
    assert "image_urls" not in empty and "Reference image" not in empty["prompt"]  # nobody in it: nothing to send
    assert sum(1 for call in session.calls if call[0] == "PUT") == 4  # each photo uploaded once
    # A model that takes three photos gives two to the main character and one to the next.
    tight = dict(draft, image_model="qwen-image-3:1k")
    assert [len(item["photos"]) for item in story.scene_references(tight, scene)] == [2, 1]
    assert "images 1 and 2 show the 6-year-old boy; image 3 shows the mother" in story.scene_prompt(tight, scene)
    # With Soul nothing changes: the trained character, no photos, no talk of references.
    soul = dict(draft, image_model="soul-v2:1080p")
    assert story.scene_references(soul, scene) == [] and "Reference image" not in story.scene_prompt(soul, scene)
    # The cast can change after the story is written: a character added later joins with its photos.
    fewer = story.update_settings(draft["id"], characters=[hero["id"]])
    assert [item["name"] for item in story.scene_references(fewer, fewer["scenes"][0])] == ["Pituzo", "Mamá"]
    alone = dict(fewer["scenes"][0], characters=[hero["id"]])
    assert [item["name"] for item in story.scene_references(fewer, alone)] == ["Pituzo"]


def test_changing_the_model_shows_which_scenes_still_have_the_old_one():
    def scene(key, model, image="x.png"):
        return {"id": key, "narration": "n", "visual": "v", "characters": [], "image": image, "video": "",
                "image_model": model}

    draft = story.save({"id": "half-new", "title": "t", "style": "", "aspect": "9:16", "characters": [],
                        "image_model": "marketing-studio:1k",
                        "scenes": [scene("a", "soul-v2:1080p"), scene("b", "marketing-studio:1k"),
                                   scene("c", "soul-v2:1080p"), scene("d", "soul-v2:1080p", image=""),
                                   scene("e", "")]})
    # Only what is drawn and known to come from another model: an empty scene or an old unmarked one is not.
    assert [item["id"] for item in story.outdated_scenes(draft)] == ["a", "c"]
    assert story.outdated_scenes(dict(draft, image_model="soul-v2:1080p")) == [draft["scenes"][1]]
    drawn = []

    def draw(story_id, scene_id, client=None, regenerate=False):
        drawn.append(scene_id)
        if scene_id == "c":
            raise story.StoryError("no balance")
        return story.get(story_id)

    with patch.object(story, "generate_image", side_effect=draw), \
            pytest.raises(story.StoryError, match="scene 3"):  # its number in the story, not in the short list
        story.redraw(draft["id"], only=["a", "c"])
    assert drawn == ["a", "c"]  # the scene already drawn with the new model is left alone: nothing paid twice
