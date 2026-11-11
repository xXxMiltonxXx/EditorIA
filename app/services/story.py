"""Story mode: short films and channel episodes with recurring characters.

Flow (each step is explicit, nothing paid runs without a click):

1. ``write``: the LLM writes the story as scenes. Each scene has the spoken
   narration, an English image prompt and the characters in it.
2. ``generate_image``: Higgsfield Soul draws the scene, with the Soul ID of
   the main character so the face and look stay the same across scenes.
3. ``animate`` (optional): Kling turns the scene image into a video shot.
4. ``render``: voice and subtitles for the whole story, each scene shown
   exactly while its narration plays, then the normal final render. The
   result is a regular task with a timeline, so it opens in the editor.

Stories live in ``storage/stories/<id>/story.json`` with their scene media.
"""

from __future__ import annotations

import json
import math
import os
import random
import re
import time
import uuid
from typing import Callable

from loguru import logger

from app.models.schema import VideoAspect, VideoParams
from app.services import characters as character_library
from app.services import higgsfield, llm, video
from app.utils import utils

_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
SECONDS_PER_SCENE = 4.5
MIN_SCENES, MAX_SCENES = 3, 24


class StoryError(ValueError):
    pass


# --- storage ----------------------------------------------------------------------------


def _folder(story_id: str) -> str:
    if not isinstance(story_id, str) or not _ID.fullmatch(story_id):
        raise StoryError("invalid story id")
    return os.path.join(utils.storage_dir("stories", create=True), story_id)


def get(story_id: str) -> dict:
    path = os.path.join(_folder(story_id), "story.json")
    if not os.path.isfile(path):
        raise StoryError("story not found")
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def save(story: dict) -> dict:
    folder = _folder(story["id"])
    os.makedirs(folder, exist_ok=True)
    story["updated_at"] = time.time()
    temporary = os.path.join(folder, "story.json.tmp")
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(story, handle, ensure_ascii=False, indent=1)
    os.replace(temporary, os.path.join(folder, "story.json"))
    return story


def list_stories() -> list[dict]:
    root = utils.storage_dir("stories", create=True)
    stories = []
    for name in os.listdir(root):
        if _ID.fullmatch(name) and os.path.isfile(os.path.join(root, name, "story.json")):
            try:
                stories.append(get(name))
            except (OSError, ValueError, StoryError):
                continue
    return sorted(stories, key=lambda item: item.get("updated_at", 0), reverse=True)


def scene_count_for(seconds: int) -> int:
    return max(MIN_SCENES, min(MAX_SCENES, round(max(10, seconds) / SECONDS_PER_SCENE)))


# --- writing ----------------------------------------------------------------------------


def build_prompt(premise: str, cast: list[dict], seconds: int, language: str, style: str) -> str:
    scenes = scene_count_for(seconds)
    words = llm.words_for_seconds(seconds)
    cast_lines = "\n".join(
        f"- {item['name']}: {item.get('description') or 'no description'}" for item in cast
    ) or "- (no fixed characters; invent at most two and describe them consistently)"
    return f"""
# Role: Short-form story writer for vertical video (TikTok, Reels, Shorts)

## Goal
Write one complete short story told by a narrator, split into exactly {scenes} scenes.

## Rules
1. The first scene is a hook: a surprising situation or question that stops scrolling.
2. Clear arc: setup, problem, twist, payoff. The last scene lands the ending; no cliffhanger unless asked.
3. Narration: about {words} words in total (about {seconds} seconds read aloud), short sentences, in {language or "the same language as the premise"}.
4. "visual" MUST be written in ENGLISH, even when the narration is in another language. It is an image prompt for ONE frame: shot type, action and facial expression, setting, lighting. Use character names exactly as given.
5. "characters" lists the cast names visible in that scene; the main one first. Use [] for scenes without them.
6. Any other recurring person or animal (a sister, a dog...) goes in "extras" ONCE with a fixed English look (age, hair, clothes, colors). Mention them by that name in the visuals; never redescribe them differently.
7. Visual style for every scene: {style or "cinematic, consistent"}.
8. Return only JSON, no markdown.

## Cast
{cast_lines}

## Premise
{premise}

## Output format
{{"title": "...", "hook_title": "max 6 words", "extras": [{{"name": "Lola", "description": "10-year-old girl, long black braids, red dress"}}], "scenes": [{{"narration": "...", "visual": "Close-up of Name ... (in English)", "characters": ["Name"]}}]}}
""".strip()


def _parse(response: str) -> dict:
    text = llm._strip_code_fence(response or "")
    try:
        data = json.loads(text)
    except ValueError:
        data = llm._extract_embedded_json(text, "{")
    if not isinstance(data, dict) or not isinstance(data.get("scenes"), list):
        raise StoryError("the story is not in the expected format")
    return data


def write(premise: str, character_ids: list[str], seconds: int = 45, language: str = "",
          style: str = "", aspect: str = "9:16", app_config=None) -> dict:
    """Write a new story with the LLM and save it as a draft storyboard."""
    premise = (premise or "").strip()
    if not premise:
        raise StoryError("write what the story is about first")
    cast = [character_library.get(cid) for cid in character_ids]
    prompt = build_prompt(premise, cast, seconds, language, style)
    data = None
    last_error = ""
    for _ in range(3):
        response = llm._generate_response(prompt) if app_config is None else llm._generate_response(
            prompt, app_config=app_config
        )
        if response.startswith("Error: "):
            raise StoryError(response)
        try:
            data = _parse(response)
            break
        except (StoryError, ValueError) as exc:
            last_error = str(exc)
    if data is None:
        raise StoryError(last_error or "the LLM did not return a story")

    by_name = {item["name"].lower(): item["id"] for item in cast}
    scenes = []
    for raw in data["scenes"]:
        if not isinstance(raw, dict) or not str(raw.get("narration") or "").strip():
            continue
        names = raw.get("characters") if isinstance(raw.get("characters"), list) else []
        scenes.append(
            {
                "id": uuid.uuid4().hex[:8],
                "narration": str(raw["narration"]).strip(),
                "visual": str(raw.get("visual") or "").strip(),
                "characters": [by_name[n.lower()] for n in names if isinstance(n, str) and n.lower() in by_name],
                "image": "",
                "video": "",
                "error": "",
            }
        )
    if not scenes:
        raise StoryError("the LLM returned no usable scenes")
    story = {
        "id": f"{re.sub(r'[^a-z0-9]+', '-', str(data.get('title') or premise).lower()).strip('-')[:40] or 'story'}-{uuid.uuid4().hex[:6]}",
        "title": str(data.get("title") or premise[:60]),
        "hook_title": str(data.get("hook_title") or ""),
        # Secondary characters with one fixed look, reused in every scene prompt.
        "extras": [
            {"name": str(item.get("name") or "").strip(), "description": str(item.get("description") or "").strip()}
            for item in (data.get("extras") if isinstance(data.get("extras"), list) else [])
            if isinstance(item, dict) and str(item.get("name") or "").strip()
        ],
        "premise": premise,
        "characters": list(character_ids),
        "seconds": int(seconds),
        "language": language,
        "style": style,
        "aspect": aspect,
        "scenes": scenes,
        "task_id": "",
        "created_at": time.time(),
    }
    return save(story)


# --- scene media --------------------------------------------------------------------------


def _main_reference(story: dict, scene: dict) -> str:
    for character_id in scene.get("characters") or []:
        try:
            character = character_library.get(character_id)
        except character_library.CharacterError:
            continue
        if character.get("status") == character_library.STATUS_READY and character.get("reference_id"):
            return character["reference_id"]
    return ""


def scene_prompt(story: dict, scene: dict) -> str:
    cast = []
    for character_id in scene.get("characters") or []:
        try:
            cast.append(character_library.prompt_for(character_library.get(character_id)))
        except character_library.CharacterError:
            continue
    visual = scene.get("visual") or scene.get("narration") or ""
    for extra in story.get("extras") or []:
        if extra.get("name") and extra["name"].lower() in visual.lower():
            cast.append(f"{extra['name']}: {extra.get('description', '')}")
    parts = [story.get("style") or "", visual]
    if cast:
        parts.append("Characters: " + "; ".join(cast))
    return ". ".join(part.strip(". ") for part in parts if part).strip()


def image_payload(story: dict, scene: dict, variation: int = 0) -> dict:
    payload = higgsfield.Client.soul_image_payload(
        scene_prompt(story, scene), _main_reference(story, scene) or None, story.get("aspect") or "9:16"
    )
    if variation:
        # A new seed is a new request: "regenerate" must not hit the idempotent cache.
        payload["seed"] = variation
    return payload


def scene_seconds(story: dict, scene: dict) -> float:
    words = max(1, len(scene.get("narration", "").split()))
    return max(2.0, words / llm.WORDS_PER_SECOND)


def video_payload(story: dict, scene: dict, image_url: str) -> dict:
    motion = f"{scene.get('visual') or ''} Natural, subtle motion; keep the characters' faces unchanged."
    return higgsfield.Client.image_to_video_payload(
        image_url, motion, math.ceil(scene_seconds(story, scene) + 0.5)
    )


def estimate(story: dict, client: higgsfield.Client, animate: bool = False) -> dict:
    """USD for drawing (and animating) the scenes that still need it."""
    scenes = story["scenes"]
    pending_images = [s for s in scenes if not s.get("image")]
    pending_videos = [s for s in scenes if animate and not s.get("video")]
    image_price = client.estimate(higgsfield.SOUL_ENDPOINT, image_payload(story, scenes[0])) if pending_images else 0.0
    video_price = None
    if pending_videos:
        sample = video_payload(story, pending_videos[0], "https://example.com/frame.png")
        video_price = client.estimate(higgsfield.VIDEO_ENDPOINTS["kling-std"], sample)
    total = None
    if image_price is not None and (video_price is not None or not pending_videos):
        total = round(image_price * len(pending_images) + (video_price or 0) * len(pending_videos), 3)
    return {
        "images": len(pending_images),
        "videos": len(pending_videos),
        "image_price": image_price,
        "video_price": video_price,
        "total": total,
    }


def _scene(story: dict, scene_id: str) -> dict:
    for scene in story["scenes"]:
        if scene["id"] == scene_id:
            return scene
    raise StoryError("scene not found")


def generate_image(story_id: str, scene_id: str, client: higgsfield.Client | None = None,
                   regenerate: bool = False) -> dict:
    story = get(story_id)
    scene = _scene(story, scene_id)
    client = client or higgsfield.Client()
    variation = random.randint(1, 1_000_000) if regenerate else 0
    result = client.wait(client.submit(higgsfield.SOUL_ENDPOINT, image_payload(story, scene, variation)))
    target = os.path.join(_folder(story_id), "scenes", f"{scene_id}-{int(time.time())}.png")
    scene["image"] = higgsfield.download(higgsfield.first_image_url(result), target)
    scene["video"] = ""  # the old animation belongs to the old image
    scene["error"] = ""
    return save(story)


def animate(story_id: str, scene_id: str, client: higgsfield.Client | None = None) -> dict:
    story = get(story_id)
    scene = _scene(story, scene_id)
    if not scene.get("image"):
        raise StoryError("draw the scene before animating it")
    client = client or higgsfield.Client()
    image_url = client.upload(scene["image"])
    request = client.submit(higgsfield.VIDEO_ENDPOINTS["kling-std"], video_payload(story, scene, image_url))
    result = client.wait(request, timeout=1800)
    target = os.path.join(_folder(story_id), "scenes", f"{scene_id}-{int(time.time())}.mp4")
    scene["video"] = higgsfield.download(higgsfield.video_url(result), target)
    scene["error"] = ""
    return save(story)


def update_scene(story_id: str, scene_id: str, **fields) -> dict:
    story = get(story_id)
    scene = _scene(story, scene_id)
    for key in ("narration", "visual"):
        if key in fields and fields[key] is not None:
            scene[key] = str(fields[key]).strip()
    if "characters" in fields and isinstance(fields["characters"], list):
        scene["characters"] = list(fields["characters"])
    return save(story)


# --- render -------------------------------------------------------------------------------


def scene_spans(story: dict, cues: list[tuple[float, float]], total: float) -> list[tuple[float, float]]:
    """
    When each scene is on screen: from its first narrated line to the next scene.

    Subtitle cues follow the script lines in order, so counting each scene's
    lines finds its start. If the counts do not match, the time is split by
    narration length instead.
    """
    scenes = story["scenes"]
    lines = [
        len([line for line in utils.split_string_by_punctuations(s["narration"]) if re.sub(r"[_\W]+", "", line)])
        for s in scenes
    ]
    starts = []
    if cues and sum(lines) == len(cues):
        index = 0
        for count in lines:
            starts.append(cues[index][0] if index < len(cues) else total)
            index += max(count, 0)
        starts[0] = 0.0
    else:
        weights = [max(1, len(s["narration"])) for s in scenes]
        acc = 0.0
        for weight in weights:
            starts.append(total * acc / sum(weights))
            acc += weight
    ends = starts[1:] + [total]
    return [(round(a, 3), round(max(b, a + 0.5), 3)) for a, b in zip(starts, ends)]


def _overlap(params: VideoParams) -> float:
    transition = getattr(params.video_transition_mode, "value", params.video_transition_mode)
    return video._CROSSFADE_SECONDS if transition == "Crossfade" else 0.0


def clip_lengths(spans: list[tuple[float, float]], overlap: float, narration: float) -> list[float]:
    """
    How long each scene clip must be so each cut lands on its narration.

    With crossfades every join overlaps ``overlap`` seconds, so each clip but
    the last is that much longer; the blend is centred on the cut. The last
    clip runs past the narration to leave room for the fade-out ending.
    """
    if not spans:
        return []
    targets = [0.0] + [max(0.0, start - overlap / 2) for start, _ in spans[1:]]
    ending = max(spans[-1][1], narration) + video._END_TAIL_SECONDS + 0.3
    lengths = []
    for index, start in enumerate(targets):
        last = index == len(targets) - 1
        following = ending if last else targets[index + 1]
        lengths.append(round(max(0.5, following - start + (0.0 if last else overlap)), 3))
    return lengths


def render(story_id: str, base_params: VideoParams,
           progress: Callable[[float, str], None] | None = None) -> str:
    """Make the video of a story. Returns the task id (it opens in the editor)."""
    from app.services import task as tm
    from app.utils.subtitle_reader import moviepy_subtitles

    report = progress or (lambda _value, _message: None)
    story = get(story_id)
    missing = [index + 1 for index, scene in enumerate(story["scenes"]) if not (scene.get("video") or scene.get("image"))]
    if missing:
        raise StoryError(f"scenes without an image: {missing}")

    script = "\n".join(scene["narration"] for scene in story["scenes"])
    params = base_params.model_copy(deep=True)
    params.video_subject = story["title"]
    params.video_script = script
    params.video_aspect = VideoAspect(story.get("aspect") or "9:16")
    params.video_source = "local"
    params.hook_title = story.get("hook_title") or params.hook_title
    task_id = f"story-{story_id}-{int(time.time())}"
    folder = utils.task_dir(task_id)

    report(0.05, "voice")
    audio_file, audio_duration, sub_maker = tm.generate_audio(task_id, params, script)
    if not audio_file:
        raise StoryError("the narration could not be generated")
    report(0.2, "subtitles")
    subtitle_path = tm.generate_subtitle(task_id, params, script, sub_maker, audio_file) if params.subtitle_enabled else ""
    cues = [(start, end) for (start, end), _ in moviepy_subtitles(subtitle_path)] if subtitle_path else []
    spans = scene_spans(story, cues, float(audio_duration))

    report(0.3, "scenes")
    timeline = []
    for scene, length in zip(story["scenes"], clip_lengths(spans, _overlap(params), float(audio_duration))):
        source = scene.get("video")
        if not source or not os.path.isfile(source):
            source = video.render_image_zoom_video(scene["image"], max(1, math.ceil(length + 0.5)))
        timeline.append({"source": source, "start": 0.0, "end": round(length, 3)})

    report(0.45, "clips")
    rendered = []
    combined = os.path.join(folder, "combined-1.mp4")
    video.combine_videos(
        combined_video_path=combined,
        video_paths=[],
        audio_file=audio_file,
        video_aspect=params.video_aspect,
        video_fit_mode=params.video_fit_mode,
        video_transition_mode=params.video_transition_mode,
        max_clip_duration=params.video_clip_duration,
        threads=params.n_threads or 2,
        video_motion=False,
        timeline=timeline,
        timeline_out=rendered,
    )
    video.save_timeline(os.path.join(folder, "timeline-1.json"), rendered)
    with open(os.path.join(folder, "script.json"), "w", encoding="utf-8") as handle:
        json.dump(
            {
                "script": script,
                "hook_title": params.hook_title,
                "params": params.model_dump(mode="json"),
                "downloaded_materials": [item["source"] for item in timeline],
                "story_id": story_id,
            },
            handle,
            ensure_ascii=False,
            indent=1,
        )

    report(0.75, "final")
    video.generate_video(
        video_path=combined,
        audio_path=audio_file,
        subtitle_path=subtitle_path,
        output_file=os.path.join(folder, "final-1.mp4"),
        params=params,
    )
    story["task_id"] = task_id
    save(story)
    report(1.0, "done")
    logger.success(f"story rendered: {story_id} -> {task_id}")
    return task_id
