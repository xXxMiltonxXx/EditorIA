"""Character library: recurring characters for stories and channels.

Each character lives in ``storage/characters/<id>/`` with ``character.json`` and
its reference photos. Training on Higgsfield turns the photos into a Soul ID
(``reference_id``) that keeps the same face and look in every scene.

Invented characters without photos can be designed first: Higgsfield draws a
few options from the description, the user keeps the good ones, and those
become the training photos.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
import uuid

from loguru import logger

from app.services import higgsfield
from app.utils import utils

STATUS_DRAFT = "draft"
STATUS_TRAINING = "training"
STATUS_READY = "ready"
STATUS_FAILED = "failed"
_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_PHOTO_TYPES = (".jpg", ".jpeg", ".png", ".webp")


class CharacterError(ValueError):
    pass


def _root() -> str:
    return utils.storage_dir("characters", create=True)


def _ensure(path: str) -> str:
    os.makedirs(path, exist_ok=True)
    return path


def _folder(character_id: str) -> str:
    if not isinstance(character_id, str) or not _ID.fullmatch(character_id):
        raise CharacterError("invalid character id")
    return os.path.join(_root(), character_id)


def _slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "character"
    return f"{slug}-{uuid.uuid4().hex[:6]}"


def _save(character: dict) -> dict:
    folder = _ensure(_folder(character["id"]))
    character["updated_at"] = time.time()
    temporary = os.path.join(folder, "character.json.tmp")
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(character, handle, ensure_ascii=False, indent=1)
    os.replace(temporary, os.path.join(folder, "character.json"))
    return character


def get(character_id: str) -> dict:
    path = os.path.join(_folder(character_id), "character.json")
    if not os.path.isfile(path):
        raise CharacterError("character not found")
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def list_characters() -> list[dict]:
    root = _root()
    characters = []
    for name in sorted(os.listdir(root)):
        if _ID.fullmatch(name) and os.path.isfile(os.path.join(root, name, "character.json")):
            try:
                characters.append(get(name))
            except (OSError, ValueError, CharacterError) as exc:
                logger.warning(f"skipping unreadable character {name}: {exc}")
    return sorted(characters, key=lambda item: item.get("created_at", 0))


def photo_paths(character: dict) -> list[str]:
    folder = os.path.join(_folder(character["id"]), "photos")
    return [
        os.path.join(folder, name)
        for name in character.get("photos", [])
        if os.path.isfile(os.path.join(folder, name))
    ]


def create(name: str, description: str, style: str = "") -> dict:
    name = (name or "").strip()
    if not name:
        raise CharacterError("the character needs a name")
    character = {
        "id": _slug(name),
        "name": name[:100],
        "description": (description or "").strip()[:1500],
        "style": (style or "").strip()[:300],
        "photos": [],
        "reference_id": "",
        "status": STATUS_DRAFT,
        "error": "",
        "created_at": time.time(),
    }
    return _save(character)


def update(character_id: str, **fields) -> dict:
    character = get(character_id)
    for key in ("name", "description", "style"):
        if key in fields and fields[key] is not None:
            character[key] = str(fields[key]).strip()
    return _save(character)


def add_photo(character_id: str, filename: str, data: bytes) -> dict:
    extension = os.path.splitext(filename or "")[1].lower()
    if extension not in _PHOTO_TYPES:
        raise CharacterError("photos must be JPG, PNG or WEBP")
    character = get(character_id)
    folder = _ensure(os.path.join(_folder(character_id), "photos"))
    name = f"{uuid.uuid4().hex[:10]}{'.jpg' if extension == '.jpeg' else extension}"
    with open(os.path.join(folder, name), "wb") as handle:
        handle.write(data)
    character["photos"].append(name)
    return _save(character)


def remove_photo(character_id: str, photo: str) -> dict:
    character = get(character_id)
    if photo in character["photos"]:
        character["photos"].remove(photo)
        path = os.path.join(_folder(character_id), "photos", photo)
        if os.path.isfile(path):
            os.remove(path)
    return _save(character)


def delete(character_id: str) -> None:
    """Delete locally. Higgsfield documents no delete endpoint for Soul IDs."""
    shutil.rmtree(_folder(character_id), ignore_errors=True)


def prompt_for(character: dict) -> str:
    """How scene prompts describe this character."""
    parts = [character.get("name", ""), character.get("description", "")]
    return ", ".join(part for part in parts if part)


# --- Higgsfield -----------------------------------------------------------------------


def design_payload(character: dict, aspect_ratio: str = "3:4") -> dict:
    """Request for 4 design options drawn from the description (no reference yet)."""
    prompt = (
        f"Character design reference, full body and clear face, neutral background. "
        f"{prompt_for(character)}. {character.get('style', '')}"
    ).strip()
    payload = higgsfield.Client.soul_image_payload(prompt, None, aspect_ratio)
    payload["batch_size"] = 4
    return payload


def design(character_id: str, client: higgsfield.Client | None = None) -> list[str]:
    """Generate 4 design options and save them as candidate photos (paid)."""
    character = get(character_id)
    client = client or higgsfield.Client()
    request = client.submit(higgsfield.SOUL_ENDPOINT, design_payload(character))
    result = client.wait(request)
    folder = _ensure(os.path.join(_folder(character_id), "designs"))
    saved = []
    for index, image in enumerate(result.get("images") or []):
        if isinstance(image, dict) and image.get("url"):
            target = os.path.join(folder, f"{int(time.time())}-{index}.png")
            saved.append(higgsfield.download(image["url"], target))
    if not saved:
        raise higgsfield.HiggsfieldError("Higgsfield finished without design images.")
    return saved


def keep_design(character_id: str, design_path: str) -> dict:
    with open(design_path, "rb") as handle:
        return add_photo(character_id, os.path.basename(design_path), handle.read())


def train(character_id: str, client: higgsfield.Client | None = None) -> dict:
    """Upload the photos and start Soul ID training on Higgsfield."""
    character = get(character_id)
    photos = photo_paths(character)
    if not photos:
        raise CharacterError("add at least one photo before training")
    client = client or higgsfield.Client()
    urls = [client.upload(path) for path in photos]
    reference = client.create_character(character["name"], urls)
    character["reference_id"] = str(reference.get("id") or "")
    character["status"] = _status(reference.get("status"))
    character["error"] = str(reference.get("fail_reason") or "")
    character["thumbnail_url"] = str(reference.get("thumbnail_url") or "")
    if not character["reference_id"]:
        character["status"] = STATUS_FAILED
        character["error"] = "Higgsfield did not return a character id."
    return _save(character)


def refresh(character_id: str, client: higgsfield.Client | None = None) -> dict:
    """Ask Higgsfield how the training is going."""
    character = get(character_id)
    if character.get("status") != STATUS_TRAINING or not character.get("reference_id"):
        return character
    client = client or higgsfield.Client()
    reference = client.character(character["reference_id"])
    character["status"] = _status(reference.get("status"))
    character["error"] = str(reference.get("fail_reason") or "")
    character["thumbnail_url"] = str(reference.get("thumbnail_url") or character.get("thumbnail_url", ""))
    return _save(character)


def _status(remote: object) -> str:
    value = str(remote or "").lower()
    if value == "completed":
        return STATUS_READY
    if value == "failed":
        return STATUS_FAILED
    return STATUS_TRAINING
