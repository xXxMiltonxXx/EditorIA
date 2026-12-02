"""Edit mode for a finished video: clips, subtitles, hook title and music.

The AI pipeline renders the first version and records which footage it used
(``timeline-<n>.json``). This module loads that into an editable project, saves
the user's changes to ``editor.json`` in the task folder and re-renders only
what changed: the clips are joined again only when the clip list changed, and
the final video (subtitles, title, music) is always rebuilt. Each previous
render is kept in ``versions/``.
"""

from __future__ import annotations

import base64
import copy
import functools
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable

from loguru import logger

from app.models.schema import VideoParams
from app.services import material, video
from app.utils import utils

EDITOR_FILE = "editor.json"
MIN_CLIP_SECONDS = 0.5
_TASK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


class EditorError(ValueError):
    pass


# --- task files ---------------------------------------------------------------


def _task_dir(task_id: str) -> str:
    if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
        raise EditorError("invalid task id")
    directory = os.path.join(utils.task_dir(), task_id)
    if not os.path.isdir(directory):
        raise EditorError("task folder not found")
    return directory


def _read_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path: str, data: dict) -> None:
    temporary = f"{path}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=1)
    os.replace(temporary, path)


def _seconds(value: str) -> float:
    hours, minutes, rest = value.replace(".", ",").split(":")
    secs, millis = rest.split(",")
    return int(hours) * 3600 + int(minutes) * 60 + int(secs) + int(millis) / 1000


def _timestamp(value: float) -> str:
    value = max(0.0, float(value))
    millis = int(round(value * 1000))
    hours, millis = divmod(millis, 3_600_000)
    minutes, millis = divmod(millis, 60_000)
    secs, millis = divmod(millis, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def read_srt(path: str) -> list[dict]:
    """SRT file as ``[{"start", "end", "text"}]``."""
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as handle:
        blocks = re.split(r"\n\s*\n", handle.read().replace("\r\n", "\n").strip())
    cues = []
    for block in blocks:
        lines = block.strip().split("\n")
        timing = next((i for i, line in enumerate(lines) if "-->" in line), None)
        if timing is None:
            continue
        start, end = (part.strip() for part in lines[timing].split("-->", 1))
        try:
            cues.append(
                {
                    "start": round(_seconds(start), 3),
                    "end": round(_seconds(end.split()[0]), 3),
                    "text": "\n".join(lines[timing + 1 :]).strip(),
                }
            )
        except (ValueError, IndexError):
            continue
    return cues


def write_srt(path: str, cues: list[dict]) -> None:
    blocks = []
    ordered = sorted(
        (cue for cue in cues if str(cue.get("text") or "").strip()),
        key=lambda cue: float(cue.get("start") or 0),
    )
    for number, cue in enumerate(ordered, start=1):
        start = float(cue.get("start") or 0)
        end = max(float(cue.get("end") or 0), start + 0.2)
        blocks.append(
            f"{number}\n{_timestamp(start)} --> {_timestamp(end)}\n{str(cue['text']).strip()}\n"
        )
    temporary = f"{path}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        handle.write("\n".join(blocks))
    os.replace(temporary, path)


# --- project ------------------------------------------------------------------


def _clean_clips(clips: list[dict]) -> list[dict]:
    cleaned = []
    for clip in clips or []:
        source = str(clip.get("source") or "")
        try:
            start = max(0.0, float(clip.get("start") or 0))
            end = float(clip.get("end") or 0)
        except (TypeError, ValueError):
            continue
        if not source or end - start < MIN_CLIP_SECONDS:
            continue
        cleaned.append(
            {"source": source, "start": round(start, 3), "end": round(end, 3)}
        )
    return cleaned


_EDITABLE_FIELDS = (
    "clips",
    "subtitles",
    "hook_title_enabled",
    "hook_title",
    "bgm_file",
    "bgm_volume",
    "bgm_ducking",
)


def fingerprint(project: dict) -> str:
    """Identity of everything a render depends on; equal fingerprints, equal videos."""
    subtitles = [
        {
            "start": round(float(cue.get("start") or 0), 3),
            "end": round(float(cue.get("end") or 0), 3),
            "text": str(cue.get("text") or "").strip(),
        }
        for cue in project.get("subtitles") or []
    ]
    state = {
        "clips": _clean_clips(project.get("clips")),
        "subtitles": subtitles,
        "hook_title_enabled": bool(project.get("hook_title_enabled")),
        "hook_title": str(project.get("hook_title") or "").strip(),
        "bgm_file": str(project.get("bgm_file") or ""),
        "bgm_volume": round(float(project.get("bgm_volume") or 0), 3),
        "bgm_ducking": bool(project.get("bgm_ducking")),
    }
    return hashlib.sha1(json.dumps(state, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def has_changes(project: dict) -> bool:
    """True when the project differs from what the current video shows."""
    return fingerprint(project) != project.get("rendered_fingerprint")


def has_timeline(task_id: str, index: int = 1) -> bool:
    try:
        directory = _task_dir(task_id)
    except EditorError:
        return False
    return os.path.isfile(os.path.join(directory, f"timeline-{index}.json")) or os.path.isfile(
        os.path.join(directory, EDITOR_FILE)
    )


def load_project(task_id: str, index: int = 1) -> dict:
    """The editable project: saved edits if any, otherwise the AI's first version."""
    directory = _task_dir(task_id)
    script = _read_json(os.path.join(directory, "script.json"))
    params = script.get("params") if isinstance(script.get("params"), dict) else {}
    saved = _read_json(os.path.join(directory, EDITOR_FILE))
    timeline = _read_json(os.path.join(directory, f"timeline-{index}.json"))
    original_clips = _clean_clips(timeline.get("clips", []))

    subtitle_file = os.path.join(directory, "subtitle.original.srt")
    if not os.path.isfile(subtitle_file):
        subtitle_file = os.path.join(directory, "subtitle.srt")

    project = {
        "task_id": task_id,
        "index": index,
        "subject": params.get("video_subject") or script.get("script", "")[:60],
        # Separate copies: edits to "clips" must never change "rendered_clips",
        # which is what decides whether the footage has to be joined again.
        "clips": _clean_clips(saved.get("clips")) or copy.deepcopy(original_clips),
        "rendered_clips": _clean_clips(saved.get("rendered_clips")) or copy.deepcopy(original_clips),
        "subtitles": saved.get("subtitles") or read_srt(subtitle_file),
        "hook_title_enabled": bool(saved.get("hook_title_enabled", params.get("hook_title_enabled", False))),
        "hook_title": str(saved.get("hook_title", script.get("hook_title") or params.get("hook_title") or "")),
        "bgm_file": str(saved.get("bgm_file", "")),
        "bgm_volume": float(saved.get("bgm_volume", params.get("bgm_volume", 0.2) or 0.0)),
        "bgm_ducking": bool(saved.get("bgm_ducking", params.get("bgm_ducking", False))),
        "renders": int(saved.get("renders", 0)),
        # Read once here so the editor never goes back to disk for them.
        "params": params,
        "downloaded": [str(item) for item in script.get("downloaded_materials", []) or []],
        "material_sources": saved.get("material_sources", script.get("material_sources") or []),
        "rendered_fingerprint": saved.get("rendered_fingerprint"),
    }
    if not saved:
        # Nothing edited yet: the AI's video is exactly this project.
        project["rendered_fingerprint"] = fingerprint(project)
    return project


def save_project(project: dict) -> None:
    directory = _task_dir(project["task_id"])
    data = {
        key: project.get(key)
        for key in (
            "clips",
            "rendered_clips",
            "subtitles",
            "hook_title_enabled",
            "hook_title",
            "bgm_file",
            "bgm_volume",
            "bgm_ducking",
            "renders",
            "rendered_fingerprint",
            "material_sources",
        )
    }
    data["clips"] = _clean_clips(data["clips"])
    data["rendered_clips"] = _clean_clips(data["rendered_clips"])
    data["saved_at"] = time.time()
    _write_json(os.path.join(directory, EDITOR_FILE), data)


def final_video(task_id: str, index: int = 1) -> str:
    path = os.path.join(_task_dir(task_id), f"final-{index}.mp4")
    return path if os.path.isfile(path) else ""


def versions(task_id: str, index: int = 1) -> list[str]:
    folder = os.path.join(_task_dir(task_id), "versions")
    if not os.path.isdir(folder):
        return []
    return sorted(
        (os.path.join(folder, name) for name in os.listdir(folder) if name.startswith(f"final-{index}-")),
        reverse=True,
    )


# --- footage ------------------------------------------------------------------


def _file_version(path: str) -> tuple[float, int]:
    try:
        stat = os.stat(path)
    except OSError:
        return (0.0, -1)
    return (stat.st_mtime, stat.st_size)


def source_duration(source: str) -> float:
    """Length of a footage file in seconds (0 when it cannot be read). Cached."""
    return _probe_duration(source, _file_version(source))


@functools.lru_cache(maxsize=512)
def _probe_duration(source: str, _version: tuple[float, int]) -> float:
    try:
        result = subprocess.run(
            [video.get_ffmpeg_binary(), "-hide_banner", "-i", source],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return 0.0
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", result.stderr)
    if not match:
        return 0.0
    hours, minutes, secs = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(secs)


def thumbnail(task_id: str, source: str, at: float, height: int = 240) -> str:
    """A cached JPEG frame of ``source`` at ``at`` seconds ('' if it fails)."""
    folder = os.path.join(_task_dir(task_id), "thumbs")
    os.makedirs(folder, exist_ok=True)
    key = hashlib.sha1(f"{source}|{at:.2f}|{height}".encode()).hexdigest()[:16]
    target = os.path.join(folder, f"{key}.jpg")
    if os.path.isfile(target):
        return target
    try:
        subprocess.run(
            [
                video.get_ffmpeg_binary(), "-y", "-v", "error",
                "-ss", f"{max(0.0, at):.2f}", "-i", source,
                "-frames:v", "1", "-vf", f"scale=-2:{height}", "-q:v", "5", target,
            ],
            capture_output=True,
            timeout=30,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning(f"thumbnail failed for {source}: {exc}")
        return ""
    return target if os.path.isfile(target) else ""


def thumbnail_data_uri(task_id: str, source: str, at: float, height: int = 240) -> str:
    """Inline JPEG for the browser timeline. Cached per file version."""
    return _thumbnail_data_uri(task_id, source, round(float(at), 2), height, _file_version(source))


@functools.lru_cache(maxsize=1024)
def _thumbnail_data_uri(task_id: str, source: str, at: float, height: int, _version) -> str:
    path = thumbnail(task_id, source, at, height)
    if not path:
        return ""
    with open(path, "rb") as handle:
        return "data:image/jpeg;base64," + base64.b64encode(handle.read()).decode()


_PROXY_SIZES = {"9:16": (360, 640), "16:9": (640, 360), "1:1": (480, 480)}


def proxy(task_id: str, source: str, start: float, end: float, aspect: str = "9:16") -> str:
    """
    Small, cropped copy of one clip segment for the live preview ('' on failure).

    The browser plays these instead of the 4K sources: a few hundred KB each,
    already cut to the segment and framed like the final video. Cached on disk
    by source, segment and aspect, so each one is made once.
    """
    width, height = _PROXY_SIZES.get(str(aspect), _PROXY_SIZES["9:16"])
    folder = os.path.join(_task_dir(task_id), "proxies")
    os.makedirs(folder, exist_ok=True)
    key = hashlib.sha1(
        f"{source}|{start:.3f}|{end:.3f}|{width}x{height}|{_file_version(source)}".encode()
    ).hexdigest()[:20]
    target = os.path.join(folder, f"{key}.mp4")
    if os.path.isfile(target) and os.path.getsize(target) > 0:
        return target
    temporary = f"{target}.part.mp4"
    try:
        subprocess.run(
            [
                video.get_ffmpeg_binary(), "-y", "-v", "error",
                "-ss", f"{max(0.0, start):.3f}", "-t", f"{max(0.1, end - start):.3f}",
                "-i", source,
                "-vf", f"scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height},fps=30",
                "-an", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
                "-pix_fmt", "yuv420p", "-movflags", "+faststart", temporary,
            ],
            capture_output=True,
            timeout=120,
            check=True,
        )
        os.replace(temporary, target)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning(f"preview proxy failed for {source}: {exc}")
        if os.path.exists(temporary):
            os.remove(temporary)
        return ""
    return target


def timeline_layout(clips: list[dict], overlap: float) -> list[dict]:
    """Where each clip sits on the video timeline (the same for preview and ruler)."""
    layout = []
    cursor = 0.0
    for index, clip in enumerate(clips):
        duration = float(clip["end"]) - float(clip["start"])
        layout.append({"start": round(cursor, 3), "duration": round(duration, 3)})
        cursor += duration - (overlap if index < len(clips) - 1 else 0.0)
    return layout


def candidate_sources(project: dict) -> list[str]:
    """Footage already on disk for this task: downloaded material and used clips."""
    if "downloaded" in project:
        sources = list(project["downloaded"])
    else:
        script = _read_json(os.path.join(_task_dir(project["task_id"]), "script.json"))
        sources = [str(item) for item in script.get("downloaded_materials", []) or []]
    sources += [clip["source"] for clip in project.get("clips", [])]
    sources += [str(item) for item in project.get("extra_sources", []) or []]
    return [source for source in dict.fromkeys(sources) if os.path.isfile(source)]


def clip_source(project: dict, clip: dict) -> dict:
    filename = os.path.basename(clip["source"])
    return next((item for item in project.get("material_sources") or []
                 if item.get("local_file") == filename), {})


def prepare_replacement(task_id: str, path: str, duration: float) -> str:
    """Keep the current timeline slot when replacing its visuals."""
    from app.services import material_upload, story

    if os.path.splitext(path)[1].lower() in material_upload.SUPPORTED_IMAGE_EXTENSIONS:
        return video.render_image_zoom_video(path, max(1, math.ceil(duration)))
    if source_duration(path) >= duration:
        return path
    name = f"replace-{os.path.splitext(os.path.basename(path))[0]}.mp4"
    return story.fit_clip(path, duration, os.path.join(_task_dir(task_id), name))


def search_footage(term: str, video_source: str, aspect: str, limit: int = 4) -> list[str]:
    """Search the stock provider and download the first results; returns local files."""
    term = (term or "").strip()
    if not term:
        return []
    searchers = {
        "pixabay": material.search_videos_pixabay,
        "pexels": material.search_videos_pexels,
    }
    searcher = searchers.get(video_source) or searchers["pixabay"]
    items = searcher(term, 2, aspect)
    files = []
    for item in items[: max(limit * 2, limit)]:
        if len(files) >= limit:
            break
        try:
            path = material.save_video(item.url)
        except Exception as exc:
            logger.warning(f"download failed for {item.url}: {exc}")
            continue
        if path and os.path.isfile(path):
            files.append(path)
    return files


# --- render -------------------------------------------------------------------

_renders: dict[str, dict] = {}
_renders_lock = threading.Lock()


def render_status(task_id: str) -> dict:
    with _renders_lock:
        return dict(_renders.get(task_id, {}))


def _set_status(task_id: str, **values: Any) -> None:
    with _renders_lock:
        _renders.setdefault(task_id, {}).update(values)


def start_render(project: dict) -> bool:
    """
    Render in a background thread.

    Idempotent: returns False, and starts nothing, while this task is already
    rendering or when nothing changed since the video on disk was made.
    """
    task_id = project["task_id"]
    if not has_changes(project) and final_video(task_id, int(project.get("index") or 1)):
        return False
    with _renders_lock:
        if _renders.get(task_id, {}).get("state") == "running":
            return False
        _renders[task_id] = {"state": "running", "progress": 0.0, "message": "", "started": time.time()}
    snapshot = copy.deepcopy(project)

    def run():
        try:
            render(snapshot, lambda progress, message: _set_status(task_id, progress=progress, message=message))
            _set_status(task_id, state="done", progress=1.0, finished=time.time())
        except Exception as exc:
            logger.exception(f"editor render failed: task_id={task_id}")
            _set_status(task_id, state="failed", error=str(exc), finished=time.time())

    threading.Thread(target=run, name=f"editor-render-{task_id}", daemon=True).start()
    return True


def _render_params(project: dict, directory: str) -> VideoParams:
    script = _read_json(os.path.join(directory, "script.json"))
    params = dict(script.get("params") or {})
    params.update(
        hook_title_enabled=bool(project.get("hook_title_enabled")),
        hook_title=str(project.get("hook_title") or "")[:120],
        bgm_volume=float(project.get("bgm_volume") or 0.0),
        bgm_ducking=bool(project.get("bgm_ducking")),
    )
    if project.get("bgm_file"):
        params.update(bgm_type="custom", bgm_file=project["bgm_file"])
    params.setdefault("video_subject", project.get("subject") or "")
    return VideoParams(**params)


def render(project: dict, progress: Callable[[float, str], None] | None = None) -> str:
    """Rebuild the video from the project. Returns the new final video path."""
    report = progress or (lambda _value, _message: None)
    directory = _task_dir(project["task_id"])
    index = int(project.get("index") or 1)
    params = _render_params(project, directory)
    audio_file = os.path.join(directory, "audio.mp3")
    if not os.path.isfile(audio_file):
        raise EditorError("the narration audio of this task is missing")
    clips = _clean_clips(project.get("clips"))
    if not clips:
        raise EditorError("the timeline has no clips")
    if _read_json(os.path.join(directory, "script.json")).get("farm_job"):
        # A video that arrived finished carries its own sound (voices and music): the sound follows the clips,
        # so a cut in the picture is a cut in the sound too, instead of a narration that decides the length.
        from app.services import farm

        report(0.02, "audio")
        farm.rebuild_audio(audio_file, clips)

    combined = os.path.join(directory, f"combined-{index}.mp4")
    if clips != _clean_clips(project.get("rendered_clips")) or not os.path.isfile(combined):
        report(0.05, "clips")
        rendered = []
        temporary = os.path.join(directory, f"combined-{index}.edit.mp4")
        video.combine_videos(
            combined_video_path=temporary,
            video_paths=[],
            audio_file=audio_file,
            video_aspect=params.video_aspect,
            video_fit_mode=params.video_fit_mode,
            video_transition_mode=params.video_transition_mode,
            max_clip_duration=params.video_clip_duration,
            threads=params.n_threads or 2,
            clip_speed=params.video_clip_speed,
            video_motion=params.video_motion,
            timeline=clips,
            timeline_out=rendered,
            progress_callback=lambda value: report(0.05 + 0.55 * value, "clips"),
        )
        os.replace(temporary, combined)
        video.save_timeline(os.path.join(directory, f"timeline-{index}.json"), rendered)
    project["rendered_clips"] = clips

    report(0.62, "subtitles")
    subtitle_file = os.path.join(directory, "subtitle.srt")
    original = os.path.join(directory, "subtitle.original.srt")
    if os.path.isfile(subtitle_file) and not os.path.isfile(original):
        shutil.copyfile(subtitle_file, original)
    if project.get("subtitles"):
        write_srt(subtitle_file, project["subtitles"])

    report(0.66, "final")
    final = os.path.join(directory, f"final-{index}.mp4")
    if os.path.isfile(final):
        folder = os.path.join(directory, "versions")
        os.makedirs(folder, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        shutil.copyfile(final, os.path.join(folder, f"final-{index}-{stamp}.mp4"))
    video.generate_video(
        video_path=combined,
        audio_path=audio_file,
        subtitle_path=subtitle_file if params.subtitle_enabled else "",
        output_file=final,
        params=params,
    )
    project["renders"] = int(project.get("renders") or 0) + 1
    project["rendered_fingerprint"] = fingerprint(project)
    save_project(project)
    report(1.0, "done")
    return final
