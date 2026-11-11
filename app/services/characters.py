"""Character library: recurring characters for stories and channels.

Each character lives in ``storage/characters/<id>/`` with ``character.json`` and
its reference photos. Training on Higgsfield turns the photos into a Soul ID
(``reference_id``) that keeps the same face and look in every scene.

Invented characters without photos can be designed first: Higgsfield draws a
few options from the description, the user keeps the good ones, and those
become the training photos.

A character belongs to a channel (``channel_id``) and can be a drawn character
or a real person (``kind``). Photos can be tagged with the side they show
(front, left and right profile, back, full body): a set that covers every
side trains a much more consistent Soul ID than several similar pictures.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import time
import uuid

from loguru import logger
from PIL import Image

from app.services import higgsfield
from app.utils import utils

STATUS_DRAFT = "draft"
STATUS_TRAINING = "training"
STATUS_READY = "ready"
STATUS_FAILED = "failed"
_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_PHOTO_TYPES = (".jpg", ".jpeg", ".png", ".webp")
# The sides of a character sheet, in the order they are shown.
VIEWS = ("front", "left", "right", "back", "body")
MAX_IMAGE_BYTES = 15 * 1024 * 1024
_KEPT_FORMATS = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}
KINDS = ("character", "person")


class CharacterError(ValueError):
    pass


def _root() -> str:
    return utils.library_dir("characters")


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
        character = json.load(handle)
    # Characters saved by older versions have no channel, kind or sides.
    character.setdefault("channel_id", "")
    character.setdefault("kind", "character")
    if not isinstance(character.get("views"), dict):
        character["views"] = {}
    return character


def list_characters(channel_id: str | None = None) -> list[dict]:
    """Every character, or only the ones of a channel ("" = without channel)."""
    root = _root()
    characters = []
    for name in sorted(os.listdir(root)):
        if _ID.fullmatch(name) and os.path.isfile(os.path.join(root, name, "character.json")):
            try:
                characters.append(get(name))
            except (OSError, ValueError, CharacterError) as exc:
                logger.warning(f"skipping unreadable character {name}: {exc}")
    if channel_id is not None:
        characters = [item for item in characters if item.get("channel_id", "") == channel_id]
    return sorted(characters, key=lambda item: item.get("created_at", 0))


def photo_paths(character: dict) -> list[str]:
    folder = os.path.join(_folder(character["id"]), "photos")
    return [
        os.path.join(folder, name)
        for name in character.get("photos", [])
        if os.path.isfile(os.path.join(folder, name))
    ]


def view_paths(character: dict) -> dict[str, str]:
    """The photo of each side that has one."""
    folder = os.path.join(_folder(character["id"]), "photos")
    return {
        view: os.path.join(folder, name)
        for view, name in (character.get("views") or {}).items()
        if view in VIEWS and name in character.get("photos", []) and os.path.isfile(os.path.join(folder, name))
    }


def create(name: str, description: str, style: str = "", channel_id: str = "",
           kind: str = "character") -> dict:
    name = (name or "").strip()
    if not name:
        raise CharacterError("the character needs a name")
    character = {
        "id": _slug(name),
        "name": name[:100],
        "description": (description or "").strip()[:1500],
        "style": (style or "").strip()[:300],
        "kind": kind if kind in KINDS else "character",
        "channel_id": channel_id or "",
        "photos": [],
        "views": {},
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
    if fields.get("kind") in KINDS:
        character["kind"] = fields["kind"]
    if "channel_id" in fields and fields["channel_id"] is not None:
        character["channel_id"] = str(fields["channel_id"])
    return _save(character)


def add_photo(character_id: str, filename: str, data: bytes, view: str = "") -> dict:
    """Add a reference photo. With ``view`` it becomes that side's photo.

    A side holds one photo: adding another one for the same side replaces it.
    """
    extension = os.path.splitext(filename or "")[1].lower()
    if extension not in _PHOTO_TYPES:
        raise CharacterError("photos must be JPG, PNG or WEBP")
    if view and view not in VIEWS:
        raise CharacterError("unknown side")
    if not data:
        raise CharacterError("the photo is empty")
    character = get(character_id)
    folder = _ensure(os.path.join(_folder(character_id), "photos"))
    name = f"{uuid.uuid4().hex[:10]}{'.jpg' if extension == '.jpeg' else extension}"
    with open(os.path.join(folder, name), "wb") as handle:
        handle.write(data)
    if view:
        previous = character["views"].get(view)
        if previous in character["photos"]:
            character["photos"].remove(previous)
            _remove_file(os.path.join(folder, previous))
        character["views"][view] = name
    character["photos"].append(name)
    return _save(character)


def add_image(character_id: str, data: bytes, view: str = "", name: str = "pegada") -> dict:
    """Add a photo from raw image bytes (a paste from the clipboard, for example).

    The bytes are checked as a real image first: PNG, JPEG and WEBP are kept as
    they are, any other picture format (BMP, GIF, TIFF...) is saved as PNG, and
    anything else is refused. Like ``add_photo``, a photo with a ``view`` takes
    that side's place.
    """
    if not data:
        raise CharacterError("the image is empty")
    if len(data) > MAX_IMAGE_BYTES:
        raise CharacterError("the image is too large (max 15 MB)")
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            extension = _KEPT_FORMATS.get((image.format or "").upper())
            if extension:
                payload = data
            else:
                buffer = io.BytesIO()
                image.convert("RGBA" if "A" in image.getbands() else "RGB").save(buffer, "PNG")
                payload, extension = buffer.getvalue(), ".png"
    except (OSError, ValueError, Image.DecompressionBombError):
        raise CharacterError("that is not a valid image") from None
    return add_photo(character_id, f"{name}{extension}", payload, view)


def replace_with_cuts(character_id: str, photo: str, cuts: list[tuple[bytes, str]]) -> dict:
    """Swap a sheet photo for its cut-outs: each ``(image bytes, side)`` becomes a photo.

    Every cut-out is checked before anything is saved, so a bad one never
    leaves the character with half a sheet.
    """
    character = get(character_id)
    if photo not in character["photos"]:
        raise CharacterError("that photo is not there any more")
    if not cuts:
        raise CharacterError("there is nothing to save")
    if character.get("reference_id") and "trained_photos" not in character:
        # Remember what the current Soul ID was trained with, to suggest training again.
        character["trained_photos"] = list(character["photos"])
        _save(character)
    for data, _view in cuts:  # every cut-out must be a real image before anything changes
        try:
            with Image.open(io.BytesIO(data)) as image:
                image.verify()
        except (OSError, ValueError, SyntaxError):
            raise CharacterError("that is not a valid image") from None
    for data, view in cuts:
        add_image(character_id, data, view if view in VIEWS else "", name="recorte")
    # A cut-out that took the sheet's own side has already replaced it.
    current = get(character_id)
    return remove_photo(character_id, photo) if photo in current["photos"] else current


def needs_retraining(character: dict) -> bool:
    """True when the photos changed after the Soul ID was trained."""
    trained = character.get("trained_photos")
    return bool(character.get("reference_id")) and isinstance(trained, list) and sorted(trained) != sorted(
        character.get("photos", []))


def _remove_file(path: str) -> None:
    if os.path.isfile(path):
        os.remove(path)


def remove_photo(character_id: str, photo: str) -> dict:
    character = get(character_id)
    if photo in character["photos"]:
        character["photos"].remove(photo)
        _remove_file(os.path.join(_folder(character_id), "photos", photo))
    character["views"] = {view: name for view, name in character["views"].items() if name != photo}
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
    framing = (
        "Photorealistic portrait of a real person, full body and clear face, neutral background."
        if character.get("kind") == "person"
        else "Character design reference, full body and clear face, neutral background."
    )
    prompt = f"{framing} {prompt_for(character)}. {character.get('style', '')}".strip()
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


def training_order(character: dict) -> list[str]:
    """Photos for training: the tagged sides first, then the rest."""
    sides = view_paths(character)
    ordered = [sides[view] for view in VIEWS if view in sides]
    return ordered + [path for path in photo_paths(character) if path not in ordered]


def train(character_id: str, client: higgsfield.Client | None = None) -> dict:
    """Upload the photos and start Soul ID training on Higgsfield."""
    character = get(character_id)
    photos = training_order(character)
    if not photos:
        raise CharacterError("add at least one photo before training")
    client = client or higgsfield.Client()
    urls = [client.upload(path) for path in photos]
    reference = client.create_character(character["name"], urls)
    character["reference_id"] = str(reference.get("id") or "")
    character["trained_photos"] = list(character["photos"])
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
