"""The interface uses real icons: no emoji, and every icon name exists."""
from __future__ import annotations

import json
import pathlib
import re

import pytest
from streamlit.material_icon_names import ALL_MATERIAL_ICONS

from app.services import trends
from webui import icons

ROOT = pathlib.Path(__file__).parent.parent.parent
WEBUI = ROOT / "webui"
# Pictographs and the dingbats that browsers draw as colour emoji, plus the
# glyphs that used to stand in for an icon (check, cross, back arrow, refresh, dot, play).
EMOJI = re.compile(
    "[\U0001F300-\U0001FAFF\U0001F000-\U0001F2FF☀-➿⬀-⯿⏩-⏿"
    "↻←●▶✅❌️]"
)
# Typographic punctuation inside prose is fine: only pictures are banned.
PROSE = set("→✓✕✗✔✖•…—–·★♪×")
MATERIAL = re.compile(r":material/([a-z0-9_]+):")
ICON_CALL = re.compile(r"icons\.(?:svg|label|streamlit_name)\(\s*[\"']([a-z0-9_]+)[\"']")
SOURCES = sorted(WEBUI.glob("*.py")) + [ROOT / "app" / "services" / "trends.py"]
LOCALES = sorted((WEBUI / "i18n").glob("*.json"))
# Main.py carries Chinese comments with full-width punctuation that is not an emoji.
CODE_ONLY_EMOJI_FILES = {"icons.py"}  # documents the rule above


def _pictures(text: str) -> list[str]:
    return [char for char in EMOJI.findall(text) if char not in PROSE]


@pytest.mark.parametrize("path", SOURCES, ids=lambda path: path.name)
def test_no_emoji_in_the_interface_code(path):
    if path.name in CODE_ONLY_EMOJI_FILES:
        pytest.skip("documents the rule")
    found = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        hits = _pictures(line)
        if hits:
            found[number] = (hits, line.strip()[:80])
    assert not found, f"emoji in {path.name}: {found}"


@pytest.mark.parametrize("path", LOCALES, ids=lambda path: path.stem)
def test_no_emoji_in_the_translations(path):
    table = json.loads(path.read_text(encoding="utf-8"))["Translation"]
    found = {key: value[:60] for key, value in table.items() if _pictures(str(value))}
    assert not found, f"emoji in {path.name}: {found}"


def test_stylesheet_has_no_emoji():
    assert not _pictures((WEBUI / "studio.css").read_text(encoding="utf-8"))


def test_every_material_icon_in_the_code_exists():
    used = set()
    for path in SOURCES:
        if path.name != "icons.py":  # its docstring shows the syntax with a placeholder name
            used |= set(MATERIAL.findall(path.read_text(encoding="utf-8")))
    # Translations may also carry :material/name: in their text.
    for path in LOCALES:
        used |= set(MATERIAL.findall(path.read_text(encoding="utf-8")))
    used |= {icon for icon, _subreddits in trends.GENRES.values()}
    assert used, "the scan found no icons: the pattern is wrong"
    assert not sorted(used - set(ALL_MATERIAL_ICONS)), "unknown Material icons"


def test_every_svg_icon_used_in_html_is_embedded():
    used = set()
    for path in SOURCES:
        if path.name != "icons.py":
            used |= set(ICON_CALL.findall(path.read_text(encoding="utf-8")))
    from webui import story_view

    used |= {icon for _group, items in story_view.NAVIGATION for _section, icon in items}
    used |= {icon for icon, _subreddits in trends.GENRES.values()} & set(icons.ICON_NAMES)
    embedded = set(icons.names())
    assert used and not sorted(used - embedded), f"missing from icons.json: {sorted(used - embedded)}"
    # Every embedded icon is declared (so `python -m webui.icons` rebuilds the same file).
    assert embedded == set(icons.ICON_NAMES)


def test_embedded_icons_are_plain_vector_shapes():
    for name in icons.names():
        body = json.loads((WEBUI / "icons.json").read_text(encoding="utf-8"))[name]
        assert icons._safe_body(body), name
        svg = icons.svg(name)
        assert svg.startswith("<svg ") and svg.endswith("</svg>") and 'aria-hidden="true"' in svg
    assert not icons._safe_body('<path d="M0 0"/><script>alert(1)</script>')
    assert not icons._safe_body('<image href="https://example.com/x.png"/>')
    assert not icons._safe_body('<path onclick="x()" d="M0 0"/>')
    with pytest.raises(KeyError):
        icons.svg("not_an_icon")


def test_the_page_has_a_real_favicon():
    from PIL import Image

    image = Image.open(WEBUI / "favicon.png")
    assert image.size[0] == image.size[1] >= 32
    assert image.getchannel("A").getextrema()[0] == 0  # rounded corners stay transparent


def test_the_emoji_detector_catches_emoji():
    for sample in ("\U0001F3AC video", "go ⚡", "play ▶", "↻", "ok ✅", "map \U0001F4CD"):
        assert _pictures(sample), sample
    assert not _pictures("Settings → LLM · 1 ✓")  # prose punctuation is allowed
