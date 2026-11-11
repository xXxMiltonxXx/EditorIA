"""Higgsfield API client: consistent characters (Soul ID), images and video.

Follows the public docs at https://docs.higgsfield.ai (checked 2026-11):

- Auth header ``Authorization: Key <key_id>:<key_secret>``; keys come from
  https://console.higgsfield.ai.
- Generation is asynchronous: POST a model endpoint, then poll ``status_url``
  until ``completed`` / ``failed`` / ``nsfw`` / ``canceled``.
- Local files are uploaded through ``/files/generate-upload-url`` (a presigned
  PUT) and passed to models as public URLs.
- A character (Soul ID, "custom reference") is trained from photos with
  ``POST /v1/custom-references`` and used through ``custom_reference_id``.
- ``POST /estimate/<endpoint>`` returns the price in USD before generating.
- The API is pay-as-you-go: a balance topped up in the Console pays each
  generation. It is not the web app's subscription, and which models an
  account can use depends on the account, so the catalog below is asked to
  Higgsfield (``Client.quote``) before a model is offered with a price.

Every paid call sends an ``Idempotency-Key`` derived from its inputs, so a retry
or a double click never pays twice for the same request.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Callable

import requests
from loguru import logger

from app.config import config
from app.utils import secret_store

BASE_URL = "https://api.higgsfield.ai"
SOUL_ENDPOINT = "higgsfield-ai/soul/v2/standard"
SOUL_MODEL_VERSION = "v2"
VIDEO_ENDPOINTS = {
    "kling-std": "kling-video/v3.0/std/image-to-video",
    "kling-pro": "kling-video/v3.0/pro/image-to-video",
}
CONSOLE_URL = "https://console.higgsfield.ai"


@dataclass(frozen=True)
class ImageModel:
    """An image model at one quality. ``reference`` = it keeps a trained character (Soul ID)."""

    key: str
    label: str
    endpoint: str
    resolution: str
    reference: bool


@dataclass(frozen=True)
class VideoModel:
    """An image-to-video model and the clip lengths it accepts (seconds)."""

    key: str
    label: str
    endpoint: str
    durations: tuple[int, ...]
    extra: tuple[tuple[str, object], ...] = ()


# Endpoints from the Higgsfield docs; parameters as the live API accepts them
# (its OpenAPI file lists 2K/4K for Soul, the API only takes 720p/1080p).
IMAGE_MODELS = {
    model.key: model
    for model in (
        ImageModel("soul-v2:1080p", "Soul V2 · 1080p", "higgsfield-ai/soul/v2/standard", "1080p", True),
        ImageModel("soul-v2:720p", "Soul V2 · 720p", "higgsfield-ai/soul/v2/standard", "720p", True),
        ImageModel("soul:1080p", "Soul · 1080p", "higgsfield-ai/soul/standard", "1080p", False),
        ImageModel("soul:720p", "Soul · 720p", "higgsfield-ai/soul/standard", "720p", False),
    )
}
DEFAULT_IMAGE_MODEL = "soul-v2:1080p"
VIDEO_MODELS = {
    model.key: model
    for model in (
        VideoModel("kling-3-std", "Kling 3.0 Standard", "kling-video/v3.0/std/image-to-video",
                   tuple(range(3, 16)), (("sound", "off"),)),
        VideoModel("kling-3-pro", "Kling 3.0 Pro", "kling-video/v3.0/pro/image-to-video",
                   tuple(range(3, 16)), (("sound", "off"),)),
        VideoModel("kling-2.5-std", "Kling 2.5 Turbo Standard",
                   "kling-video/v2.5-turbo/standard/image-to-video", (5, 10)),
        VideoModel("kling-2.5-pro", "Kling 2.5 Turbo Pro", "kling-video/v2.5-turbo/pro/image-to-video", (5, 10)),
        VideoModel("hailuo-2.3", "Hailuo 2.3 Standard", "minimax/hailuo-2.3/standard/image-to-video", (6, 10)),
    )
}
DEFAULT_VIDEO_MODEL = "kling-3-std"
# A model that Higgsfield answers with one of these is not open to this account.
_UNAVAILABLE = (404, 423)


_RATE = re.compile(r"\$\s*([0-9]+(?:\.[0-9]+)?)")


def price_from(result: dict, payload: dict) -> float | None:
    """USD of a request, from what the estimate endpoint answered.

    Most models answer a total (``usd``). Some answer only their rate per
    second of video, in words; the total is then that rate times the clip's
    duration. With several rates in the text the price is left unknown rather
    than guessed.
    """
    try:
        if result.get("usd") is not None:
            return float(result["usd"])
    except (TypeError, ValueError):
        return None
    text = str(result.get("pricing_description") or "")
    if "per video second" not in text.lower():
        return None
    rates = _RATE.findall(text.split("Total price")[0])
    try:
        seconds = float(payload.get("duration") or 0)
    except (TypeError, ValueError):
        return None
    if len(rates) != 1 or seconds <= 0:
        return None
    return round(float(rates[0]) * seconds, 4)


def image_model(key: str | None) -> ImageModel:
    return IMAGE_MODELS.get(key or "", IMAGE_MODELS[DEFAULT_IMAGE_MODEL])


def video_model(key: str | None) -> VideoModel:
    return VIDEO_MODELS.get(key or "", VIDEO_MODELS[DEFAULT_VIDEO_MODEL])


def image_request(model_key: str | None, prompt: str, reference_id: str | None, aspect_ratio: str,
                  count: int = 1) -> dict:
    """The request body of an image for the chosen model and quality."""
    model = image_model(model_key)
    aspect = aspect_ratio if aspect_ratio in ASPECT_RATIOS else "9:16"
    if model.endpoint.endswith("soul/v2/standard"):
        payload = Client.soul_image_payload(prompt, reference_id if model.reference else None, aspect,
                                            model.resolution)
        payload["batch_size"] = max(1, min(4, int(count)))
        return payload
    return {"prompt": prompt[:2000], "aspect_ratio": aspect, "resolution": model.resolution,
            "num_images": max(1, min(4, int(count)))}


def video_request(model_key: str | None, image_url: str, prompt: str, seconds: float) -> dict:
    """The request body of a clip: the shortest length the model accepts that covers the scene."""
    model = video_model(model_key)
    wanted = max(1, int(-(-float(seconds) // 1)))
    duration = next((value for value in model.durations if value >= wanted), model.durations[-1])
    payload = {"image_url": image_url, "prompt": (prompt or "Subtle cinematic motion.")[:2500],
               "duration": duration}
    payload.update(dict(model.extra))
    return payload


TERMINAL_STATES = {"completed", "failed", "nsfw", "canceled", "cancelled"}
ASPECT_RATIOS = {"9:16", "16:9", "4:3", "3:4", "1:1", "2:3", "3:2"}
_UPLOAD_TYPES = {"image/jpeg", "image/jpg", "image/png", "image/webp", "image/gif"}
_TIMEOUT = 60


class HiggsfieldError(RuntimeError):
    """A readable failure; never contains credentials or response bodies with them."""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Credentials:
    key_id: str
    key_secret: str

    @property
    def header(self) -> str:
        return f"Key {self.key_id}:{self.key_secret}"

    def __repr__(self) -> str:  # never let a log or a traceback print the keys
        return "Credentials(<hidden>)"


def _saved(name: str) -> str:
    return secret_store.reveal(str(config.app.get(name) or ""))


def credentials() -> Credentials | None:
    """Keys saved from the app (encrypted in config.toml) or from the environment."""
    key_id = (_saved("higgsfield_key_id") or os.environ.get("HF_API_KEY_ID") or "").strip()
    secret = (_saved("higgsfield_key_secret") or os.environ.get("HF_API_KEY_SECRET") or "").strip()
    if not key_id or not secret:
        return None
    return Credentials(key_id, secret)


def is_configured() -> bool:
    return credentials() is not None


def key_hint() -> str:
    """The end of the key ID, to recognise the connected key without showing it."""
    creds = credentials()
    return secret_store.mask(creds.key_id) if creds else ""


def keys_from_environment() -> bool:
    return not _saved("higgsfield_key_id") and bool(os.environ.get("HF_API_KEY_ID"))


def keys_encrypted() -> bool:
    return all(
        secret_store.is_protected(str(config.app.get(name) or ""))
        for name in ("higgsfield_key_id", "higgsfield_key_secret")
    )


def protect_saved_credentials() -> bool:
    """Encrypt keys that an older version saved as plain text. True if it did."""
    changed = False
    for name in ("higgsfield_key_id", "higgsfield_key_secret"):
        value = str(config.app.get(name) or "").strip()
        protected = secret_store.protect(value)
        if value and protected != value:
            config.app[name] = protected
            changed = True
    if changed:
        config.save_config()
    return changed


# Higgsfield answers 401 only to missing, malformed or invalid credentials. Any
# other answer of the API (no balance, model closed to the account, a rejected
# parameter...) comes after the keys were accepted.
_AUTHENTICATED = (400, 403, 404, 409, 422, 423, 429)
_UUID = re.compile(r"^[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}$", re.IGNORECASE)
# Invisible characters that come along when copying from a web page.
_INVISIBLE = re.compile("[\u200b\u200c\u200d\u2060\ufeff\u00a0]")


def check_credentials(creds: Credentials, session: requests.Session | None = None) -> tuple[bool | None, str]:
    """Ask Higgsfield whether the keys work, with a free price estimate.

    Returns (True, note) when accepted (the note says if the account has no
    balance), (False, reason) when rejected and (None, reason) when it could
    not be checked (no network, service down).
    """
    try:
        Client(creds, session)._request(
            "POST", f"estimate/{SOUL_ENDPOINT}", Client.soul_image_payload("test", None, "9:16")
        )
        return True, ""
    except HiggsfieldError as exc:
        if exc.status == 401:
            return False, str(exc)
        if exc.status in _AUTHENTICATED:
            return True, str(exc) if exc.status == 403 else ""
        return None, str(exc)


def clean_key(value: str) -> str:
    """What the user meant to paste: no quotes, spaces, line breaks or ``Key `` prefix."""
    value = _INVISIBLE.sub("", value or "").strip().strip("\"'`").strip()
    value = re.sub(r"^(authorization\s*:\s*)?key\s+", "", value, flags=re.IGNORECASE)
    return re.sub(r"\s+", "", value)


def credential_candidates(key_id: str, key_secret: str) -> list[Credentials]:
    """The key pairs a paste may mean, most likely first.

    People paste the whole ``ID:SECRET`` line into one field, the two values
    in the wrong fields, or the secret with the ID in front. Each candidate is
    cheap to check, so the form tries them instead of failing on the first.
    """
    key_id, key_secret = clean_key(key_id), clean_key(key_secret)
    pairs: list[tuple[str, str]] = []
    if ":" in key_secret:
        left, right = key_secret.split(":", 1)
        pairs.append((left, right))
        if key_id and key_id != left:
            pairs += [(key_id, right), (key_id, key_secret)]
    elif ":" in key_id:
        left, right = key_id.split(":", 1)
        pairs.append((left, key_secret or right))
        if key_secret and key_secret != right:
            pairs.append((left, right))
    elif key_id and key_secret:
        pairs.append((key_id, key_secret))
        if _UUID.fullmatch(key_secret) and not _UUID.fullmatch(key_id):
            pairs.append((key_secret, key_id))  # the two fields were swapped
    seen, candidates = set(), []
    for pair in pairs:
        if all(pair) and pair[0] != pair[1] and pair not in seen:
            seen.add(pair)
            candidates.append(Credentials(*pair))
    return candidates[:3]


def describe_keys(key_id: str, key_secret: str) -> dict:
    """The shape of what was pasted, to explain a rejection without showing any key."""
    key_id, key_secret = clean_key(key_id), clean_key(key_secret)
    return {
        "id_length": len(key_id),
        "secret_length": len(key_secret),
        "id_is_uuid": bool(_UUID.fullmatch(key_id)),
        "secret_is_uuid": bool(_UUID.fullmatch(key_secret)),
        "same": bool(key_id) and key_id == key_secret,
    }


def connect(key_id: str, key_secret: str, session: requests.Session | None = None) -> tuple[bool | None, str]:
    """Check what the user pasted and save the pair Higgsfield accepts.

    Returns like ``check_credentials``. Nothing is saved when every candidate
    is rejected; an unverifiable pair (no network) is saved so the app works
    once the connection is back.
    """
    candidates = credential_candidates(key_id, key_secret)
    if not candidates:
        return False, ""
    unknown = None
    reason = ""
    for creds in candidates:
        accepted, detail = check_credentials(creds, session)
        if accepted:
            save_credentials(creds.key_id, creds.key_secret)
            return True, detail
        if accepted is None and unknown is None:
            unknown, reason = creds, detail
        elif accepted is False and unknown is None:
            reason = detail
    if unknown is not None:
        save_credentials(unknown.key_id, unknown.key_secret)
        return None, reason
    return False, reason


def save_credentials(key_id: str, key_secret: str) -> None:
    """Save the keys encrypted. They are never sent back to the browser."""
    key_id, key_secret = (key_id or "").strip(), (key_secret or "").strip()
    if not key_id or not key_secret:
        raise HiggsfieldError("Both the key ID and the secret are needed.")
    if any(character.isspace() for character in key_id + key_secret):
        raise HiggsfieldError("The keys cannot contain spaces: copy them again.")
    config.app["higgsfield_key_id"] = secret_store.protect(key_id)
    config.app["higgsfield_key_secret"] = secret_store.protect(key_secret)
    config.save_config()


def forget_credentials() -> None:
    config.app["higgsfield_key_id"] = ""
    config.app["higgsfield_key_secret"] = ""
    config.save_config()


def _idempotency_key(*parts: Any) -> str:
    raw = json.dumps(parts, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:48]


class Client:
    def __init__(self, creds: Credentials | None = None, session: requests.Session | None = None):
        self.creds = creds or credentials()
        if self.creds is None:
            raise HiggsfieldError("Higgsfield is not connected: add the API key ID and secret first.")
        self.http = session or requests.Session()

    # --- transport -----------------------------------------------------------------

    def _headers(self, idempotency_key: str | None = None) -> dict:
        headers = {
            "Authorization": self.creds.header,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    def _request(self, method: str, path: str, payload: dict | None = None,
                 idempotency_key: str | None = None) -> dict:
        url = path if path.startswith("http") else f"{BASE_URL}/{path.lstrip('/')}"
        try:
            response = self.http.request(
                method, url, headers=self._headers(idempotency_key),
                data=json.dumps(payload) if payload is not None else None, timeout=_TIMEOUT,
            )
        except requests.RequestException as exc:
            raise HiggsfieldError(f"Could not reach Higgsfield: {type(exc).__name__}") from exc
        if response.status_code in (200, 201, 202):
            try:
                return response.json() if response.content else {}
            except ValueError as exc:
                raise HiggsfieldError("Higgsfield returned an unreadable response.") from exc
        raise HiggsfieldError(_explain(response), response.status_code)

    # --- account --------------------------------------------------------------------

    def estimate(self, endpoint: str, payload: dict) -> float | None:
        """Price in USD of one request, or None when the estimate is unavailable."""
        try:
            return price_from(self._request("POST", f"estimate/{endpoint}", payload), payload)
        except HiggsfieldError as exc:
            logger.info(f"higgsfield estimate unavailable for {endpoint}: {exc}")
            return None

    def quote(self, endpoint: str, payload: dict) -> tuple[float | None, bool]:
        """(price in USD, available) of a model for this account.

        The price is None when it could not be read. ``available`` is False
        only when Higgsfield says the model is not open to the account.
        """
        try:
            return price_from(self._request("POST", f"estimate/{endpoint}", payload), payload), True
        except HiggsfieldError as exc:
            return None, exc.status not in _UNAVAILABLE

    # --- files ----------------------------------------------------------------------

    def upload(self, path: str) -> str:
        """Upload a local image and return its public URL."""
        content_type = mimetypes.guess_type(path)[0] or "image/jpeg"
        if content_type not in _UPLOAD_TYPES:
            raise HiggsfieldError(f"Unsupported image type for Higgsfield: {content_type}")
        ticket = self._request("POST", "files/generate-upload-url", {"content_type": content_type})
        upload_url, public_url = ticket.get("upload_url"), ticket.get("public_url")
        if not upload_url or not public_url:
            raise HiggsfieldError("Higgsfield did not return an upload URL.")
        headers = dict(ticket.get("upload_headers") or {"Content-Type": content_type})
        with open(path, "rb") as handle:
            # Presigned storage URL: never send Higgsfield credentials here.
            response = self.http.put(upload_url, data=handle.read(), headers=headers, timeout=_TIMEOUT * 2)
        if response.status_code not in (200, 201, 204):
            raise HiggsfieldError(f"Upload failed with HTTP {response.status_code}.")
        return public_url

    # --- characters (Soul ID) ---------------------------------------------------------

    def create_character(self, name: str, image_urls: list[str]) -> dict:
        if not image_urls:
            raise HiggsfieldError("A character needs at least one reference photo.")
        payload = {
            "name": name[:100],
            "model_version": SOUL_MODEL_VERSION,
            "input_images": [{"type": "image_url", "image_url": url} for url in image_urls[:100]],
        }
        return self._request(
            "POST", "v1/custom-references", payload,
            idempotency_key=_idempotency_key("character", payload),
        )

    def character(self, reference_id: str) -> dict:
        return self._request("GET", f"v1/custom-references/{reference_id}")

    # --- generation ---------------------------------------------------------------------

    def submit(self, endpoint: str, payload: dict) -> dict:
        return self._request(
            "POST", endpoint, payload, idempotency_key=_idempotency_key(endpoint, payload)
        )

    def wait(self, request: dict, timeout: float = 900, interval: float = 3.0,
             on_status: Callable[[str], None] | None = None) -> dict:
        """Poll a submitted request until it ends; returns the completed payload."""
        status_url = request.get("status_url") or (
            f"{BASE_URL}/requests/{request.get('request_id')}/status"
        )
        deadline = time.monotonic() + timeout
        last = None
        while True:
            result = self._request("GET", status_url)
            status = str(result.get("status") or "").lower()
            if status != last and on_status:
                on_status(status)
            last = status
            if status in TERMINAL_STATES:
                if status == "completed":
                    return result
                if status == "nsfw":
                    raise HiggsfieldError("Higgsfield blocked this scene as unsafe content (not charged).")
                raise HiggsfieldError(f"Higgsfield could not generate it ({status}): {result.get('error') or ''}".strip())
            if time.monotonic() > deadline:
                raise HiggsfieldError("Higgsfield took too long; the request keeps running on their side.")
            time.sleep(interval)

    @staticmethod
    def soul_image_payload(prompt: str, reference_id: str | None, aspect_ratio: str,
                           resolution: str = "1080p") -> dict:
        payload = {
            "prompt": prompt[:2000],
            "aspect_ratio": aspect_ratio if aspect_ratio in ASPECT_RATIOS else "9:16",
            "resolution": resolution if resolution in ("720p", "1080p") else "1080p",
            "batch_size": 1,
        }
        if reference_id:
            payload["custom_reference_id"] = reference_id
            payload["custom_reference_strength"] = 1.0
        return payload

    @staticmethod
    def image_to_video_payload(image_url: str, prompt: str, duration: int) -> dict:
        return {
            "image_url": image_url,
            "prompt": (prompt or "Subtle cinematic motion.")[:2500],
            "duration": max(3, min(15, int(round(duration)))),
            "sound": "off",
        }


def first_image_url(result: dict) -> str:
    images = result.get("images") or []
    if images and isinstance(images[0], dict) and images[0].get("url"):
        return images[0]["url"]
    raise HiggsfieldError("Higgsfield finished without an image.")


def video_url(result: dict) -> str:
    video = result.get("video") or {}
    if isinstance(video, dict) and video.get("url"):
        return video["url"]
    raise HiggsfieldError("Higgsfield finished without a video.")


def download(url: str, target: str) -> str:
    """Save a result file (results expire after 7 days on Higgsfield)."""
    os.makedirs(os.path.dirname(target), exist_ok=True)
    temporary = f"{target}.part"
    with requests.get(url, stream=True, timeout=_TIMEOUT * 3) as response:
        if response.status_code != 200:
            raise HiggsfieldError(f"Could not download the result (HTTP {response.status_code}).")
        with open(temporary, "wb") as handle:
            for chunk in response.iter_content(1 << 20):
                handle.write(chunk)
    os.replace(temporary, target)
    return target


def _explain(response: requests.Response) -> str:
    code = response.status_code
    detail = ""
    try:
        body = response.json()
        detail = str(body.get("detail") or body.get("error") or body.get("message") or "")[:300]
    except ValueError:
        pass
    messages = {
        401: "Higgsfield rejected the API key (check the key ID and secret).",
        402: "Your Higgsfield balance is not enough for this generation.",
        403: "Your Higgsfield balance is not enough: top it up in the Console.",
        404: "This Higgsfield model is not available for your account.",
        409: "Higgsfield says this request is still running.",
        423: "This Higgsfield model is locked for your account.",
        429: "Higgsfield is busy for your account (too many requests or trainings at once). Try again in a minute.",
        503: "Higgsfield is temporarily unavailable.",
    }
    message = messages.get(code, f"Higgsfield returned HTTP {code}.")
    return f"{message} {detail}".strip()
