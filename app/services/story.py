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

``produce`` runs the four steps in one go (the one-click episode) and
``complete`` finishes a story that is already written.

Stories live in ``storage/stories/<id>/story.json`` with their scene media.
"""

from __future__ import annotations

import json
import math
import os
import random
import re
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from loguru import logger

from app.models.schema import VideoAspect, VideoParams, VideoTransitionMode
from app.services import characters as character_library
from app.services import higgsfield, llm, material_upload, video
from app.utils import utils

_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
SECONDS_PER_SCENE = 4.5
MIN_SCENES, MAX_SCENES = 3, 70  # up to about five minutes of narration


class StoryError(ValueError):
    pass


# --- storage ----------------------------------------------------------------------------


def _folder(story_id: str) -> str:
    if not isinstance(story_id, str) or not _ID.fullmatch(story_id):
        raise StoryError("invalid story id")
    return os.path.join(utils.library_dir("stories"), story_id)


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
    utils.replace_file(temporary, os.path.join(folder, "story.json"))
    return story


def list_stories() -> list[dict]:
    root = utils.library_dir("stories")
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


# --- who tells the story ------------------------------------------------------------------
# "narrator": a voice-over reads the story over the scenes (the app makes that voice).
# "characters": nobody narrates; in every shot a character says a line, and the video
# model makes the voice and moves the lips, so each scene must be an animated clip.
SPEECH = ("narrator", "characters")
SECONDS_PER_SHOT = 6


def speaks(story: dict) -> bool:
    """True when the characters of a story talk in their clips instead of a narrator telling it."""
    return story.get("speech") == "characters"


def shots_within(budget: float, per_shot: float | None, wanted: int) -> int | None:
    """How many shots of a spoken video fit in a budget (None when the price is unknown or not even 3 fit).

    Never more than ``wanted``: a budget only shortens a video.
    """
    if not per_shot or per_shot <= 0 or budget <= 0:
        return None
    fit = int((budget + 1e-9) // per_shot)
    return min(wanted, fit) if fit >= 3 else None


def shot_count_for(seconds: int) -> int:
    return max(4, min(50, round(max(20, seconds) / SECONDS_PER_SHOT)))  # up to about five minutes


# --- writing ----------------------------------------------------------------------------


def build_prompt(premise: str, cast: list[dict], seconds: int, language: str, style: str,
                 knowledge: str = "", speech: str = "narrator", shots: int | None = None) -> str:
    if speech == "characters":
        return _dialogue_prompt(premise, cast, seconds, language, style, knowledge, shots)
    scenes = scene_count_for(seconds)
    words = llm.words_for_seconds(seconds)
    cast_lines = "\n".join(
        f"- {item['name']}: {item.get('description') or 'no description'}" for item in cast
    ) or "- (no fixed characters; invent at most two and describe them consistently)"
    return f"""
# Role: Screenwriter and storyboard artist for short vertical videos (TikTok, Reels, Shorts)

## Goal
Write one complete short story told by a narrator, split into exactly {scenes} scenes. Each scene has its narration and ONE prompt for an AI image model.

## Story
1. Scene 1 is a hook: a surprising situation or question that stops scrolling.
2. Clear arc: setup, problem, twist, payoff. The last scene lands the ending; no cliffhanger unless asked.
3. Only concrete, physical events a camera can see. Never an idea ("he makes a plan"): show what the character does with their hands, where, with what.
4. Narration: about {words} words in total (about {seconds} seconds read aloud), short sentences, in {language or "the same language as the premise"}. Use the characters' names in the narration.

## Image prompts ("visual")
The image model knows NOTHING about the story, the names or the other scenes. Each "visual" must work completely alone.
5. English, 30 to 60 words, ONE single frame: shot type and camera angle, who is in frame, what they are doing, their expression, where, the light and the mood.
6. NEVER write a character's name as plain text in a visual: the image model does not know who that is. Write the name in braces, like {{Name}}. The app replaces it with that character's tag and adds their exact face, hair, body and clothes. Do not describe their face, hair, age or clothes yourself.
7. "people" is the exact number of persons and animals visible in the frame. Prefer the main character alone with the face clearly visible: their face is matched to reference photos, so no extreme close-ups of eyes, no shots from behind, no tiny figures far away. Never the same character twice in one frame.
8. Literal and physical only: no metaphors, no written text or signs, no split screens, no collages, no thought bubbles.
9. "characters" lists the cast names visible in that scene, the main one first. Use [] for scenes without them.

## Consistency
10. "wardrobe": one entry for EVERY cast member with a "tag" and an "outfit". The tag is a short English noun phrase an image model understands, different for each character ("the grandmother", "the brown dog"). For a child the tag says the age the Cast gives ("the 6-year-old boy"): image models draw children older unless told. The outfit is ONE set of clothes for this episode that fits the story (pyjamas at night, a coat in the snow). The cast descriptions have no clothes on purpose. If the story changes the clothes, say the new ones in that scene's visual.
11. Any other recurring person or animal (a sister, a dog...) goes in "extras" ONCE with a "tag" and a fixed English "description" (age, hair, clothes, colors). In the visuals write them in braces too: {{Lola}}. If the channel material describes them, keep that look exactly (same age, hair and clothes).
12. Every place goes in "locations" ONCE with a fixed English look (walls, colors, furniture, light, time of day). Each scene's "location" is one of those names. If the channel lists recurring places, reuse them by their exact name, and if the channel material describes a place (the house, the street), keep that look.
13. Continuity: each scene continues the previous one. Same props, weather and time of day unless the story changes them. Vary the shot (wide, medium, close) but never the look.
14. Visual style of the whole episode: {style or "cinematic, consistent"}. Do not repeat the style inside each visual.
15. Return only JSON, no markdown.

## Cast
How the main characters really look, taken from their photos. If the channel material says something different about them, this section wins.
{cast_lines}

## Premise
{premise}

## Output format
{{"title": "...", "hook_title": "max 6 words", "summary": "two sentences: who appears, what happens, how it ends", "wardrobe": [{{"name": "Name", "tag": "the boy", "outfit": "green raincoat, yellow rubber boots"}}], "extras": [{{"name": "Lola", "tag": "the girl", "description": "10-year-old girl, long black braids, red dress"}}], "locations": [{{"name": "Kitchen", "description": "small yellow kitchen, wooden table, morning light"}}], "scenes": [{{"narration": "...", "visual": "Medium shot of {{Name}} standing on a chair, reaching for a cake on the kitchen counter, tongue out in concentration, warm morning light from the window", "people": 1, "location": "Kitchen", "characters": ["Name"]}}]}}
""".strip() + (f"\n\n{knowledge.strip()}" if knowledge.strip() else "")


def _dialogue_prompt(premise: str, cast: list[dict], seconds: int, language: str, style: str,
                     knowledge: str = "", shots: int | None = None) -> str:
    """The request for a story whose characters talk: a sketch in shots, one spoken line per shot.

    ``shots`` fixes how many there are (a video made to a budget); otherwise the length decides.
    """
    shots = max(3, min(50, int(shots))) if shots else shot_count_for(seconds)
    narrated = build_prompt(premise, cast, seconds, language, style)
    pictures = narrated[narrated.index("## Image prompts"):narrated.index("## Premise")].strip()
    tongue = language or "the same language as the premise"
    accent, sample = "the accent", "a small boy's high-pitched, playful voice"
    if (language or "").lower().startswith("es"):
        sample += " with a neutral Latin American accent"
        # The language setting often says "es-ES" by default: without this the lines come out in Spain's slang.
        tongue = ("neutral Latin American Spanish (no Spain-only words such as 'vale', 'listillo' or 'vosotros'), "
                  "unless the channel material asks for another variety")
        accent = "the accent (a neutral Latin American accent unless the channel material asks for another)"
    voices = "\n".join(
        f"- {item['name']}: {item['voice']}" for item in cast if (item.get("voice") or "").strip())
    fixed = f"""
## Voices already chosen (use them exactly as written)
{voices}
""" if voices else ""
    return f"""
# Role: Screenwriter and storyboard artist of short comic scenes for vertical video (TikTok, Reels, Shorts)

## Goal
Write one complete short scene in which the CHARACTERS TALK, like a family sketch filmed at home. There is NO narrator and no voice-over. Split it into exactly {shots} shots. Each shot becomes ONE video clip of 4 to 8 seconds made by an AI video model that also makes the voice and moves the lips.

## Story
1. Shot 1 is the hook: something is already happening or about to go wrong, and the first line makes people stay.
2. A clear arc: setup, problem, it gets worse, a twist, and a last line that lands (a punchline or a tender ending).
3. In every shot exactly ONE character speaks ONE line: natural spoken {tongue}, the way that person really talks at home, 3 to 14 words. No speeches, nobody explains the plot. A reaction can be three words.
4. The shot shows the one who speaks, facing the camera or three-quarters, mouth visible: the video model moves those lips. Cut between speakers like in a film (shot, reverse shot). At most 2 people in a shot.
4b. What happens must be understood from what they say and do: there is no narrator to explain it.

{pictures}

## Voices
16. Every "wardrobe" and "extras" entry also has a "voice": the sound of that character's voice as an English noun phrase starting with "a" (age, pitch, energy and {accent}), the same in every shot. Example: "{sample}".
17. "delivery" is how that one line is said, in a few English words ("excited, proud", "whispering", "annoyed, hands on hips").
{fixed}
## Premise
{premise}

## Output format
{{"title": "...", "hook_title": "max 6 words", "summary": "two sentences: who appears, what happens, how it ends", "wardrobe": [{{"name": "Name", "tag": "the 6-year-old boy", "outfit": "green raincoat, yellow rubber boots", "voice": "a small boy's high-pitched, playful voice"}}], "extras": [{{"name": "Lola", "tag": "the mother", "description": "35-year-old woman, long black hair, blue bathrobe", "voice": "a warm, tired woman's voice"}}], "locations": [{{"name": "Kitchen", "description": "small yellow kitchen, wooden table, morning light"}}], "scenes": [{{"speaker": "Name", "line": "the words this character says", "delivery": "excited, proud", "visual": "Medium shot of {{Name}} facing the camera, holding up a toothbrush, grinning, white bathroom behind", "people": 1, "location": "Kitchen", "characters": ["Name"]}}]}}
""".strip() + (f"\n\n{knowledge.strip()}" if knowledge.strip() else "")


def _people(value) -> int | None:
    """How many people the writer said are in frame (None when it did not say)."""
    try:
        count = int(value)
    except (TypeError, ValueError):
        return None
    return count if 0 <= count <= 8 else None


def _parse(response: str) -> dict:
    text = llm._strip_code_fence(response or "")
    try:
        data = json.loads(text)
    except ValueError:
        data = llm._extract_embedded_json(text, "{")
    if not isinstance(data, dict) or not isinstance(data.get("scenes"), list):
        raise StoryError("the story is not in the expected format")
    return data


def _ask_writer(prompt: str, app_config=None, scenes: int | None = None) -> dict:
    """The writer's answer as data. An answer that cannot be used is asked again, three times at most."""
    last_error = ""
    for _ in range(3):
        # Stories are long writing: the writing model if one is set.
        response = llm.generate_writing(prompt, app_config)
        if response.startswith("Error: "):
            raise StoryError(response)
        try:
            data = _parse(response)
            if scenes is not None and len(data["scenes"]) != scenes:
                raise StoryError("the writer returned a different number of scenes")
            return data
        except (StoryError, ValueError) as exc:
            last_error = str(exc)
    raise StoryError(last_error or "the writer did not return a story")


def _listed(data: dict, field: str) -> list[dict]:
    items = data.get(field) if isinstance(data.get(field), list) else []
    return [item for item in items if isinstance(item, dict) and str(item.get("name") or "").strip()]


def _text(item: dict, key: str, limit: int = 400) -> str:
    return str(item.get(key) or "").strip()[:limit]


def _voiced(entry: dict, raw: dict) -> dict:
    """Keep the voice the writer gave a character (only stories whose characters speak have one)."""
    voice = _text(raw, "voice", 200)
    return dict(entry, voice=voice) if voice else entry


def _details(data: dict) -> dict:
    """Who and where, as the writer fixed them for the whole episode."""
    return {
        # Secondary characters with one fixed look, reused in every scene prompt.
        "extras": [_voiced({"name": _text(item, "name"), "tag": _text(item, "tag", 60),
                             "description": _text(item, "description")}, item)
                   for item in _listed(data, "extras")],
        # What each character wears in this episode, repeated in every scene it is in.
        "wardrobe": [_voiced({"name": _text(item, "name"), "tag": _text(item, "tag", 60),
                               "outfit": _text(item, "outfit", 200)}, item)
                     for item in _listed(data, "wardrobe") if _text(item, "outfit") or _text(item, "tag")],
        # Places with one fixed look, reused in every scene set there.
        "locations": [{"name": _text(item, "name"), "description": _text(item, "description")}
                      for item in _listed(data, "locations")],
    }


def _scene_cast_ids(raw: dict, cast: list[dict]) -> list[str]:
    by_name = {item["name"].lower(): item["id"] for item in cast}
    names = raw.get("characters") if isinstance(raw.get("characters"), list) else []
    return [by_name[name.lower()] for name in names if isinstance(name, str) and name.lower() in by_name]


def _new_scenes(data: dict, cast: list[dict]) -> list[dict]:
    scenes = []
    for raw in data["scenes"]:
        # A spoken story calls its text "line"; it is kept as the scene's narration either way.
        said = str((raw.get("narration") or raw.get("line") or "") if isinstance(raw, dict) else "").strip()
        if not said:
            continue
        scenes.append(
            {
                "id": uuid.uuid4().hex[:8],
                "narration": said,
                "speaker": _text(raw, "speaker", 80),
                "delivery": _text(raw, "delivery", 120),
                "visual": str(raw.get("visual") or "").strip(),
                "people": _people(raw.get("people")),
                "location": _text(raw, "location", 80),
                "characters": _scene_cast_ids(raw, cast),
                "image": "",
                "video": "",
                "error": "",
            }
        )
    if not scenes:
        raise StoryError("the writer returned no usable scenes")
    return scenes


def _remember(story: dict, cast: list[dict]) -> None:
    """The channel remembers the episode so the next one continues from it."""
    from app.services import channels

    if not story.get("channel_id"):
        return
    summary = story.get("summary") or " ".join(scene["narration"] for scene in story["scenes"])[:300]
    try:
        channels.add_episode(story["channel_id"], story["title"], summary, "story", story["id"],
                             [item["name"] for item in cast])
    except channels.ChannelError as exc:
        logger.warning(f"could not remember the story in channel {story['channel_id']}: {exc}")


def write(premise: str, character_ids: list[str], seconds: int = 45, language: str = "",
          style: str = "", aspect: str = "9:16", app_config=None, channel_id: str = "",
          image_model: str = "", video_model: str = "", speech: str = "narrator",
          shots: int | None = None) -> dict:
    """Write a new story with the LLM and save it as a draft storyboard.

    With a channel, its bible, related documents and past episodes go into
    the prompt, and the new story is remembered as the channel's next episode.
    """
    from app.services import channels

    premise = (premise or "").strip()
    if not premise:
        raise StoryError("write what the story is about first")
    cast = [character_library.get(cid) for cid in character_ids]
    speech = speech if speech in SPEECH else SPEECH[0]
    data = _ask_writer(build_prompt(premise, cast, seconds, language, style, channels.context(channel_id, premise),
                                    speech, shots), app_config)
    scenes = _new_scenes(data, cast)
    story = {
        "id": f"{re.sub(r'[^a-z0-9]+', '-', str(data.get('title') or premise).lower()).strip('-')[:40] or 'story'}-{uuid.uuid4().hex[:6]}",
        "title": str(data.get("title") or premise[:60]),
        "hook_title": str(data.get("hook_title") or ""),
        **_details(data),
        "premise": premise,
        "speech": speech,
        "summary": str(data.get("summary") or "").strip()[:800],
        "channel_id": channel_id or "",
        "characters": list(character_ids),
        "seconds": int(seconds),
        "language": language,
        "style": style,
        "aspect": aspect if aspect in ASPECTS else "9:16",
        # The Higgsfield models chosen for this episode ("" = the defaults).
        "image_model": image_model if image_model in higgsfield.IMAGE_MODELS else "",
        "video_model": video_model if video_model in higgsfield.VIDEO_MODELS else "",
        "scenes": scenes,
        "task_id": "",
        "created_at": time.time(),
    }
    save(story)
    _remember(story, cast)
    return story


# --- scene media --------------------------------------------------------------------------


def scene_cast(story: dict, scene: dict) -> list[dict]:
    """The story's characters that are in a scene, the main one first.

    The ones the scene lists, then any other character of the story that the
    picture names: a name typed by hand in the storyboard, or one the writer
    forgot to list, still gets its face and its look.
    """
    visual = scene.get("visual") or ""
    listed = list(scene.get("characters") or [])
    cast, seen = [], set()
    for character_id in listed + [cid for cid in story.get("characters") or [] if cid not in listed]:
        if character_id in seen:
            continue
        seen.add(character_id)
        try:
            character = character_library.get(character_id)
        except character_library.CharacterError:
            continue
        name = character.get("name", "").strip()
        if character_id in listed or (name and _mentions(name).search(visual)):
            cast.append(character)
    return cast


def _main_reference(story: dict, scene: dict) -> str:
    for character in scene_cast(story, scene):
        if character.get("status") == character_library.STATUS_READY and character.get("reference_id"):
            return character["reference_id"]
    return ""


def _first_lower(text: str) -> str:
    return text[:1].lower() + text[1:] if text else text


def _mentions(name: str) -> re.Pattern:
    """A character written as {Name}, Name or Name's (any case)."""
    return re.compile(r"\{\s*" + re.escape(name) + r"\s*\}('s)?|\b" + re.escape(name) + r"\b('s)?", re.IGNORECASE)


_AGE = re.compile(r"(?<!\d)(\d{1,2})\s*-?\s*(?:years?|yrs?|a\u00f1os?)(?:\s*-?\s*old)?\b", re.IGNORECASE)


def _age(look: str) -> int | None:
    """The age a description gives ("about 6 years old", "6-year-old", "de 6 a\u00f1os"), if it gives one."""
    found = _AGE.search(look or "")
    return int(found.group(1)) if found and 0 < int(found.group(1)) < 100 else None


def _aged_tag(tag: str, age: int | None) -> str:
    """ "the boy" -> "the 6-year-old boy": the sentence that describes the action carries the age too.

    Image models age children up, and they weigh the first sentence most. A
    tag that already says an age is left as the writer made it.
    """
    if age is None or age >= 18 or re.search(r"\d|year", tag, re.IGNORECASE):
        return tag
    words = tag.split()
    article = words[0] if words and words[0].lower() in ("the", "a", "an") else ""
    rest = " ".join(words[1:] if article else words)
    return f"{article or 'the'} {age}-year-old {rest}".strip()


def scene_people(story: dict, scene: dict) -> list[dict]:
    """Who is in a scene, as the image model must hear it: a tag and a full look, never a name.

    Cast members come first (the scene lists them), then the story's extras
    that the visual mentions. ``tag`` is the noun phrase used in the sentence
    ("the boy"); ``look`` is their lasting description plus this episode's outfit.
    """
    visual = scene.get("visual") or scene.get("narration") or ""
    wardrobe = {
        str(item.get("name") or "").strip().lower(): item
        for item in story.get("wardrobe") or [] if isinstance(item, dict)
    }
    people, taken = [], set()

    def add(name: str, tag: str, look: str, fallback: str) -> None:
        tag = (tag or fallback).strip()
        age = _age(look) if _age(look) is not None else _age(tag)
        tag = _aged_tag(tag, age)
        while tag.lower() in taken:  # two characters must never share a tag
            tag = f"the other {tag.removeprefix('the ').strip()}"
        taken.add(tag.lower())
        people.append({"name": name, "tag": tag, "look": look.strip(" .,"), "age": age})

    for character in scene_cast(story, scene):
        name = character.get("name", "").strip()
        entry = wardrobe.get(name.lower(), {})
        look = (character.get("description") or "").strip(" .,")
        tag = str(entry.get("tag") or "").strip()
        if not tag:
            # A story written before tags: "A boy of about 8 years old, slim..." already starts with one.
            head, _, rest = look.partition(",")
            words = head.split()
            if 2 <= len(words) <= 8 and words[0].lower() in ("a", "an", "the") and rest.strip():
                tag, look = "the " + " ".join(words[1:]), rest.strip()
        outfit = str(entry.get("outfit") or "").strip(" .,")
        if outfit:
            look = f"{look}, wearing {outfit}" if look else f"wearing {outfit}"
        add(name, tag, look, "the person" if character.get("kind") == "person" else "the main character")
    for extra in story.get("extras") or []:
        name = str(extra.get("name") or "").strip()
        if name and _mentions(name).search(visual) and name.lower() not in {p["name"].lower() for p in people}:
            add(name, str(extra.get("tag") or ""), str(extra.get("description") or ""), "the second character")
    return people


def scene_action(story: dict, scene: dict) -> str:
    """The scene's visual with every name replaced by that character's tag."""
    visual = scene.get("visual") or scene.get("narration") or ""
    for person in scene_people(story, scene):
        if not person["name"]:
            continue
        visual = _mentions(person["name"]).sub(
            lambda match, tag=person["tag"]: tag + ("'s" if (match.group(1) or match.group(2)) else ""), visual)
    visual = re.sub(r"\{([^{}]{1,60})\}", r"\1", visual)  # a brace left over reads as plain words
    return re.sub(r"\s+", " ", visual).strip()


MAX_REFERENCE_PHOTOS = 2  # per character: the face and the whole body


def scene_references(story: dict, scene: dict) -> list[dict]:
    """The characters of a scene whose photos can be sent as references, with how many of each fit.

    Only for image models that draw from photos. The main character gets its
    photos first; the others share what the model still accepts.
    """
    room = higgsfield.image_model(story.get("image_model")).photos
    people = {person["name"].strip().lower(): person for person in scene_people(story, scene)}
    chosen = []
    for character in scene_cast(story, scene):
        photos = character_library.reference_photos(character, min(MAX_REFERENCE_PHOTOS, room))
        if not photos:
            continue
        person = people.get(character.get("name", "").strip().lower())
        chosen.append({"id": character["id"], "name": character.get("name", ""),
                       "tag": person["tag"] if person else character.get("name", ""), "photos": photos})
        room -= len(photos)
        if room <= 0:
            break
    return chosen


def _reference_sentence(references: list[dict]) -> str:
    """ "Reference images 1 and 2 show the 6-year-old boy; image 3 shows the mother. Keep..." """
    if not references:
        return ""
    described, number = [], 1
    for item in references:
        numbers = list(range(number, number + len(item["photos"])))
        number += len(numbers)
        which = (f"image {numbers[0]}" if len(numbers) == 1
                 else f"images {', '.join(str(n) for n in numbers[:-1])} and {numbers[-1]}")
        described.append(f"{which} show{'s' if len(numbers) == 1 else ''} {item['tag']}")
    return ("Reference " + "; ".join(described) + ". Keep each one exactly as in the reference: the same face, "
            "the same age, the same height and body proportions. Do not copy the reference's background or pose")


def scene_prompt(story: dict, scene: dict) -> str:
    """The prompt of a scene for the image model.

    An image model does not know the story or the names. So the sentence says
    "the boy" (a noun it understands), the next sentence says exactly what the
    boy looks like and wears, and the count of people is spelled out. Sending a
    bare name plus a separate cast list made it draw the "name" and "a boy" as
    two different persons.
    """
    people = scene_people(story, scene)
    action = scene_action(story, scene)
    parts = [action[:1].upper() + action[1:] if action else ""]
    parts.append(_reference_sentence(scene_references(story, scene)))
    for person in people:
        tag = person["tag"][:1].upper() + person["tag"][1:]
        if person["look"]:
            parts.append(f"{tag}: {_first_lower(person['look'])}")
        if person.get("age") is not None and person["age"] <= 12:
            # Said on its own: the reference face alone drifts towards an older child.
            height = "waist" if person["age"] <= 7 else "chest"
            parts.append(f"{tag} is a small child, clearly {person['age']} years old: short, small body, "
                         f"round childlike face, head no higher than an adult's {height}, never a teenager")
    setting = scene_setting(story, scene)
    if setting:
        parts.append(f"Setting: {setting}")
    count = scene.get("people")
    if "people" not in scene and len(people) == 1:
        count = 1  # stories written before the count: one character in the scene means one person
    tags = [person["tag"] for person in people]
    if count == 0:
        parts.append("No people in the frame")
    elif isinstance(count, int) and count == len(tags):
        # Named by their tag, never "one person": the only one in the frame may be the dog.
        who = tags[0] if count == 1 else f"{', '.join(tags[:-1])} and {tags[-1]}"
        parts.append(f"Only {who} in the frame, {'shown once' if count == 1 else 'each shown once'}, nobody else")
    elif isinstance(count, int):
        parts.append(f"Exactly {count} character{'s' if count != 1 else ''} in the frame, each shown once")
    if story.get("style"):
        parts.append(f"Style: {story['style'].strip(' .')}")
    parts.append("No text, letters or watermarks")
    return ". ".join(part.strip(". ") for part in parts if part).strip() + "."


def scene_setting(story: dict, scene: dict) -> str:
    """The fixed look of the place a scene happens in ("" when it has none).

    The story's own locations come first, then the channel's recurring
    places: the same kitchen is described with the same words in every scene
    and every episode, which is what keeps the backgrounds consistent.
    """
    from app.services import channels

    known = list(story.get("locations") or []) + channels.places(story.get("channel_id") or "")
    wanted = (scene.get("location") or "").strip().lower()
    visual = (scene.get("visual") or "").lower()
    for place in known:
        name = (place.get("name") or "").strip()
        if name and (name.lower() == wanted or (not wanted and name.lower() in visual)):
            return f"{name}, {place.get('description', '')}".strip(", ")
    return ""


def image_payload(story: dict, scene: dict, variation: int = 0, image_urls: list[str] | None = None) -> dict:
    """The request of a scene's picture. ``image_urls`` are the uploaded photos of ``scene_references``."""
    payload = higgsfield.image_request(
        story.get("image_model"), scene_prompt(story, scene), _main_reference(story, scene) or None,
        story.get("aspect") or "9:16", image_urls=image_urls,
    )
    if variation and higgsfield.image_model(story.get("image_model")).seed:
        # A new seed is a new picture. Models without a seed get a new request id instead (see generate_image).
        payload["seed"] = variation
    return payload


def scene_seconds(story: dict, scene: dict) -> float:
    words = max(1, len(scene.get("narration", "").split()))
    return max(2.0, words / llm.WORDS_PER_SECOND)


CLIP_STRETCH = 1.3  # how much a clip may be slowed down in the final video without it showing
_LANGUAGES = {"es": "Spanish", "en": "English", "pt": "Brazilian Portuguese", "fr": "French",
              "it": "Italian", "de": "German", "ja": "Japanese", "ko": "Korean", "zh": "Mandarin Chinese"}


def clip_model(story: dict) -> higgsfield.VideoModel:
    """The video model of a story's clips. One whose characters speak needs a model with sound."""
    chosen = higgsfield.video_model(story.get("video_model"))
    if speaks(story) and not chosen.voices(story.get("language") or ""):
        return higgsfield.video_model(higgsfield.DEFAULT_VIDEO_MODEL)
    return chosen


def scene_speaker(story: dict, scene: dict) -> dict | None:
    """Who says the line of a scene: their tag for the prompt and how their voice sounds.

    The character's own voice comes first (it is the same in every episode),
    then the one the writer gave them for this story.
    """
    wanted = (scene.get("speaker") or "").strip().lower()
    if not wanted:
        return None
    voices, ages = {}, {}
    for character_id in story.get("characters") or []:
        try:
            character = character_library.get(character_id)
        except character_library.CharacterError:
            continue
        name = character.get("name", "").strip().lower()
        ages[name] = _age(character.get("description") or "")
        if (character.get("voice") or "").strip():
            voices[name] = character["voice"].strip()
    for entry in list(story.get("extras") or []) + list(story.get("wardrobe") or []):
        name = str(entry.get("name") or "").strip().lower()
        if name and str(entry.get("voice") or "").strip():
            voices.setdefault(name, str(entry["voice"]).strip())
        if name and entry.get("description"):
            ages.setdefault(name, _age(str(entry["description"])))
    person = next((item for item in scene_people(story, scene) if item["name"].strip().lower() == wanted), None)
    if person is None:
        entry = next((item for item in list(story.get("wardrobe") or []) + list(story.get("extras") or [])
                      if str(item.get("name") or "").strip().lower() == wanted), {})
        # Not in the picture as written (the speaker was changed by hand): still called by tag and age.
        person = {"name": scene["speaker"].strip(),
                  "tag": _aged_tag(str(entry.get("tag") or "").strip() or "the speaker", ages.get(wanted))}
    return {"name": person["name"], "tag": person["tag"], "voice": voices.get(wanted, "")}


def spoken_seconds(scene: dict) -> int:
    """How long the clip of a spoken line must be: the line at a natural pace plus a breath around it."""
    words = max(1, len((scene.get("narration") or "").split()))
    return max(4, math.ceil(words / 2.3 + 1.5))


def spoken_prompt(story: dict, scene: dict) -> str:
    """What the video model is told for a scene whose character speaks: the action and the exact line."""
    action = scene_action(story, scene)
    line = (scene.get("narration") or "").strip().replace('"', "'")
    who = scene_speaker(story, scene)
    code = (story.get("language") or "").split("-")[0].lower()
    tongue = _LANGUAGES.get(code, "the language the line is written in")
    parts = [action.rstrip(". ")]
    if who and line:
        tag = who["tag"][:1].upper() + who["tag"][1:]
        voice = f", in {who['voice']}" if who["voice"] else ""
        delivery = f", {scene['delivery'].strip(' .')}" if (scene.get("delivery") or "").strip() else ""
        parts.append(f'{tag} says in {tongue}{voice}{delivery}: "{line}"')
        parts.append(f"Only {who['tag']} speaks, clearly, with the lips moving with the words; nobody else talks")
    elif line:
        parts.append(f'A voice says in {tongue}: "{line}"')
    parts.append("No narrator, no music, no subtitles or text on screen")
    parts.append("Natural acting and motion; every face stays the same")
    return ". ".join(part for part in parts if part) + "."


def video_payload(story: dict, scene: dict, image_url: str) -> dict:
    """The request of a scene's clip.

    Clips come in a few lengths (5 or 10 seconds) and every second is paid.
    The final video slows a clip down a little to cover its narration (see
    ``fit_clip``), so a scene of 6 seconds asks for a clip of 5, not of 10.
    """
    if speaks(story):
        # The voice is in the clip, so it cannot be slowed down later: it gets the time the line needs.
        return higgsfield.video_request(clip_model(story).key, image_url, spoken_prompt(story, scene),
                                        spoken_seconds(scene), story.get("aspect") or "9:16", sound=True)
    motion = f"{scene_action(story, scene)}. Natural, subtle motion; keep the characters' faces unchanged."
    return higgsfield.video_request(
        story.get("video_model"), image_url, motion, math.ceil(scene_seconds(story, scene) / CLIP_STRETCH),
        story.get("aspect") or "9:16",
    )


def animation_cost(story: dict, client: higgsfield.Client) -> dict:
    """USD for animating the scenes that have no clip yet, each at the length its narration needs."""
    endpoint = clip_model(story).endpoint
    prices: dict[int, float | None] = {}
    clips, seconds, total = 0, 0, 0.0
    for scene in story["scenes"]:
        if scene.get("video"):
            continue
        payload = video_payload(story, scene, "https://example.com/frame.png")
        length = payload["duration"]
        if length not in prices:
            prices[length] = client.estimate(endpoint, payload)
        clips += 1
        seconds += length
        total = None if total is None or prices[length] is None else total + prices[length]
    return {"clips": clips, "seconds": seconds, "total": None if total is None else round(total, 3)}


def estimate(story: dict, client: higgsfield.Client, animate: bool = False) -> dict:
    """USD for drawing (and animating) the scenes that still need it."""
    scenes = story["scenes"]
    pending_images = [s for s in scenes if not (s.get("image") or s.get("video"))]
    pending_videos = [s for s in scenes if animate and not s.get("video")]
    image_endpoint = higgsfield.image_model(story.get("image_model")).endpoint
    image_price = client.estimate(image_endpoint, image_payload(story, scenes[0])) if pending_images else 0.0
    video_price = None
    if pending_videos:
        sample = video_payload(story, pending_videos[0], "https://example.com/frame.png")
        video_price = client.estimate(higgsfield.video_model(story.get("video_model")).endpoint, sample)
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


def spoken_clip_request(video_model: str, aspect: str = "9:16") -> tuple[str, dict]:
    """The endpoint and request of a typical spoken clip, to ask its price before a story exists."""
    model = clip_model({"speech": "characters", "video_model": video_model})
    return model.endpoint, higgsfield.video_request(model.key, "https://example.com/frame.png", "a line",
                                                    SECONDS_PER_SHOT, aspect, sound=True)


def estimate_new(seconds: int, client: higgsfield.Client, aspect: str = "9:16",
                 animated: bool = False, image_model: str = "", video_model: str = "") -> float | None:
    """USD for a whole new episode of this length, before it is written."""
    scenes = scene_count_for(seconds)
    image = client.estimate(
        higgsfield.image_model(image_model).endpoint, higgsfield.image_request(image_model, "scene", None, aspect)
    )
    if image is None:
        return None
    total = image * scenes
    if animated:
        clip = client.estimate(
            higgsfield.video_model(video_model).endpoint,
            higgsfield.video_request(video_model, "https://example.com/frame.png", "motion",
                                     math.ceil(SECONDS_PER_SCENE + 0.5), aspect),
        )
        if clip is None:
            return None
        total += clip * scenes
    return round(total, 3)


def _story_cast(story: dict) -> list[dict]:
    cast = []
    for character_id in story.get("characters") or []:
        try:
            cast.append(character_library.get(character_id))
        except character_library.CharacterError:
            continue
    return cast


def _story_knowledge(story: dict) -> str:
    """What the channel knows, for a story that already exists (its own episode left out)."""
    from app.services import channels

    return channels.context(story.get("channel_id") or "", story.get("premise") or story.get("title") or "",
                            skip_ref=story["id"])


def visuals_prompt(story: dict, cast: list[dict], knowledge: str = "") -> str:
    """Ask the writer for new image prompts for a story whose narration stays as it is."""
    rules = build_prompt(story.get("premise") or story.get("title") or "", cast, int(story.get("seconds") or 30),
                         story.get("language") or "", story.get("style") or "")
    rules = rules[rules.index("## Image prompts"):rules.index("## Premise")].strip()
    scenes = "\n".join(f"{number}. {scene['narration']}" for number, scene in enumerate(story["scenes"], start=1))
    material = f"""
## Channel material (the world of this story: respect it in every picture)
{knowledge.strip()}
""" if knowledge.strip() else ""
    return f"""
# Role: Storyboard artist for short vertical videos

## Goal
This story is already written. Keep every narration exactly as it is and write, for each scene, ONE new prompt for an AI image model that shows what that narration tells. Return exactly {len(story["scenes"])} scenes, in the same order.

{rules}

## Story: {story.get("title") or ""}
{scenes}
{material}
## Output format
{{"wardrobe": [{{"name": "Name", "tag": "the boy", "outfit": "..."}}], "extras": [{{"name": "Lola", "tag": "the girl", "description": "..."}}], "locations": [{{"name": "Kitchen", "description": "..."}}], "scenes": [{{"visual": "Medium shot of {{Name}} ...", "people": 1, "location": "Kitchen", "characters": ["Name"]}}]}}
""".strip()


def _same_scenes(story_id: str, asked: list[str]) -> dict:
    """The story as it is now. Writing takes a while: what was edited or drawn meanwhile is kept."""
    story = get(story_id)
    if [scene["id"] for scene in story["scenes"]] != asked:
        raise StoryError("the story changed while it was being rewritten")
    return story


def rewrite_visuals(story_id: str, app_config=None, progress=None) -> dict:
    """Write the image prompts of a story again with the writing model. The narration is kept.

    For stories written before the image prompts were self-contained, or by a
    weaker model. The channel's bible, places and documents go into the prompt
    like when a story is written. Pictures already drawn stay until each scene
    is redrawn.
    """
    progress = progress or (lambda value, stage="": None)
    story = get(story_id)
    cast = _story_cast(story)
    progress(0.1, "reading")
    prompt = visuals_prompt(story, cast, _story_knowledge(story))
    progress(0.25, "writing")
    data = _ask_writer(prompt, app_config, scenes=len(story["scenes"]))
    progress(0.9, "saving")
    story = _same_scenes(story_id, [scene["id"] for scene in story["scenes"]])
    for scene, raw in zip(story["scenes"], data["scenes"]):
        if not isinstance(raw, dict) or not str(raw.get("visual") or "").strip():
            continue
        scene["visual"] = str(raw["visual"]).strip()
        scene["people"] = _people(raw.get("people"))
        scene["location"] = _text(raw, "location", 80) or scene.get("location") or ""
        scene["characters"] = _scene_cast_ids(raw, cast)
    for field, items in _details(data).items():
        if items:
            story[field] = items
    story["rewritten_at"] = time.time()
    return save(story)


def rewrite_story(story_id: str, app_config=None, progress=None, speech: str | None = None) -> dict:
    """Write the whole story again, narration and pictures, from the same idea.

    ``speech`` changes who tells it ("narrator" or "characters"); left out,
    the story keeps the way it is told.

    The story keeps its place: same id, channel, characters, length and
    models. Its scenes are new, so the pictures drawn for the old ones are
    left behind (the storyboard says so before starting).
    """
    progress = progress or (lambda value, stage="": None)
    story = get(story_id)
    cast = _story_cast(story)
    premise = (story.get("premise") or story.get("title") or "").strip()
    if not premise:
        raise StoryError("this story has no idea to write from")
    progress(0.1, "reading")
    draft = "\n".join(f"{number}. {scene['narration']}" for number, scene in enumerate(story["scenes"], start=1))
    speech = speech if speech in SPEECH else (story.get("speech") if story.get("speech") in SPEECH else SPEECH[0])
    prompt = build_prompt(premise, cast, int(story.get("seconds") or 45), story.get("language") or "",
                          story.get("style") or "", _story_knowledge(story), speech) + f"""

## First draft of this story (it is weak: write it again, better)
Keep what the story is about. Fix what fails: a stronger hook, a clear problem and twist, an ending that lands, concrete actions a camera can see, and the channel's voice and rules. Do not copy its sentences.
{draft}"""
    progress(0.25, "writing")
    data = _ask_writer(prompt, app_config)
    scenes = _new_scenes(data, cast)
    progress(0.9, "saving")
    story = _same_scenes(story_id, [scene["id"] for scene in story["scenes"]])
    story.update(_details(data))
    story.update(
        title=str(data.get("title") or story.get("title") or premise[:60]),
        hook_title=str(data.get("hook_title") or ""),
        summary=str(data.get("summary") or "").strip()[:800],
        scenes=scenes,
        speech=speech,
        task_id="",  # the finished video, if there was one, told the old story
        rewritten_at=time.time(),
    )
    save(story)
    _remember(story, cast)
    return story


ASPECTS = ("9:16", "16:9", "1:1")  # the shapes the final video can be rendered in


def update_settings(story_id: str, **fields) -> dict:
    """Change how a story is drawn: shape, models and style. Scenes already drawn stay as they are."""
    story = get(story_id)
    if fields.get("aspect") in ASPECTS:
        story["aspect"] = fields["aspect"]
    if fields.get("image_model") in higgsfield.IMAGE_MODELS:
        story["image_model"] = fields["image_model"]
    if fields.get("video_model") in higgsfield.VIDEO_MODELS:
        story["video_model"] = fields["video_model"]
    if isinstance(fields.get("style"), str):
        story["style"] = fields["style"].strip()[:300]
    if "animated" in fields:
        story["animated"] = bool(fields["animated"])
    if fields.get("transition") in TRANSITIONS:
        story["transition"] = fields["transition"]
    if isinstance(fields.get("characters"), list):
        story["characters"] = [item for item in fields["characters"] if isinstance(item, str)]
    return save(story)


def _scene(story: dict, scene_id: str) -> dict:
    for scene in story["scenes"]:
        if scene["id"] == scene_id:
            return scene
    raise StoryError("scene not found")


SCENE_WORKERS = 4  # scenes drawn or animated at the same time
_scene_lock = threading.RLock()
_spenders: dict[str, Callable[[str, dict], None]] = {}


class SpendingRefused(StoryError):
    """A spending guard said no to the next paid request. Nothing is wrong with the scene itself."""


def _finish_scene(story_id: str, scene_id: str, **fields) -> dict:
    """Write the result of one scene into the story as it is now.

    Drawing and animating take minutes, and several scenes run at once: each
    one reads the story again and changes only its own scene, so no scene
    saves an old copy over what another one just finished.
    """
    with _scene_lock:
        story = get(story_id)
        _scene(story, scene_id).update(fields)
        return save(story)


def _spend(story_id: str, endpoint: str, payload: dict) -> None:
    """Ask the story's spending guard, if it has one, before a paid request (it raises to refuse)."""
    guard = _spenders.get(story_id)
    if guard:
        guard(endpoint, payload)


def generate_image(story_id: str, scene_id: str, client: higgsfield.Client | None = None,
                   regenerate: bool = False) -> dict:
    story = get(story_id)
    scene = _scene(story, scene_id)
    client = client or higgsfield.Client()
    variation = random.randint(1, 1_000_000) if regenerate else 0
    model = higgsfield.image_model(story.get("image_model"))
    # A model that draws from photos gets the real pictures of who is in the scene: no training involved.
    image_urls = [url for item in scene_references(story, scene)
                  for url in character_library.reference_urls(item["id"], client, len(item["photos"]))]
    endpoint = model.endpoint_for(bool(image_urls))
    # "Draw again" is a new paid request on purpose: the nonce keeps it from being answered from the first one.
    payload = image_payload(story, scene, variation, image_urls)
    _spend(story_id, endpoint, payload)
    request = client.submit(endpoint, payload, nonce=str(variation or ""))
    result = client.wait(request)
    target = os.path.join(_folder(story_id), "scenes", f"{scene_id}-{int(time.time())}.png")
    return _finish_scene(
        story_id, scene_id, image=higgsfield.download(higgsfield.first_image_url(result), target),
        image_model=model.key,  # what drew it, for the storyboard
        video="",  # the old animation belongs to the old image
        media_source={},
        error="")


def animate(story_id: str, scene_id: str, client: higgsfield.Client | None = None) -> dict:
    story = get(story_id)
    scene = _scene(story, scene_id)
    if not scene.get("image"):
        raise StoryError("draw the scene before animating it")
    client = client or higgsfield.Client()
    image_url = client.upload(scene["image"])
    endpoint = clip_model(story).endpoint
    payload = video_payload(story, scene, image_url)
    _spend(story_id, endpoint, payload)
    request = client.submit(endpoint, payload)
    result = client.wait(request, timeout=1800)
    target = os.path.join(_folder(story_id), "scenes", f"{scene_id}-{int(time.time())}.mp4")
    return _finish_scene(story_id, scene_id, video=higgsfield.download(higgsfield.video_url(result), target), error="")


def update_scene(story_id: str, scene_id: str, **fields) -> dict:
    with _scene_lock:
        return _update_scene(story_id, scene_id, **fields)


def use_scene_media(story_id: str, scene_id: str, path: str, source: dict) -> dict:
    """Use media already validated by the upload library for the current scene."""
    if not os.path.isfile(path):
        raise StoryError("the selected media file could not be found")
    extension = os.path.splitext(path)[1].lower()
    if extension in material_upload.SUPPORTED_IMAGE_EXTENSIONS:
        return _finish_scene(story_id, scene_id, image=path, image_model="", video="", media_source=source, error="")
    if extension in material_upload.SUPPORTED_VIDEO_EXTENSIONS and not speaks(get(story_id)):
        return _finish_scene(story_id, scene_id, video=path, media_source=source, error="")
    raise StoryError("this scene requires an image as the input for its character's dialogue")


def _update_scene(story_id: str, scene_id: str, **fields) -> dict:
    story = get(story_id)
    scene = _scene(story, scene_id)
    for key in ("narration", "visual"):
        if key in fields and fields[key] is not None:
            text = str(fields[key]).strip()
            if key == "visual" and text != scene.get("visual"):
                scene["people"] = None  # the count was the writer's, for the old picture
            scene[key] = text
    if "characters" in fields and isinstance(fields["characters"], list):
        scene["characters"] = list(fields["characters"])
    for key, limit in (("speaker", 80), ("delivery", 120)):
        if isinstance(fields.get(key), str):
            scene[key] = fields[key].strip()[:limit]
    return save(story)


# --- the whole episode in one go ------------------------------------------------------------


def _draw_with_retry(story_id: str, scene_id: str, client: higgsfield.Client | None, retries: int) -> None:
    """Draw a scene; a failed attempt is tried again with a new seed."""
    for attempt in range(retries + 1):
        try:
            generate_image(story_id, scene_id, client, regenerate=attempt > 0)
            return
        except higgsfield.HiggsfieldError as exc:
            # Unsafe content and money problems do not go away by trying again.
            if attempt >= retries or exc.status in (401, 402, 403) or "unsafe" in str(exc).lower():
                raise
            logger.warning(f"scene {scene_id} failed, trying again: {exc}")
            time.sleep(2)


def prepare(story_id: str, animated: bool = False,
            progress: Callable[[float, str], None] | None = None,
            client: higgsfield.Client | None = None, retries: int = 1,
            on_scene: Callable[[str], None] | None = None, workers: int = 1,
            spend: Callable[[str, dict], None] | None = None) -> dict:
    """Draw every scene that has no picture and, if asked, animate every scene that has no clip.

    Scenes already done are kept, so running it again after a failure only
    pays for what is missing. ``on_scene`` gets the scene being worked on
    (again when its animation starts) and "" when none is. With ``workers``
    above 1 that many scenes are made at the same time; a scene that fails
    does not stop the ones already running, and the first failure is raised
    at the end. ``spend`` is asked before every paid request and refuses by
    raising (the production queue uses it to keep to its budget).
    """
    report = progress or (lambda _value, _message="": None)
    tell = on_scene or (lambda _scene_id: None)
    scenes = get(story_id)["scenes"]
    todo = []
    for index, scene in enumerate(scenes):
        current = _scene(get(story_id), scene["id"])
        draw = not (current.get("image") or current.get("video"))
        clip = animated and not current.get("video")
        if draw or clip:
            todo.append((index, scene["id"], draw, clip))
    done = [0]
    refused: list[SpendingRefused] = []
    count = threading.Lock()

    def make(job) -> StoryError | None:
        index, scene_id, draw, clip = job
        if refused:
            return None  # the guard already said no: asking again for every scene left would change nothing
        report((index if workers <= 1 else done[0]) / len(scenes), f"{index + 1}/{len(scenes)}")
        tell(scene_id)
        try:
            if draw:
                _draw_with_retry(story_id, scene_id, client, retries)
            if clip:
                if draw:
                    tell(scene_id)  # the picture is there: the storyboard shows it is being animated now
                animate(story_id, scene_id, client)
        except SpendingRefused as exc:
            refused.append(exc)  # not an error of this scene: it stays as it was, to be made later
            return None
        except (higgsfield.HiggsfieldError, StoryError) as exc:
            _finish_scene(story_id, scene_id, error=str(exc))
            return StoryError(f"scene {index + 1}: {exc}")
        finally:
            with count:
                done[0] += 1
        return None

    if spend:
        _spenders[story_id] = spend
    try:
        if workers <= 1:
            for job in todo:
                failure = make(job)
                if failure:
                    raise failure
        elif todo:
            with ThreadPoolExecutor(max_workers=min(workers, len(todo))) as pool:
                failures = [failure for failure in pool.map(make, todo) if failure]
            if failures:
                raise failures[0]
        if refused:
            raise refused[0]
    finally:
        _spenders.pop(story_id, None)
        tell("")  # no scene is being worked on any more
    return get(story_id)


def outdated_scenes(story: dict) -> list[dict]:
    """The drawn scenes whose picture was made with another image model than the story has now.

    Changing the model in the settings does not redraw anything by itself.
    These are the scenes that still show the old model's work.
    """
    now = higgsfield.image_model(story.get("image_model")).key
    return [scene for scene in story["scenes"]
            if scene.get("image") and scene.get("image_model") and scene["image_model"] != now]


def redraw(story_id: str, progress: Callable[[float, str], None] | None = None,
           client: higgsfield.Client | None = None,
           on_scene: Callable[[str], None] | None = None, only: list[str] | None = None) -> dict:
    """Draw scenes again: new pictures after the character, the style or the model changed.

    All of them, or just the ones in ``only`` (scene ids). Each new picture
    replaces the old one, and the clip made from the old picture goes with it
    (the storyboard says so before starting).
    """
    report = progress or (lambda _value, _message="": None)
    tell = on_scene or (lambda _scene_id: None)
    scenes = [scene for scene in get(story_id)["scenes"] if only is None or scene["id"] in only]
    try:
        for index, scene in enumerate(scenes):
            report(index / len(scenes), f"{index + 1}/{len(scenes)}")
            tell(scene["id"])
            try:
                generate_image(story_id, scene["id"], client, regenerate=True)
            except (higgsfield.HiggsfieldError, StoryError) as exc:
                failed = get(story_id)
                _scene(failed, scene["id"])["error"] = str(exc)
                save(failed)
                number = next(i for i, item in enumerate(failed["scenes"], start=1) if item["id"] == scene["id"])
                raise StoryError(f"scene {number}: {exc}") from exc
    finally:
        tell("")
    return get(story_id)


def complete(story_id: str, base_params: VideoParams, animated: bool = False,
             progress: Callable[[float, str], None] | None = None,
             client: higgsfield.Client | None = None, retries: int = 1,
             on_scene: Callable[[str], None] | None = None, workers: int = 1,
             spend: Callable[[str, dict], None] | None = None) -> str:
    """Draw (and animate) what a story still needs, then make its video. Returns the task id."""
    report = progress or (lambda _value, _message="": None)
    animated = bool(animated) or speaks(get(story_id))  # characters only talk inside an animated clip
    prepare(story_id, animated, lambda value, message="": report(0.65 * value, message), client, retries, on_scene,
            workers=workers, spend=spend)
    return render(story_id, base_params, lambda value, message="": report(0.65 + 0.35 * value, message))


def produce(premise: str, character_ids: list[str], seconds: int, language: str, style: str,
            base_params: VideoParams, channel_id: str = "", animated: bool = False,
            progress: Callable[[float, str], None] | None = None,
            client: higgsfield.Client | None = None,
            on_written: Callable[[str], None] | None = None,
            image_model: str = "", video_model: str = "", aspect: str = "9:16",
            on_scene: Callable[[str], None] | None = None, speech: str = "narrator",
            workers: int = 1, shots: int | None = None) -> dict:
    """The one-click episode: write the story, draw every scene, make the video.

    ``on_written`` gets the story id as soon as the story exists, so the
    storyboard can be shown (and the work resumed) if a later step fails.
    """
    report = progress or (lambda _value, _message="": None)
    report(0.02, "writing")
    story = write(premise, character_ids, seconds, language, style, aspect=aspect, channel_id=channel_id,
                  image_model=image_model, video_model=video_model, speech=speech, shots=shots)
    animated = bool(animated) or speaks(story)  # characters only talk inside an animated clip
    story["animated"] = bool(animated)
    save(story)
    if on_written:
        on_written(story["id"])
    task_id = complete(story["id"], base_params, animated,
                       lambda value, message="": report(0.1 + 0.9 * value, message), client, on_scene=on_scene,
                       workers=workers)
    return {"story_id": story["id"], "task_id": task_id}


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


TRANSITIONS = ("Crossfade", "", "FadeIn", "SlideIn", "ZoomIn", "Shuffle")  # "" is a plain cut


def transition_of(story: dict) -> str:
    """The transition between the scenes of a story (a soft blend unless another was chosen)."""
    chosen = story.get("transition")
    return chosen if chosen in TRANSITIONS else TRANSITIONS[0]


def fit_clip(source: str, length: float, target: str) -> str:
    """A scene clip that lasts ``length`` seconds, so the next scene starts with its narration.

    An AI clip is 5 or 10 seconds; the narration of its scene may be longer.
    Cut short, every later scene would start early. The clip is slowed down
    (up to 1.5 times) and its last frame held for what is still missing.
    Clips that are long enough are returned as they are.
    """
    clip = None
    try:
        clip = video._open_video_clip_quietly(source)
        duration = float(clip.duration)
        rate = max(12, min(60, round(float(getattr(clip, "fps", 0) or 30))))
    except Exception as exc:
        logger.warning(f"could not read the scene clip {source}: {exc}")
        return source
    finally:
        video.close_clip(clip)
    if duration <= 0 or duration + 0.05 >= length:
        return source
    slow = min(length / duration, 1.5)
    hold = max(0.0, length - duration * slow) + 0.1
    command = [
        utils.get_ffmpeg_binary(), "-y", "-loglevel", "error", "-i", source, "-an",
        # A steady frame rate before holding the last frame: without it the hold adds nothing.
        "-vf", f"setpts={slow:.4f}*PTS,fps={rate},tpad=stop_mode=clone:stop_duration={hold:.3f}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", target,
    ]
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=300)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning(f"could not stretch the scene clip {source}: {exc}")
        return source
    return target


_XFADE = {"Crossfade": ("fade",), "FadeIn": ("fadeblack",), "SlideIn": ("slideleft",), "ZoomIn": ("zoomin",),
          "Shuffle": ("fade", "slideleft", "zoomin", "fadeblack", "wipeleft", "circleopen")}
_JOIN_SECONDS = 0.4


def clip_info(path: str) -> tuple[float, bool]:
    """How long a clip is and whether it has a sound track."""
    try:
        text = subprocess.run([utils.get_ffmpeg_binary(), "-hide_banner", "-i", path], capture_output=True,
                              text=True, errors="ignore", timeout=60).stderr
    except (OSError, subprocess.SubprocessError) as exc:
        raise StoryError(f"could not read the clip {os.path.basename(path)}: {exc}") from exc
    found = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", text)
    if not found:
        raise StoryError(f"could not read the clip {os.path.basename(path)}")
    seconds = int(found.group(1)) * 3600 + int(found.group(2)) * 60 + float(found.group(3))
    return seconds, bool(re.search(r"Stream #\S+.*Audio:", text))


def join_clips(sources: list[str], target: str, size: tuple[int, int], transition: str = "") -> list[tuple[float, float]]:
    """Join clips into one video, each with its own sound. Returns when each one is on screen.

    Every clip is fitted to the frame and to one frame rate first, a clip
    without sound gets silence, and each sound track is made exactly as long
    as its picture: otherwise the voices drift away from the lips after the
    first join. ``transition`` is a name of ``TRANSITIONS`` ("" is a plain cut).
    """
    if not sources:
        raise StoryError("there are no clips to join")
    infos = [clip_info(path) for path in sources]
    width, height = size
    names = _XFADE.get(transition, ()) if len(sources) > 1 else ()
    overlap = min(_JOIN_SECONDS, min(seconds for seconds, _ in infos) / 3) if names else 0.0
    command = [utils.get_ffmpeg_binary(), "-y", "-loglevel", "error"]
    graph = []
    for index, (path, (seconds, sound)) in enumerate(zip(sources, infos)):
        command += ["-i", path]
        graph.append(f"[{index}:v]scale={width}:{height}:force_original_aspect_ratio=increase,"
                     f"crop={width}:{height},setsar=1,fps=30,format=yuv420p,settb=AVTB[v{index}]")
        fitted = f"aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,apad,atrim=0:{seconds:.3f},asetpts=N/SR/TB"
        graph.append(f"[{index}:a]{fitted}[a{index}]" if sound
                     else f"anullsrc=r=44100:cl=stereo,atrim=0:{seconds:.3f}[a{index}]")
    spans = []
    if names:
        picture, sound, elapsed = "v0", "a0", infos[0][0]
        starts = [0.0]
        for index in range(1, len(sources)):
            offset = max(0.0, elapsed - overlap)
            name = names[(index - 1) % len(names)]
            graph.append(f"[{picture}][v{index}]xfade=transition={name}:duration={overlap:.3f}:offset={offset:.3f}[x{index}]")
            graph.append(f"[{sound}][a{index}]acrossfade=d={overlap:.3f}:c1=tri:c2=tri[y{index}]")
            picture, sound = f"x{index}", f"y{index}"
            starts.append(offset + overlap / 2)
            elapsed = offset + infos[index][0]
        ends = starts[1:] + [elapsed]
        spans = [(round(start, 3), round(end, 3)) for start, end in zip(starts, ends)]
    else:
        graph.append("".join(f"[v{index}][a{index}]" for index in range(len(sources)))
                     + f"concat=n={len(sources)}:v=1:a=1[vout][aout]")
        picture, sound, elapsed = "vout", "aout", 0.0
        for seconds, _ in infos:
            spans.append((round(elapsed, 3), round(elapsed + seconds, 3)))
            elapsed += seconds
    command += ["-filter_complex", ";".join(graph), "-map", f"[{picture}]", "-map", f"[{sound}]",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", target]
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=1800)
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or b"").decode("utf-8", "ignore").strip().splitlines()[-1:] or [str(exc)]
        raise StoryError(f"the clips could not be joined: {detail[0]}") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise StoryError(f"the clips could not be joined: {exc}") from exc
    return spans


def _srt_time(seconds: float) -> str:
    millis = max(0, int(round(seconds * 1000)))
    return f"{millis // 3600000:02d}:{millis // 60000 % 60:02d}:{millis // 1000 % 60:02d},{millis % 1000:03d}"


def spoken_subtitles(story: dict, spans: list[tuple[float, float]]) -> str:
    """The lines of a spoken story as subtitles, each while its shot is on screen."""
    blocks = []
    for scene, (start, end) in zip(story["scenes"], spans):
        line = (scene.get("narration") or "").strip()
        if line and end - start > 0.4:
            blocks.append(f"{len(blocks) + 1}\n{_srt_time(start + 0.1)} --> {_srt_time(end - 0.15)}\n{line}\n")
    return "\n".join(blocks)


def render_spoken(story_id: str, base_params: VideoParams,
                  progress: Callable[[float, str], None] | None = None) -> str:
    """Make the video of a story whose characters speak: their clips joined, each with its own voice.

    No narration is generated. The voices are the ones the video model made
    inside each clip, so every scene must be animated first. Subtitles, the
    opening title and the music are added by the same last step as any video.
    """
    report = progress or (lambda _value, _message: None)
    story = get(story_id)
    silent = [index + 1 for index, scene in enumerate(story["scenes"])
              if not (scene.get("video") and os.path.isfile(scene["video"]))]
    if silent:
        raise StoryError(f"animate these scenes first, the characters speak inside their clips: {silent}")
    params = base_params.model_copy(deep=True)
    script = "\n".join(scene["narration"] for scene in story["scenes"])
    params.video_subject = story["title"]
    params.video_script = script
    params.video_aspect = VideoAspect(story.get("aspect") or "9:16")
    params.video_source = "local"
    params.video_transition_mode = VideoTransitionMode(transition_of(story) or None)
    params.hook_title = story.get("hook_title") or params.hook_title
    task_id = f"story-{story_id}-{int(time.time())}"
    folder = utils.task_dir(task_id)

    report(0.1, "clips")
    combined = os.path.join(folder, "combined-1.mp4")
    sources = [scene["video"] for scene in story["scenes"]]
    spans = join_clips(sources, combined, params.video_aspect.to_resolution(), transition_of(story))
    report(0.55, "voices")
    audio_file = os.path.join(folder, "audio.mp3")
    try:
        subprocess.run([utils.get_ffmpeg_binary(), "-y", "-loglevel", "error", "-i", combined, "-vn",
                        "-c:a", "libmp3lame", "-q:a", "2", audio_file], check=True, capture_output=True, timeout=600)
    except (OSError, subprocess.SubprocessError) as exc:
        raise StoryError(f"the voices could not be taken from the clips: {exc}") from exc
    subtitle_path = ""
    if params.subtitle_enabled:
        report(0.6, "subtitles")
        subtitle_path = os.path.join(folder, "subtitle.srt")
        with open(subtitle_path, "w", encoding="utf-8") as handle:
            handle.write(spoken_subtitles(story, spans))
    video.save_timeline(os.path.join(folder, "timeline-1.json"), [
        {"source": source, "start": 0.0, "end": round(end - start, 3), "duration": round(end - start, 3)}
        for source, (start, end) in zip(sources, spans)])
    media_sources = [
        {**scene["media_source"], "local_file": os.path.basename(scene["video"])}
        for scene in story["scenes"] if scene.get("media_source")
    ]
    with open(os.path.join(folder, "script.json"), "w", encoding="utf-8") as handle:
        json.dump({"script": script, "hook_title": params.hook_title, "params": params.model_dump(mode="json"),
                   "downloaded_materials": sources, "material_sources": media_sources,
                   "story_id": story_id, "speech": "characters"},
                  handle, ensure_ascii=False, indent=1)

    report(0.7, "final")
    video.generate_video(video_path=combined, audio_path=audio_file, subtitle_path=subtitle_path,
                         output_file=os.path.join(folder, "final-1.mp4"), params=params)
    story = get(story_id)
    story["task_id"] = task_id
    save(story)
    report(1.0, "done")
    logger.success(f"spoken story rendered: {story_id} -> {task_id}")
    return task_id


def render(story_id: str, base_params: VideoParams,
           progress: Callable[[float, str], None] | None = None) -> str:
    """Make the video of a story. Returns the task id (it opens in the editor)."""
    from app.services import task as tm
    from app.utils.subtitle_reader import moviepy_subtitles

    report = progress or (lambda _value, _message: None)
    story = get(story_id)
    if speaks(story):
        return render_spoken(story_id, base_params, progress)
    missing = [index + 1 for index, scene in enumerate(story["scenes"]) if not (scene.get("video") or scene.get("image"))]
    if missing:
        raise StoryError(f"scenes without an image: {missing}")

    script = "\n".join(scene["narration"] for scene in story["scenes"])
    params = base_params.model_copy(deep=True)
    params.video_subject = story["title"]
    params.video_script = script
    params.video_aspect = VideoAspect(story.get("aspect") or "9:16")
    params.video_source = "local"
    params.video_transition_mode = VideoTransitionMode(transition_of(story) or None)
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
    media_sources = []
    lengths = clip_lengths(spans, _overlap(params), float(audio_duration))
    for index, (scene, length) in enumerate(zip(story["scenes"], lengths)):
        source = scene.get("video")
        if source and os.path.isfile(source):
            source = fit_clip(source, length, os.path.join(folder, f"scene-{index + 1:02d}.mp4"))
        else:
            source = video.render_image_zoom_video(scene["image"], max(1, math.ceil(length + 0.5)))
        timeline.append({"source": source, "start": 0.0, "end": round(length, 3)})
        if scene.get("media_source"):
            media_sources.append({**scene["media_source"], "local_file": os.path.basename(source)})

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
                "material_sources": media_sources,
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
