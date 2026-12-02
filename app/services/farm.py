"""
The farm: shots made by agents on other computers, with their own subscriptions.

The app writes the story and keeps the queue. Each worker (an agent such as
Antigravity on another PC, talking to this app over MCP) takes one shot, makes
the clip in its own browser session, and sends the file back. The app checks
the file before accepting it, puts it in the scene, and the video is made from
the clips as always. No paid API is used here.

A job is one shot. It holds everything a worker needs and nothing else: the
prompt, the line to say, the reference photos and the length. Nothing in a job
is a credential.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import threading
import time
import uuid

from loguru import logger

from app.config import config
from app.services import characters as character_library
from app.services import story
from app.services import video
from app.utils import secret_store, utils

QUEUED, CLAIMED, DONE, FAILED, HUMAN = "queued", "claimed", "done", "failed", "human"
LEASE_SECONDS = 900  # a worker that says nothing for this long loses its job
EPISODE_LEASE_SECONDS = 7200  # a whole episode takes a long time: the same rule, much more patience
MAX_ATTEMPTS = 3
MAX_CLIP_BYTES = 400 * 1024 * 1024
_ID = re.compile(r"^[a-f0-9]{10}$")
_lock = threading.RLock()


class FarmError(ValueError):
    pass


# --- who may work: people with their own key, invited by a link ------------------------------------
# Nobody shares a password. The admin invites each person with a link that works once; opening it gives
# that person's computer its own key. A key can be taken away at any time without touching the others.
# Only hashes are kept here, so a stolen file opens nothing.

INVITE_HOURS = 48
LINK_MINUTES = 120


_SETTINGS = {
    "public_url": "", "tunnel": "quick", "tunnel_token": "", "port": 8765, "signing_key": "",
    "notify_url": "", "notify_telegram_token": "", "notify_telegram_chat": "", "notify_on_done": False,
    "keep_previous_days": 7, "keep_parts_days": 2, "delete_published_days": 0,
}
_SECRET_SETTINGS = ("tunnel_token", "signing_key", "notify_telegram_token", "notify_url")


def _settings_path() -> str:
    return os.path.join(_root(), "settings.json")


def settings() -> dict:
    """The farm's settings, secrets revealed. Kept in the farm's own folder (not in the screen's config), so the hub
    process reads the same ones with or without the screen."""
    data = dict(_SETTINGS)
    with _lock:
        if os.path.isfile(_settings_path()):
            try:
                with open(_settings_path(), encoding="utf-8") as handle:
                    data.update(json.load(handle))
            except (OSError, ValueError):
                pass
    for key in _SECRET_SETTINGS:
        data[key] = secret_store.reveal(data[key]) if data.get(key) else ""
    return data


def update_settings(**fields) -> dict:
    with _lock:
        current = settings()
        for key, value in fields.items():
            if key not in _SETTINGS:
                raise FarmError(f"unknown setting {key}")
            current[key] = value
        saved = {key: (secret_store.protect(value) if key in _SECRET_SETTINGS and value else value)
                 for key, value in current.items()}
        with open(f"{_settings_path()}.tmp", "w", encoding="utf-8") as handle:
            json.dump(saved, handle, ensure_ascii=False, indent=1)
        utils.replace_file(f"{_settings_path()}.tmp", _settings_path())
    return settings()


def signing_key() -> str:
    """The key that signs the links of a job. Made once and kept encrypted."""
    with _lock:
        value = settings()["signing_key"]
        if not value:
            value = secrets.token_urlsafe(32)
            update_settings(signing_key=value)
        return value


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def public_url() -> str:
    """The address the other computers use to reach this one ("" until it is set)."""
    return str(settings()["public_url"] or "").rstrip("/")


def set_public_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if url and not re.fullmatch(r"https?://[A-Za-z0-9._:-]+(/[A-Za-z0-9._~/-]*)?", url):
        raise FarmError("the address must look like https://name.example.com")
    update_settings(public_url=url)
    return url


def _people_path() -> str:
    return os.path.join(_root(), "people.json")


def _people() -> dict:
    with _lock:
        if os.path.isfile(_people_path()):
            with open(_people_path(), encoding="utf-8") as handle:
                return json.load(handle)
    return {"workers": {}, "invites": {}}


def _write_people(data: dict) -> None:
    with _lock:
        with open(f"{_people_path()}.tmp", "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=1)
        utils.replace_file(f"{_people_path()}.tmp", _people_path())


def create_invite(name: str, hours: int = INVITE_HOURS) -> str:
    """A one-use code for a person. The admin sends them the link; the code is shown once and not kept."""
    name = _worker_name(name)
    with _lock:
        data = _people()
        if name in data["workers"] and not data["workers"][name].get("revoked"):
            raise FarmError(f"{name} is already connected: take their access away first to invite them again")
        code = secrets.token_urlsafe(9)
        data["invites"] = {key: item for key, item in data["invites"].items()
                           if item["expires"] > time.time() and item["name"] != name}
        data["invites"][_hash(code)] = {"name": name, "expires": time.time() + hours * 3600}
        _write_people(data)
        return code


def invite_name(code: str) -> str | None:
    """Whose invitation this is, if it is still good (it is not used up by looking at it)."""
    item = _people()["invites"].get(_hash(code or ""))
    return item["name"] if item and item["expires"] > time.time() else None


def redeem(code: str) -> tuple[str, str]:
    """Use an invitation: the person's name and the key of their computer. An invitation works once."""
    with _lock:
        data = _people()
        item = data["invites"].pop(_hash(code or ""), None)
        if not item or item["expires"] <= time.time():
            raise FarmError("this invitation is not valid any more: ask for a new one")
        key = secrets.token_urlsafe(32)
        data["workers"][item["name"]] = {"key": _hash(key), "created_at": time.time(), "revoked": False}
        _write_people(data)
        return item["name"], key


def worker_for_key(key: str) -> str | None:
    """The person who owns this key, unless their access was taken away."""
    if not key:
        return None
    digest = _hash(key)
    for name, info in _people()["workers"].items():
        if not info.get("revoked") and hmac.compare_digest(info["key"], digest):
            return name
    return None


def revoke(name: str) -> None:
    """Take someone's access away. What they were making goes back to the queue."""
    with _lock:
        data = _people()
        if name not in data["workers"]:
            raise FarmError("nobody with that name")
        data["workers"][name]["revoked"] = True
        _write_people(data)
        for job in list_jobs():
            if job["state"] == CLAIMED and job["worker"] == name:
                job.update(state=QUEUED, worker="", note="their access was taken away")
                _save(job)


def sign_link(job_id: str, worker: str) -> str:
    """A link that works for one job and one person for a while: it lets them fetch the photos and send
    the clip with no key at all, so a worker only runs two plain commands."""
    expires = int(time.time()) + LINK_MINUTES * 60
    mac = hmac.new(signing_key().encode(), f"{job_id}:{worker}:{expires}".encode(), "sha256").hexdigest()[:32]
    return f"{expires}.{mac}"


def link_owner(job_id: str, link: str, worker: str) -> bool:
    try:
        expires, mac = link.split(".", 1)
        good = hmac.new(signing_key().encode(), f"{job_id}:{worker}:{expires}".encode(), "sha256").hexdigest()[:32]
        return int(expires) > time.time() and hmac.compare_digest(mac, good)
    except (ValueError, AttributeError):
        return False


# --- storage ----------------------------------------------------------------------------------------


def _root() -> str:
    return utils.library_dir("farm")


def _path(job_id: str) -> str:
    if not isinstance(job_id, str) or not _ID.fullmatch(job_id):
        raise FarmError("invalid job id")
    return os.path.join(_root(), f"{job_id}.json")


def get(job_id: str) -> dict:
    path = _path(job_id)
    with _lock:
        if not os.path.isfile(path):
            raise FarmError("job not found")
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)


def _save(job: dict) -> dict:
    job["updated_at"] = time.time()
    path = _path(job["id"])
    with open(f"{path}.tmp", "w", encoding="utf-8") as handle:
        json.dump(job, handle, ensure_ascii=False, indent=1)
    utils.replace_file(f"{path}.tmp", path)
    return job


def list_jobs(story_id: str | None = None) -> list[dict]:
    jobs = []
    with _lock:
        for name in os.listdir(_root()):
            if name.endswith(".json") and _ID.fullmatch(name[:-5]):
                try:
                    job = get(name[:-5])
                except (FarmError, ValueError, OSError):
                    continue
                if story_id is None or job.get("story_id") == story_id:
                    jobs.append(job)
    return sorted(jobs, key=lambda job: (job.get("created_at", 0), job.get("order", 0)))


def counts(story_id: str | None = None) -> dict:
    result = {state: 0 for state in (QUEUED, CLAIMED, DONE, FAILED, HUMAN)}
    for job in list_jobs(story_id):
        result[job["state"]] = result.get(job["state"], 0) + 1
    return result


def workers() -> dict[str, dict]:
    """Everyone invited and what they are doing: when last heard, current job, clips delivered, access."""
    seen: dict[str, dict] = {}
    for name, info in _people()["workers"].items():
        seen[name] = {"last_seen": 0.0, "current": "", "done": 0, "revoked": bool(info.get("revoked")),
                      "since": info.get("created_at", 0), "limits": dict(info.get("limits") or {}), "today": 0}
    today = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))
    for job in list_jobs():
        name = job.get("worker") or ""
        if name:
            entry = seen.setdefault(name, {"last_seen": 0.0, "current": "", "done": 0, "revoked": False, "since": 0,
                                           "limits": {}, "today": 0})
            entry["last_seen"] = max(entry["last_seen"], job.get("heard_at") or 0.0)
            if job["state"] == CLAIMED:
                entry["current"] = job["id"]
            if job["state"] == DONE:
                entry["done"] += 1
            if job.get("claimed_at", 0) >= today and job["state"] in (CLAIMED, DONE):
                entry["today"] += 1
    return seen


# --- making jobs from a story ---------------------------------------------------------------------


def references(current: dict, scene: dict) -> list[dict]:
    """The photos a worker gets for a shot: who is in it (face and body), in the order the prompt names them."""
    found = []
    for character in story.scene_cast(current, scene):
        photos = character_library.reference_photos(character, story.MAX_REFERENCE_PHOTOS)
        if photos:
            people = {p["name"].strip().lower(): p for p in story.scene_people(current, scene)}
            person = people.get(character.get("name", "").strip().lower())
            found.append({"name": character.get("name", ""), "tag": person["tag"] if person else character.get("name", ""),
                          "photos": photos})
    return found


def job_prompt(current: dict, scene: dict, refs: list[dict]) -> str:
    """What the worker types: the shot, who is who in the photos, and the exact line if someone speaks."""
    if story.speaks(current):
        body = story.spoken_prompt(current, scene)
    else:
        body = f"{story.scene_action(current, scene)}. Natural, subtle motion; keep the characters' faces unchanged."
    sentence = story._reference_sentence(refs)
    style = (current.get("style") or "").strip(" .")
    return " ".join(part for part in (
        body, (sentence + ".") if sentence else "", f"Style: {style}." if style else "") if part)


def create_for_story(story_id: str) -> list[dict]:
    """One job for every scene of the story that has no clip and no job in progress. Free: nothing is paid."""
    current = story.get(story_id)
    taken = {job["scene_id"] for job in list_jobs(story_id) if job["state"] in (QUEUED, CLAIMED, HUMAN)}
    made = []
    with _lock:
        for order, scene in enumerate(current["scenes"]):
            if scene.get("video") and os.path.isfile(scene["video"]) or scene["id"] in taken:
                continue
            refs = references(current, scene)
            made.append(_save({
                "id": uuid.uuid4().hex[:10], "kind": "shot", "story_id": story_id, "scene_id": scene["id"], "order": order,
                "title": current.get("title", ""), "number": order + 1, "of": len(current["scenes"]),
                "prompt": job_prompt(current, scene, refs),
                "speaker": scene.get("speaker") or "", "line": scene.get("narration") if story.speaks(current) else "",
                "seconds": story.spoken_seconds(scene) if story.speaks(current) else 5,
                "aspect": current.get("aspect") or "9:16",
                "references": [{"name": item["name"], "files": [os.path.basename(p) for p in item["photos"]],
                                "paths": item["photos"]} for item in refs],
                "state": QUEUED, "worker": "", "attempts": 0, "note": "", "clip": "",
                "created_at": time.time(), "lease_until": 0, "heard_at": 0,
            }))
    return made


# --- what workers do ------------------------------------------------------------------------------


def _expire(now: float) -> None:
    """A job whose worker went quiet goes back to the queue (or fails after too many tries)."""
    for job in list_jobs():
        if job["state"] == CLAIMED and job["lease_until"] < now:
            job.update(state=QUEUED if job["attempts"] < MAX_ATTEMPTS else FAILED, worker="",
                       note="the worker went quiet" if job["attempts"] < MAX_ATTEMPTS else "the worker went quiet 3 times")
            _save(job)


def claim(worker: str) -> dict | None:
    """The next shot for a worker, or None when nothing waits. One worker per job, always."""
    worker = _worker_name(worker)
    with _lock:
        now = time.time()
        _expire(now)
        if why_not(worker):
            return None
        for job in list_jobs():
            if job["state"] == QUEUED:
                if job.get("prefer_worker") and job["prefer_worker"] != worker and now < job.get("prefer_until", 0):
                    continue  # they have the files: ten minutes for them to take the change first
                job.update(state=CLAIMED, worker=worker, attempts=job["attempts"] + 1, note="",
                           lease_until=now + _lease(job), heard_at=now, claimed_at=now)
                return _save(job)
    return None


def request_changes(job_id: str, what: str, note: str) -> dict:
    """The admin wants a delivered episode changed: the thumbnail, the video or both. It goes back to the queue
    with the note, and the person who made it gets the first chance (ten minutes) since they have the files."""
    if what not in ("thumbnail", "video", "both"):
        raise FarmError("what must be thumbnail, video or both")
    note = str(note or "").strip()[:2000]
    if not note:
        raise FarmError("say what to change")
    with _lock:
        job = get(job_id)
        if job.get("kind") != "episode" or job["state"] != DONE:
            raise FarmError("only a delivered episode can be changed")
        job["previous"] = {key: value for key, value in (("clip", job.get("clip")), ("thumbnail", job.get("thumbnail"))) if value}
        job.update(state=QUEUED, prefer_worker=job["worker"], prefer_until=time.time() + 600, worker="", attempts=0, note="",
                   revision={"what": what, "note": note, "at": time.time()})
        return _save(job)


def storage() -> dict:
    """What the farm keeps on this computer, and how much room is left (the videos are heavy)."""
    used = 0
    for base, _, names in os.walk(_root()):
        for name in names:
            try:
                used += os.path.getsize(os.path.join(base, name))
            except OSError:
                pass
    return {"used": used, "free": shutil.disk_usage(_root()).free}


def _uploads() -> str:
    folder = os.path.join(_root(), "uploads")
    os.makedirs(folder, exist_ok=True)
    return folder


def received(job_id: str, kind: str) -> int:
    """How many bytes of an upload in progress are already here (so a cut connection can go on from there)."""
    part = os.path.join(_uploads(), f"{job_id}-{kind}.part")
    return os.path.getsize(part) if os.path.isfile(part) else 0


class OutOfOrder(FarmError):
    """A part came at the wrong place; ``received`` says where to go on from."""

    def __init__(self, received: int):
        super().__init__(f"the next part must start at {received}")
        self.received = received


def receive_part(job_id: str, worker: str, kind: str, offset: int, total: int, data: bytes) -> dict:
    """One part of a big file. Parts go in order; when the last one arrives the file is checked like any other.

    A connection that dies in the middle loses nothing: the worker asks how much is here and goes on from there.
    """
    job = get(job_id)
    _owned(job_id, worker) if job.get("kind") == "episode" else _mine(job_id, worker)
    limit = MAX_EPISODE_BYTES if job.get("kind") == "episode" else MAX_CLIP_BYTES
    if not 0 < total <= limit:
        raise FarmError(f"the file must be between 1 byte and {limit // 1024 ** 3 or limit // 1024 ** 2} "
                        f"{'GB' if limit >= 1024 ** 3 else 'MB'}")
    if len(data) > MAX_CHUNK_BYTES:
        raise FarmError("the part is too big: send parts of 48 MB or less")
    part = os.path.join(_uploads(), f"{job_id}-{kind}.part")
    with _lock:
        have = os.path.getsize(part) if os.path.isfile(part) else 0
        if offset == 0:
            if shutil.disk_usage(_root()).free < total + MIN_FREE_BYTES:
                raise FarmError("there is not enough room on the admin's computer for this file")
            have = 0
        elif offset != have:
            raise OutOfOrder(have)
        with open(part, "wb" if offset == 0 else "ab") as handle:
            handle.write(data)
        have += len(data)
        if have > total:
            os.remove(part)
            raise FarmError("more bytes arrived than the file has: start again")
    if have < total:
        return {"ok": True, "received": have, "done": False}
    try:
        done = submit_episode(job_id, worker, part, kind) if job.get("kind") == "episode" else submit(job_id, worker, part)
    finally:
        if os.path.exists(part):
            os.remove(part)
    return {"ok": True, "received": have, "done": True, "state": done["state"], "warnings": done.get("flags") or []}


def set_limits(name: str, daily_max: int | None = None, paused: bool | None = None, at_once: int | None = None) -> dict:
    """What one person may do: how many jobs a day (0 = no limit), how many at the same time, and a pause.

    Subscriptions have their own daily limits and a person may be busy: the admin sets what each can take.
    """
    with _lock:
        data = _people()
        if name not in data["workers"]:
            raise FarmError("nobody with that name")
        limits = dict(data["workers"][name].get("limits") or {})
        if daily_max is not None:
            limits["daily_max"] = max(0, min(500, int(daily_max)))
        if paused is not None:
            limits["paused"] = bool(paused)
        if at_once is not None:
            limits["at_once"] = max(1, min(5, int(at_once)))
        data["workers"][name]["limits"] = limits
        _write_people(data)
        return limits


def limits(name: str) -> dict:
    return dict(_people()["workers"].get(name, {}).get("limits") or {})


def why_not(worker: str) -> str:
    """Why this person gets no job right now ("" when they may take one). The agent is told, so it can say so."""
    name = _worker_name(worker)
    rule = limits(name)
    if rule.get("paused"):
        return "your access is paused by the admin for now"
    mine = [job for job in list_jobs() if job.get("worker") == name]
    if sum(1 for job in mine if job["state"] == CLAIMED) >= int(rule.get("at_once") or 1):
        return "you already have a job in progress: finish it, or report it, before taking another"
    cap = int(rule.get("daily_max") or 0)
    today = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))
    if cap and sum(1 for job in mine if job.get("claimed_at", 0) >= today and job["state"] in (CLAIMED, DONE)) >= cap:
        return f"you reached your limit of {cap} jobs for today: try again tomorrow"
    return ""


def _lease(job: dict) -> int:
    return EPISODE_LEASE_SECONDS if job.get("kind") == "episode" else LEASE_SECONDS


def _worker_name(worker: str) -> str:
    name = re.sub(r"[^A-Za-z0-9 _.-]", "", str(worker or "")).strip()[:40]
    if not name:
        raise FarmError("say who you are: a worker name")
    return name


def _mine(job_id: str, worker: str) -> dict:
    job = get(job_id)
    if job["state"] != CLAIMED or job["worker"] != _worker_name(worker):
        raise FarmError(f"this job is not yours any more (it is {job['state']})")
    return job


def heartbeat(job_id: str, worker: str) -> dict:
    """The worker is still on it: keeps the job for another while."""
    with _lock:
        job = _mine(job_id, worker)
        job.update(lease_until=time.time() + _lease(job), heard_at=time.time())
        return _save(job)


def report(job_id: str, worker: str, outcome: str, reason: str = "") -> dict:
    """The worker could not deliver. ``needs_human``: a person must step in (a check, a limit, a login);
    nothing is retried behind their back. ``bad_result``: the clip came out wrong, try the shot again."""
    reason = str(reason or "").strip()[:500]
    with _lock:
        job = _mine(job_id, worker)
        if outcome == "needs_human":
            job.update(state=HUMAN, worker="", note=reason or "a person is needed")
        elif outcome in ("bad_result", "cannot_do"):
            again = outcome == "bad_result" and job["attempts"] < MAX_ATTEMPTS
            job.update(state=QUEUED if again else FAILED, worker="", note=reason or outcome)
        else:
            raise FarmError("outcome must be needs_human, bad_result or cannot_do")
        return _save(job)


def resume(job_id: str) -> dict:
    """A person has dealt with it: the job goes back to the queue (a failed one gets its tries back)."""
    with _lock:
        job = get(job_id)
        if job["state"] in (HUMAN, FAILED, CLAIMED):
            job.update(state=QUEUED, worker="", note="", attempts=0 if job["state"] == FAILED else job["attempts"])
        return _save(job)


def delete(job_id: str) -> None:
    with _lock:
        path = _path(job_id)
        if os.path.isfile(path):
            os.remove(path)


def check_clip(path: str, needs_sound: bool, seconds: float) -> tuple[float, bool]:
    """The clip a worker sent, checked before it is accepted: it must be a video, long enough, and have a voice."""
    length, sound = story.clip_info(path)
    if length < 1.5:
        raise FarmError(f"the clip lasts {length:.1f} s: too short to be a shot")
    if length < min(seconds, 4) * 0.6:
        raise FarmError(f"the clip lasts {length:.1f} s and the line needs about {seconds} s")
    if needs_sound and not sound:
        raise FarmError("the clip has no sound, and in this story the characters speak inside it")
    return length, sound


def submit(job_id: str, worker: str, data_path: str) -> dict:
    """The clip of a job, already on this computer. Checked, put in its scene, and the job is done.

    A clip that fails the check is refused and the job stays with the worker,
    who is told why and can send another.
    """
    with _lock:
        job = _mine(job_id, worker)
    current = story.get(job["story_id"])
    check_clip(data_path, story.speaks(current), job["seconds"])
    folder = os.path.join(utils.library_dir("stories"), job["story_id"], "scenes")
    os.makedirs(folder, exist_ok=True)
    target = os.path.join(folder, f"{job['scene_id']}-farm-{int(time.time())}.mp4")
    shutil.move(data_path, target)
    story._finish_scene(job["story_id"], job["scene_id"], video=target, error="")
    with _lock:
        job = get(job_id)
        job.update(state=DONE, clip=target, note="", lease_until=0)
        logger.info(f"farm: {job['worker']} finished shot {job['number']} of {job['story_id']}")
        return _save(job)


def worker_for_key_exists(name: str) -> bool:
    """True when this person is still invited and not revoked (their job links stop working the moment they are)."""
    info = _people()["workers"].get(name)
    return bool(info) and not info.get("revoked")


# --- whole episodes: the worker's own computer does everything ---------------------------------------------
# The hub (the admin's computer) writes nothing and renders nothing for these. It sends a brief: the idea, the
# rules of the channel, who is in it with their photos, and the files the admin attached (a reference video,
# music, a thumbnail to imitate). The worker's agent writes, makes the clips, adds voice, subtitles and music,
# assembles the video on that computer, and sends back the finished file and its thumbnail. The hub only checks
# it and keeps it.

ATTACHMENT_ROLES = ("reference_video", "music", "sfx", "thumbnail_reference", "subtitles_style", "logo", "other")
MAX_EPISODE_BYTES = 8 * 1024 ** 3  # long, heavy videos are normal here
MAX_CHUNK_BYTES = 64 * 1024 ** 2   # a part: small enough for any tunnel
MIN_FREE_BYTES = 2 * 1024 ** 3     # the admin's disk is never filled to the last byte
MUSIC = ("attached", "find", "none")


def min_short_side() -> int:
    """The least resolution (short side, in pixels) a finished video may have. 0 = no limit."""
    try:
        return int(config.app.get("farm_min_short_side", 1080))
    except (TypeError, ValueError):
        return 1080


def create_episode(channel_id: str, idea: str, settings: dict, character_ids: list[str],
                   attachments: list[dict] | None = None) -> dict:
    """One job: make this whole video. ``attachments`` are {"role", "path"} files the worker will receive."""
    from app.services import channels

    idea = (idea or "").strip()
    if not idea:
        raise FarmError("write the idea of the episode")
    cast = [character_library.get(cid) for cid in character_ids]
    seconds = int(settings.get("seconds") or 60)
    speech = settings.get("speech") if settings.get("speech") in story.SPEECH else story.SPEECH[0]
    language = str(settings.get("language") or "")
    style = str(settings.get("style") or "").strip()[:300]
    notes = str(settings.get("notes") or "").strip()[:4000]
    links = [str(item).strip()[:500] for item in settings.get("links") or [] if str(item).strip()][:10]
    music = settings.get("music") if settings.get("music") in MUSIC else (
        "attached" if any(item.get("role") == "music" for item in attachments or []) else "find")
    writer = story.build_prompt(idea, cast, seconds, language, style, channels.context(channel_id, idea), speech,
                                int(settings["shots"]) if settings.get("shots") else None)
    refs = []
    for character in cast:
        photos = character_library.reference_photos(character, story.MAX_REFERENCE_PHOTOS)
        if photos:
            refs.append({"name": character.get("name", ""), "files": [os.path.basename(p) for p in photos], "paths": photos})
    files = []
    for item in attachments or []:
        if item.get("role") in ATTACHMENT_ROLES and os.path.isfile(item.get("path", "")):
            files.append({"role": item["role"], "name": os.path.basename(item["path"]), "path": item["path"]})
    with _lock:
        return _save({
            "id": uuid.uuid4().hex[:10], "kind": "episode", "story_id": "", "scene_id": "", "order": 0,
            "channel_id": channel_id, "title": idea[:60], "number": 1, "of": 1, "idea": idea,
            "seconds": seconds, "aspect": settings.get("aspect") or "9:16", "language": language, "style": style,
            "speech": speech, "writer_instructions": writer, "references": refs, "attachments": files,
            "notes": notes, "links": links, "music": music, "flags": [], "history": [], "credits": "",
            "revision": None, "previous": {}, "prefer_worker": "", "prefer_until": 0,
            "speaker": "", "line": "", "prompt": "",
            "state": QUEUED, "worker": "", "attempts": 0, "note": "", "clip": "", "thumbnail": "", "summary": "",
            "created_at": time.time(), "lease_until": 0, "heard_at": 0,
        })


def video_info(path: str) -> dict:
    """Length, sound and size of a video file."""
    import subprocess

    try:
        text = subprocess.run([utils.get_ffmpeg_binary(), "-hide_banner", "-i", path], capture_output=True, text=True,
                              errors="ignore", timeout=60).stderr
    except (OSError, subprocess.SubprocessError) as exc:
        raise FarmError(f"the video could not be read: {exc}") from exc
    length = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", text)
    size = re.search(r"Video: .*?, (\d{2,5})x(\d{2,5})", text)
    if not length or not size:
        raise FarmError("the file is not a video")
    seconds = int(length.group(1)) * 3600 + int(length.group(2)) * 60 + float(length.group(3))
    return {"seconds": seconds, "sound": bool(re.search(r"Stream #\S+.*Audio:", text)),
            "width": int(size.group(1)), "height": int(size.group(2))}


def check_episode_video(path: str, seconds: float, aspect: str) -> tuple[dict, list[str]]:
    """The finished video of an episode. Only a file that is not a video (or lasts a blink) is refused; creative
    work is not policed by a rule, so everything else that differs from the brief is a flag: accepted, kept, shown
    to the admin, and told to the worker so they can fix it and send again if they agree it is wrong."""
    info = video_info(path)
    if info["seconds"] < 3:
        raise FarmError(f"the video lasts {info['seconds']:.1f} s: that is not an episode")
    flags = []
    if info["seconds"] < seconds * 0.5 or info["seconds"] > seconds * 2 + 10:
        flags.append(f"it lasts {info['seconds']:.0f} s and about {seconds:.0f} s were asked for")
    if not info["sound"]:
        flags.append("it has no sound at all (no voices, no music)")
    wide, tall = info["width"], info["height"]
    if (aspect == "9:16" and tall <= wide) or (aspect == "16:9" and wide <= tall):
        flags.append(f"it is {wide}x{tall} and the shape asked for is {aspect}")
    least = min_short_side()
    if least and min(wide, tall) < least:
        flags.append(f"it is {wide}x{tall}: the short side is under {least} pixels")
    return info, flags


def _owned(job_id: str, worker: str) -> dict:
    """A job this person has, still being made or already delivered by them."""
    job = get(job_id)
    if job["worker"] != _worker_name(worker) or job["state"] not in (CLAIMED, DONE):
        raise FarmError(f"this job is not yours any more (it is {job['state']})")
    return job


def submit_episode(job_id: str, worker: str, data_path: str, kind: str = "video") -> dict:
    """The finished video (or its thumbnail) of an episode, already on this computer."""
    with _lock:
        job = _owned(job_id, worker)
    if job.get("kind") != "episode":
        raise FarmError("this job is a single shot, not an episode")
    folder = os.path.join(_root(), "episodes", job_id)
    os.makedirs(folder, exist_ok=True)
    if kind == "thumbnail":
        from PIL import Image

        try:
            with Image.open(data_path) as picture:
                picture.verify()
                extension = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}.get(picture.format or "")
        except Exception as exc:
            raise FarmError("the thumbnail is not a picture (JPG, PNG or WEBP)") from exc
        if not extension:
            raise FarmError("the thumbnail must be JPG, PNG or WEBP")
        target = os.path.join(folder, f"thumbnail{extension}")
        shutil.move(data_path, target)
        with _lock:
            job = get(job_id)
            job["thumbnail"] = target
            revision = job.get("revision")
            if revision and revision.get("what") == "thumbnail":  # only the thumbnail was asked again: this is it
                job["history"] = (job.get("history") or []) + [dict(revision, done_at=time.time())]
                job.update(revision=None, state=DONE, lease_until=0, note="")
            return _save(job)
    info, flags = check_episode_video(data_path, job["seconds"], job["aspect"])
    target = os.path.join(folder, "final.mp4")
    if os.path.isfile(target):  # a new version: the one before is kept (one only), the older ones go
        older = os.path.join(folder, "previous.mp4")
        if os.path.isfile(older):
            os.remove(older)
        os.replace(target, older)
        job_previous = older
    else:
        job_previous = ""
    shutil.move(data_path, target)
    with _lock:
        job = get(job_id)
        if job_previous:
            job["previous"] = dict(job.get("previous") or {}, clip=job_previous)
        if job.get("revision"):
            job["history"] = (job.get("history") or []) + [dict(job["revision"], done_at=time.time())]
            job["revision"] = None
        job.update(state=DONE, clip=target, note="", lease_until=0, flags=flags,
                   size=[info["width"], info["height"], round(info["seconds"])])
        logger.info(f"farm: {job['worker']} delivered the episode {job_id}" + (f" with flags: {flags}" if flags else ""))
        return _save(job)


def finish_episode(job_id: str, worker: str, title: str, summary: str, credits: str = "") -> dict:
    """The worker names the episode and says in a few sentences what happens in it. The channel remembers it,
    so the next episode (anyone's) continues from it and never repeats it."""
    from app.services import channels

    with _lock:
        job = _owned(job_id, worker)
    if job.get("kind") != "episode" or not job.get("clip"):
        raise FarmError("send the finished video first")
    title, summary = str(title or "").strip()[:120], str(summary or "").strip()[:800]
    if not title:
        raise FarmError("give the episode a title")
    with _lock:
        job = get(job_id)
        job.update(title=title, summary=summary, credits=str(credits or "").strip()[:1500])
        if not job.get("remembered") and job.get("channel_id"):
            try:
                channels.add_episode(job["channel_id"], title, summary, "video", job_id)
                job["remembered"] = True
            except channels.ChannelError as exc:
                logger.warning(f"farm: could not remember episode {job_id}: {exc}")
        return _save(job)


# --- the manual editor: any delivered episode can be opened and edited by hand ----------------------------------
# A person who made the video elsewhere cannot always get it right, and an admin may simply want to cut, trim,
# reorder, change the music or the subtitles. The editor of this app works on a "task" (a folder with the clips of a
# timeline and a sound track). An episode becomes one: its video is the single clip of the timeline and its own sound
# (voices and music together) is the track, so the admin can split it up and rework it by hand. Nothing is sent back
# to the worker; the edited video is the admin's.


def editor_task(job_id: str) -> str:
    """The id of the editor task of an episode, made on first use and kept (so the edits are kept) after that."""
    import subprocess

    from app.models.schema import VideoAspect, VideoParams

    job = get(job_id)
    if job.get("kind") != "episode" or job["state"] != DONE or not os.path.isfile(job.get("clip") or ""):
        raise FarmError("only a delivered episode can be opened in the editor")
    task_id = f"farm-{job_id}"
    folder = os.path.join(utils.task_dir(), task_id)
    if os.path.isfile(os.path.join(folder, "timeline-1.json")):
        return task_id
    os.makedirs(folder, exist_ok=True)
    info = video_info(job["clip"])
    final = os.path.join(folder, "final-1.mp4")
    try:
        os.link(job["clip"], final)  # the same file, no second copy of a heavy video
    except OSError:
        shutil.copyfile(job["clip"], final)
    audio = os.path.join(folder, "audio.mp3")
    if info["sound"]:
        subprocess.run([utils.get_ffmpeg_binary(), "-y", "-loglevel", "error", "-i", job["clip"], "-vn",
                        "-c:a", "libmp3lame", "-q:a", "2", audio], check=True, timeout=3600)
    else:  # a silent video still needs a track to edit against
        subprocess.run([utils.get_ffmpeg_binary(), "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
                        "-t", f"{info['seconds']:.2f}", "-c:a", "libmp3lame", audio], check=True, timeout=600)
    params = VideoParams(video_subject=job["title"][:120])
    params.video_aspect = VideoAspect(job["aspect"] if job["aspect"] in ("9:16", "16:9", "1:1") else "9:16")
    params.video_source = "local"
    params.subtitle_enabled = False  # the video comes with its subtitles already in it
    params.hook_title_enabled = False
    params.bgm_type = ""
    video.save_timeline(os.path.join(folder, "timeline-1.json"), [
        {"source": job["clip"], "start": 0.0, "end": round(info["seconds"], 3), "duration": round(info["seconds"], 3)}])
    with open(os.path.join(folder, "script.json"), "w", encoding="utf-8") as handle:
        json.dump({"script": job.get("summary") or job["idea"], "hook_title": "", "params": params.model_dump(mode="json"),
                   "downloaded_materials": [job["clip"]], "farm_job": job_id}, handle, ensure_ascii=False, indent=1)
    return task_id


def rebuild_audio(target: str, clips: list[dict]) -> None:
    """The sound track of an edited timeline: the sound of each clip's own piece, one after another.

    A clip with no sound of its own gets silence for its length, so picture and sound always last the same.
    """
    import subprocess

    command = [utils.get_ffmpeg_binary(), "-y", "-loglevel", "error"]
    graph, labels = [], []
    for index, clip in enumerate(clips):
        length = max(0.05, float(clip["end"]) - float(clip["start"]))
        command += ["-i", clip["source"]]
        _, sound = story.clip_info(clip["source"])
        if sound:
            graph.append(f"[{index}:a]atrim=start={float(clip['start']):.3f}:end={float(clip['end']):.3f},"
                         f"asetpts=PTS-STARTPTS,aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                         f"apad,atrim=0:{length:.3f}[a{index}]")
        else:
            graph.append(f"anullsrc=r=44100:cl=stereo,atrim=0:{length:.3f}[a{index}]")
        labels.append(f"[a{index}]")
    graph.append("".join(labels) + f"concat=n={len(clips)}:v=0:a=1[out]")
    command += ["-filter_complex", ";".join(graph), "-map", "[out]", "-c:a", "libmp3lame", "-q:a", "2", f"{target}.new.mp3"]
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=3600)
    except (OSError, subprocess.SubprocessError) as exc:
        raise FarmError(f"the sound of the edited timeline could not be made: {exc}") from exc
    utils.replace_file(f"{target}.new.mp3", target)


# --- approval and publishing -------------------------------------------------------------------------------------
# Nothing goes out by itself. A delivered episode waits for the admin to approve it; publishing is a second, explicit
# click per episode, through the publishing service the app already has.


def approve(job_id: str) -> dict:
    with _lock:
        job = get(job_id)
        if job.get("kind") != "episode" or job["state"] != DONE:
            raise FarmError("only a delivered episode can be approved")
        job.update(review="approved", approved_at=time.time())
        return _save(job)


def publish(job_id: str, platforms: list[str], title: str = "") -> dict:
    """Publish an approved episode. Returns the job with what the publishing service answered."""
    from app.services import upload_post

    with _lock:
        job = get(job_id)
    if job.get("review") != "approved":
        raise FarmError("approve the episode before publishing it")
    if not platforms:
        raise FarmError("choose where to publish it")
    result = upload_post.cross_post_video(job["clip"], (title or job["title"]).strip()[:150], list(platforms))
    with _lock:
        job = get(job_id)
        job["published"] = {"at": time.time(), "platforms": list(platforms), "answer": str(result)[:500]}
        return _save(job)


# --- keeping the disk from filling ---------------------------------------------------------------------------------


def cleanup(dry_run: bool = False) -> dict:
    """Remove what is only clutter: uploads that were never finished, the version before the last one, and (only if the
    admin turned it on) the file of an episode that was published long enough ago. Returns what it freed."""
    rules = settings()
    now = time.time()
    found, freed = [], 0

    def old(path: str, days: float) -> bool:
        return days > 0 and now - os.path.getmtime(path) > days * 86400

    for name in os.listdir(_uploads()):
        path = os.path.join(_uploads(), name)
        if name.endswith(".part") and old(path, rules["keep_parts_days"]):
            found.append(path)
    for job in list_jobs():
        if job.get("kind") != "episode":
            continue
        folder = os.path.join(_root(), "episodes", job["id"])
        older = os.path.join(folder, "previous.mp4")
        if os.path.isfile(older) and old(older, rules["keep_previous_days"]):
            found.append(older)
        published = (job.get("published") or {}).get("at", 0)
        if rules["delete_published_days"] and published and now - published > rules["delete_published_days"] * 86400:
            if job.get("clip") and os.path.isfile(job["clip"]):
                found.append(job["clip"])
    for path in found:
        freed += os.path.getsize(path)
        if not dry_run:
            os.remove(path)
    return {"freed": freed, "files": found}
