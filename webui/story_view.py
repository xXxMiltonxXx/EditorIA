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

import hashlib
import html
import os

import streamlit as st

from app.config import config
from app.models.schema import VideoParams
from app.services import characters, higgsfield, story
from webui import channels_view, icons, jobs, photo_paste, sheet_split
from webui.channels_view import card_title, note

DEFAULT_STYLE = "3D cartoon, Pixar style, warm cinematic lighting"
SECONDS = (15, 30, 45, 60, 90)
SECTION = "workspace_section"
DEFAULT_SECTION = "episode"
# (group, ((section id, icon), ...)) in the order the sidebar shows them.
NAVIGATION = (
    ("Nav Create", (("episode", "bolt"), ("stories", "auto_stories"))),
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


@st.cache_data(ttl=1800, show_spinner=False)
def _model_prices(key_hint: str) -> dict:
    """What each model costs this account, asked to Higgsfield once per connected key.

    ``{"image": {key: (usd per image, available)}, "video": {key: (usd per clip, available)}}``
    """
    try:
        client = higgsfield.Client()
    except higgsfield.HiggsfieldError:
        return {"image": {}, "video": {}}
    images = {
        key: client.quote(model.endpoint, higgsfield.image_request(key, "scene", None, "9:16"))
        for key, model in higgsfield.IMAGE_MODELS.items()
    }
    videos = {
        key: client.quote(model.endpoint, higgsfield.video_request(key, "https://example.com/frame.png", "motion", 5))
        for key, model in higgsfield.VIDEO_MODELS.items()
    }
    return {"image": images, "video": videos}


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
    rows = []
    for kind, catalog, unit in (("image", higgsfield.IMAGE_MODELS, tr("Story Per Image")),
                                ("video", higgsfield.VIDEO_MODELS, tr("Story Per Clip"))):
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
    if actions[1].button(
        tr("Story Train") if character.get("status") != characters.STATUS_READY else tr("Story Retrain"),
        key=f"train-{selected}", type="primary", use_container_width=True,
        disabled=not can_train, help=reason or tr("Story Train Help"),
    ):
        jobs.start_job(f"train-{selected}", tr("Story Training"), lambda report: characters.train(selected))
        st.rerun()
    if training and connected:
        _watch_training(tr, selected)
    elif characters.needs_retraining(character):
        st.info(tr("Story Retrain Hint"))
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


def _pick_model(tr, kind: str, catalog: dict, prices: dict, unit: str, default: str) -> str:
    """A model selector whose options carry the price for this account. Returns the model key."""
    setting = f"story_{kind}_model"
    current = st.session_state.get(setting) or config.ui.get(setting) or default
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
        if kind == "image" and not model.reference:
            label += f" · {tr('Story Model No Reference')}"
        keys.append(key)
        labels.append(label)
    if current not in keys:
        current = keys[0]
    # The labels change when prices arrive: a key derived from them keeps the choice valid.
    widget = f"{setting}-{hashlib.sha1('|'.join(labels).encode()).hexdigest()[:8]}"
    picked = st.selectbox(tr(f"Story {kind.title()} Model"), labels, index=keys.index(current), key=widget)
    chosen = keys[labels.index(picked)] if picked in labels else current
    if chosen != (config.ui.get(setting) or default):
        config.ui[setting] = chosen
        config.save_config()
    st.session_state[setting] = chosen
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
        columns = st.columns([1, 2])
        seconds = columns[0].selectbox(tr("Video Duration Target"), list(SECONDS), key="story_seconds",
                                       format_func=lambda v: f"{v} s")
        style = columns[1].text_input(tr("Story Style"), key="story_style")

        _step(4, tr("Episode Step Visuals"), tr("Episode Step Visuals Help"))
        if not connected:
            row = st.columns([3, 1.3], vertical_alignment="center")
            row[0].caption(tr("Episode Needs Higgsfield"))
            row[1].button(tr("Episode Go Connections"), key="episode_go_connections", use_container_width=True,
                          on_click=_go, args=("connections",))
        image_model = _pick_model(tr, "image", higgsfield.IMAGE_MODELS, prices["image"], tr("Story Per Image"),
                                  higgsfield.DEFAULT_IMAGE_MODEL)
        animated = st.toggle(tr("Story Animate"), key="story_animated", help=tr("Story Animate Help"))
        video_model = higgsfield.DEFAULT_VIDEO_MODEL
        if animated:
            video_model = _pick_model(tr, "video", higgsfield.VIDEO_MODELS, prices["video"], tr("Story Per Clip"),
                                      higgsfield.DEFAULT_VIDEO_MODEL)

    scenes = story.scene_count_for(int(seconds))
    image_price = prices["image"].get(image_model, (None, True))[0]
    video_price = prices["video"].get(video_model, (None, True))[0] if animated else 0.0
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
                (tr("Episode Row Length"), tr("Episode Length Value").format(seconds=int(seconds), scenes=scenes)),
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

                def produce(report):
                    return story.produce(
                        premise, cast, int(seconds), language, style, params, channel_id=cid,
                        animated=bool(animated), progress=report,
                        on_written=lambda story_id: jobs.note("oneshot", story_id=story_id),
                        image_model=image_model, video_model=video_model,
                    )

                jobs.start_job("oneshot", tr("Story One Shot Running"), produce)
                st.session_state["awaiting-oneshot"] = True
                st.rerun()
            if st.button(
                tr("Story Write Button"), key="story_write", use_container_width=True,
                disabled=not has_premise or busy,
                help=tr("Story Write Help") if has_premise else tr("Story Needs Premise"),
            ):
                def write(report):
                    report(0.2, tr("Story Writing"))
                    written = story.write(premise, cast, int(seconds), language, style, channel_id=cid,
                                          image_model=image_model, video_model=video_model)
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
        details.append(tr("Story Extras") + ": " + "; ".join(f"{e['name']} ({e['description']})" for e in current["extras"]))
    if current.get("locations"):
        details.append(tr("Story Locations") + ": " + "; ".join(f"{e['name']} ({e['description']})" for e in current["locations"]))
    for line in details:
        st.caption(line)

    image_label = higgsfield.image_model(current.get("image_model")).label
    video_label = higgsfield.video_model(current.get("video_model")).label
    animate_key = f"animate-{story_id}"
    st.session_state.setdefault(animate_key, bool(current.get("animated")))
    animated = st.toggle(f"{tr('Story Animate')} · {video_label}", key=animate_key, help=tr("Story Animate Help"))
    pending = [s for s in current["scenes"] if not s.get("image")]
    pending_videos = [s for s in current["scenes"] if animated and not s.get("video")]
    needs_drawing = bool(pending or pending_videos)
    estimate = _story_estimate(
        story_id, len(pending), sum(1 for s in current["scenes"] if not s.get("video")), animated,
        f"{current.get('image_model')}|{current.get('video_model')}", current,
    ) if connected and needs_drawing else None
    busy = (jobs.any_running(f"scenes-{story_id}") or jobs.any_running(f"render-{story_id}")
            or jobs.any_running("oneshot"))
    price = f" {_price(estimate.get('total'))}" if estimate else ""
    actions = st.columns(2)
    if actions[0].button(
        tr("Story Draw All").format(count=len(pending)) + price, key=f"draw-all-{story_id}",
        use_container_width=True, disabled=not connected or busy or not needs_drawing,
        help=tr("Story Draw All Help").format(model=image_label) if connected else tr("Story Needs Connection"),
    ):
        def draw(report):
            scenes = story.get(story_id)["scenes"]
            for index, scene in enumerate(scenes):
                report(index / len(scenes), f"{index + 1}/{len(scenes)}")
                if not scene.get("image"):
                    story.generate_image(story_id, scene["id"])
                if animated and not story.get(story_id)["scenes"][index].get("video"):
                    story.animate(story_id, scene["id"])
            return story_id

        jobs.start_job(f"scenes-{story_id}", tr("Story Drawing"), draw)
        st.rerun()
    # One button finishes the episode: it draws what is missing, then makes the video.
    blocked = needs_drawing and not connected
    if actions[1].button(
        (tr("Story Finish") + price) if needs_drawing else tr("Story Render"),
        key=f"render-{story_id}", type="primary", use_container_width=True,
        disabled=blocked or busy, help=tr("Story Needs Connection") if blocked else tr("Story Finish Help"),
        icon=":material/bolt:" if needs_drawing else ":material/movie:",
    ):
        params = _base_params()
        jobs.start_job(f"render-{story_id}", tr("Story Rendering"),
                       lambda report: story.complete(story_id, params, animated, report))
        st.rerun()
    jobs.render_jobs(f"scenes-{story_id}", tr)
    jobs.render_jobs(f"render-{story_id}", tr)
    jobs.render_jobs("oneshot", tr)

    if current.get("task_id"):
        from webui import editor_view

        done = st.columns([3, 1.3], vertical_alignment="center")
        done[0].success(tr("Story Done"))
        done[1].button(tr("Editor Open"), key=f"open-editor-{story_id}", icon=":material/edit:",
                       use_container_width=True, on_click=editor_view.open_editor, args=(current["task_id"],))

    grid = st.columns(2, gap="medium")
    for index, scene in enumerate(current["scenes"], start=1):
        with grid[(index - 1) % 2]:
            with st.container(border=True, key=f"scene-{scene['id']}"):
                left, right = st.columns([1, 2.1])
                with left:
                    media = scene.get("video") or scene.get("image")
                    if scene.get("video") and os.path.isfile(scene["video"]):
                        st.video(scene["video"])
                    elif media and os.path.isfile(media):
                        st.image(media, use_container_width=True)
                    else:
                        st.markdown(f'<div class="mpt-scene-empty">{index:02d}</div>', unsafe_allow_html=True)
                    if scene.get("location"):
                        st.caption(f":material/location_on: {scene['location']}")
                with right:
                    narration = st.text_area(tr("Story Narration"), scene["narration"], key=f"nar-{scene['id']}", height=80)
                    visual = st.text_area(tr("Story Visual"), scene["visual"], key=f"vis-{scene['id']}", height=80)
                    if (narration, visual) != (scene["narration"], scene["visual"]):
                        story.update_scene(story_id, scene["id"], narration=narration, visual=visual)
                    if scene.get("error"):
                        st.caption(f":material/warning: {scene['error']}")
                    buttons = st.columns(2)
                    if buttons[0].button(
                        tr("Story Redraw") if scene.get("image") else tr("Story Draw"),
                        key=f"draw-{scene['id']}", use_container_width=True, disabled=not connected or busy,
                    ):
                        jobs.start_job(f"scenes-{story_id}-{scene['id']}", tr("Story Drawing"),
                                       lambda report, sid=scene["id"], again=bool(scene.get("image")):
                                       story.generate_image(story_id, sid, regenerate=again))
                        st.rerun()
                    if buttons[1].button(
                        tr("Story Animate One"), key=f"anim-{scene['id']}", use_container_width=True,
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
