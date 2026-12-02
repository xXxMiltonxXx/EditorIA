"""Story mode with a fake Higgsfield: no network, no cost."""
import json
import os
import shutil
import unittest
from unittest.mock import patch

from app.services import characters, higgsfield, llm, story
from app.utils import utils


class FakeResponse:
    def __init__(self, status_code=200, payload=None, content=b""):
        self.status_code = status_code
        self._payload = payload
        self.content = content or (json.dumps(payload).encode() if payload is not None else b"")

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeSession:
    """Answers like the Higgsfield API and records every call."""

    def __init__(self):
        self.calls = []
        self.status_polls = 0

    def request(self, method, url, headers=None, data=None, timeout=None):
        body = json.loads(data) if data else None
        self.calls.append((method, url, headers, body))
        if url.endswith("/files/generate-upload-url"):
            return FakeResponse(200, {"upload_url": "https://storage.test/put", "public_url": "https://cdn.test/photo.jpg",
                                      "upload_headers": {"Content-Type": "image/jpeg"}})
        if url.endswith("/v1/custom-references"):
            return FakeResponse(200, {"id": "ref-123", "status": "queued", "thumbnail_url": ""})
        if "/v1/custom-references/" in url:
            return FakeResponse(200, {"id": "ref-123", "status": "completed", "thumbnail_url": "https://cdn.test/t.jpg"})
        if url.endswith("/estimate/higgsfield-ai/soul/v2/standard"):
            return FakeResponse(200, {"usd": "0.05"})
        if "/estimate/" in url:
            return FakeResponse(200, {"usd": "0.40"})
        if url.endswith("/status"):
            self.status_polls += 1
            if self.status_polls < 2:
                return FakeResponse(200, {"status": "in_progress"})
            return FakeResponse(200, {"status": "completed", "images": [{"url": "https://cdn.test/scene.png"}]})
        return FakeResponse(200, {"status": "queued", "request_id": "req-1",
                                  "status_url": "https://api.higgsfield.ai/requests/req-1/status"})

    def put(self, url, data=None, headers=None, timeout=None):
        assert "Authorization" not in (headers or {}), "credentials must not go to storage URLs"
        self.calls.append(("PUT", url, headers, None))
        return FakeResponse(200)


def client(session=None):
    return higgsfield.Client(higgsfield.Credentials("kid", "ksecret"), session or FakeSession())


class TestHiggsfieldClient(unittest.TestCase):
    def test_auth_header_and_idempotency(self):
        session = FakeSession()
        api = client(session)
        payload = api.soul_image_payload("a cat", "ref-1", "9:16")
        api.submit(higgsfield.SOUL_ENDPOINT, payload)
        api.submit(higgsfield.SOUL_ENDPOINT, payload)
        first, second = session.calls[0][2], session.calls[1][2]
        self.assertEqual(first["Authorization"], "Key kid:ksecret")
        # Same request twice: same key, so Higgsfield never charges twice.
        self.assertEqual(first["Idempotency-Key"], second["Idempotency-Key"])
        self.assertEqual(session.calls[0][3]["custom_reference_id"], "ref-1")

    def test_wait_polls_until_completed(self):
        api = client()
        result = api.wait({"status_url": "https://api.higgsfield.ai/requests/x/status"}, interval=0)
        self.assertEqual(higgsfield.first_image_url(result), "https://cdn.test/scene.png")

    def test_errors_are_readable(self):
        session = FakeSession()
        session.request = lambda *a, **k: FakeResponse(402, {"detail": "low balance"})
        with self.assertRaisesRegex(higgsfield.HiggsfieldError, "balance"):
            client(session).submit(higgsfield.SOUL_ENDPOINT, {})

    def test_nsfw_is_reported_as_not_charged(self):
        session = FakeSession()
        session.request = lambda *a, **k: FakeResponse(200, {"status": "nsfw"})
        with self.assertRaisesRegex(higgsfield.HiggsfieldError, "not charged"):
            client(session).wait({"request_id": "r"}, interval=0)

    def test_not_configured_without_keys(self):
        with patch.dict(higgsfield.config.app, {"higgsfield_key_id": "", "higgsfield_key_secret": ""}), \
                patch.dict(os.environ, {"HF_API_KEY_ID": "", "HF_API_KEY_SECRET": ""}):
            self.assertFalse(higgsfield.is_configured())
            with self.assertRaises(higgsfield.HiggsfieldError):
                higgsfield.Client()


class TestCharactersAndStories(unittest.TestCase):
    def setUp(self):
        self.root = utils.library_dir("characters")
        self.stories = utils.library_dir("stories")
        self.created = []

    def tearDown(self):
        for path in self.created:
            shutil.rmtree(path, ignore_errors=True)

    def _character(self, name="Pituzo", description="niño de 8 años, pelo rizado, camiseta amarilla"):
        character = characters.create(name, description, "3D cartoon")
        self.created.append(os.path.join(self.root, character["id"]))
        return character

    def test_character_training_flow(self):
        character = self._character()
        with self.assertRaises(characters.CharacterError):
            characters.train(character["id"], client())  # no photos yet
        characters.add_photo(character["id"], "front.jpg", b"\xff\xd8fake")
        trained = characters.train(character["id"], client())
        self.assertEqual((trained["reference_id"], trained["status"]), ("ref-123", characters.STATUS_TRAINING))
        ready = characters.refresh(character["id"], client())
        self.assertEqual(ready["status"], characters.STATUS_READY)

    def test_write_story_maps_cast_and_scenes(self):
        character = self._character()
        reply = json.dumps({
            "title": "Pituzo y la tarta",
            "hook_title": "Nadie lo vio venir",
            "scenes": [
                {"narration": "Pituzo vio una tarta.", "visual": "Pituzo staring at a cake", "characters": ["Pituzo"]},
                {"narration": "Y se la comió entera.", "visual": "empty plate", "characters": []},
            ],
        })
        with patch.object(llm, "_generate_response", return_value=reply) as model:
            draft = story.write("Pituzo y una tarta", [character["id"]], seconds=15, language="es")
        self.created.append(os.path.join(self.stories, draft["id"]))
        self.assertIn("Pituzo: niño de 8 años", model.call_args.kwargs["prompt"])
        self.assertEqual(len(draft["scenes"]), 2)
        self.assertEqual(draft["scenes"][0]["characters"], [character["id"]])
        self.assertEqual(draft["hook_title"], "Nadie lo vio venir")

    def test_scene_image_uses_the_trained_character(self):
        character = self._character()
        characters.add_photo(character["id"], "front.jpg", b"\xff\xd8fake")
        characters.train(character["id"], client())
        characters.refresh(character["id"], client())
        draft = story.save({
            "id": "test-story-ref", "title": "t", "style": "3D cartoon", "aspect": "9:16",
            "characters": [character["id"]],
            "scenes": [{"id": "s1", "narration": "hola", "visual": "Pituzo waving", "characters": [character["id"]]}],
        })
        self.created.append(os.path.join(self.stories, draft["id"]))
        payload = story.image_payload(draft, draft["scenes"][0])
        self.assertEqual(payload["custom_reference_id"], "ref-123")
        # The image model never hears the name: it hears who that is and what they look like.
        self.assertNotIn("Pituzo", payload["prompt"])
        self.assertIn("main character waving", payload["prompt"])
        self.assertIn("camiseta amarilla", payload["prompt"])
        self.assertIn("Only the 8-year-old main character in the frame, shown once, nobody else", payload["prompt"])
        self.assertIn("Style: 3D cartoon", payload["prompt"])
        # Regenerating changes the seed, so it is a new paid request on purpose.
        self.assertIn("seed", story.image_payload(draft, draft["scenes"][0], variation=7))

    def test_estimate_counts_pending_media(self):
        draft = {"style": "", "aspect": "9:16", "scenes": [
            {"id": "a", "narration": "uno dos tres", "visual": "x", "characters": [], "image": "", "video": ""},
            {"id": "b", "narration": "cuatro", "visual": "y", "characters": [], "image": "done.png", "video": ""},
        ]}
        price = story.estimate(draft, client(), animate=True)
        self.assertEqual((price["images"], price["videos"]), (1, 2))
        self.assertAlmostEqual(price["total"], 0.05 + 2 * 0.40)

    def test_clip_lengths_put_each_cut_on_its_narration(self):
        spans = [(0.0, 3.0), (3.0, 7.0), (7.0, 10.0)]
        lengths = story.clip_lengths(spans, 0.5, 10.0)
        # Rebuild where each clip starts in the joined video (each join overlaps 0.5 s).
        starts, cursor = [], 0.0
        for length in lengths:
            starts.append(cursor)
            cursor += length - 0.5
        # Crossfades are centred on the narration cuts at 3 s and 7 s.
        self.assertAlmostEqual(starts[1], 2.75)
        self.assertAlmostEqual(starts[2], 6.75)
        # The last scene covers the narration plus the ending tail.
        self.assertGreaterEqual(starts[-1] + lengths[-1], 10.0 + story.video._END_TAIL_SECONDS)
        no_fade = story.clip_lengths(spans, 0.0, 10.0)
        self.assertEqual(no_fade[:2], [3.0, 4.0])

    def test_scene_spans_follow_subtitle_lines(self):
        draft = {"scenes": [{"narration": "Uno. Dos."}, {"narration": "Tres."}]}
        cues = [(0.1, 1.0), (1.2, 2.0), (2.5, 3.5)]
        self.assertEqual(story.scene_spans(draft, cues, 4.0), [(0.0, 2.5), (2.5, 4.0)])
        # Line counts that do not match the cues fall back to narration length.
        spans = story.scene_spans(draft, [(0.0, 1.0)], 4.0)
        self.assertEqual(spans[0][0], 0.0)
        self.assertEqual(spans[-1][1], 4.0)


if __name__ == "__main__":
    unittest.main()
