"""Channels: everything a series is made of, and what the writer must know.

A channel is a series (a YouTube channel, a saga, a client). It owns:

- its characters and its stories (they carry the channel's id);
- a bible: who it is for, the tone, the rules and free notes;
- recurring places and situations with one fixed look, so a kitchen or a
  running gag is the same in every episode;
- sources: reference documents (TXT, MD, PDF) and videos, which are
  transcribed. Only the passages related to an episode's topic go into the
  prompt, so a long source never floods the model;
- a memory: one short summary per episode already made, so a new episode
  continues the story and does not repeat a topic.

``context(channel_id, topic)`` builds the block that the script and story
prompts append. Everything lives in ``storage/channels/<id>/``.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import threading
import time
import uuid
from typing import Callable

from loguru import logger

from app.config import config
from app.utils import utils

_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_DOC = re.compile(r"^[a-f0-9]{8}$")
DOCUMENT_TYPES = ("txt", "md", "markdown", "pdf")
VIDEO_TYPES = ("mp4", "mov", "webm", "mkv", "m4a", "mp3", "wav")
MAX_DOCUMENT_BYTES = 15 * 1024 * 1024
MAX_DOCUMENT_CHARS = 400_000
CONTEXT_CHARS = 6000
EPISODES_IN_CONTEXT = 8
CHUNK_CHARS = 700
MAX_PLACES = 40
BIBLE_FIELDS = ("audience", "tone", "rules", "notes")
# A small multilingual model is enough to turn a video into knowledge and
# is far lighter than the large model used for subtitles.
TRANSCRIPTION_MODEL = "small"
_STOPWORDS = frozenset(
    """a al algo como con de del el en es esa ese esta este la las lo los mas muy no o para pero por que
    se sin su sus un una uno y ya the of and to in is it that for on with as by at an be this are was or
    from his her their they he she its not but have has had you your we our""".split()
)


class ChannelError(ValueError):
    pass


# --- storage ----------------------------------------------------------------------------


def _root() -> str:
    return utils.library_dir("channels")


def _folder(channel_id: str) -> str:
    if not isinstance(channel_id, str) or not _ID.fullmatch(channel_id):
        raise ChannelError("invalid channel id")
    return os.path.join(_root(), channel_id)


def get(channel_id: str) -> dict:
    path = os.path.join(_folder(channel_id), "channel.json")
    if not os.path.isfile(path):
        raise ChannelError("channel not found")
    with open(path, encoding="utf-8") as handle:
        channel = json.load(handle)
    for key in ("documents", "episodes", "places"):
        if not isinstance(channel.get(key), list):
            channel[key] = []
    return channel


def _save(channel: dict) -> dict:
    folder = _folder(channel["id"])
    os.makedirs(folder, exist_ok=True)
    channel["updated_at"] = time.time()
    temporary = os.path.join(folder, "channel.json.tmp")
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(channel, handle, ensure_ascii=False, indent=1)
    utils.replace_file(temporary, os.path.join(folder, "channel.json"))
    return channel


def list_channels() -> list[dict]:
    channels = []
    for name in os.listdir(_root()):
        if _ID.fullmatch(name) and os.path.isfile(os.path.join(_root(), name, "channel.json")):
            try:
                channels.append(get(name))
            except (OSError, ValueError):
                continue
    return sorted(channels, key=lambda item: item.get("name", "").lower())


def create(name: str) -> dict:
    name = (name or "").strip()
    if not name:
        raise ChannelError("give the channel a name")
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "channel"
    channel = {
        "id": f"{slug}-{uuid.uuid4().hex[:6]}",
        "name": name[:80],
        **{field: "" for field in BIBLE_FIELDS},
        "places": [],
        "documents": [],
        "episodes": [],
        "created_at": time.time(),
    }
    return _save(channel)


def update(channel_id: str, **fields) -> dict:
    channel = get(channel_id)
    for key, value in fields.items():
        if key == "name":
            value = (value or "").strip()[:80]
            if not value:
                raise ChannelError("give the channel a name")
        elif key not in BIBLE_FIELDS:
            raise ChannelError(f"unknown field {key}")
        channel[key] = (value or "").strip()
    return _save(channel)


def delete(channel_id: str) -> None:
    """Delete the bible, sources and memory. Characters and stories stay, without channel."""
    folder = _folder(channel_id)
    if os.path.isdir(folder):
        shutil.rmtree(folder)


# --- what belongs to the channel ------------------------------------------------------------


def _known_ids() -> set[str]:
    return {item["id"] for item in list_channels()}


def orphans() -> tuple[list[dict], list[dict]]:
    """Characters and stories whose channel is missing (made before channels, or deleted)."""
    from app.services import characters, story

    known = _known_ids()
    return (
        [item for item in characters.list_characters() if item.get("channel_id", "") not in known],
        [item for item in story.list_stories() if item.get("channel_id", "") not in known],
    )


def adopt_orphans(channel_id: str) -> tuple[int, int]:
    """Bring characters and stories without a channel into this one."""
    from app.services import characters, story

    get(channel_id)
    lost_characters, lost_stories = orphans()
    for character in lost_characters:
        characters.update(character["id"], channel_id=channel_id)
    for item in lost_stories:
        item["channel_id"] = channel_id
        story.save(item)
    return len(lost_characters), len(lost_stories)


# --- places and situations --------------------------------------------------------------------


def add_place(channel_id: str, name: str, description: str) -> dict:
    """A recurring place or situation with one fixed look or set-up."""
    name = (name or "").strip()[:80]
    if not name:
        raise ChannelError("give the place a name")
    channel = get(channel_id)
    if len(channel["places"]) >= MAX_PLACES:
        raise ChannelError("too many places")
    if any(place["name"].lower() == name.lower() for place in channel["places"]):
        raise ChannelError("that place already exists")
    place = {"id": uuid.uuid4().hex[:8], "name": name, "description": (description or "").strip()[:600]}
    channel["places"].append(place)
    _save(channel)
    return place


def remove_place(channel_id: str, place_id: str) -> dict:
    channel = get(channel_id)
    channel["places"] = [place for place in channel["places"] if place["id"] != place_id]
    return _save(channel)


def places(channel_id: str) -> list[dict]:
    if not channel_id:
        return []
    try:
        return get(channel_id)["places"]
    except ChannelError:
        return []


# --- sources: documents ---------------------------------------------------------------------


def _extension(filename: str) -> str:
    return os.path.splitext(filename or "")[1].lower().lstrip(".")


def extract_text(filename: str, data: bytes) -> str:
    """The plain text of a TXT, Markdown or PDF document."""
    extension = _extension(filename)
    if extension not in DOCUMENT_TYPES:
        raise ChannelError("only TXT, MD and PDF documents are supported")
    if len(data) > MAX_DOCUMENT_BYTES:
        raise ChannelError("the document is too large (max 15 MB)")
    if extension == "pdf":
        try:
            from pypdf import PdfReader
        except ImportError:
            raise ChannelError("reading PDF needs the pypdf package") from None
        try:
            reader = PdfReader(io.BytesIO(data))
            text = "\n\n".join((page.extract_text() or "") for page in reader.pages)
        except Exception as exc:  # pypdf raises many types on broken files
            raise ChannelError(f"could not read the PDF: {exc}") from None
    else:
        for encoding in ("utf-8-sig", "cp1252", "latin-1"):
            try:
                text = data.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
    return _clean(text)


def _clean(text: str) -> str:
    text = re.sub(r"[ \t]+", " ", (text or "").replace("\r\n", "\n"))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        raise ChannelError("the source has no readable text (a scanned PDF needs OCR first)")
    return text[:MAX_DOCUMENT_CHARS]


def _store_source(channel_id: str, filename: str, text: str, kind: str) -> dict:
    channel = get(channel_id)
    name = os.path.basename(filename or "document")[:120]
    # The same file uploaded twice replaces the old copy instead of doubling it.
    for document in list(channel["documents"]):
        if document["name"] == name:
            _remove_document_file(channel_id, document["id"])
            channel["documents"].remove(document)
    document = {"id": uuid.uuid4().hex[:8], "name": name, "kind": kind, "chars": len(text),
                "added_at": time.time()}
    folder = os.path.join(_folder(channel_id), "documents")
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, f"{document['id']}.txt"), "w", encoding="utf-8") as handle:
        handle.write(text)
    channel["documents"].append(document)
    _save(channel)
    return document


def add_document(channel_id: str, filename: str, data: bytes) -> dict:
    return _store_source(channel_id, filename, extract_text(filename, data), "document")


def _remove_document_file(channel_id: str, document_id: str) -> None:
    path = os.path.join(_folder(channel_id), "documents", f"{document_id}.txt")
    if os.path.isfile(path):
        os.remove(path)


def remove_document(channel_id: str, document_id: str) -> dict:
    if not _DOC.fullmatch(document_id or ""):
        raise ChannelError("invalid document id")
    channel = get(channel_id)
    channel["documents"] = [item for item in channel["documents"] if item["id"] != document_id]
    _remove_document_file(channel_id, document_id)
    return _save(channel)


def document_text(channel_id: str, document_id: str) -> str:
    if not _DOC.fullmatch(document_id or ""):
        raise ChannelError("invalid document id")
    path = os.path.join(_folder(channel_id), "documents", f"{document_id}.txt")
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except OSError:
        return ""


# --- sources: videos ------------------------------------------------------------------------

_transcriber = None
_transcriber_lock = threading.Lock()


def transcribe(media_path: str) -> str:
    """What is said in a video or audio file (local Whisper, nothing is uploaded)."""
    global _transcriber
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        raise ChannelError("transcribing videos needs the faster-whisper package") from None
    with _transcriber_lock:
        if _transcriber is None:
            size = str(config.whisper.get("knowledge_model_size") or TRANSCRIPTION_MODEL)
            local = os.path.join(utils.root_dir(), "models", f"whisper-{size}")
            logger.info(f"loading the transcription model: {size}")
            try:
                _transcriber = WhisperModel(
                    local if os.path.isfile(os.path.join(local, "model.bin")) else size,
                    device=str(config.whisper.get("device") or "cpu"),
                    compute_type=str(config.whisper.get("compute_type") or "int8"),
                )
            except Exception as exc:
                raise ChannelError(f"the transcription model could not be loaded: {exc}") from None
        model = _transcriber
    try:
        segments, _info = model.transcribe(media_path, beam_size=5, vad_filter=True)
        return " ".join(segment.text.strip() for segment in segments if segment.text.strip())
    except Exception as exc:
        raise ChannelError(f"could not transcribe the video: {exc}") from None


def add_video(channel_id: str, filename: str, data: bytes, app_config=None,
              progress: Callable[[float, str], None] | None = None) -> dict:
    """Turn a video of the channel into knowledge.

    The video is transcribed on this computer; the transcript becomes a
    source and a summary goes to the memory as a past episode. The video
    itself is not kept.
    """
    report = progress or (lambda _value, _message="": None)
    extension = _extension(filename)
    if extension not in VIDEO_TYPES:
        raise ChannelError("only MP4, MOV, WEBM, MKV, M4A, MP3 and WAV files are supported")
    if not data:
        raise ChannelError("the file is empty")
    get(channel_id)
    folder = os.path.join(_folder(channel_id), "uploads")
    os.makedirs(folder, exist_ok=True)
    temporary = os.path.join(folder, f"{uuid.uuid4().hex[:10]}.{extension}")
    try:
        with open(temporary, "wb") as handle:
            handle.write(data)
        report(0.1, "transcribing")
        text = _clean_transcript(transcribe(temporary))
    finally:
        if os.path.isfile(temporary):
            os.remove(temporary)
    report(0.8, "summary")
    title = os.path.splitext(os.path.basename(filename))[0][:120]
    document = _store_source(channel_id, filename, text, "video")
    add_episode(channel_id, title, summarize(title, text, app_config), "video", f"source-{document['name']}")
    report(1.0, "done")
    return document


def _clean_transcript(text: str) -> str:
    try:
        return _clean(text)
    except ChannelError:
        raise ChannelError("no speech was found in the video") from None


# --- episode memory ---------------------------------------------------------------------


_memory_lock = threading.RLock()


def add_episode(channel_id: str, title: str, summary: str, kind: str = "video", ref: str = "",
                characters: list[str] | None = None) -> dict:
    """Remember an episode. The same ``ref`` (task or story id) is updated, not doubled."""
    # Several episodes of a queue are written at once: one at a time here, or one would erase another.
    with _memory_lock:
        return _add_episode(channel_id, title, summary, kind, ref, characters)


def _add_episode(channel_id: str, title: str, summary: str, kind: str = "video", ref: str = "",
                 characters: list[str] | None = None) -> dict:
    channel = get(channel_id)
    episode = {
        "id": uuid.uuid4().hex[:8],
        "title": (title or "").strip()[:120],
        "summary": (summary or "").strip()[:800],
        "kind": kind,
        "ref": ref,
        "characters": [name for name in (characters or []) if name][:12],
        "created_at": time.time(),
    }
    if not episode["summary"]:
        raise ChannelError("an episode needs a summary")
    if ref:
        for index, existing in enumerate(channel["episodes"]):
            if existing.get("ref") == ref:
                episode["id"] = existing["id"]
                episode["created_at"] = existing.get("created_at", episode["created_at"])
                channel["episodes"][index] = episode
                _save(channel)
                return episode
    channel["episodes"].append(episode)
    _save(channel)
    return episode


def remove_episode(channel_id: str, episode_id: str) -> dict:
    channel = get(channel_id)
    channel["episodes"] = [item for item in channel["episodes"] if item["id"] != episode_id]
    return _save(channel)


def summarize_prompt(title: str, text: str) -> str:
    return (
        "Summarize this video episode in at most two sentences for a series bible: who appears, "
        "what happens and how it ends. Same language as the text. Return only the summary.\n\n"
        f"Title: {title}\n\n{text[:6000]}"
    )


def summarize(title: str, text: str, app_config=None) -> str:
    """A short summary with the main (quick) model; the opening lines if it fails."""
    from app.services import llm

    fallback = re.sub(r"\s+", " ", text or "").strip()[:300]
    try:
        response = llm._generate_response(summarize_prompt(title, text)) if app_config is None else (
            llm._generate_response(summarize_prompt(title, text), app_config=app_config)
        )
    except Exception as exc:
        logger.warning(f"episode summary failed: {exc}")
        return fallback
    response = (response or "").strip()
    if not response or response.startswith("Error:"):
        return fallback
    return re.sub(r"\s+", " ", response)[:800]


def remember_video(channel_id: str, task_id: str, title: str, script: str, app_config=None) -> None:
    """Add a finished studio video to the channel's memory. Never raises."""
    if not channel_id or not (script or "").strip():
        return
    try:
        get(channel_id)
        add_episode(channel_id, title, summarize(title, script, app_config), "video", task_id)
    except Exception as exc:
        logger.warning(f"could not remember the episode in channel {channel_id}: {exc}")


# --- context for the writer ---------------------------------------------------------------


def _words(text: str) -> set[str]:
    return {
        word for word in re.findall(r"\w+", (text or "").lower())
        if len(word) > 2 and word not in _STOPWORDS and not word.isdigit()
    }


def _chunks(text: str) -> list[str]:
    chunks, current = [], ""
    for paragraph in re.split(r"\n\s*\n", text):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        if current and len(current) + len(paragraph) > CHUNK_CHARS:
            chunks.append(current)
            current = ""
        current = f"{current}\n{paragraph}".strip()
        while len(current) > CHUNK_CHARS * 2:
            chunks.append(current[:CHUNK_CHARS])
            current = current[CHUNK_CHARS:]
    if current:
        chunks.append(current)
    return chunks


def relevant_passages(channel_id: str, topic: str, budget: int) -> list[tuple[str, str]]:
    """The source passages that share the most words with the topic.

    A small keyword ranking, no embeddings: enough to pick the lore about the
    characters and places the episode mentions. With no topic overlap, the
    start of each source is used (usually the most general part).
    """
    channel = get(channel_id)
    query = _words(topic)
    scored = []
    for order, document in enumerate(channel.get("documents") or []):
        for position, chunk in enumerate(_chunks(document_text(channel_id, document["id"]))):
            overlap = len(query & _words(chunk)) if query else 0
            scored.append((overlap, -position, -order, document["name"], chunk))
    if not scored:
        return []
    if any(item[0] for item in scored):
        scored = [item for item in scored if item[0]]  # only passages about the topic
    else:
        scored = [item for item in scored if item[1] == 0]  # the first passage of each source
    scored.sort(reverse=True)
    picked, used = [], 0
    for _, _, _, name, chunk in scored:
        if used + len(chunk) > budget:
            continue
        picked.append((name, chunk))
        used += len(chunk)
    return picked


def context(channel_id: str, topic: str = "", budget: int = CONTEXT_CHARS, skip_ref: str = "") -> str:
    """The channel block for the writing prompt ("" when there is no channel).

    ``skip_ref`` leaves one episode out of the memory: the story being
    rewritten must not be told to avoid repeating itself.
    """
    if not channel_id:
        return ""
    try:
        channel = get(channel_id)
    except ChannelError:
        return ""
    labels = {"audience": "Audience", "tone": "Tone and voice", "rules": "Rules (always follow)",
              "notes": "Notes"}
    lines = [f"# Channel bible: {channel['name']}",
             "This episode belongs to this channel. Keep its voice, rules and continuity."]
    for field in BIBLE_FIELDS:
        if (channel.get(field) or "").strip():
            lines.append(f"## {labels[field]}\n{channel[field].strip()}")
    if channel["places"]:
        lines.append(
            "## Recurring places and situations (use these exact names; their look never changes)\n"
            + "\n".join(f"- {place['name']}: {place['description']}" for place in channel["places"])
        )
    remembered = [episode for episode in channel.get("episodes") or []
                  if not (skip_ref and episode.get("ref") == skip_ref)]
    episodes = remembered[-EPISODES_IN_CONTEXT:]
    if episodes:
        first = len(remembered) - len(episodes) + 1
        lines.append(
            "## Previous episodes (continue from them; never repeat the same topic or twist)\n"
            + "\n".join(
                f"{number}. {episode['title']}"
                + (f" [{', '.join(episode['characters'])}]" if episode.get("characters") else "")
                + f": {episode['summary']}"
                for number, episode in enumerate(episodes, start=first)
            )
        )
    block = "\n\n".join(lines)
    passages = relevant_passages(channel_id, topic, max(0, budget - len(block)))
    if passages:
        block += "\n\n## Reference material (facts to respect; do not copy it word for word)"
        for name, chunk in passages:
            block += f"\n[{name}]\n{chunk}"
    return block
