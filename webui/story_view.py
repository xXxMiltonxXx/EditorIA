"""The channel workspace: characters, knowledge and episodes as one set.

A sidebar on the left picks the channel and one section at a time; the main
area shows that section only, so every screen has one job:

- Create: "New episode" (the idea, who is in it, the format, how it is drawn,
  and a summary with the price before any click) and "Stories" (the channel's
  storyboards).
- The channel: characters (with a photo of each side), bible, places, sources
  and memory.
- Set-up: connections (Higgsfield and the model that writes).

Paid steps (designing a character, drawing or animating scenes, the one-click
episode) always show the Higgsfield estimate first and run only on an
explicit click. Long work runs in background jobs (``webui.jobs``).
"""

from __future__ import annotations

import functools
import hashlib
import html
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import streamlit as st

from app.config import config
from app.models.schema import VideoParams
from app.services import channels, characters, higgsfield, story
from app.utils import utils
from webui import channels_view, icons, jobs, media_picker, photo_paste, sheet_split
from webui.channels_view import card_title, note

DEFAULT_STYLE = "3D cartoon, Pixar style, warm cinematic lighting"
SECONDS = (15, 30, 45, 60, 90, 120, 180, 300)
SECTION = "workspace_section"
DEFAULT_SECTION = "episode"
# (group, ((section id, icon), ...)) in the order the sidebar shows them.
NAVIGATION = (
    ("Nav Create", (("episode", "bolt"), ("queue", "playlist_play"), ("farm", "hub"), ("stories", "auto_stories"))),
    ("Nav Channel", (("characters", "person"), ("bible", "menu_book"), ("places", "location_on"),
                     ("sources", "library_books"), ("memory", "psychology"))),
    ("Nav Setup", (("connections", "link"),)),
)
SECTIONS = tuple(section for _, items in NAVIGATION for section, _ in items)
_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


# --- helpers -------------------------------------------------------------------------------


def _money(value: float) -> str:
    """A price with the cents that matter: $0.36, but $0.006 for an image that costs less than a cent."""
    if value >= 0.1 or value == 0:
        return f"${value:.2f}"
    text = f"{value:.3f}"
    if text == "0.000":
        return "<$0.001"
    return "$" + (text[:-1] if text.endswith("0") else text)


def _price(value) -> str:
    return f"≈ {_money(value)}" if isinstance(value, (int, float)) else "≈ ?"


def _go(section: str) -> None:
    st.session_state[SECTION] = section


@st.cache_data(ttl=600, show_spinner=False)
def _cached_estimate(endpoint: str, payload_key: str, _payload: dict) -> float | None:
    try:
        return higgsfield.Client().estimate(endpoint, _payload)
    except higgsfield.HiggsfieldError:
        return None


@st.cache_data(ttl=600, show_spinner=False)
def _story_estimate(story_id: str, images: int, videos: int, animate: bool, models: str, _story: dict):
    """Cached per story, pending counts and models: one estimate call, not one per rerun."""
    try:
        return story.estimate(_story, higgsfield.Client(), animate=animate)
    except higgsfield.HiggsfieldError:
        return None


@st.cache_data(ttl=600, show_spinner=False)
def _animation_cost(story_id: str, signature: str, _story: dict):
    """What animating the scenes without a clip costs, cached until the story or its video model changes."""
    try:
        return story.animation_cost(_story, higgsfield.Client())
    except higgsfield.HiggsfieldError:
        return None


def _progress(tr):
    """Wrap a job's ``report`` so its stages read as sentences.

    The services report short stage names ("voice", "3/13"). They are put
    into words here, before the job starts: its thread cannot translate.
    """
    stages = {name: tr(f"Story Stage {name}") for name in
              ("writing", "voice", "voices", "subtitles", "scenes", "clips", "final", "done")}
    scene = tr("Story Stage scene")

    def wrap(report):
        def tell(value, message=""):
            count = str(message).split("/")
            if len(count) == 2 and all(part.isdigit() for part in count):
                message = scene.format(number=count[0], total=count[1])
            report(value, stages.get(message, message))
        return tell

    return wrap


@st.cache_data(ttl=1800, show_spinner=False)
def _model_prices(key_hint: str) -> dict:
    """What each model costs this account, asked to Higgsfield once per connected key.

    ``{"image": {key: (usd per image, available)}, "video": {key: (usd per clip, available)}}``
    """
    if not higgsfield.is_configured():
        return {"image": {}, "video": {}}

    def quote(item):
        kind, key, model = item
        endpoint = model.endpoint
        if kind == "image":
            sample = ["https://example.com/face.png", "https://example.com/body.png"][:model.photos]
            payload = higgsfield.image_request(key, "scene", None, "9:16", image_urls=sample)
            endpoint = model.endpoint_for(bool(sample))
        else:
            payload = higgsfield.video_request(key, "https://example.com/frame.png", "motion", 5)
        try:
            return kind, key, higgsfield.Client().quote(endpoint, payload)
        except higgsfield.HiggsfieldError:
            return kind, key, (None, True)

    items = [("image", key, model) for key, model in higgsfield.IMAGE_MODELS.items()]
    items += [("video", key, model) for key, model in higgsfield.VIDEO_MODELS.items()]
    prices: dict = {"image": {}, "video": {}}
    # Dozens of models: asked side by side, the whole list takes a couple of seconds.
    with ThreadPoolExecutor(max_workers=8) as pool:
        for kind, key, answer in pool.map(quote, items):
            prices[kind][key] = answer
    return prices


@st.cache_data(show_spinner=False, max_entries=500)
def _image_size(path: str, modified: float) -> str:
    """"1080 × 1920" for a picture on disk ("" when it cannot be read)."""
    from PIL import Image

    try:
        with Image.open(path) as image:
            return f"{image.width} × {image.height}"
    except (OSError, ValueError):
        return ""


def _base_params() -> VideoParams:
    """The studio's voice, subtitle and music choices, reused for stories."""
    values = {"video_subject": "story"}
    for name in VideoParams.model_fields:
        if name in config.ui and name != "video_subject":
            values[name] = config.ui[name]
    try:
        return VideoParams(**values)
    except Exception:
        safe = {}
        for key, value in values.items():
            try:
                VideoParams(video_subject="story", **{key: value})
                safe[key] = value
            except Exception:
                continue
        return VideoParams(**{"video_subject": "story", **safe})


def _step(number: int, title: str, help_text: str = "") -> None:
    extra = f"<small>{html.escape(help_text)}</small>" if help_text else ""
    st.markdown(
        f'<div class="mpt-step"><span>{number}</span><b>{html.escape(title)}</b>{extra}</div>',
        unsafe_allow_html=True,
    )


# --- sidebar -------------------------------------------------------------------------------


def _channel_stories(channel: dict) -> list[dict]:
    return [item for item in story.list_stories() if item.get("channel_id") == channel["id"]]


def _render_nav(tr, channel: dict, section: str) -> None:
    counts = {
        "stories": len(_channel_stories(channel)),
        "characters": len(characters.list_characters(channel["id"])),
        "places": len(channel["places"]),
        "sources": len(channel["documents"]),
        "memory": len(channel["episodes"]),
    }
    for group, items in NAVIGATION:
        st.markdown(f'<div class="mpt-nav-group">{html.escape(tr(group))}</div>', unsafe_allow_html=True)
        for item, icon in items:
            label = tr("Section " + item)
            if item in counts:
                label += f"  ·  {counts[item]}"
            st.button(label, key=f"nav-{item}", icon=f":material/{icon}:", use_container_width=True,
                      on_click=_go, args=(item,), type="primary" if item == section else "secondary")
    connected = higgsfield.is_configured()
    writer_ok = channels_view.writer_ready()
    st.markdown(
        '<div class="mpt-nav-status">'
        f'<span class="{"is-on" if connected else "is-off"}">Higgsfield · '
        f'{html.escape(tr("Story Connected") if connected else tr("Nav Not Connected"))}</span>'
        f'<span class="{"is-on" if writer_ok else "is-off"}">{html.escape(tr("Nav Writer"))} · '
        f'{html.escape(channels_view.writer_label())}</span></div>',
        unsafe_allow_html=True,
    )


# --- connections ----------------------------------------------------------------------------


def _rejection(key_id: str, secret: str, tr) -> str:
    """Why the keys were refused, with the shape of what was pasted (never the keys)."""
    shape = higgsfield.describe_keys(key_id, secret)
    lines = [tr("Story Keys Rejected")]
    if shape["same"]:
        lines.append(tr("Story Keys Hint Same"))
    elif shape["secret_is_uuid"]:
        lines.append(tr("Story Keys Hint Secret Is Id"))
    elif not shape["id_is_uuid"]:
        lines.append(tr("Story Keys Hint Id Shape").format(length=shape["id_length"]))
    lines.append(tr("Story Keys Shape").format(id_length=shape["id_length"], secret_length=shape["secret_length"]))
    lines.append(tr("Story Keys Hint Secret Once"))
    return "\n\n".join(lines)


def _save_keys(key_id: str, secret: str, tr) -> None:
    """Check the keys with Higgsfield, then save them encrypted."""
    if not higgsfield.credential_candidates(key_id, secret):
        shape = higgsfield.describe_keys(key_id, secret)
        st.session_state["higgsfield_flash"] = (
            "error", tr("Story Keys Hint Same") if shape["same"] else tr("Story Keys Both Needed"))
        return
    try:
        accepted, reason = higgsfield.connect(key_id, secret)
    except higgsfield.HiggsfieldError as exc:
        st.session_state["higgsfield_flash"] = ("error", str(exc))
        return
    if accepted is False:
        st.session_state["higgsfield_flash"] = ("error", _rejection(key_id, secret, tr))
        return
    _cached_estimate.clear()
    _story_estimate.clear()
    _model_prices.clear()
    if accepted and reason:
        st.session_state["higgsfield_flash"] = ("warning", tr("Story Keys Saved No Balance"))
    elif accepted:
        st.session_state["higgsfield_flash"] = ("success", tr("Story Keys Saved"))
    else:
        st.session_state["higgsfield_flash"] = ("warning", tr("Story Keys Unchecked").format(reason=reason))


def _keys_form(tr, form_key: str) -> None:
    # The fields always start empty: a saved key is never sent back to the
    # browser, so nobody at this screen (or a browser extension) can read it.
    with st.form(form_key, border=False, clear_on_submit=True):
        key_id = st.text_input("API Key ID", type="password", autocomplete="off")
        secret = st.text_input("API Key Secret", type="password", autocomplete="new-password")
        st.caption(tr("Story Keys Combined Hint"))
        if st.form_submit_button(tr("Story Save Keys"), type="primary", use_container_width=True):
            _save_keys(key_id, secret, tr)
            st.rerun()


def _render_higgsfield(tr) -> None:
    higgsfield.protect_saved_credentials()  # keys saved by an older version get encrypted
    connected = higgsfield.is_configured()
    card_title("Higgsfield", "lock" if connected else None)
    st.caption(tr("Story Higgsfield What"))
    flash = st.session_state.pop("higgsfield_flash", None)
    if flash:
        getattr(st, flash[0])(flash[1])
    address = str(st.get_option("server.address") or "")
    if address not in _LOCAL_HOSTS:
        st.warning(tr("Story Network Warning"))
    if not connected:
        st.info(tr("Story Subscription Note"))
        st.markdown(tr("Story Connection Steps").format(url=higgsfield.CONSOLE_URL))
        _keys_form(tr, "higgsfield_keys")
        return
    st.markdown(
        f'<div class="mpt-doc"><b>API Key ID {html.escape(higgsfield.key_hint())}</b>'
        f'<span>{html.escape(tr("Story Keys Encrypted") if higgsfield.keys_encrypted() else tr("Story Keys Plain"))}</span></div>',
        unsafe_allow_html=True,
    )
    st.caption(tr("Story Keys Safe") if higgsfield.keys_encrypted() else tr("Story Keys Plain Help"))
    st.caption(tr("Story Balance Note").format(url=higgsfield.CONSOLE_URL))
    if higgsfield.keys_from_environment():
        st.caption(tr("Story Keys From Environment"))
    else:
        with st.popover(tr("Story Change Keys"), use_container_width=True):
            _keys_form(tr, "higgsfield_keys_change")
            if st.button(tr("Story Disconnect"), key="higgsfield_disconnect", use_container_width=True):
                higgsfield.forget_credentials()
                st.rerun()


def _render_price_list(tr) -> None:
    """Every model of the catalog with its price for the connected account."""
    card_title(tr("Story Models Title"))
    if not higgsfield.is_configured():
        note(tr("Story Models Need Connection"))
        return
    prices = _model_prices(higgsfield.key_hint())
    for kind, catalog, unit, title in (
        ("image", higgsfield.IMAGE_MODELS, tr("Story Per Image"), tr("Story Models Images")),
        ("video", higgsfield.VIDEO_MODELS, tr("Story Per Clip"), tr("Story Models Videos")),
    ):
        rows = []
        for key, model in catalog.items():
            price, available = prices[kind].get(key, (None, True))
            if not available:
                value = tr("Story Model Unavailable")
            elif price is None:
                value = "≈ ?"
            else:
                value = f"≈ {_money(price)} {unit}"
            rows.append(
                f'<div class="mpt-doc"><b>{icons.svg("image" if kind == "image" else "movie")}{html.escape(model.label)}</b>'
                f'<span>{html.escape(value)}</span></div>'
            )
        with st.expander(title.format(count=len(rows)), expanded=kind == "image"):
            st.markdown("".join(rows), unsafe_allow_html=True)
    st.caption(tr("Story Models Help"))


def _render_connections(tr) -> None:
    left, right = st.columns(2, gap="large")
    with left:
        with st.container(border=True, key="connection_higgsfield"):
            _render_higgsfield(tr)
        with st.container(border=True, key="connection_models"):
            _render_price_list(tr)
    with right:
        with st.container(border=True, key="connection_writer"):
            card_title(tr("Writer Model"), "edit_note")
            channels_view.render_writer_model(tr)


# --- characters ----------------------------------------------------------------------------


def _status_badge(character: dict, tr) -> str:
    labels = {
        characters.STATUS_READY: ("mpt-tag", tr("Story Status Ready")),
        characters.STATUS_TRAINING: ("mpt-tag mpt-tag--ghost", tr("Story Status Training")),
        characters.STATUS_FAILED: ("mpt-tag mpt-tag--ghost", tr("Story Status Failed")),
    }
    css, label = labels.get(character.get("status"), ("mpt-tag mpt-tag--ghost", tr("Story Status Draft")))
    return f'<span class="{css}">{html.escape(label)}</span>'


def _side_labels(tr) -> dict:
    return {
        "front": tr("Story Side Front"), "left": tr("Story Side Left"), "right": tr("Story Side Right"),
        "back": tr("Story Side Back"), "body": tr("Story Side Body"),
    }


@st.fragment(run_every="12s")
def _watch_training(tr, character_id: str) -> None:
    """Training runs at Higgsfield for minutes: ask again by itself and refresh when it ends."""
    try:
        character = characters.refresh(character_id)
    except (higgsfield.HiggsfieldError, characters.CharacterError) as exc:
        st.caption(str(exc))
        return
    if character.get("status") != characters.STATUS_TRAINING:
        st.rerun(scope="app")
    st.caption(f":material/hourglass_top: {tr('Story Training Now')}")


def _render_sides(tr, character: dict) -> None:
    """The character sheet: one photo per side, then any other reference photo."""
    cid = character["id"]
    side_labels = _side_labels(tr)
    sides = characters.view_paths(character)
    st.caption(tr("Story Sides Help").format(done=len(sides), total=len(characters.VIEWS)))
    # Keyed so the stylesheet gives the five slots one shape, whatever each photo's.
    grid = st.container(key=f"side-grid-{cid}").columns(len(characters.VIEWS))
    for column, view in zip(grid, characters.VIEWS):
        with column:
            # The label sits on top so the five slots line up with or without a photo.
            st.markdown(f'<div class="mpt-side-label">{html.escape(side_labels[view])}</div>',
                        unsafe_allow_html=True)
            if view in sides:
                st.image(sides[view], use_container_width=True)
                if st.button("", icon=":material/close:", key=f"side-del-{cid}-{view}",
                             help=tr("Story Remove Photo"), use_container_width=True):
                    characters.remove_photo(cid, os.path.basename(sides[view]))
                    st.rerun()
            else:
                st.markdown('<div class="mpt-side-empty">+</div>', unsafe_allow_html=True)

    others = [path for path in characters.photo_paths(character) if path not in sides.values()]
    if others:
        st.caption(tr("Story Other Photos"))
        grid = st.columns(6)
        for index, path in enumerate(others[:24]):
            with grid[index % 6]:
                st.image(path, use_container_width=True)
                if st.button("", icon=":material/close:", key=f"photo-del-{cid}-{index}",
                             help=tr("Story Remove Photo"), use_container_width=True):
                    characters.remove_photo(cid, os.path.basename(path))
                    st.rerun()

    with st.container(border=True, key=f"photo-add-{cid}"):
        card_title(tr("Story Add Photos"))
        # Options are plain labels: the side they map to is looked up afterwards.
        options = [side_labels[view] for view in characters.VIEWS] + [tr("Story Side Other")]
        missing = next((side_labels[view] for view in characters.VIEWS if view not in sides), options[-1])
        nonce = st.session_state.get(f"photos-nonce-{cid}", 0)
        side_key = f"photo-side-{cid}-{nonce}"
        st.session_state.setdefault(side_key, missing)
        pick, paste = st.columns([1, 2], vertical_alignment="bottom")
        picked = pick.selectbox(tr("Story Photo Side"), options, key=side_key)
        nonce_key = f"photos-nonce-{cid}"
        with paste:
            # Ctrl+V (or the button) saves a copied image on the side chosen at the left.
            photo_paste.render(
                tr, cid, {label: view for view, label in side_labels.items()},
                lambda: f"photo-side-{cid}-{st.session_state.get(nonce_key, 0)}", nonce_key,
            )
        uploads = st.file_uploader(
            tr("Story Character Photos"), type=["jpg", "jpeg", "png", "webp"], accept_multiple_files=True,
            key=f"photos-{cid}-{nonce}", help=tr("Story Character Photos Help"),
        )
        if st.button(tr("Story Add Photos"), key=f"add-photos-{cid}", use_container_width=True,
                     disabled=not uploads):
            view = next((view for view in characters.VIEWS if side_labels[view] == picked), "")
            for index, item in enumerate(uploads):
                # A side holds one photo: the first file takes it, the rest are extra references.
                characters.add_photo(cid, item.name, item.getvalue(), view if index == 0 else "")
            st.session_state[f"photos-nonce-{cid}"] = nonce + 1
            st.rerun()


_EDIT_FIELDS = ("name", "description", "style", "voice")


def _edit_key(character_id: str, field: str) -> str:
    return f"character-edit-{character_id}-{field}"


def _save_character(character_id: str, kinds: dict) -> None:
    values = {field: st.session_state.get(_edit_key(character_id, field), "") for field in _EDIT_FIELDS}
    kind = kinds.get(st.session_state.get(_edit_key(character_id, "kind")), "character")
    try:
        characters.update(character_id, kind=kind, **values)
    except characters.CharacterError as exc:
        st.session_state["character_flash"] = str(exc)


def _render_character_editor(tr, character: dict) -> None:
    """Name, type, look and style of a character. Editing the text is free: no new training."""
    cid = character["id"]
    kinds = {tr("Story Kind Character"): "character", tr("Story Kind Person"): "person"}
    kind_labels = {value: label for label, value in kinds.items()}
    describe_key = f"describe-{cid}"
    described = jobs.job(describe_key)
    if described.get("state") == "done" and described.get("result"):
        # Before the field is drawn: the proposal goes into it for the user to review and save.
        st.session_state[_edit_key(cid, "description")] = described["result"]
        st.session_state[f"character-edit-open-{cid}"] = True
        jobs.forget(describe_key)
    busy = jobs.any_running(describe_key)
    opened = bool(st.session_state.get(f"character-edit-open-{cid}")) or busy or described.get("state") == "failed"
    with st.expander(tr("Story Edit Character"), icon=":material/edit:", expanded=opened):
        for field in _EDIT_FIELDS:
            st.session_state.setdefault(_edit_key(cid, field), character.get(field) or "")
        st.session_state.setdefault(_edit_key(cid, "kind"), kind_labels.get(character.get("kind"), next(iter(kinds))))
        st.text_input(tr("Story Character Name"), key=_edit_key(cid, "name"))
        st.radio(tr("Story Kind"), list(kinds), key=_edit_key(cid, "kind"), horizontal=True)
        st.text_area(tr("Story Character Description"), key=_edit_key(cid, "description"), height=90,
                     help=tr("Story Character Description Help"))
        has_photos = bool(character.get("photos"))
        if st.button(
            tr("Story Describe"), key=f"character-describe-{cid}", icon=":material/auto_awesome:",
            use_container_width=True, disabled=not has_photos or busy,
            help=tr("Story Describe Help") if has_photos else tr("Story Needs Photos"),
        ):
            st.session_state[f"character-edit-open-{cid}"] = True
            jobs.start_job(describe_key, tr("Story Describing"), lambda report: characters.describe(cid))
            st.rerun()
        jobs.render_jobs(describe_key, tr)
        st.text_input(tr("Story Character Style"), key=_edit_key(cid, "style"),
                      placeholder="3D cartoon, Pixar style")
        st.text_input(tr("Story Character Voice"), key=_edit_key(cid, "voice"),
                      placeholder="a small boy's high-pitched, playful voice", help=tr("Story Character Voice Help"))
        changed = any(
            (st.session_state.get(_edit_key(cid, field)) or "").strip() != (character.get(field) or "").strip()
            for field in _EDIT_FIELDS
        ) or kinds.get(st.session_state.get(_edit_key(cid, "kind"))) != character.get("kind", "character")
        st.caption(tr("Story Edit Character Help"))
        st.button(
            tr("Story Save Character") if changed else tr("Channel Saved"), key=f"character-save-{cid}",
            type="primary", use_container_width=True, disabled=not changed,
            icon=None if changed else ":material/check:", on_click=_save_character, args=(cid, kinds),
        )
        flash = st.session_state.pop("character_flash", None)
        if flash:
            st.error(flash)


def _render_character(tr, selected: str) -> None:
    connected = higgsfield.is_configured()
    character = characters.get(selected)
    training = character.get("status") == characters.STATUS_TRAINING
    kind_label = tr("Story Kind Person") if character.get("kind") == "person" else tr("Story Kind Character")
    st.markdown(
        f"#### {html.escape(character['name'])} {_status_badge(character, tr)} "
        f'<span class="mpt-tag mpt-tag--ghost">{html.escape(kind_label)}</span>',
        unsafe_allow_html=True,
    )
    if character.get("description"):
        st.caption(character["description"])
    if character.get("error"):
        st.caption(character["error"])
    _render_character_editor(tr, character)

    # A photo that is a whole sheet of views is better split into one photo per side.
    sheet_split.render(tr, character, _side_labels(tr))
    _render_sides(tr, character)
    photos = characters.photo_paths(character)

    designs_key = f"designs-{selected}"
    payload = characters.design_payload(character)
    design_price = _cached_estimate(higgsfield.SOUL_ENDPOINT, str(payload), payload) if connected else None
    actions = st.columns(2)
    if actions[0].button(
        f"{tr('Story Design Character')} {_price(design_price) if connected else ''}",
        key=f"design-{selected}", use_container_width=True, disabled=not connected,
        help=tr("Story Design Help") if connected else tr("Story Needs Connection"),
    ):
        jobs.start_job(designs_key, tr("Story Designing"), lambda report: characters.design(selected))
        st.rerun()
    can_train = connected and bool(photos) and not training
    reason = None
    if not connected:
        reason = tr("Story Needs Connection")
    elif training:
        reason = tr("Story Training Now")
    elif not photos:
        reason = tr("Story Needs Photos")
    # Training is the most expensive click of the app and cannot be undone: the
    # price is on the button and it only starts after a second, explicit click.
    training_price = _money(higgsfield.SOUL_ID_TRAINING_USD)
    trained = character.get("status") == characters.STATUS_READY
    label = f"{tr('Story Retrain') if trained else tr('Story Train')} ≈ {training_price}"
    with actions[1].popover(label, use_container_width=True, disabled=not can_train,
                            help=reason or tr("Story Train Help")):
        st.markdown(tr("Story Train Cost").format(price=training_price))
        if sheet_split.find_sheet(character):
            st.warning(tr("Story Train Sheet Warning"))
        elif trained and not characters.needs_retraining(character):
            st.warning(tr("Story Train Same Photos"))
        st.caption(tr("Story Train Photos Count").format(count=len(photos)))
        if st.button(
            tr("Story Train Confirm").format(price=training_price), key=f"train-{selected}", type="primary",
            use_container_width=True, disabled=not can_train, help=reason,
        ):
            jobs.start_job(f"train-{selected}", tr("Story Training"), lambda report: characters.train(selected))
            st.rerun()
    if training and connected:
        _watch_training(tr, selected)
    elif characters.needs_retraining(character):
        st.info(tr("Story Retrain Hint").format(price=training_price))
    st.caption(f":material/photo_library: {tr('Story Train Optional')}")
    design_job = jobs.job(designs_key)
    if design_job.get("state") == "done" and design_job.get("result"):
        st.caption(tr("Story Pick Designs"))
        grid = st.columns(4)
        for index, path in enumerate(design_job["result"]):
            with grid[index % 4]:
                st.image(path, use_container_width=True)
                if st.button(tr("Story Keep"), key=f"keep-{selected}-{index}", use_container_width=True):
                    characters.keep_design(selected, path)
                    st.rerun()
    jobs.render_jobs(f"train-{selected}", tr)
    jobs.render_jobs(designs_key, tr)
    with st.popover(tr("Story Delete Character"), use_container_width=True):
        st.caption(tr("Story Delete Character Help"))
        if st.button(tr("Channel Delete Confirm"), key=f"character-delete-{selected}", type="primary"):
            characters.delete(selected)
            st.session_state.pop("story_character", None)
            st.session_state.pop("story_cast_channel", None)
            st.rerun()


def _render_characters(tr, channel: dict) -> None:
    library = characters.list_characters(channel["id"])
    kinds = {tr("Story Kind Character"): "character", tr("Story Kind Person"): "person"}
    listing, detail = st.columns([1, 2.4], gap="large")
    selected = None
    with listing:
        if library:
            ids = [item["id"] for item in library]
            names = {item["id"]: item["name"] for item in library}
            current = st.session_state.get("story_character")
            if st.session_state.get("story_character_pick") not in ids:
                st.session_state["story_character_pick"] = current if current in ids else ids[0]
            selected = st.radio(
                tr("Story Characters"), ids, format_func=lambda cid: names.get(cid, cid),
                key="story_character_pick", label_visibility="collapsed",
            )
            st.session_state["story_character"] = selected
        with st.expander(tr("Story New Character"), expanded=not library):
            with st.form("new_character", border=False, clear_on_submit=True):
                name = st.text_input(tr("Story Character Name"), placeholder="Pituzo")
                kind = st.radio(tr("Story Kind"), list(kinds))
                description = st.text_area(
                    tr("Story Character Description"), height=80,
                    placeholder="8-year-old boy, curly brown hair, yellow t-shirt, mischievous smile",
                    help=tr("Story Character Description Help"),
                )
                style = st.text_input(tr("Story Character Style"), placeholder="3D cartoon, Pixar style")
                if st.form_submit_button(tr("Story Create Character"), use_container_width=True):
                    if name.strip():
                        created = characters.create(name, description, style, channel["id"],
                                                    kinds.get(kind, "character"))
                        st.session_state["story_character"] = created["id"]
                        st.session_state.pop("story_cast_channel", None)  # the cast takes the new character in
                        st.rerun()
                    st.warning(tr("Story Character Needs Name"))
    with detail:
        if selected:
            _render_character(tr, selected)
        else:
            note(tr("Story No Characters"))


# --- new episode ----------------------------------------------------------------------------


def _open_written_story(job_key: str) -> None:
    """Show the story this tab asked for as soon as it exists, once.

    Only the tab that started the job follows it: jobs are shared, and another
    tab (or a reload) must keep the story it had open.
    """
    waiting_key = f"awaiting-{job_key}"
    if not st.session_state.get(waiting_key):
        return
    item = jobs.job(job_key)
    result = item.get("result")
    story_id = item.get("story_id") or (result if isinstance(result, str) else "")
    if isinstance(result, dict):
        story_id = result.get("story_id") or story_id
    if story_id and st.session_state.get(f"opened-{job_key}") != story_id:
        st.session_state[f"opened-{job_key}"] = story_id
        st.session_state["story_id"] = story_id
        st.session_state[SECTION] = "stories"  # the storyboard is where the new story is seen
    if item.get("state") in ("done", "failed"):
        st.session_state[waiting_key] = False


def _voiced_models() -> set[str]:
    """The video models that can make the characters speak in the language of the videos."""
    language = config.ui.get("video_language") or ""
    return {key for key, model in higgsfield.VIDEO_MODELS.items() if model.voices(language)}


def _shots_for_budget(tr, wanted: int, image_price, clip_price, key: str) -> tuple[int, int | None]:
    """The optional budget of one spoken video: how many shots fit. Returns (shots to show, shots to ask for).

    With no budget the length decides, as always. With one, the video gets
    only the shots that fit: a budget never lengthens a video.
    """
    budget = st.number_input(tr("Story Video Budget"), min_value=0.0, max_value=100.0, value=0.0, step=0.5,
                             key=key, help=tr("Story Video Budget Help"))
    if budget <= 0:
        return wanted, None
    per_shot = None if image_price is None or clip_price is None else image_price + clip_price
    fit = story.shots_within(budget, per_shot, wanted)
    if fit is None:
        st.warning(tr("Story Video Budget Short").format(
            price=_price(per_shot * 3) if per_shot else tr("Episode Price Unknown")), icon=":material/warning:")
        return wanted, None
    st.caption(tr("Story Video Budget Fits").format(shots=fit, seconds=fit * story.SECONDS_PER_SHOT,
                                                    price=_price(fit * per_shot)))
    return fit, fit


def _model_options(tr, kind: str, prices: dict, current: str, only: set | None = None) -> tuple[list[str], list[str]]:
    """The models of a kind as (keys, labels); each label carries the price for this account."""
    catalog = higgsfield.IMAGE_MODELS if kind == "image" else higgsfield.VIDEO_MODELS
    if only is not None:
        catalog = {key: model for key, model in catalog.items() if key in only}
    unit = tr("Story Per Image") if kind == "image" else tr("Story Per Clip")
    keys, labels = [], []
    for key, model in catalog.items():
        price, available = prices.get(key, (None, True))
        if not available and key != current:
            continue  # Higgsfield does not open this model to the account
        label = model.label
        if not available:
            label += f" — {tr('Story Model Unavailable')}"
        elif price is not None:
            label += f" — ≈ {_money(price)} {unit}"
        if kind == "image":
            how = "Photos" if model.photos else "Trained" if model.reference else "No Reference"
            label += f" · {tr(f'Story Model {how}')}"
        keys.append(key)
        labels.append(label)
    return keys, labels


def _model_select(tr, kind: str, prices: dict, current: str, key_prefix: str, disabled: bool = False,
                  container=None, only: set | None = None) -> str:
    """A model selector. Type in it to filter the list. Returns the chosen model key."""
    keys, labels = _model_options(tr, kind, prices, current, only)
    if current not in keys:
        current = keys[0]
    # The labels change when prices arrive: a key derived from them keeps the choice valid.
    widget = f"{key_prefix}-{hashlib.sha1('|'.join(labels + [current]).encode()).hexdigest()[:8]}"
    picked = (container or st).selectbox(
        tr(f"Story {kind.title()} Model"), labels, index=keys.index(current), key=widget, disabled=disabled,
        help=tr("Story Model Help"),
    )
    return keys[labels.index(picked)] if picked in labels else current


def _pick_model(tr, kind: str, catalog: dict, prices: dict, unit: str, default: str,
                only: set | None = None) -> str:
    """The model for new episodes, remembered for the next one. Returns the model key."""
    setting = f"story_{kind}_model"
    current = st.session_state.get(setting) or config.ui.get(setting) or default
    if current not in catalog or (only is not None and current not in only):
        current = default
    chosen = _model_select(tr, kind, prices, current, setting, only=only)
    if chosen != (config.ui.get(setting) or default):
        config.ui[setting] = chosen
        config.save_config()
    st.session_state[setting] = chosen
    return chosen


def _aspect_labels(tr) -> dict:
    return {aspect: tr("Aspect " + aspect) for aspect in story.ASPECTS}


def _pick_aspect(tr, container) -> str:
    """The shape of new episodes, remembered for the next one."""
    labels = _aspect_labels(tr)
    saved = st.session_state.get("story_aspect") or config.ui.get("story_aspect") or story.ASPECTS[0]
    if saved not in labels:
        saved = story.ASPECTS[0]
    st.session_state.setdefault("story_aspect_pick", labels[saved])
    if st.session_state["story_aspect_pick"] not in labels.values():
        st.session_state["story_aspect_pick"] = labels[saved]
    picked = container.selectbox(tr("Story Aspect"), list(labels.values()), key="story_aspect_pick")
    chosen = next(aspect for aspect, label in labels.items() if label == picked)
    if chosen != (config.ui.get("story_aspect") or story.ASPECTS[0]):
        config.ui["story_aspect"] = chosen
        config.save_config()
    st.session_state["story_aspect"] = chosen
    return chosen


def _render_episode(tr, channel: dict) -> None:
    cid = channel["id"]
    library = characters.list_characters(cid)
    known = [item["id"] for item in library]
    # The cast starts with the whole channel and follows the channel when it changes.
    if st.session_state.get("story_cast_channel") != cid or "story_cast" not in st.session_state:
        st.session_state["story_cast"] = list(known)
        st.session_state["story_cast_channel"] = cid
    else:
        st.session_state["story_cast"] = [item for item in st.session_state["story_cast"] or [] if item in known]
    # A restored draft already holds these values: a default as well makes
    # Streamlit warn that the widget got two initial values.
    if st.session_state.get("story_seconds") not in SECONDS:
        st.session_state["story_seconds"] = 30
    st.session_state.setdefault("story_style", DEFAULT_STYLE)
    connected = higgsfield.is_configured()
    prices = _model_prices(higgsfield.key_hint()) if connected else {"image": {}, "video": {}}

    form, summary = st.columns([1.75, 1], gap="large")
    with form:
        _step(1, tr("Episode Step Idea"), tr("Episode Step Idea Help"))
        premise = st.text_area(tr("Story Premise"), height=110, key="story_premise",
                               placeholder=tr("Story Premise Placeholder"), label_visibility="collapsed")
        from webui import trends_view

        cast_profiles = [
            f"{item['name']} ({item.get('description') or ''})".strip()
            for item in library if item["id"] in st.session_state["story_cast"]
        ]
        trends_view.render_trends_picker(tr, "story_premise", "story", cast_profiles)

        _step(2, tr("Episode Step Cast"), tr("Episode Step Cast Help"))
        if library:
            cast = st.multiselect(
                tr("Story Cast"), known,
                format_func=lambda item: next((i["name"] for i in library if i["id"] == item), item),
                key="story_cast", label_visibility="collapsed",
            )
        else:
            cast = []
            row = st.columns([3, 1.3], vertical_alignment="center")
            row[0].caption(tr("Story No Characters"))
            row[1].button(tr("Episode Go Characters"), key="episode_go_characters", use_container_width=True,
                          on_click=_go, args=("characters",))

        _step(3, tr("Episode Step Format"), tr("Episode Step Format Help"))
        tellers = {"narrator": tr("Story Speech Narrator"), "characters": tr("Story Speech Characters")}
        if st.session_state.get("story_speech") not in tellers.values():
            st.session_state["story_speech"] = tellers["narrator"]
        told_by = st.radio(tr("Story Speech"), list(tellers.values()), key="story_speech", horizontal=True,
                           help=tr("Story Speech Help"))
        speech = next(name for name, label in tellers.items() if label == told_by)
        spoken = speech == "characters"
        columns = st.columns([1, 1.6, 2])
        seconds = columns[0].selectbox(tr("Video Duration Target"), list(SECONDS), key="story_seconds",
                                       format_func=lambda v: f"{v} s")
        aspect = _pick_aspect(tr, columns[1])
        style = columns[2].text_input(tr("Story Style"), key="story_style")

        _step(4, tr("Episode Step Visuals"), tr("Episode Step Visuals Help"))
        if not connected:
            row = st.columns([3, 1.3], vertical_alignment="center")
            row[0].caption(tr("Episode Needs Higgsfield"))
            row[1].button(tr("Episode Go Connections"), key="episode_go_connections", use_container_width=True,
                          on_click=_go, args=("connections",))
        image_model = _pick_model(tr, "image", higgsfield.IMAGE_MODELS, prices["image"], tr("Story Per Image"),
                                  higgsfield.DEFAULT_IMAGE_MODEL)
        video_model = higgsfield.DEFAULT_VIDEO_MODEL
        if spoken:
            # The voices are made inside each clip: every scene is animated, with a model that has sound.
            animated = True
            st.caption(tr("Story Speech Animated"))
            video_model = _pick_model(tr, "video", higgsfield.VIDEO_MODELS, prices["video"], tr("Story Per Clip"),
                                      higgsfield.DEFAULT_VIDEO_MODEL, only=_voiced_models())
        else:
            animated = st.toggle(tr("Story Animate"), key="story_animated", help=tr("Story Animate Help"))
            if animated:
                video_model = _pick_model(tr, "video", higgsfield.VIDEO_MODELS, prices["video"], tr("Story Per Clip"),
                                          higgsfield.DEFAULT_VIDEO_MODEL)

    scenes = story.shot_count_for(int(seconds)) if spoken else story.scene_count_for(int(seconds))
    image_price = prices["image"].get(image_model, (None, True))[0]
    video_price = prices["video"].get(video_model, (None, True))[0] if animated else 0.0
    if spoken and connected:
        # A spoken clip is longer than the one the price list asks about, and sound can cost more.
        endpoint, request = story.spoken_clip_request(video_model, aspect)
        video_price = _cached_estimate(endpoint, f"{video_model}|{aspect}|spoken", request)
    shots = None
    if spoken:
        scenes, shots = _shots_for_budget(tr, scenes, image_price, video_price, "story_video_budget")
    total = None
    if image_price is not None and video_price is not None:
        total = round((image_price + video_price) * scenes, 3)
    has_premise = bool(premise.strip())
    busy = jobs.any_running("write") or jobs.any_running("oneshot")
    language = config.ui.get("video_language") or ""
    names = ", ".join(item["name"] for item in library if item["id"] in cast) or tr("Episode No Cast")

    with summary:
        with st.container(border=True, key="episode_summary"):
            card_title(tr("Episode Summary"))
            rows = [
                (tr("Channel"), channel["name"]),
                (tr("Episode Row Writer"), channels_view.writer_label()),
                (tr("Story Characters"), names),
                (tr("Story Speech"), told_by),
                (tr("Episode Row Length"), tr("Episode Length Value").format(seconds=int(seconds), scenes=scenes)),
                (tr("Story Aspect"), _aspect_labels(tr)[aspect]),
                (tr("Episode Row Images"),
                 f"{higgsfield.image_model(image_model).label} · "
                 + (_price(image_price * scenes) if image_price is not None else tr("Episode Price Unknown"))),
            ]
            if animated:
                rows.append((tr("Episode Row Animation"),
                             f"{higgsfield.video_model(video_model).label} · "
                             + (_price(video_price * scenes) if video_price is not None else tr("Episode Price Unknown"))))
            st.markdown(
                '<div class="mpt-summary">' + "".join(
                    f"<div><span>{html.escape(label)}</span><b>{html.escape(str(value))}</b></div>"
                    for label, value in rows
                ) + (f'<div class="is-total"><span>{html.escape(tr("Episode Row Total"))}</span>'
                     f'<b>{html.escape(_price(total) if connected else tr("Episode Price Unknown"))}</b></div>')
                + "</div>",
                unsafe_allow_html=True,
            )
            reason = None
            if not has_premise:
                reason = tr("Story Needs Premise")
            elif not connected:
                reason = tr("Story Needs Connection")
            if st.button(
                f"{tr('Story One Shot')} {_price(total) if connected else ''}".strip(),
                key="story_oneshot", type="primary", use_container_width=True,
                disabled=bool(reason) or busy, help=reason or tr("Story One Shot Help"),
                icon=":material/bolt:",
            ):
                params = _base_params()

                tell = _progress(tr)

                def produce(report):
                    return story.produce(
                        premise, cast, int(seconds), language, style, params, channel_id=cid,
                        animated=bool(animated), progress=tell(report),
                        on_written=lambda story_id: jobs.note("oneshot", story_id=story_id),
                        image_model=image_model, video_model=video_model, aspect=aspect,
                        on_scene=lambda scene_id: jobs.note("oneshot", scene_id=scene_id), speech=speech,
                        workers=story.SCENE_WORKERS, shots=shots,
                    )

                jobs.start_job("oneshot", tr("Story One Shot Running"), produce)
                st.session_state["awaiting-oneshot"] = True
                st.rerun()
            if st.button(
                tr("Story Write Button"), key="story_write", use_container_width=True,
                disabled=not has_premise or busy,
                help=tr("Story Write Help") if has_premise else tr("Story Needs Premise"),
            ):
                writing = tr("Story Writing")  # translated here: the job's thread has no session to read the language from

                def write(report):
                    report(0.2, writing)
                    written = story.write(premise, cast, int(seconds), language, style, aspect=aspect,
                                          channel_id=cid, image_model=image_model, video_model=video_model,
                                          speech=speech, shots=shots)
                    written["animated"] = bool(animated)
                    return story.save(written)["id"]

                jobs.start_job("write", tr("Story Writing"), write)
                st.session_state["awaiting-write"] = True
                st.rerun()
            if reason:
                st.caption(f"ⓘ {reason}")
            jobs.render_jobs("write", tr)
            jobs.render_jobs("oneshot", tr)


# --- stories and storyboard -------------------------------------------------------------------


def _story_state(item: dict, tr) -> str:
    scenes = item.get("scenes") or []
    drawn = sum(1 for scene in scenes if scene.get("image") or scene.get("video"))
    if item.get("task_id"):
        state = tr("Story State Video")
    elif scenes and drawn == len(scenes):
        state = tr("Story State Drawn")
    elif drawn:
        state = tr("Story State Partly").format(done=drawn, total=len(scenes))
    else:
        state = tr("Story State Draft")
    return f"{len(scenes)} {tr('Story Scenes Word')} · {state}"


def _render_story_list(tr, channel: dict) -> None:
    saved = _channel_stories(channel)
    if not saved:
        note(tr("Story None Saved"))
        st.button(tr("Story First Episode"), key="stories_go_episode", type="primary", on_click=_go, args=("episode",))
        return
    for item in saved[:40]:
        row = st.columns([6, 1.2], vertical_alignment="center")
        row[0].markdown(
            f'<div class="mpt-doc"><b>{icons.svg("movie" if item.get("task_id") else "draft")}{html.escape(item["title"])}</b>'
            f'<span>{html.escape(_story_state(item, tr))}</span></div>',
            unsafe_allow_html=True,
        )
        if row[1].button(tr("Story Open"), key=f"open-story-{item['id']}", use_container_width=True):
            st.session_state["story_id"] = item["id"]
            st.rerun()


def _scenes_in_progress(story_id: str) -> set[str]:
    """The scenes of a story that a running job is drawing or animating right now."""
    active = set()
    single = f"scenes-{story_id}-"
    for key, item in jobs.running().items():
        whole = key in (f"scenes-{story_id}", f"render-{story_id}") or (
            key == "oneshot" and item.get("story_id") == story_id)
        if whole and item.get("scene_id"):
            active.add(item["scene_id"])
        elif key.startswith(single):
            active.add(key[len(single):].removesuffix("-v"))
    return active


def _render_story_settings(tr, current: dict, prices: dict, busy: bool) -> None:
    """How this story is drawn: shape, models and style. A change is saved at once."""
    story_id = current["id"]
    aspects = _aspect_labels(tr)
    now = {
        "aspect": current.get("aspect") if current.get("aspect") in aspects else story.ASPECTS[0],
        "image_model": higgsfield.image_model(current.get("image_model")).key,
        "video_model": story.clip_model(current).key,
        "style": (current.get("style") or "").strip(),
        "transition": story.transition_of(current),
    }
    library = {item["id"]: item["name"] for item in characters.list_characters(current.get("channel_id") or None)}
    now["characters"] = [item for item in current.get("characters") or [] if item in library]
    transitions = {name: tr(f"Story Transition {name or 'Cut'}") for name in story.TRANSITIONS}
    with st.expander(tr("Story Settings"), icon=":material/tune:"):
        top = st.columns([1, 2])
        aspect_key = f"set-{story_id}-aspect"
        if st.session_state.get(aspect_key) not in aspects.values():
            st.session_state[aspect_key] = aspects[now["aspect"]]
        picked = top[0].selectbox(tr("Story Aspect"), list(aspects.values()), key=aspect_key, disabled=busy)
        style_key = f"set-{story_id}-style"
        st.session_state.setdefault(style_key, now["style"])
        style = top[1].text_input(tr("Story Style"), key=style_key, disabled=busy)
        models = st.columns(2)
        transition_key = f"set-{story_id}-transition"
        if st.session_state.get(transition_key) not in transitions.values():
            st.session_state[transition_key] = transitions[now["transition"]]
        cut = st.selectbox(tr("Story Transition"), list(transitions.values()), key=transition_key, disabled=busy,
                           help=tr("Story Transition Help"))
        cast_key = f"set-{story_id}-cast"
        if cast_key not in st.session_state:
            st.session_state[cast_key] = list(now["characters"])
        cast = st.multiselect(tr("Story Settings Cast"), list(library), key=cast_key, disabled=busy,
                              format_func=lambda item: library.get(item, item), help=tr("Story Settings Cast Help"))
        chosen = {
            "characters": list(cast),
            "aspect": next(aspect for aspect, label in aspects.items() if label == picked),
            "transition": next(name for name, label in transitions.items() if label == cut),
            "style": style.strip()[:300],
            "image_model": _model_select(tr, "image", prices["image"], now["image_model"],
                                         f"set-{story_id}-image", busy, models[0]),
            "video_model": _model_select(tr, "video", prices["video"], now["video_model"],
                                         f"set-{story_id}-video", busy, models[1],
                                         only=_voiced_models() if story.speaks(current) else None),
        }
        st.caption(tr("Story Settings Help"))
    changes = {name: value for name, value in chosen.items() if value != now[name]}
    if changes and not busy:
        story.update_settings(story_id, **changes)
        st.rerun()


@st.cache_data(show_spinner=False, max_entries=500)
def _clip_summary(path: str, modified: float) -> tuple[float, bool] | None:
    """Length of a scene's clip and whether it carries sound, read once per file."""
    try:
        return story.clip_info(path)
    except story.StoryError:
        return None


def _open_folder(folder: str) -> None:
    """Show a folder of this app in the computer's file explorer.

    Only folders inside the app's storage are opened: the path comes from a
    story, and a button must not become a way to open anything else.
    """
    target = os.path.abspath(folder)
    root = os.path.abspath(utils.storage_dir())
    if not target.startswith(root + os.sep) or not os.path.isdir(target):
        return
    try:
        if sys.platform.startswith("win"):
            os.startfile(target)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", target])
        elif os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
            subprocess.Popen(["xdg-open", target])
    except OSError:
        pass


def _render_finished_video(tr, current: dict) -> None:
    """The finished video, playable here, with where its file is."""
    from webui import editor_view

    story_id = current["id"]
    # Joined by hand: asking for a task's folder creates it, and looking must not leave empty folders behind.
    folder = os.path.join(utils.task_dir(), os.path.basename(str(current["task_id"])))
    final = os.path.join(folder, "final-1.mp4")
    with st.container(border=True, key=f"final-{story_id}"):
        if not os.path.isfile(final):
            st.warning(tr("Story Final Missing"), icon=":material/warning:")
            return
        player, about = st.columns([1, 2.4], gap="medium")
        player.video(final)
        with about:
            st.success(tr("Story Done"), icon=":material/check_circle:")
            summary = _clip_summary(final, os.path.getmtime(final))
            if summary:
                st.caption(tr("Story Final About").format(seconds=round(summary[0])))
            st.caption(tr("Story File Where"))
            st.code(final, language=None, wrap_lines=True)
            row = st.columns(2)
            row[0].button(tr("Story Open Folder"), key=f"open-final-{story_id}", icon=":material/folder_open:",
                          use_container_width=True, on_click=_open_folder, args=(folder,))
            row[1].button(tr("Editor Open"), key=f"open-editor-{story_id}", icon=":material/edit:",
                          use_container_width=True, on_click=editor_view.open_editor, args=(current["task_id"],))


def _render_likeness(tr, current: dict, drawer) -> None:
    """How the chosen image model keeps the characters: their photos, a trained Soul ID or nothing."""
    cast = []
    for character_id in current.get("characters") or []:
        try:
            cast.append(characters.get(character_id))
        except characters.CharacterError:
            continue
    if drawer.photos:
        sent = [tr("Story Likeness Count").format(name=item["name"], count=len(characters.reference_photos(
            item, min(story.MAX_REFERENCE_PHOTOS, drawer.photos)))) for item in cast if item.get("photos")]
        missing = [item["name"] for item in cast if not item.get("photos")]
        if sent:
            st.caption(f":material/photo_library: {tr('Story Likeness Photos').format(people='; '.join(sent))}")
        if missing or not cast:
            st.caption(f":material/warning: {tr('Story Likeness No Photos').format(people=', '.join(missing) or '—')}")
    elif drawer.reference:
        trained = [item["name"] for item in cast
                   if item.get("status") == characters.STATUS_READY and item.get("reference_id")]
        st.caption(f":material/face: {tr('Story Likeness Trained').format(people=', '.join(trained) or '—')}")
    else:
        st.caption(f":material/warning: {tr('Story Likeness None')}")


def _who(entry: dict, detail: str | None) -> str:
    """A character of the story on one line: name, how the image model is told ("the boy") and the detail."""
    tag = f' = "{entry["tag"]}"' if entry.get("tag") else ""
    return f"{entry.get('name', '')}{tag}" + (f" ({detail})" if detail else "")


def _text_revision(current: dict) -> int:
    """Changes when the writer rewrites the story, so the scene boxes are new boxes.

    A text box is known by its key, and the browser keeps what it was showing:
    with the same key the boxes kept the old text after a rewrite and saved it
    back over the new one. A new key is a new box that shows what was written.
    """
    return int((current.get("rewritten_at") or 0) * 1000)


def _channel_material(tr, current: dict) -> str:
    """What of the channel goes to the writer, so nobody wonders whether it is used."""
    channel_id = current.get("channel_id") or ""
    try:
        channel = channels.get(channel_id) if channel_id else None
    except channels.ChannelError:
        channel = None
    if channel is None:
        return tr("Story Rewrite No Channel")
    bible = sum(1 for field in channels.BIBLE_FIELDS if (channel.get(field) or "").strip())
    memory = sum(1 for episode in channel["episodes"] if episode.get("ref") != current["id"])
    return tr("Story Rewrite Material").format(
        channel=channel["name"], bible=bible, fields=len(channels.BIBLE_FIELDS), places=len(channel["places"]),
        sources=len(channel["documents"]), memory=memory)


def _render_rewrite(tr, current: dict, busy: bool) -> bool:
    """Write the story again with the writing model: only its pictures, or all of it. True while it runs."""
    story_id = current["id"]
    key = f"rewrite-{story_id}"
    running = jobs.any_running(key)
    ready = channels_view.writer_ready()
    writer = channels_view.writer_label()
    stages = {"reading": tr("Story Rewrite Stage Reading"),
              "writing": tr("Story Rewrite Stage Writing").format(writer=writer),
              "saving": tr("Story Rewrite Stage Saving")}

    def start(work, label: str, whole: bool = False) -> None:
        def run(report):
            done = work(story_id, progress=lambda value, stage="": report(value, stages.get(stage, "")))
            return {"scenes": len(done["scenes"]), "whole": whole}

        jobs.forget(key)
        jobs.start_job(key, label, run)
        st.rerun()

    row = st.columns([2, 3], vertical_alignment="center")
    with row[0].popover(tr("Story Rewrite"), icon=":material/auto_fix_high:", use_container_width=True,
                        disabled=busy or running or not ready,
                        help=None if ready else tr("Story Rewrite Needs Writer")):
        st.caption(_channel_material(tr, current))
        st.markdown(f"**{tr('Story Rewrite Visuals')}**")
        st.caption(tr("Story Rewrite Visuals Help"))
        if st.button(tr("Story Rewrite Visuals Button"), key=f"rewrite-btn-{story_id}", icon=":material/image:",
                     use_container_width=True):
            start(story.rewrite_visuals, tr("Story Rewriting"))
        st.markdown(f"**{tr('Story Rewrite Whole')}**")
        st.caption(tr("Story Rewrite Whole Help"))
        drawn = sum(1 for scene in current["scenes"] if scene.get("image") or scene.get("video"))
        if drawn:
            st.warning(tr("Story Rewrite Whole Warning").format(count=drawn), icon=":material/warning:")
        tellers = {"narrator": tr("Story Speech Narrator"), "characters": tr("Story Speech Characters")}
        told_by = st.radio(tr("Story Speech"), list(tellers.values()), key=f"rewrite-speech-{story_id}",
                           index=1 if story.speaks(current) else 0, horizontal=True, help=tr("Story Speech Help"))
        speech = next(name for name, label in tellers.items() if label == told_by)
        if st.button(tr("Story Rewrite Whole Button"), key=f"rewrite-all-{story_id}", icon=":material/edit_note:",
                     type="primary", use_container_width=True):
            start(functools.partial(story.rewrite_story, speech=speech), tr("Story Rewriting Whole"), whole=True)
    row[1].caption(tr("Story Rewrite Note").format(writer=writer))
    jobs.render_jobs(key, tr)
    finished = jobs.job(key)
    if finished.get("state") == "done" and isinstance(finished.get("result"), dict):
        result = finished["result"]
        done = st.columns([5, 1.2], vertical_alignment="center")
        done[0].success(
            tr("Story Rewrite Done Whole" if result.get("whole") else "Story Rewrite Done").format(
                count=result.get("scenes"), writer=writer), icon=":material/check_circle:")
        if done[1].button(tr("Story Dismiss"), key=f"rewrite-seen-{story_id}", use_container_width=True):
            jobs.forget(key)
            st.rerun()
    return running


def _close_story() -> None:
    st.session_state.pop("story_id", None)


def _render_storyboard(tr, current: dict) -> None:
    story_id = current["id"]
    connected = higgsfield.is_configured()
    top = st.columns([1.3, 5], vertical_alignment="center")
    top[0].button(tr("Story Back"), key="story_back", icon=":material/arrow_back:", use_container_width=True,
                  on_click=_close_story)
    top[1].markdown(f"#### {html.escape(current['title'])}")
    details = []
    if current.get("hook_title"):
        details.append(f"{tr('Hook Title')}: {current['hook_title']}")
    if current.get("extras"):
        details.append(tr("Story Extras") + ": " + "; ".join(
            _who(e, e.get("description")) for e in current["extras"]))
    if current.get("wardrobe"):
        details.append(tr("Story Wardrobe") + ": " + "; ".join(
            _who(e, e.get("outfit")) for e in current["wardrobe"]))
    if current.get("locations"):
        details.append(tr("Story Locations") + ": " + "; ".join(f"{e['name']} ({e['description']})" for e in current["locations"]))
    spoken = story.speaks(current)
    if spoken:
        voices = [f"{entry['name']} ({entry['voice']})"
                  for entry in list(current.get("wardrobe") or []) + list(current.get("extras") or [])
                  if entry.get("voice")]
        if voices:
            details.append(tr("Story Voices") + ": " + "; ".join(voices))
    for line in details:
        st.caption(line)
    if spoken:
        st.info(tr("Story Spoken Note"), icon=":material/record_voice_over:")

    unit = _model_prices(higgsfield.key_hint()) if connected else {"image": {}, "video": {}}
    working = (jobs.any_running(f"scenes-{story_id}") or jobs.any_running(f"render-{story_id}")
               or jobs.any_running("oneshot"))
    rewriting = _render_rewrite(tr, current, working)
    working = working or rewriting
    revision = _text_revision(current)
    _render_story_settings(tr, current, unit, working)
    drawer = higgsfield.image_model(current.get("image_model"))
    image_label = drawer.label
    video_label = story.clip_model(current).label
    _render_likeness(tr, current, drawer)
    drawing = _scenes_in_progress(story_id)
    # What one scene costs, for the buttons that draw or animate a single scene.
    image_unit = unit["image"].get(higgsfield.image_model(current.get("image_model")).key, (None, True))[0]
    video_unit = unit["video"].get(story.clip_model(current).key, (None, True))[0]
    draw_price = f" {_price(image_unit)}" if connected else ""
    animate_price = f" {_price(video_unit)}" if connected else ""
    busy = working
    scenes = current["scenes"]
    outdated = {scene["id"] for scene in story.outdated_scenes(current)}
    no_image = [s for s in scenes if not (s.get("image") or s.get("video"))]
    no_clip = [s for s in scenes if not s.get("video")]
    tell = _progress(tr)

    def watch(job_key: str, phase: str = ""):
        # The storyboard shows which scene is being worked on (and that it is drawn, not animated, on a redraw).
        return lambda scene_id: jobs.note(job_key, scene_id=scene_id, phase=phase)

    images_total = image_unit * len(no_image) if image_unit is not None else None
    clips = _animation_cost(
        story_id, f"{current.get('video_model')}|{'.'.join(s['id'] for s in no_clip)}|"
                  f"{sum(len(s['narration']) for s in no_clip)}", current) if connected and no_clip else None
    animate_total = None
    if clips and clips.get("total") is not None and (images_total is not None or not no_image):
        animate_total = round(clips["total"] + (images_total or 0), 3)
    st.caption(tr("Story Progress").format(
        images=len(scenes) - len(no_image), clips=len(scenes) - len(no_clip), total=len(scenes), model=video_label))
    if outdated:
        st.warning(tr("Story Outdated Scenes").format(count=len(outdated), total=len(scenes), now=image_label),
                   icon=":material/sync_problem:")
    actions = st.columns(3)
    # 1. The pictures that are missing, to look at them before paying for anything else.
    if no_image:
        if actions[0].button(
            tr("Story Draw All").format(count=len(no_image)) + (f" {_price(images_total)}" if connected else ""),
            key=f"draw-all-{story_id}", use_container_width=True, icon=":material/image:",
            disabled=not connected or busy,
            help=tr("Story Draw All Help").format(model=image_label) if connected else tr("Story Needs Connection"),
        ):
            jobs.start_job(f"scenes-{story_id}", tr("Story Drawing"),
                           lambda report: story.prepare(story_id, False, tell(report), workers=story.SCENE_WORKERS,
                                                        on_scene=watch(f"scenes-{story_id}"))["id"])
            st.rerun()
    else:
        # Everything is drawn: the same place draws it all again (a changed character, style or model).
        redraw_total = image_unit * len(scenes) if image_unit is not None else None
        behind = [scene for scene in scenes if scene["id"] in outdated]
        with actions[0].popover(
            tr("Story Redraw All").format(count=len(scenes)) + (f" {_price(redraw_total)}" if connected else ""),
            icon=":material/refresh:", use_container_width=True, disabled=not connected or busy,
            help=None if connected else tr("Story Needs Connection"),
        ):
            st.caption(tr("Story Redraw All Help").format(model=image_label))
            if len(no_clip) < len(scenes):
                st.warning(tr("Story Redraw All Warning").format(count=len(scenes) - len(no_clip)),
                           icon=":material/warning:")
            if behind and len(behind) < len(scenes):
                # Only the scenes that the changed model has not drawn yet: the rest is already as wanted.
                some_total = image_unit * len(behind) if image_unit is not None else None
                ids = [scene["id"] for scene in behind]
                if st.button(tr("Story Redraw Outdated Confirm").format(count=len(behind), total=_price(some_total)),
                             key=f"redraw-outdated-{story_id}", type="primary", use_container_width=True,
                             icon=":material/sync:"):
                    jobs.start_job(f"scenes-{story_id}", tr("Story Drawing"),
                                   lambda report: story.redraw(story_id, tell(report), only=ids,
                                                               on_scene=watch(f"scenes-{story_id}", "draw"))["id"])
                    st.rerun()
            if st.button(tr("Story Redraw All Confirm").format(total=_price(redraw_total)),
                         key=f"redraw-all-{story_id}", type="secondary" if behind and len(behind) < len(scenes) else "primary",
                         use_container_width=True, icon=":material/refresh:"):
                jobs.start_job(f"scenes-{story_id}", tr("Story Drawing"),
                               lambda report: story.redraw(story_id, tell(report),
                                                           on_scene=watch(f"scenes-{story_id}", "draw"))["id"])
                st.rerun()
    # 2. Every scene as an AI clip. It is the expensive step: the price is on the button and it asks again.
    with actions[1].popover(
        tr("Story Animate All").format(count=len(no_clip)) + (f" {_price(animate_total)}" if connected and no_clip else ""),
        icon=":material/movie_filter:", use_container_width=True, disabled=not connected or busy or not no_clip,
        help=None if connected else tr("Story Needs Connection"),
    ):
        st.markdown(tr("Story Animate All Cost").format(
            model=video_label, count=len(no_clip), seconds=clips.get("seconds") if clips else "?",
            total=_price(animate_total)))
        if no_image:
            st.caption(tr("Story Animate All Draws").format(count=len(no_image), price=_price(images_total)))
        st.caption(tr("Story Animate All Help"))
        then_video = st.checkbox(tr("Story Animate Then Video"), value=True, key=f"animate-video-{story_id}")
        if st.button(tr("Story Animate All Confirm").format(total=_price(animate_total)), key=f"animate-all-{story_id}",
                     type="primary", use_container_width=True, icon=":material/movie_filter:"):
            params = _base_params()
            job_key = f"render-{story_id}" if then_video else f"scenes-{story_id}"

            def animate_all(report):
                if then_video:
                    return story.complete(story_id, params, True, tell(report), on_scene=watch(job_key),
                                          workers=story.SCENE_WORKERS)
                return story.prepare(story_id, True, tell(report), on_scene=watch(job_key),
                                     workers=story.SCENE_WORKERS)["id"]

            story.update_settings(story_id, animated=True)
            jobs.start_job(job_key, tr("Story Animating All"), animate_all)
            st.rerun()
    # 3. The video, with what there is: clips where a scene is animated, the picture with camera movement where not.
    animated_scenes = len(scenes) - len(no_clip)
    if spoken:
        # The voices are inside the clips: the video can only be made once every scene is animated,
        # and this button never pays for anything (animating has its own button, with its price).
        if actions[2].button(
            tr("Story Render"), key=f"render-{story_id}", type="primary", use_container_width=True,
            disabled=bool(no_clip) or busy, icon=":material/movie:",
            help=tr("Story Spoken Needs Clips") if no_clip else tr("Story Spoken Render Help"),
        ):
            params = _base_params()
            jobs.start_job(f"render-{story_id}", tr("Story Rendering"),
                           lambda report: story.render(story_id, params, tell(report)))
            st.rerun()
        st.caption(tr("Story Spoken Missing").format(count=len(no_clip)) if no_clip
                   else tr("Story Spoken Ready").format(count=animated_scenes))
    else:
        blocked = bool(no_image) and not connected
        if actions[2].button(
            (tr("Story Finish") + (f" {_price(images_total)}" if connected else "")) if no_image else tr("Story Render"),
            key=f"render-{story_id}", type="primary", use_container_width=True,
            disabled=blocked or busy, help=tr("Story Needs Connection") if blocked else tr("Story Finish Help"),
            icon=":material/bolt:" if no_image else ":material/movie:",
        ):
            params = _base_params()
            jobs.start_job(f"render-{story_id}", tr("Story Rendering"),
                           lambda report: story.complete(story_id, params, False, tell(report),
                                                         on_scene=watch(f"render-{story_id}")))
            st.rerun()
    if spoken:
        pass
    elif animated_scenes == len(scenes):
        st.caption(tr("Story Video Uses Clips").format(count=animated_scenes))
    elif animated_scenes:
        st.caption(tr("Story Video Uses Mixed").format(clips=animated_scenes, stills=len(no_clip)))
    else:
        st.caption(tr("Story Video Uses Stills"))
    jobs.render_jobs(f"scenes-{story_id}", tr)
    jobs.render_jobs(f"render-{story_id}", tr)
    jobs.render_jobs("oneshot", tr)

    if current.get("task_id"):
        _render_finished_video(tr, current)
    scenes_folder = os.path.join(utils.library_dir("stories"), story_id, "scenes")
    if os.path.isdir(scenes_folder):
        where = st.columns([4, 1.2], vertical_alignment="center")
        where[0].caption(f":material/folder: {tr('Story Scenes Where').format(folder=scenes_folder)}")
        where[1].button(tr("Story Open Folder"), key=f"open-scenes-{story_id}", icon=":material/folder_open:",
                        use_container_width=True, on_click=_open_folder, args=(scenes_folder,))

    speakers = []
    if spoken:
        for character_id in current.get("characters") or []:
            try:
                speakers.append(characters.get(character_id)["name"])
            except characters.CharacterError:
                continue
        speakers += [entry["name"] for entry in current.get("extras") or [] if entry.get("name") not in speakers]
    grid = st.columns(2, gap="medium")
    for index, scene in enumerate(current["scenes"], start=1):
        with grid[(index - 1) % 2]:
            with st.container(border=True, key=f"scene-{scene['id']}"):
                left, right = st.columns([1, 2.1])
                with left:
                    if scene["id"] in drawing:
                        # Being drawn or animated right now: say so where the picture will appear.
                        redraw = (jobs.job(f"scenes-{story_id}-{scene['id']}").get("state") == "running"
                                  or jobs.job(f"scenes-{story_id}").get("phase") == "draw")
                        doing = tr("Story Drawing Scene" if redraw or not scene.get("image") else "Story Animating Scene")
                        st.markdown(
                            f'<div class="mpt-scene-loading"><i></i><span>{html.escape(doing)}'
                            '</span></div>', unsafe_allow_html=True)
                    else:
                        picture = scene.get("image") if scene.get("image") and os.path.isfile(scene["image"]) else ""
                        clip = scene.get("video") if scene.get("video") and os.path.isfile(scene["video"]) else ""
                        if picture and clip:
                            # Both exist: each in its own tab, so it is clear which is the picture and which the clip.
                            names = [tr("Story Tab Clip"), tr("Story Tab Image")]
                            clip_box, picture_box = st.tabs(names, key=f"media-{scene['id']}")
                        else:
                            clip_box = picture_box = st.container()
                        if clip:
                            with clip_box:
                                st.video(clip)
                                made = _clip_summary(clip, os.path.getmtime(clip))
                                st.caption(" · ".join(part for part in (
                                    tr("Story Tab Clip"),
                                    tr("Story Clip Seconds").format(seconds=round(made[0])) if made else "",
                                    tr("Story Clip Sound" if made and made[1] else "Story Clip Silent") if made else "",
                                    os.path.basename(clip)) if part))
                        if picture:
                            with picture_box:
                                st.image(picture, use_container_width=True)
                                drawn_with = higgsfield.IMAGE_MODELS.get(scene.get("image_model") or "")
                                st.caption(" · ".join(part for part in (
                                    tr("Story Tab Image"), _image_size(picture, os.path.getmtime(picture)),
                                    drawn_with.label if drawn_with else "", os.path.basename(picture)) if part))
                        if not (picture or clip):
                            st.markdown(f'<div class="mpt-scene-empty">{index:02d}</div>', unsafe_allow_html=True)
                        if scene["id"] in outdated:
                            st.caption(f":material/sync_problem: {tr('Story Scene Outdated').format(now=image_label)}")
                    if scene.get("location"):
                        st.caption(f":material/location_on: {scene['location']}")
                    if scene.get("media_source"):
                        media_picker.credit(tr, scene["media_source"])
                with right:
                    if rewriting:
                        st.markdown(
                            f'<div class="mpt-job is-small"><i></i><div><b>{html.escape(tr("Story Rewriting Scene"))}'
                            '</b></div></div>', unsafe_allow_html=True)
                    if spoken:
                        said_by = scene.get("speaker") or ""
                        choices = speakers if said_by in speakers else [said_by] + speakers
                        picked = st.selectbox(
                            tr("Story Speaker"), choices, index=choices.index(said_by),
                            format_func=lambda name: name or tr("Story Speaker Nobody"),
                            key=f"spk-{scene['id']}-{revision}", disabled=busy,
                            help=(scene.get("delivery") or None))
                        if not busy and picked != said_by:
                            saved = story.update_scene(story_id, scene["id"], speaker=picked)
                            scene = next(item for item in saved["scenes"] if item["id"] == scene["id"])
                    narration = st.text_area(tr("Story Line") if spoken else tr("Story Narration"), scene["narration"],
                                             key=f"nar-{scene['id']}-{revision}", height=80, disabled=busy)
                    visual = st.text_area(tr("Story Visual"), scene["visual"], key=f"vis-{scene['id']}-{revision}",
                                          height=110, disabled=busy, help=tr("Story Visual Help"))
                    if not busy and (narration, visual) != (scene["narration"], scene["visual"]):
                        saved = story.update_scene(story_id, scene["id"], narration=narration, visual=visual)
                        scene = next(item for item in saved["scenes"] if item["id"] == scene["id"])
                    with st.popover(tr("Story Sent Prompt"), icon=":material/visibility:", use_container_width=True):
                        st.caption(tr("Story Sent Prompt Help"))
                        st.code(story.scene_prompt(current, scene), language=None, wrap_lines=True)
                        carried = story.scene_references(current, scene)
                        if carried:
                            st.caption(tr("Story Sent Photos").format(people="; ".join(
                                tr("Story Likeness Count").format(name=item["name"], count=len(item["photos"]))
                                for item in carried)))
                        if spoken:
                            st.caption(tr("Story Sent Clip Help"))
                            st.code(story.spoken_prompt(current, scene), language=None, wrap_lines=True)
                    media = media_picker.pick(
                        tr, f"story_media_{story_id}_{scene['id']}",
                        story.scene_action(current, scene), image_only=spoken, disabled=busy,
                    )
                    if media:
                        path, credit = media
                        try:
                            story.use_scene_media(story_id, scene["id"], path, credit)
                            st.rerun()
                        except story.StoryError as exc:
                            st.error(tr("Media Import Failed").format(error=str(exc)))
                    if scene.get("error"):
                        st.caption(f":material/warning: {scene['error']}")
                    buttons = st.columns(2)
                    draw_label = (tr("Story Redraw") if scene.get("image") else tr("Story Draw")) + draw_price
                    if scene.get("video"):
                        # A new picture leaves the scene's clip behind, and that clip was paid for:
                        # the button asks again and says what is lost.
                        with buttons[0].popover(draw_label, use_container_width=True, disabled=not connected or busy):
                            st.warning(tr("Story Redraw Clip Warning").format(price=animate_price.strip() or "?"),
                                       icon=":material/warning:")
                            redraw_now = st.button(tr("Story Redraw Clip Confirm") + draw_price,
                                                   key=f"draw-{scene['id']}", type="primary", use_container_width=True)
                    else:
                        redraw_now = buttons[0].button(draw_label, key=f"draw-{scene['id']}", use_container_width=True,
                                                       disabled=not connected or busy)
                    if redraw_now:
                        jobs.start_job(f"scenes-{story_id}-{scene['id']}", tr("Story Drawing"),
                                       lambda report, sid=scene["id"], again=bool(scene.get("image")):
                                       story.generate_image(story_id, sid, regenerate=again))
                        st.rerun()
                    if buttons[1].button(
                        tr("Story Animate One") + animate_price, key=f"anim-{scene['id']}",
                        use_container_width=True,
                        disabled=not connected or busy or not scene.get("image"),
                    ):
                        jobs.start_job(f"scenes-{story_id}-{scene['id']}-v", tr("Story Animating"),
                                       lambda report, sid=scene["id"]: story.animate(story_id, sid))
                        st.rerun()


def _open_story(channel: dict) -> dict | None:
    """The story open in this tab, if it still exists and belongs to this channel."""
    story_id = st.session_state.get("story_id")
    try:
        current = story.get(story_id) if story_id else None
    except story.StoryError:
        current = None
    if current and current.get("channel_id") not in ("", None, channel["id"]):
        current = None
    if not current:
        st.session_state.pop("story_id", None)
    return current


def _render_stories(tr, channel: dict) -> None:
    current = _open_story(channel)
    if current:
        _render_storyboard(tr, current)
    else:
        _render_story_list(tr, channel)


# --- view -----------------------------------------------------------------------------------


def _section_head(tr, section: str, channel: dict) -> None:
    st.markdown(
        f'<div class="mpt-section-head"><h3>{html.escape(tr("Section " + section))}</h3>'
        f'<p>{html.escape(tr("Section Help " + section).format(channel=channel["name"]))}</p></div>',
        unsafe_allow_html=True,
    )


def render_stories(tr) -> None:
    nav, main = st.columns([0.24, 1], gap="medium")
    with nav:
        with st.container(border=True, key="channel_nav"):
            channel = channels_view.channel_switcher(tr)
            if channel is None:
                st.caption(tr("Nav Empty"))
            else:
                # Jobs finished by this tab may move it to the storyboard before the nav is drawn.
                _open_written_story("write")
                _open_written_story("oneshot")
                section = st.session_state.get(SECTION)
                if section not in SECTIONS:
                    section = st.session_state[SECTION] = DEFAULT_SECTION
                _render_nav(tr, channel, section)
    with main:
        with st.container(border=True, key="story_board"):
            if channel is None:
                # No channel yet: everything starts by creating one.
                channels_view.render_first_channel(tr)
                return
            channels_view.render_orphans(tr, channel["id"])
            _section_head(tr, section, channel)
            if section == "episode":
                _render_episode(tr, channel)
            elif section == "farm":
                from webui import farm_view

                farm_view.render(tr, channel)
            elif section == "queue":
                from webui import queue_view

                queue_view.render(tr, channel)
            elif section == "stories":
                _render_stories(tr, channel)
            elif section == "characters":
                _render_characters(tr, channel)
            elif section == "bible":
                channels_view.render_bible(tr, channel)
            elif section == "places":
                channels_view.render_places(tr, channel)
            elif section == "sources":
                channels_view.render_sources(tr, channel)
            elif section == "memory":
                channels_view.render_memory(tr, channel)
            else:
                _render_connections(tr)
