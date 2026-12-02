"""
The production queue: many episodes made in a row, several at a time, within a budget.

A queue is a list of ideas with one set of choices (length, who tells the
story, models, shape). Running it writes each idea into a story, draws its
scenes and, unless it stops for a review, animates them and makes the video.
Every paid request is priced first (a free estimate) and counted against the
queue's budget: when the next request does not fit, nothing more is spent and
what is already made is kept. A queue lives in a file, so a reload or a
restart does not lose it, and running it again continues where it stopped.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from loguru import logger

from app.models.schema import VideoParams
from app.services import higgsfield, story
from app.utils import utils

# What an idea of a queue is doing.
WAITING, WRITING, DRAWING, REVIEW = "waiting", "writing", "drawing", "review"
ANIMATING, RENDERING, DONE, FAILED = "animating", "rendering", "done", "failed"
MAX_IDEAS = 40
MAX_AT_ONCE = 3
_ID = re.compile(r"^[a-f0-9]{10}$")
_lock = threading.RLock()


class QueueError(ValueError):
    pass


class BudgetReached(story.SpendingRefused):
    """The next paid request does not fit in what is left of the queue's budget."""


def _path(queue_id: str) -> str:
    if not isinstance(queue_id, str) or not _ID.fullmatch(queue_id):
        raise QueueError("invalid queue id")
    return os.path.join(utils.library_dir("queues"), f"{queue_id}.json")


def get(queue_id: str) -> dict:
    path = _path(queue_id)
    if not os.path.isfile(path):
        raise QueueError("queue not found")
    with _lock:  # never read while another episode of the queue is saving it
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)


def _save(queue: dict) -> dict:
    queue["updated_at"] = time.time()
    path = _path(queue["id"])
    with open(f"{path}.tmp", "w", encoding="utf-8") as handle:
        json.dump(queue, handle, ensure_ascii=False, indent=1)
    utils.replace_file(f"{path}.tmp", path)
    return queue


def _change(queue_id: str, item_id: str | None = None, **fields) -> dict:
    """Change the queue (or one of its ideas) as it is now: several episodes report at the same time."""
    with _lock:
        queue = get(queue_id)
        target = queue if item_id is None else next(item for item in queue["items"] if item["id"] == item_id)
        target.update(fields)
        return _save(queue)


def list_queues(channel_id: str | None = None) -> list[dict]:
    """Every queue, newest first (only a channel's when one is given)."""
    queues = []
    root = utils.library_dir("queues")
    for name in os.listdir(root):
        if not name.endswith(".json") or not _ID.fullmatch(name[:-5]):
            continue
        try:
            queue = get(name[:-5])
        except (QueueError, ValueError, OSError):
            continue
        if channel_id is None or queue.get("channel_id") == channel_id:
            queues.append(queue)
    return sorted(queues, key=lambda queue: queue.get("created_at", 0), reverse=True)


def ideas_from(text: str) -> list[str]:
    """One idea per line; empty lines and list marks ("1.", "-") are dropped."""
    ideas = []
    for line in (text or "").splitlines():
        idea = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", line).strip()
        if idea and idea not in ideas:
            ideas.append(idea)
    return ideas


def create(channel_id: str, ideas: list[str], settings: dict, budget: float, review: bool = True,
           at_once: int = 2) -> dict:
    """A new queue, not started. ``budget`` is the most it may spend on Higgsfield, in USD."""
    ideas = [idea.strip() for idea in ideas if isinstance(idea, str) and idea.strip()]
    if not ideas:
        raise QueueError("write at least one idea")
    if len(ideas) > MAX_IDEAS:
        raise QueueError(f"a queue takes at most {MAX_IDEAS} ideas")
    try:
        budget = round(float(budget), 2)
    except (TypeError, ValueError):
        budget = 0.0
    if budget <= 0:
        raise QueueError("set the most this queue may spend")
    speech = settings.get("speech") if settings.get("speech") in story.SPEECH else story.SPEECH[0]
    queue = {
        "id": uuid.uuid4().hex[:10],
        "channel_id": channel_id or "",
        "created_at": time.time(),
        "budget": budget,
        "spent": 0.0,
        "review": bool(review),
        "at_once": max(1, min(MAX_AT_ONCE, int(at_once or 1))),
        "stop": False,
        "note": "",
        "settings": {
            "seconds": int(settings.get("seconds") or 45),
            "speech": speech,
            "language": str(settings.get("language") or ""),
            "style": str(settings.get("style") or "").strip()[:300],
            "aspect": settings.get("aspect") if settings.get("aspect") in story.ASPECTS else story.ASPECTS[0],
            "image_model": str(settings.get("image_model") or ""),
            "video_model": str(settings.get("video_model") or ""),
            "characters": [item for item in settings.get("characters") or [] if isinstance(item, str)],
            # Characters only talk inside an animated clip; a narrated story may stay as pictures.
            "animated": bool(settings.get("animated")) or speech == "characters",
            # A fixed number of shots per episode, when each video was given a budget.
            "shots": int(settings["shots"]) if settings.get("shots") else None,
        },
        "items": [{"id": uuid.uuid4().hex[:8], "idea": idea[:2000], "state": WAITING, "story_id": "", "task_id": "",
                   "error": ""} for idea in ideas],
    }
    return _save(queue)


def stop(queue_id: str) -> dict:
    """Ask a running queue to stop: nothing new is paid, what is being made right now is finished."""
    return _change(queue_id, stop=True)


def delete(queue_id: str) -> None:
    """Forget a queue. Its stories and videos stay where they are."""
    with _lock:
        path = _path(queue_id)
        if os.path.isfile(path):
            os.remove(path)


class Budget:
    """Counts what a queue spends and refuses the request that would go over its limit.

    The price of each request is asked to Higgsfield first (free). A request
    whose price cannot be known is refused too: a queue must never spend an
    amount it could not show.
    """

    def __init__(self, queue_id: str, client: higgsfield.Client):
        self.queue_id = queue_id
        self.client = client
        self._prices: dict[str, float | None] = {}
        self._lock = threading.Lock()

    def _price(self, endpoint: str, payload: dict) -> float | None:
        # The price depends on the model and its options, not on the words or the pictures sent.
        shape = {key: (len(value) if key == "image_urls" else value) for key, value in payload.items()
                 if key not in ("prompt", "image_url", "seed")}
        key = endpoint + json.dumps(shape, sort_keys=True, default=str)
        if key not in self._prices:
            self._prices[key] = self.client.estimate(endpoint, payload)
        return self._prices[key]

    def charge(self, endpoint: str, payload: dict) -> None:
        with self._lock:
            price = self._price(endpoint, payload)
            with _lock:
                queue = get(self.queue_id)
                if queue.get("stop"):
                    raise BudgetReached("the queue was stopped")
                if price is None:
                    raise BudgetReached(f"the price of {endpoint} could not be known")
                if queue["spent"] + price > queue["budget"] + 1e-9:
                    raise BudgetReached(
                        f"the budget of ${queue['budget']:.2f} is used up (${queue['spent']:.2f} spent)")
                queue["spent"] = round(queue["spent"] + price, 4)
                _save(queue)


def _make(queue_id: str, item: dict, finish: bool, base_params: VideoParams, client: higgsfield.Client,
          budget: Budget) -> None:
    """Take one idea as far as this run goes. Its state is saved at every step; failures stay on the idea."""
    queue = get(queue_id)
    settings = queue["settings"]
    item_id = item["id"]
    try:
        story_id = item.get("story_id") or ""
        if not story_id:
            _change(queue_id, item_id, state=WRITING, error="")
            written = story.write(
                item["idea"], settings["characters"], settings["seconds"], settings["language"], settings["style"],
                aspect=settings["aspect"], channel_id=queue["channel_id"], image_model=settings["image_model"],
                video_model=settings["video_model"], speech=settings["speech"], shots=settings.get("shots"))
            written["animated"] = settings["animated"]
            story.save(written)
            story_id = written["id"]
            _change(queue_id, item_id, story_id=story_id, title=written["title"])
        if get(queue_id).get("stop"):
            raise BudgetReached("the queue was stopped")
        _change(queue_id, item_id, state=DRAWING, error="")
        story.prepare(story_id, False, client=client, workers=story.SCENE_WORKERS, spend=budget.charge)
        if queue["review"] and not finish:
            _change(queue_id, item_id, state=REVIEW)  # drawn: waiting for a look before the expensive step
            return
        if settings["animated"]:
            _change(queue_id, item_id, state=ANIMATING)
            story.prepare(story_id, True, client=client, workers=story.SCENE_WORKERS, spend=budget.charge)
        _change(queue_id, item_id, state=RENDERING)
        task_id = story.render(story_id, base_params)
        _change(queue_id, item_id, state=DONE, task_id=task_id, error="")
    except BudgetReached as exc:
        # Not a failure of the idea: it waits where it is until there is budget or the queue is resumed.
        current = next(entry for entry in get(queue_id)["items"] if entry["id"] == item_id)
        back = REVIEW if current.get("state") in (ANIMATING, RENDERING) else WAITING
        _change(queue_id, item_id, state=back, error="")
        _change(queue_id, note=str(exc))
    except Exception as exc:  # one idea failing must not stop the others
        logger.warning(f"queue {queue_id}: idea {item_id} failed: {exc}")
        _change(queue_id, item_id, state=FAILED, error=str(exc)[:500])


def pending(queue: dict, finish: bool = False) -> list[dict]:
    """The ideas a run would work on: new and failed ones, and with ``finish`` the reviewed ones too."""
    states = (WAITING, FAILED, WRITING, DRAWING) + ((REVIEW, ANIMATING, RENDERING) if finish else ())
    return [item for item in queue["items"] if item["state"] in states]


def run(queue_id: str, base_params: VideoParams, finish: bool = False,
        client: higgsfield.Client | None = None,
        progress: Callable[[float, str], None] | None = None) -> dict:
    """Work through a queue, ``at_once`` episodes at a time.

    Without ``finish`` a queue with review stops each episode once it is
    drawn. With ``finish`` the drawn episodes are animated and made into
    videos (and anything still waiting is taken all the way).
    """
    report = progress or (lambda _value, _message="": None)
    queue = _change(queue_id, stop=False, note="")
    client = client or higgsfield.Client()
    budget = Budget(queue_id, client)
    todo = pending(queue, finish)
    done = [0]
    count = threading.Lock()

    def work(item: dict) -> None:
        if not get(queue_id).get("stop"):
            _make(queue_id, item, finish, base_params, client, budget)
        with count:
            done[0] += 1
            report(done[0] / max(1, len(todo)), f"{done[0]}/{len(todo)}")

    if todo:
        with ThreadPoolExecutor(max_workers=min(queue["at_once"], len(todo))) as pool:
            list(pool.map(work, todo))
    return get(queue_id)
