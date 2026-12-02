"""Search Wikimedia Commons and import selected media into the local library."""

from __future__ import annotations

import html
import re
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO
from urllib.parse import urlencode, urlsplit

import requests
from loguru import logger
from PIL import Image, ImageOps

from app.config import config
from app.services import material_upload, video

_API = "https://commons.wikimedia.org/w/api.php"
_HEADERS = {
    "User-Agent": "MoneyPrinterTurbo media picker/1.0 (https://github.com/harry0703/MoneyPrinterTurbo)"
}
_DOWNLOAD_HOSTS = {"upload.wikimedia.org", "thumb.wikimedia.org"}
_FORMATS = {
    "image/jpeg": ("image", ".jpg"),
    "image/png": ("image", ".png"),
    "video/webm": ("video", ".webm"),
    "video/mp4": ("video", ".mp4"),
    "video/ogg": ("video", ".ogv"),
    "application/ogg": ("video", ".ogv"),
}


class MediaSearchError(ValueError):
    pass


@dataclass(frozen=True)
class Result:
    title: str
    kind: str
    extension: str
    url: str
    page: str
    preview: str
    creator: str
    license: str
    license_url: str
    seconds: float = 0

    def credit(self, path: str) -> dict:
        return {
            "provider": "wikimedia",
            "title": self.title,
            "source_page": self.page,
            "creator": {"name": self.creator} if self.creator else {},
            "license": self.license,
            "license_url": self.license_url,
            "local_file": Path(path).name,
        }


def _public_url(value: str, hosts: set[str]) -> str:
    parts = urlsplit(value or "")
    return value if parts.scheme == "https" and parts.netloc in hosts else ""


def _plain(value: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", value)).split())


def _license(value: str, url: str, creator: str) -> bool:
    if value in {"Public domain", "CC0"}:
        return True
    return bool(
        creator
        and re.fullmatch(r"CC BY(?:-SA)? \d\.\d", value)
        and _public_url(url, {"creativecommons.org"})
    )


def _file_size(kind: str) -> int:
    if kind == "image":
        return material_upload.MAX_IMAGE_MATERIAL_UPLOAD_BYTES
    return material_upload.MAX_VIDEO_MATERIAL_UPLOAD_BYTES


def _result(page: dict, file_type: str) -> Result | None:
    info = (page.get("imageinfo") or [{}])[0]
    media_format = _FORMATS.get(info.get("mime"))
    if not media_format:
        return None
    kind, extension = media_format
    if kind != file_type or info.get("size", 0) > _file_size(kind):
        return None
    seconds = float(info.get("duration") or 0)
    # OGG is also used for audio. Check the dimensions and duration of motion media.
    if kind == "video" and (not info.get("width") or seconds < 0.5):
        return None
    url = _public_url(info.get("url", ""), _DOWNLOAD_HOSTS)
    page_url = _public_url(info.get("descriptionurl", ""), {"commons.wikimedia.org"})
    metadata = info.get("extmetadata") or {}
    license_name = _plain(metadata.get("LicenseShortName", {}).get("value", ""))
    license_url = _public_url(metadata.get("LicenseUrl", {}).get("value", ""), {"creativecommons.org"})
    creator = _plain(metadata.get("Artist", {}).get("value", ""))[:240]
    if not url or not page_url or not _license(license_name, license_url, creator):
        return None
    title = page.get("title", "").removeprefix("File:")
    preview = _public_url(info.get("thumburl", ""), _DOWNLOAD_HOSTS)
    return Result(title, kind, extension, url, page_url, preview, creator, license_name, license_url, seconds)


def _search(query: str, kind: str) -> list[Result]:
    filters = {
        "action": "query",
        "generator": "search",
        "gsrsearch": f"{query} filetype:{'video' if kind == 'video' else 'bitmap'}",
        "gsrnamespace": 6,
        "gsrlimit": 12,
        "prop": "imageinfo",
        "iiprop": "url|mime|size|extmetadata",
        "iiextmetadatafilter": "LicenseShortName|LicenseUrl|Artist",
        "iiurlwidth": 400,
        "formatversion": 2,
        "format": "json",
    }
    with requests.get(_API, params=filters, headers=_HEADERS, proxies=config.proxy, timeout=(5, 14)) as response:
        response.raise_for_status()
        data = response.json()
    if "error" in data:
        raise MediaSearchError("Wikimedia Commons could not process the search.")
    pages = sorted(data.get("query", {}).get("pages", []), key=lambda page: page.get("index", 0))
    return [asset for page in pages if (asset := _result(page, kind)) is not None]


def search(query: str, *, image_only: bool = False) -> list[Result]:
    """Return ranked results of both media types, with enough metadata for reuse."""
    query = " ".join(re.sub(r"[^\w\s'-]", " ", query[:200]).split())
    if not query:
        return []

    def fetch(kind: str) -> list[Result] | None:
        try:
            return _search(query, kind)
        except (requests.RequestException, MediaSearchError, ValueError) as exc:
            logger.warning(f"Wikimedia search for {kind} failed: {type(exc).__name__}")
            return None

    if image_only:
        groups = [fetch("image")]
    else:
        with ThreadPoolExecutor(max_workers=2) as pool:
            groups = list(pool.map(fetch, ("video", "image")))
    if all(group is None for group in groups):
        raise MediaSearchError("Wikimedia Commons is unavailable.")
    return [item for group in groups if group for item in group[:4]]


def youtube_url(query: str) -> str:
    return "https://www.youtube.com/results?" + urlencode({"search_query": query[:200]})


def import_file(filename: str, source: BinaryIO) -> str:
    name = material_upload.save_material_upload(filename, source)
    return str(Path(material_upload.uploaded_material_dir()) / name)


def _download(result: Result, target: Path) -> None:
    if not _public_url(result.url, _DOWNLOAD_HOSTS):
        raise MediaSearchError("Invalid Wikimedia file address.")
    with requests.get(
        result.url, headers=_HEADERS, proxies=config.proxy, timeout=(8, 45),
        stream=True, allow_redirects=False,
    ) as response, target.open("wb") as output:
        response.raise_for_status()
        if response.status_code != 200:
            raise MediaSearchError("Wikimedia returned an unexpected download response.")
        size = 0
        for chunk in response.iter_content(chunk_size=1024 * 1024):
            size += len(chunk)
            if size > _file_size(result.kind):
                raise MediaSearchError("The Wikimedia file exceeds the media size limit.")
            output.write(chunk)


def import_result(result: Result) -> str:
    """Validate and save the chosen download, converting Ogg/WebM for the editor."""
    with tempfile.TemporaryDirectory(prefix="mpt-web-media-") as directory:
        source = Path(directory) / f"source{result.extension}"
        _download(result, source)
        if result.kind == "image":
            with Image.open(source) as original:
                if max(original.size) > 1920:
                    resized = Path(directory) / f"resized{result.extension}"
                    with ImageOps.exif_transpose(original) as image:
                        image.thumbnail((1920, 1920), Image.Resampling.LANCZOS)
                        image.save(resized, quality=92)
                    source = resized
        elif result.extension != ".mp4":
            converted = Path(directory) / "clip.mp4"
            try:
                subprocess.run(
                    [
                        video.get_ffmpeg_binary(), "-v", "error", "-y", "-i", str(source),
                        "-map", "0:v:0", "-an", "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                        "-movflags", "+faststart", str(converted),
                    ],
                    check=True, capture_output=True, timeout=180,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise MediaSearchError("The Wikimedia video could not be converted.") from exc
            source = converted
        with source.open("rb") as handle:
            return import_file(source.name, handle)
