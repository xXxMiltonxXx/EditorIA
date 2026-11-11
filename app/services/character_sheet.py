"""Turn a character sheet (one image with several views) into one photo per side.

A Soul ID learns a character from several photos, each showing it once. A
sheet with five small figures in one picture trains badly: the model sees a
crowd. This module:

1. finds each figure on the sheet's plain background (``find_figures``) and
   cuts it out (``split``). Plain image maths, nothing leaves the computer;
2. asks a vision model which side each cut-out shows (``classify``). It uses
   Claude through the user's own sign-in when available; without it the
   sides are left for the user to pick.

The result is a proposal: the interface shows it and saves only what the
user confirms.
"""

from __future__ import annotations

import io
import json
import re
from collections import deque

import numpy as np
from loguru import logger
from PIL import Image

from app.services import characters

ANALYSIS_SIZE = 256  # the long side of the copy the figures are searched on
MAX_FIGURES = 12
_BACKGROUND_SPREAD = 30.0  # how much the border may vary and still be "plain"
_DISTANCE = 34.0  # how far from the background colour a pixel must be to count
SIDES = ("front", "left", "right", "back")


def _open(data: bytes) -> Image.Image:
    if not data or len(data) > characters.MAX_IMAGE_BYTES:
        raise characters.CharacterError("that is not a valid image")
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except (OSError, ValueError, Image.DecompressionBombError):
        raise characters.CharacterError("that is not a valid image") from None
    return image


def _mask(image: Image.Image) -> np.ndarray | None:
    """True where there is a figure, on a small copy. None if the background is not plain."""
    small = image.copy()
    small.thumbnail((ANALYSIS_SIZE, ANALYSIS_SIZE))
    if "A" in small.getbands() and np.asarray(small.getchannel("A")).min() < 16:
        return np.asarray(small.getchannel("A")) > 40  # a cut-out sheet: transparency is the background
    pixels = np.asarray(small.convert("RGB"), dtype=np.float32)
    edge = max(1, min(pixels.shape[0], pixels.shape[1]) // 40)
    border = np.concatenate([
        pixels[:edge].reshape(-1, 3), pixels[-edge:].reshape(-1, 3),
        pixels[:, :edge].reshape(-1, 3), pixels[:, -edge:].reshape(-1, 3),
    ])
    background = np.median(border, axis=0)
    spread = np.linalg.norm(border - background, axis=1)
    if np.percentile(spread, 90) > _BACKGROUND_SPREAD:
        return None  # a photo with a real background, not a sheet
    return np.linalg.norm(pixels - background, axis=2) > _DISTANCE


def _components(mask: np.ndarray) -> list[tuple[int, int, int, int, int]]:
    """Connected blobs of the mask as (left, top, right, bottom, area), 8-connected."""
    height, width = mask.shape
    seen = np.zeros_like(mask, dtype=bool)
    blobs = []
    for start_y, start_x in zip(*np.nonzero(mask)):
        if seen[start_y, start_x]:
            continue
        queue = deque([(int(start_y), int(start_x))])
        seen[start_y, start_x] = True
        left = right = int(start_x)
        top = bottom = int(start_y)
        area = 0
        while queue:
            y, x = queue.popleft()
            area += 1
            left, right, top, bottom = min(left, x), max(right, x), min(top, y), max(bottom, y)
            for ny in (y - 1, y, y + 1):
                for nx in (x - 1, x, x + 1):
                    if 0 <= ny < height and 0 <= nx < width and mask[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        queue.append((ny, nx))
        blobs.append((left, top, right + 1, bottom + 1, area))
    return blobs


def _join_parts(blobs: list[tuple[int, int, int, int, int]]) -> list[list[int]]:
    """Whole figures: small loose parts (a shoe, a shadow, a hair tuft) join the figure they touch."""
    if not blobs:
        return []
    tallest = max(bottom - top for _, top, _, bottom, _ in blobs)
    figures = [list(blob) for blob in blobs if blob[3] - blob[1] >= tallest * 0.45]
    for left, top, right, bottom, area in blobs:
        if bottom - top >= tallest * 0.45 or area < 6:
            continue
        centre_x, centre_y = (left + right) / 2, (top + bottom) / 2
        for figure in figures:
            margin = (figure[2] - figure[0]) * 0.15
            if figure[0] - margin <= centre_x <= figure[2] + margin and figure[1] - margin <= centre_y <= figure[3] + margin:
                figure[0], figure[1] = min(figure[0], left), min(figure[1], top)
                figure[2], figure[3] = max(figure[2], right), max(figure[3], bottom)
                break
    return figures


def find_figures(data: bytes) -> list[tuple[int, int, int, int]]:
    """The box of every figure on a sheet, in reading order. [] when the image is not a sheet."""
    image = _open(data)
    mask = _mask(image)
    if mask is None or not mask.any() or mask.mean() > 0.85:
        return []
    figures = _join_parts(_components(mask))
    if not 2 <= len(figures) <= MAX_FIGURES:
        return []
    scale_x, scale_y = image.width / mask.shape[1], image.height / mask.shape[0]
    boxes = []
    for index, (left, top, right, bottom, _area) in enumerate(figures):
        pad_x, pad_y = (right - left) * 0.06 + 1, (bottom - top) * 0.04 + 1
        new_left, new_top, new_right, new_bottom = left - pad_x, top - pad_y, right + pad_x, bottom + pad_y
        # The margin stops halfway to a neighbour, so a cut-out never shows a piece of another figure.
        for other, (o_left, o_top, o_right, o_bottom, _o_area) in enumerate(figures):
            if other == index:
                continue
            if o_left < right and o_right > left:  # above or below this figure
                if o_bottom <= top:
                    new_top = max(new_top, (o_bottom + top) / 2)
                elif o_top >= bottom:
                    new_bottom = min(new_bottom, (bottom + o_top) / 2)
            if o_top < bottom and o_bottom > top:  # beside this figure
                if o_right <= left:
                    new_left = max(new_left, (o_right + left) / 2)
                elif o_left >= right:
                    new_right = min(new_right, (right + o_left) / 2)
        boxes.append((
            max(0, int(new_left * scale_x)), max(0, int(new_top * scale_y)),
            min(image.width, int(new_right * scale_x)), min(image.height, int(new_bottom * scale_y)),
        ))
    # Reading order: rows from the top, then left to right inside a row.
    row_height = max(bottom - top for _, top, _, bottom in boxes) * 0.5
    boxes.sort(key=lambda box: (round(((box[1] + box[3]) / 2) / row_height), box[0]))
    return boxes


def split(data: bytes) -> list[bytes]:
    """One PNG per figure of the sheet ([] when the image is not a sheet)."""
    boxes = find_figures(data)
    if not boxes:
        return []
    image = _open(data)
    image = image.convert("RGBA" if "A" in image.getbands() else "RGB")
    cuts = []
    for box in boxes:
        buffer = io.BytesIO()
        image.crop(box).save(buffer, "PNG")
        cuts.append(buffer.getvalue())
    return cuts


def classify_prompt(names: list[str]) -> str:
    return (
        "The image files " + ", ".join(names) + " in the current folder are cut-outs of ONE character "
        "from a character sheet. Look at each file and say which side of the character the camera sees:\n"
        '- "front": the face looks at the camera (both eyes visible);\n'
        '- "left": a profile or three-quarter view whose nose points to the LEFT edge of the image;\n'
        '- "right": a profile or three-quarter view whose nose points to the RIGHT edge of the image;\n'
        '- "back": the back of the head, no face visible;\n'
        '- "other": anything else (a detail, an object, text).\n'
        'Answer with JSON only, for example {"1.png": "front", "2.png": "back"}.'
    )


def parse_sides(reply: str, names: list[str]) -> list[str]:
    """The side of each file from the model's answer ("" where it is missing or unknown)."""
    match = re.search(r"\{.*\}", reply or "", re.DOTALL)
    try:
        answer = json.loads(match.group(0)) if match else {}
    except ValueError:
        answer = {}
    if not isinstance(answer, dict):
        answer = {}
    sides = []
    for name in names:
        side = str(answer.get(name) or "").strip().lower()
        sides.append(side if side in SIDES else "")
    return sides


def assign(sides: list[str], spare: str = "body") -> list[str]:
    """One photo per side: the first of each side keeps it, the rest become extra photos ("").

    A second front view takes the ``spare`` side (the full-body slot) when it is free.
    """
    taken, result = set(), []
    for side in sides:
        if side and side not in taken:
            taken.add(side)
            result.append(side)
        elif side == "front" and spare and spare not in taken and spare not in sides:
            taken.add(spare)
            result.append(spare)
        else:
            result.append("")
    return result


def classify(cuts: list[bytes], app_config=None) -> list[str]:
    """Which side each cut-out shows, asked to Claude. All "" when it cannot be asked."""
    from app.services import llm

    names = [f"{index}.png" for index in range(1, len(cuts) + 1)]
    try:
        reply = llm.ask_claude_about_images(classify_prompt(names), dict(zip(names, cuts)), app_config)
    except Exception as exc:  # no CLI, not signed in, timeout: the user picks the sides
        logger.info(f"character sheet sides not classified: {exc}")
        return [""] * len(cuts)
    return assign(parse_sides(reply, names))
