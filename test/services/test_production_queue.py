"""The production queue: many episodes, several at a time, never over its budget."""

from __future__ import annotations

import json
import os
import threading
import time
from unittest.mock import patch

import pytest

from app.config import config
from app.models.schema import VideoParams
from app.services import channels, characters, higgsfield, llm, production, story

REPLY = json.dumps({
    "title": "Un episodio", "summary": "s",
    "wardrobe": [{"name": "Pituzo", "tag": "the boy", "outfit": "pyjamas", "voice": "a small boy's voice"}],
    "scenes": [{"speaker": "Pituzo", "line": "Hola, mamá.", "delivery": "happy", "visual": "Close-up of {Pituzo}",
                "people": 1, "characters": ["Pituzo"]},
               {"speaker": "Pituzo", "line": "Adiós, mamá.", "delivery": "happy", "visual": "Medium shot of {Pituzo}",
                "people": 1, "characters": ["Pituzo"]}],
})
SETTINGS = {"seconds": 30, "speech": "characters", "language": "es", "style": "Realistic photo", "aspect": "9:16"}


class Prices:
    """A client that only knows prices: 0.05 per picture, 0.30 per clip."""

    def __init__(self, picture=0.05, clip=0.30):
        self.picture, self.clip, self.asked = picture, clip, 0

    def estimate(self, endpoint, payload):
        self.asked += 1
        return self.clip if "image_url" in payload else self.picture


def _fake_work():
    """Drawing and animating that cost nothing: they ask the budget like the real ones, then mark the scene."""
    made = []

    def draw(story_id, scene_id, client=None, regenerate=False):
        story._spend(story_id, "pictures", {"prompt": "x"})
        made.append(("draw", story_id, scene_id))
        return story._finish_scene(story_id, scene_id, image=f"{scene_id}.png", error="")

    def animate(story_id, scene_id, client=None):
        story._spend(story_id, "clips", {"prompt": "x", "image_url": "u"})
        made.append(("animate", story_id, scene_id))
        return story._finish_scene(story_id, scene_id, video=f"{scene_id}.mp4", error="")

    return made, draw, animate


def _queue(ideas=3, budget=10.0, review=True, **settings):
    channel = channels.create("Pituzo")
    hero = characters.create("Pituzo", "A boy of about 6 years old.", channel_id=channel["id"])
    return production.create(channel["id"], [f"Idea {number}" for number in range(1, ideas + 1)],
                             dict(SETTINGS, characters=[hero["id"]], **settings), budget, review=review, at_once=2)


def test_ideas_are_read_one_per_line():
    text = "1. Pituzo esconde las verduras\\n\\n- Pituzo no quiere dormir\\n  \\nPituzo esconde las verduras\\n3) El celular de mamá"
    assert production.ideas_from(text.replace("\\\\n", "\\n").replace("\\n", "\n")) == [
        "Pituzo esconde las verduras", "Pituzo no quiere dormir", "El celular de mamá"]
    with pytest.raises(production.QueueError):
        production.create("c", [], SETTINGS, 5)
    with pytest.raises(production.QueueError):
        production.create("c", ["una idea"], SETTINGS, 0)  # a queue without a limit is never started
    with pytest.raises(production.QueueError):
        production.create("c", ["x"] * (production.MAX_IDEAS + 1), SETTINGS, 5)


def test_a_queue_draws_everything_and_waits_for_the_review():
    queue = _queue()
    made, draw, animate = _fake_work()
    with patch.object(llm, "_generate_response", return_value=REPLY), \
            patch.object(story, "generate_image", side_effect=draw), \
            patch.object(story, "animate", side_effect=animate), \
            patch.object(story, "render", return_value="task-1") as render:
        after = production.run(queue["id"], VideoParams(video_subject="x"), client=Prices())
        # Written and drawn, nothing animated: the expensive step waits for a look.
        assert [item["state"] for item in after["items"]] == [production.REVIEW] * 3
        assert all(item["story_id"] and item["title"] == "Un episodio" for item in after["items"])
        assert sorted(kind for kind, _, _ in made) == ["draw"] * 6 and after["spent"] == pytest.approx(0.30)
        render.assert_not_called()
        assert production.pending(after) == [] and len(production.pending(after, finish=True)) == 3
        # After the review: animated and made into videos, and the spending keeps adding up.
        done = production.run(queue["id"], VideoParams(video_subject="x"), finish=True, client=Prices())
    assert [item["state"] for item in done["items"]] == [production.DONE] * 3
    assert all(item["task_id"] == "task-1" for item in done["items"])
    assert sum(1 for kind, _, _ in made if kind == "animate") == 6
    assert done["spent"] == pytest.approx(0.30 + 6 * 0.30)
    # Every story belongs to the channel and is spoken, as the queue was told.
    written = story.get(done["items"][0]["story_id"])
    assert story.speaks(written) and written["channel_id"] == queue["channel_id"] and written["animated"] is True


def test_a_queue_never_spends_over_its_budget_and_goes_on_later():
    queue = _queue(ideas=2, budget=0.90, review=False)  # each episode: 2 pictures (0.10) + 2 clips (0.60)
    made, draw, animate = _fake_work()
    with patch.object(llm, "_generate_response", return_value=REPLY), \
            patch.object(story, "generate_image", side_effect=draw), \
            patch.object(story, "animate", side_effect=animate), \
            patch.object(story, "render", return_value="task-1"):
        after = production.run(queue["id"], VideoParams(video_subject="x"), client=Prices())
        assert after["spent"] <= 0.90 + 1e-9  # never a cent over
        assert "budget" in after["note"]
        states = sorted(item["state"] for item in after["items"])
        assert production.DONE not in states or states.count(production.DONE) <= 1
        assert production.FAILED not in states  # running out of budget is not a failure of the idea
        paid = len(made)
        # Nothing is lost: with more budget the queue continues and pays only for what is missing.
        production._change(queue["id"], budget=5.0)
        done = production.run(queue["id"], VideoParams(video_subject="x"), finish=True, client=Prices())
    assert [item["state"] for item in done["items"]] == [production.DONE] * 2
    assert len(made) == 8 and len(made) > paid  # 4 pictures and 4 clips in all, none paid twice
    assert done["spent"] == pytest.approx(1.40)


def test_an_unknown_price_or_a_stop_spends_nothing():
    queue = _queue(ideas=1, budget=50, review=False)
    made, draw, animate = _fake_work()

    class Unknown:
        def estimate(self, endpoint, payload):
            return None

    with patch.object(llm, "_generate_response", return_value=REPLY), \
            patch.object(story, "generate_image", side_effect=draw), \
            patch.object(story, "animate", side_effect=animate), patch.object(story, "render", return_value="t"):
        after = production.run(queue["id"], VideoParams(video_subject="x"), client=Unknown())
        assert made == [] and after["spent"] == 0 and "could not be known" in after["note"]
        # One failing idea does not stop the rest, and says what went wrong.
        with patch.object(story, "write", side_effect=story.StoryError("the writer is offline")):
            other = _queue(ideas=1, budget=5)
            failed = production.run(other["id"], VideoParams(video_subject="x"), client=Prices())
        assert failed["items"][0]["state"] == production.FAILED and "offline" in failed["items"][0]["error"]
    stopped = production.stop(queue["id"])
    assert stopped["stop"] is True
    production.delete(queue["id"])
    assert queue["id"] not in [item["id"] for item in production.list_queues()]
    assert story.get(after["items"][0]["story_id"])  # the stories stay


def test_scenes_made_at_the_same_time_do_not_overwrite_each_other():
    scenes = [{"id": f"s{number}", "narration": "n", "visual": "v", "characters": [], "image": "", "video": ""}
              for number in range(8)]
    draft = story.save({"id": "at-once", "title": "t", "style": "", "aspect": "9:16", "characters": [],
                        "scenes": scenes})
    running, most = [0], [0]
    gate = threading.Lock()

    def draw(story_id, scene_id, client, retries):
        with gate:
            running[0] += 1
            most[0] = max(most[0], running[0])
        time.sleep(0.05)  # every scene reads the story before any of them saves
        story._finish_scene(story_id, scene_id, image=f"{scene_id}.png", error="")
        with gate:
            running[0] -= 1

    with patch.object(story, "_draw_with_retry", side_effect=draw):
        after = story.prepare(draft["id"], workers=4)
    assert most[0] > 1  # really several at once
    assert [scene["image"] for scene in after["scenes"]] == [f"s{number}.png" for number in range(8)]  # none lost
    # A scene that fails does not stop the others, and the failure is reported at the end.
    again = story.save(dict(draft, id="at-once-2", scenes=[dict(scene, image="") for scene in scenes]))

    def flaky(story_id, scene_id, client, retries):
        if scene_id == "s3":
            raise story.StoryError("unsafe content")
        story._finish_scene(story_id, scene_id, image=f"{scene_id}.png", error="")

    with patch.object(story, "_draw_with_retry", side_effect=flaky), pytest.raises(story.StoryError, match="scene 4"):
        story.prepare(again["id"], workers=4)
    result = story.get(again["id"])
    assert sum(1 for scene in result["scenes"] if scene["image"]) == 7 and "unsafe" in result["scenes"][3]["error"]


def test_the_queue_screen_shows_the_cost_and_starts_within_the_limit():
    from streamlit.testing.v1 import AppTest

    from test.services.test_webui_channels import NO_ENV, NO_KEYS, WEBUI_MAIN, WORKSPACE, _button
    from webui import jobs

    channel = channels.create("Pituzo")
    characters.create("Pituzo", "A boy of about 6 years old.", channel_id=channel["id"])
    connected = dict(NO_KEYS, higgsfield_key_id="kid-00008383", higgsfield_key_secret="secret")
    started = []
    with patch.object(config, "try_save_config", return_value=True), \
            patch.object(config, "save_config", return_value=None), \
            patch.dict(config.app, connected), patch.dict(os.environ, NO_ENV), \
            patch.object(higgsfield.Client, "quote", lambda self, endpoint, payload: (0.05, True)), \
            patch.object(higgsfield.Client, "estimate", return_value=0.40), \
            patch.object(production, "run", side_effect=lambda queue_id, params, finish=False, progress=None:
                         started.append((queue_id, finish)) or production.get(queue_id)):
        app = AppTest.from_file(str(WEBUI_MAIN), default_timeout=60)
        app.session_state["ui_language"] = "en"
        app.session_state["workspace_section"] = "queue"
        app.run()
        app.session_state["app_mode_pick"] = WORKSPACE
        app.run()
        assert not app.exception
        assert _button(app, "queue_start").disabled  # no ideas yet
        next(a for a in app.text_area if a.key == "queue_ideas").set_value("Idea one\nIdea two\n\nIdea three").run()
        assert not app.exception
        written = " ".join(str(element.value) for element in app.markdown)
        # 60 s spoken: 10 shots, each a picture (0.05) and a clip with voice (0.40): 4.50 per episode, 13.50 in all.
        assert "$4.50" in written and "$13.50" in written and "$1.50" in written
        assert any("costs ≈ $13.50 and the limit is $10.00" in w.value for w in app.warning)
        start = _button(app, "queue_start")
        assert not start.disabled and start.label == "Start the queue · 3 episodes · limit $10.00"
        start.click().run()
        assert not app.exception
        queue = production.list_queues(channel["id"])[0]
        deadline = time.time() + 10
        while jobs.job(f"queue-{queue['id']}").get("state") == "running" and time.time() < deadline:
            time.sleep(0.05)
        assert started == [(queue["id"], False)]
        assert (queue["budget"], queue["review"], queue["at_once"], len(queue["items"])) == (10.0, True, 2, 3)
        assert queue["settings"]["speech"] == "characters" and queue["settings"]["seconds"] == 60
        app.run()
        assert any("Queue of" in str(element.value) and "3 episodes" in str(element.value) for element in app.markdown)
        assert any("Spent $0.00 of $10.00 · finished 0 of 3" in c.value for c in app.caption)
    jobs.forget(f"queue-{queue['id']}")


def test_a_video_made_to_a_budget_gets_only_the_shots_that_fit():
    # 2.50 with a picture of 0.023 and a clip of 0.481: four shots fit, a fifth does not.
    assert story.shots_within(2.50, 0.504, 10) == 4
    assert story.shots_within(50, 0.504, 10) == 10          # a budget never lengthens a video
    assert story.shots_within(1.0, 0.504, 10) is None        # not even three shots: said, not hidden
    assert story.shots_within(2.5, None, 10) is None and story.shots_within(0, 0.5, 10) is None
    asked = story.build_prompt("x", [], 60, "es", "Realistic", speech="characters", shots=4)
    assert "exactly 4 shots" in asked
    assert "exactly 10 shots" in story.build_prompt("x", [], 60, "es", "Realistic", speech="characters")
    queue = production.create("c", ["una idea"], dict(SETTINGS, shots=4), 5)
    assert queue["settings"]["shots"] == 4
    assert production.create("c", ["una idea"], SETTINGS, 5)["settings"]["shots"] is None


def test_a_voice_model_is_only_offered_for_a_language_it_speaks():
    old = higgsfield.video_model("kling-2.6-pro")
    assert old.voices("en-US") and old.voices("zh") and not old.voices("es-ES")  # English and Chinese only
    assert higgsfield.video_model("kling-3-pro").voices("es-ES") and higgsfield.video_model("kling-3-std").voices("es")
    assert not higgsfield.video_model("kling-2.5-std").voices("en")  # no sound at all
    # A spoken story in Spanish never animates with a model that would speak another language.
    spanish = {"speech": "characters", "language": "es-ES", "video_model": "kling-2.6-pro"}
    assert story.clip_model(spanish).key == higgsfield.DEFAULT_VIDEO_MODEL
    assert story.clip_model(dict(spanish, language="en-US")).key == "kling-2.6-pro"
    assert story.clip_model(dict(spanish, video_model="kling-3-pro")).key == "kling-3-pro"
    assert "1080p" in higgsfield.video_model("kling-3-pro").label and "720p" in higgsfield.video_model("kling-3-std").label
