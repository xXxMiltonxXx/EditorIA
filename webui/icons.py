"""Icons for the interface: Material Symbols (Rounded), embedded as SVG.

Streamlit draws its own icons (``icon=":material/bolt:"``, ``:material/bolt:``
inside markdown) with the Material Symbols Rounded font. Custom HTML cannot
use that syntax, so this module serves the same icons as inline SVG: same
family, same look, tinted by ``currentColor`` and with no font to wait for.

The icons live in ``icons.json`` (Material Symbols by Google, Apache License
2.0), taken from Iconify (https://iconify.design) so the app never needs the
network to draw them. To add one, put its name (underscores, as Streamlit
spells it) in ``ICON_NAMES`` and run::

    python -m webui.icons

Never put an emoji in the interface: use ``svg()`` in HTML, ``icon=`` on
Streamlit widgets and ``:material/name:`` in Streamlit markdown.
"""

from __future__ import annotations

import html
import json
import pathlib
import re

_FILE = pathlib.Path(__file__).with_name("icons.json")
_API = "https://api.iconify.design/material-symbols.json?icons={names}"
_NAME = re.compile(r"^[a-z0-9_]+$")
# What an icon body may contain: Iconify sends paths and basic shapes only.
_ALLOWED_TAGS = {"path", "g", "circle", "rect", "ellipse", "line", "polyline", "polygon"}

# Every icon the interface uses. Keep it sorted.
ICON_NAMES = (
    "auto_awesome", "auto_stories", "bolt", "playlist_play", "notifications", "group", "person_add", "public", "hub", "front_hand", "playlist_add", "power_settings_new", "computer", "check_circle", "content_paste", "description", "download", "draft",
    "edit_note",
    "fitness_center",
    "folder_open", "heart_broken", "image", "library_books", "lightbulb", "link",
    "local_fire_department", "location_on", "lock", "manage_search", "menu_book", "movie",
    "newspaper", "pause", "person", "play_arrow", "psychology", "refresh", "sentiment_very_satisfied",
    "skull", "smart_toy", "swords", "trending_up", "videocam", "warning",
)

_cache: dict[str, str] | None = None


def _iconify_name(name: str) -> str:
    return name.replace("_", "-") + "-rounded"


def _load() -> dict[str, str]:
    global _cache
    if _cache is None:
        _cache = json.loads(_FILE.read_text(encoding="utf-8"))
    return _cache


def names() -> list[str]:
    return sorted(_load())


def svg(name: str, size: float = 1.15, css_class: str = "") -> str:
    """The icon as an inline ``<svg>``, ``size`` em wide, coloured by the text around it."""
    try:
        body = _load()[name]
    except KeyError:
        raise KeyError(f"unknown icon {name!r}: add it to ICON_NAMES and run `python -m webui.icons`") from None
    extra = f" {css_class}" if css_class else ""
    return (
        f'<svg class="mpt-ico{extra}" viewBox="0 0 24 24" width="{size}em" height="{size}em" '
        f'fill="currentColor" aria-hidden="true" focusable="false">{body}</svg>'
    )


def label(name: str, text: str, size: float = 1.15) -> str:
    """An icon followed by an (escaped) text, for headings and list rows."""
    return f'<span class="mpt-ico-label">{svg(name, size)}<span>{html.escape(text)}</span></span>'


def streamlit_name(name: str) -> str:
    """The same icon spelled for Streamlit widgets: ``icon=streamlit_name("bolt")``."""
    if name not in _load():
        raise KeyError(f"unknown icon {name!r}")
    return f":material/{name}:"


# --- maintenance ---------------------------------------------------------------------------


def _safe_body(body: str) -> bool:
    """Only plain vector shapes: no scripts, no event handlers, no external references."""
    tags = set(re.findall(r"<\s*([a-zA-Z0-9]+)", body))
    lowered = body.lower()
    return (
        tags <= _ALLOWED_TAGS
        and "script" not in lowered
        and "javascript:" not in lowered
        and "href" not in lowered
        and not re.search(r"\son[a-z]+\s*=", lowered)
    )


def _resolve(data: dict, name: str) -> dict | None:
    """The icon called ``name``, following Iconify aliases (same shape under another name)."""
    entry = data.get("icons", {}).get(name)
    if entry:
        return entry
    alias = data.get("aliases", {}).get(name)
    if alias and set(alias) == {"parent"}:  # a rotated or flipped alias is a different picture
        return data.get("icons", {}).get(alias["parent"])
    return None


def update() -> int:
    """Download the icons of ``ICON_NAMES`` from Iconify and save them in ``icons.json``."""
    import urllib.request

    from streamlit.material_icon_names import ALL_MATERIAL_ICONS

    unknown = [name for name in ICON_NAMES if not _NAME.fullmatch(name) or name not in ALL_MATERIAL_ICONS]
    if unknown:
        raise SystemExit(f"Streamlit does not know these Material icons: {unknown}")
    url = _API.format(names=",".join(_iconify_name(name) for name in ICON_NAMES))
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; icon-update)"})
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310  (fixed https URL)
        data = json.load(response)
    icons = {}
    for name in ICON_NAMES:
        entry = _resolve(data, _iconify_name(name))
        if not entry or not _safe_body(entry["body"]):
            raise SystemExit(f"Iconify has no usable icon for {name!r}")
        icons[name] = entry["body"]
    _FILE.write_text(json.dumps(icons, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return len(icons)


if __name__ == "__main__":
    print(f"saved {update()} icons to {_FILE.name}")
