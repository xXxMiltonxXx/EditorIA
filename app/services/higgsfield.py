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

Every paid call sends an ``Idempotency-Key`` derived from its inputs, so a retry
or a double click never pays twice for the same request.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import time
from dataclasses import dataclass
from typing import Any, Callable

import requests
from loguru import logger

from app.config import config

BASE_URL = "https://api.higgsfield.ai"
SOUL_ENDPOINT = "higgsfield-ai/soul/v2/standard"
SOUL_MODEL_VERSION = "v2"
VIDEO_ENDPOINTS = {
    "kling-std": "kling-video/v3.0/std/image-to-video",
    "kling-pro": "kling-video/v3.0/pro/image-to-video",
}
TERMINAL_STATES = {"completed", "failed", "nsfw", "canceled", "cancelled"}
ASPECT_RATIOS = {"9:16", "16:9", "4:3", "3:4", "1:1", "2:3", "3:2"}
_UPLOAD_TYPES = {"image/jpeg", "image/jpg", "image/png", "image/webp", "image/gif"}
_TIMEOUT = 60


class HiggsfieldError(RuntimeError):
    """A readable failure; never contains credentials or response bodies with them."""


@dataclass(frozen=True)
class Credentials:
    key_id: str
    key_secret: str

    @property
    def header(self) -> str:
        return f"Key {self.key_id}:{self.key_secret}"


def credentials() -> Credentials | None:
    """Keys from config.toml ([app] higgsfield_key_id / higgsfield_key_secret) or env."""
    key_id = str(config.app.get("higgsfield_key_id") or os.environ.get("HF_API_KEY_ID") or "").strip()
    secret = str(config.app.get("higgsfield_key_secret") or os.environ.get("HF_API_KEY_SECRET") or "").strip()
    if not key_id or not secret:
        return None
    return Credentials(key_id, secret)


def is_configured() -> bool:
    return credentials() is not None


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
        raise HiggsfieldError(_explain(response))

    # --- account --------------------------------------------------------------------

    def estimate(self, endpoint: str, payload: dict) -> float | None:
        """Price in USD of one request, or None when the estimate is unavailable."""
        try:
            result = self._request("POST", f"estimate/{endpoint}", payload)
            return float(result.get("usd"))
        except (HiggsfieldError, TypeError, ValueError) as exc:
            logger.info(f"higgsfield estimate unavailable for {endpoint}: {exc}")
            return None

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
        404: "This Higgsfield model is not available for your account.",
        409: "Higgsfield says this request is still running.",
        423: "This Higgsfield model is locked for your account.",
        429: "Higgsfield is busy for your account (too many requests or trainings at once). Try again in a minute.",
        503: "Higgsfield is temporarily unavailable.",
    }
    message = messages.get(code, f"Higgsfield returned HTTP {code}.")
    return f"{message} {detail}".strip()
