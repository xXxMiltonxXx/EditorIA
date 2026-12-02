"""Compare stock footage with its subject using a local CLIP model.

Install or refresh the pinned model with `python -m app.services.visual_search`.
Search still works on installations without the optional local model.
"""

from __future__ import annotations

import hashlib
import math
import os
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import numpy as np
import requests
from loguru import logger

from app.utils import utils

_MODEL_URL = (
    "https://huggingface.co/Xenova/clip-vit-base-patch32/resolve/"
    "6b7c523703ae26e39be4b03774966f8571c7f523/"
)
_FILES = {
    "tokenizer.json": (2_224_119, "f7f3b7af117d467b58374797691a6438d3e6b9e9cef800dfd5dced7f697a90cd"),
    "onnx/text_model_quantized.onnx": (64_504_507, "73baab855d406190da9faa498cfedf65f15cf309f4cc7385b7b032e6d08e5c3a"),
    "onnx/vision_model_quantized.onnx": (89_117_001, "583fd1110a514667812fee7d684952aaf82a99b959760c8d7dca7e0ab9839299"),
}
_SIZE = 224
_MEAN = np.array([0.48145466, 0.4578275, 0.40821073], dtype=np.float32)
_STD = np.array([0.26862954, 0.26130258, 0.27577711], dtype=np.float32)
_model_lock = threading.Lock()


def _model_dir() -> Path:
    override = os.environ.get("MPT_VISUAL_MODEL_DIR")
    return Path(override or utils.storage_dir("models/clip-vit-base-patch32"))


def _checksum_matches(path: Path, size: int, digest: str) -> bool:
    if not path.is_file() or path.stat().st_size != size:
        return False
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest() == digest


def install() -> None:
    directory = _model_dir()
    directory.mkdir(parents=True, exist_ok=True)

    def download(relative_path: str) -> None:
        size, checksum = _FILES[relative_path]
        path = directory / Path(relative_path).name
        if _checksum_matches(path, size, checksum):
            return
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=directory, delete=False) as output:
                temporary = Path(output.name)
                with requests.get(
                    _MODEL_URL + relative_path, params={"download": "true"},
                    timeout=(10, 60), stream=True,
                ) as response:
                    response.raise_for_status()
                    received = 0
                    for block in response.iter_content(1024 * 1024):
                        received += len(block)
                        if received > size:
                            raise ValueError(f"Unexpected size for {path.name}")
                        output.write(block)
            if not _checksum_matches(temporary, size, checksum):
                raise ValueError(f"Checksum verification failed for {path.name}")
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    with ThreadPoolExecutor(max_workers=len(_FILES)) as workers:
        list(workers.map(download, _FILES))
    print(f"Visual search model ready in {directory}")


def _normalize(vectors: np.ndarray) -> np.ndarray:
    return vectors / np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-12)


def _sample_frames(path: str, duration: float) -> list[np.ndarray]:
    import av

    frames = {}
    with av.open(path, mode="r", options={"protocol_whitelist": "file"}) as container:
        if not container.streams.video:
            return []
        stream = container.streams.video[0]
        if not stream.time_base:
            return []
        stream.codec_context.thread_count = 2
        positions = [
            (stream.start_time or 0) + int(duration * fraction / stream.time_base)
            for fraction in (0.12, 0.46, 0.82)
        ]
        stream.codec_context.skip_frame = "NONKEY"
        for timestamp in positions:
            try:
                container.seek(timestamp, stream=stream)
                frame = next(container.decode(stream), None)
            except av.FFmpegError:
                continue
            if frame is not None:
                frames[frame.pts] = frame
        if len(frames) == 1:
            # Some short clips have one keyframe. Sample near the end too.
            stream.codec_context.skip_frame = "NONREF"
            try:
                container.seek(positions[-1], stream=stream)
                for frame in container.decode(stream):
                    if frame.pts is not None and frame.pts >= positions[-1]:
                        frames[frame.pts] = frame
                        break
            except av.FFmpegError:
                pass

        samples = []
        for frame in frames.values():
            scale = _SIZE / min(frame.width, frame.height)
            width, height = round(scale * frame.width), round(scale * frame.height)
            rgb = frame.reformat(width=width, height=height, format="rgb24").to_ndarray()
            left, top = (width - _SIZE) // 2, (height - _SIZE) // 2
            crop = rgb[top:top + _SIZE, left:left + _SIZE]
            samples.append(((crop.astype(np.float32) / 255 - _MEAN) / _STD).transpose(2, 0, 1))
    return samples


class _ClipModel:
    def __init__(self, directory: Path):
        import onnxruntime
        from tokenizers import Tokenizer

        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        self.text = onnxruntime.InferenceSession(
            str(directory / "text_model_quantized.onnx"), options, providers=["CPUExecutionProvider"],
        )
        self.vision = onnxruntime.InferenceSession(
            str(directory / "vision_model_quantized.onnx"), options, providers=["CPUExecutionProvider"],
        )
        self.tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=77)

    @lru_cache(maxsize=128)
    def describe(self, caption: str) -> np.ndarray:
        tokens = self.tokenizer.encode(f"a video frame showing {caption}").ids
        result = self.text.run(None, {"input_ids": np.array([tokens], dtype=np.int64)})[0]
        return _normalize(result)[0]

    @lru_cache(maxsize=128)
    def frames(self, path: str, modified_ns: int, size: int, duration: float) -> np.ndarray | None:
        # The file stat in the cache key invalidates embeddings after a refresh.
        samples = _sample_frames(path, duration)
        if not samples:
            return None
        return _normalize(self.vision.run(None, {"pixel_values": np.stack(samples)})[0])


@lru_cache(maxsize=1)
def _load(directory: Path) -> _ClipModel:
    if any(not _checksum_matches(directory / Path(name).name, *details) for name, details in _FILES.items()):
        raise ValueError("Model files did not match their checksums.")
    return _ClipModel(directory)


@dataclass(frozen=True)
class VisualScore:
    subject: float
    scene: float


class Matcher:
    def __init__(self, model: _ClipModel, subject: str):
        self.model = model
        self.subject = subject
        self.best_subject_score = 0.0

    def score(self, path: str, duration: float, scene: str) -> VisualScore | None:
        if not math.isfinite(duration) or duration <= 0:
            return None
        try:
            stat = Path(path).stat()
            frames = self.model.frames(path, stat.st_mtime_ns, stat.st_size, duration)
            if frames is None:
                return None
            caption = scene or self.subject
            if not caption:
                return None
            subject_scores = frames @ self.model.describe(self.subject or caption)
            scene_scores = frames @ self.model.describe(caption)
            # A single fleeting match should not outweigh the rest of the clip.
            return VisualScore(float(np.median(subject_scores)), float(np.max(scene_scores)))
        except Exception as exc:
            logger.debug(f"Visual scoring failed for a stock clip: {type(exc).__name__}")
            return None


def matcher(subject: str) -> Matcher | None:
    directory = _model_dir()
    if not all((directory / Path(name).name).is_file() for name in _FILES):
        return None
    try:
        with _model_lock:
            model = _load(directory)
    except Exception as exc:
        logger.warning(f"Could not load the stock-vision model: {type(exc).__name__}")
        return None
    return Matcher(model, subject)


if __name__ == "__main__":
    install()
