"""The channel's knowledge: sections of the channel workspace.

A channel is one set: its characters, its bible, its places, its sources and
its memory feed every story written for it. ``webui.story_view`` shows one of
these sections at a time, picked in the workspace's sidebar:

- ``channel_switcher``: pick or create the channel everything belongs to;
- ``render_bible``: audience, tone, rules and notes, next to what the writer reads;
- ``render_places``: recurring places and situations with one fixed look;
- ``render_sources``: reference documents and videos (transcribed locally);
- ``render_memory``: the summaries of the episodes already made;
- ``render_writer_model``: which model writes scripts and stories.

``channel_picker`` is the small selector the stock-video studio shows next to
the topic.
"""

from __future__ import annotations

import html
import threading
import time

import streamlit as st

from app.config import config
from app.models.llm_provider import get_llm_provider
from app.services import channels, llm
from webui import icons, jobs

ACTIVE = "active_channel"  # the channel the studio and the stories write for
SWITCHER = "workspace_channel_pick"
WRITER_CHOICES = ("", "claude_code", "anthropic", "openai", "gemini", "deepseek", "openrouter")


def head(number: str, title: str) -> None:
    st.markdown(
        f'<div class="mpt-panel-head"><span class="mpt-panel-head__num">{html.escape(number)}</span>'
        f'<span class="mpt-panel-head__title">{html.escape(title)}</span>'
        '<span class="mpt-panel-head__line"></span></div>',
        unsafe_allow_html=True,
    )


def note(text: str) -> None:
    st.markdown(f'<div class="mpt-empty-note">{html.escape(text)}</div>', unsafe_allow_html=True)


def card_title(text: str, icon: str | None = None) -> None:
    mark = icons.svg(icon, 1.2) if icon else ""
    st.markdown(f'<div class="mpt-card-title">{mark}{html.escape(text)}</div>', unsafe_allow_html=True)


def _labels(items: list[dict]) -> list[str]:
    """Channel names, made unique so a label always maps back to one channel."""
    labels, seen = [], {}
    for item in items:
        name = item["name"]
        seen[name] = seen.get(name, 0) + 1
        labels.append(name if seen[name] == 1 else f"{name} ({seen[name]})")
    return labels


# --- picker used by the stock-video studio ----------------------------------------------------


def channel_picker(tr, key: str) -> str:
    """Select the channel the next script is written for. Returns its id."""
    items = channels.list_channels()
    if not items:
        st.session_state[ACTIVE] = ""
        st.caption(tr("Channel Picker Empty"))
        return ""
    labels = [tr("Channel None")] + _labels(items)
    ids = [""] + [item["id"] for item in items]
    current = st.session_state.get(ACTIVE) or ""
    if key in st.session_state and st.session_state[key] not in labels:
        del st.session_state[key]  # the channel was renamed or deleted
    label = st.selectbox(
        tr("Channel"), labels, index=ids.index(current) if current in ids else 0,
        key=key, help=tr("Channel Help"),
    )
    chosen = ids[labels.index(label)] if label in labels else ""
    st.session_state[ACTIVE] = chosen
    return chosen


# --- the channel everything belongs to ----------------------------------------------------------


def _create_channel(name: str) -> None:
    channel = channels.create(name)
    if len(channels.list_channels()) == 1:
        # The first channel takes in what was made before channels existed.
        channels.adopt_orphans(channel["id"])
    st.session_state[ACTIVE] = channel["id"]
    st.session_state.pop(SWITCHER, None)  # the selector follows the new channel


def _new_channel_form(tr, key: str) -> None:
    with st.form(key, border=False, clear_on_submit=True):
        name = st.text_input(tr("Channel New Name"), placeholder=tr("Channel New Placeholder"))
        if st.form_submit_button(tr("Channel Create"), type="primary", use_container_width=True):
            if name.strip():
                _create_channel(name)
                st.rerun()
            st.warning(tr("Channel Needs Name"))


def render_first_channel(tr) -> None:
    """Shown instead of the workspace while there is no channel yet."""
    head("01", tr("Channel First Title"))
    st.markdown(tr("Channel First Help"))
    _new_channel_form(tr, "channel_first")


def channel_switcher(tr) -> dict | None:
    """The channel selector on top of the sidebar. None when there is no channel."""
    items = channels.list_channels()
    if not items:
        st.session_state[ACTIVE] = ""
        return None
    ids = [item["id"] for item in items]
    labels = _labels(items)
    current = st.session_state.get(ACTIVE)
    if current not in ids:
        current = ids[0]
    if SWITCHER in st.session_state and st.session_state[SWITCHER] not in labels:
        del st.session_state[SWITCHER]  # the channel was renamed or deleted
    label = st.selectbox(tr("Channel"), labels, index=ids.index(current), key=SWITCHER)
    chosen = ids[labels.index(label)] if label in labels else current
    with st.popover(tr("Channel New"), use_container_width=True):
        _new_channel_form(tr, "channel_new")
    st.session_state[ACTIVE] = chosen
    return next(item for item in items if item["id"] == chosen)


def render_orphans(tr, channel_id: str) -> None:
    """Characters and stories made before channels existed must not get lost."""
    lost_characters, lost_stories = channels.orphans()
    if not lost_characters and not lost_stories:
        return
    if len(channels.list_channels()) == 1:
        channels.adopt_orphans(channel_id)  # only one channel: they can only be its own
        st.rerun()
    row = st.columns([4, 1.4], vertical_alignment="center")
    row[0].info(tr("Channel Orphans").format(characters=len(lost_characters), stories=len(lost_stories)))
    if row[1].button(tr("Channel Adopt"), key="channel_adopt", use_container_width=True):
        channels.adopt_orphans(channel_id)
        st.rerun()


# --- bible ----------------------------------------------------------------------------------


def _field_key(channel_id: str, field: str) -> str:
    return f"bible-{channel_id}-{field}"


def _save_bible(channel_id: str) -> None:
    values = {field: st.session_state.get(_field_key(channel_id, field), "")
              for field in ("name", *channels.BIBLE_FIELDS)}
    try:
        channels.update(channel_id, **values)
    except channels.ChannelError as exc:
        st.session_state["channel_flash"] = str(exc)


def render_bible(tr, channel: dict) -> None:
    cid = channel["id"]
    form, preview_column = st.columns([1.5, 1], gap="large")
    with form:
        fields = {
            "name": (tr("Channel Name"), None, 0),
            "audience": (tr("Channel Audience"), tr("Channel Audience Placeholder"), 68),
            "tone": (tr("Channel Tone"), tr("Channel Tone Placeholder"), 68),
            "rules": (tr("Channel Rules"), tr("Channel Rules Placeholder"), 110),
            "notes": (tr("Channel Notes"), tr("Channel Notes Placeholder"), 150),
        }
        for field, (label, placeholder, height) in fields.items():
            key = _field_key(cid, field)
            if key not in st.session_state:
                st.session_state[key] = channel.get(field) or ""
            if height:
                st.text_area(label, key=key, placeholder=placeholder, height=height)
            else:
                st.text_input(label, key=key)
        changed = any(
            (st.session_state.get(_field_key(cid, field)) or "").strip() != (channel.get(field) or "").strip()
            for field in fields
        )
        st.button(
            tr("Channel Save") if changed else tr("Channel Saved"), key="channel_save", type="primary",
            use_container_width=True, disabled=not changed, on_click=_save_bible, args=(cid,),
            icon=None if changed else ":material/check:",
        )
        flash = st.session_state.pop("channel_flash", None)
        if flash:
            st.error(flash)
    with preview_column:
        with st.container(border=True, key="bible_preview"):
            card_title(tr("Channel Preview"))
            topic = st.text_input(tr("Channel Preview Topic"), key=f"channel-preview-{cid}")
            preview = channels.context(cid, topic)
            st.caption(tr("Channel Preview Help").format(chars=len(preview)))
            st.code(preview or "—", language=None, wrap_lines=True, height=360)
        with st.popover(tr("Channel Delete"), use_container_width=True):
            st.caption(tr("Channel Delete Help"))
            if st.button(tr("Channel Delete Confirm"), key="channel_delete", type="primary"):
                channels.delete(cid)
                st.session_state[ACTIVE] = ""
                st.session_state.pop(SWITCHER, None)
                st.rerun()


# --- places and situations --------------------------------------------------------------------


def render_places(tr, channel: dict) -> None:
    cid = channel["id"]
    form, listing = st.columns([1, 1.5], gap="large")
    with form:
        with st.container(border=True, key="place_new"):
            card_title(tr("Channel Place Add"))
            with st.form(f"place-new-{cid}", border=False, clear_on_submit=True):
                name = st.text_input(tr("Channel Place Name"), placeholder=tr("Channel Place Name Placeholder"))
                description = st.text_area(tr("Channel Place Look"), height=90,
                                           placeholder=tr("Channel Place Look Placeholder"))
                if st.form_submit_button(tr("Channel Place Add"), use_container_width=True):
                    try:
                        channels.add_place(cid, name, description)
                        st.rerun()
                    except channels.ChannelError:
                        st.warning(tr("Channel Place Needs Name"))
    with listing:
        if not channel["places"]:
            note(tr("Channel Places Empty"))
        for place in channel["places"]:
            row = st.columns([8, 1], vertical_alignment="top")
            row[0].markdown(
                f'<div class="mpt-episode"><b>{icons.svg("location_on")}{html.escape(place["name"])}</b>'
                f'<p>{html.escape(place.get("description") or "")}</p></div>',
                unsafe_allow_html=True,
            )
            if row[1].button("", icon=":material/close:", key=f"place-del-{place['id']}",
                             help=tr("Channel Place Remove")):
                channels.remove_place(cid, place["id"])
                st.rerun()


# --- sources: documents and videos ----------------------------------------------------------------


def render_sources(tr, channel: dict) -> None:
    cid = channel["id"]
    job_key = f"sources-{cid}"
    form, listing = st.columns([1, 1.5], gap="large")
    with form:
        with st.container(border=True, key="source_new"):
            card_title(tr("Channel Add Sources"))
            nonce = st.session_state.get(f"channel-upload-{cid}", 0)
            uploads = st.file_uploader(
                tr("Channel Sources"), type=list(channels.DOCUMENT_TYPES + channels.VIDEO_TYPES),
                accept_multiple_files=True, key=f"channel-docs-{cid}-{nonce}", label_visibility="collapsed",
            )
            busy = jobs.any_running(job_key)
            if st.button(tr("Channel Add Sources"), key="channel_add_docs", use_container_width=True,
                         disabled=not uploads or busy):
                errors, videos = [], []
                for upload in uploads or []:
                    extension = upload.name.rsplit(".", 1)[-1].lower() if "." in upload.name else ""
                    if extension in channels.VIDEO_TYPES:
                        videos.append((upload.name, upload.getvalue()))
                        continue
                    try:
                        channels.add_document(cid, upload.name, upload.getvalue())
                    except channels.ChannelError as exc:
                        errors.append(f"{upload.name}: {exc}")
                if videos:
                    # Transcribing takes a while: it runs in the background, one video after another.
                    snapshot = dict(config.app)

                    def work(report):
                        for index, (name, data) in enumerate(videos):
                            channels.add_video(
                                cid, name, data, snapshot,
                                lambda value, message="", index=index, name=name: report(
                                    (index + value) / len(videos), f"{name} ({index + 1}/{len(videos)})"),
                            )
                        return len(videos)

                    jobs.start_job(job_key, tr("Channel Transcribing"), work)
                st.session_state[f"channel-upload-{cid}"] = nonce + 1
                st.session_state["channel_doc_errors"] = errors
                st.rerun()
            st.caption(tr("Channel Sources Video Note"))
        for error in st.session_state.pop("channel_doc_errors", []) or []:
            st.error(error)
        jobs.render_jobs(job_key, tr)
    with listing:
        if not channel["documents"]:
            note(tr("Channel Sources Empty"))
        for document in channel["documents"]:
            row = st.columns([8, 1], vertical_alignment="center")
            icon = icons.svg("movie" if document.get("kind") == "video" else "description")
            row[0].markdown(
                f'<div class="mpt-doc"><b>{icon}{html.escape(document["name"])}</b>'
                f'<span>{document["chars"]:,} {html.escape(tr("Channel Characters"))}</span></div>',
                unsafe_allow_html=True,
            )
            if row[1].button("", icon=":material/close:", key=f"channel-doc-del-{document['id']}",
                             help=tr("Channel Remove Document")):
                channels.remove_document(cid, document["id"])
                st.rerun()


# --- writing model --------------------------------------------------------------------------


# The Claude program takes seconds to say whether it is signed in. Asking on
# every page run would freeze every screen, so the answer is kept and renewed
# in the background; only the Connections section ever waits for it.
_CLAUDE_FRESH_SECONDS = 300
# After "Sign in to Claude" the page looks again by itself for this long.
_LOGIN_WAIT_SECONDS = 600
_LOGIN_WAITING = "writer_login_waiting"
_claude = {"cli": None, "status": None, "checked": 0.0, "running": False}
_claude_lock = threading.Lock()


def _check_claude(cli_path: str) -> dict:
    status = llm.claude_auth_status({"claude_code_cli_path": cli_path})
    with _claude_lock:
        _claude.update(cli=cli_path, status=status, checked=time.time(), running=False)
    return status


def _claude_status(cli_path: str, wait: bool = False, max_age: float = _CLAUDE_FRESH_SECONDS) -> dict | None:
    """The last known sign-in status of Claude (None while it is not known yet).

    An answer older than ``max_age`` seconds is renewed: in the background by
    default (the last answer is returned meanwhile), or right now with ``wait``.
    """
    with _claude_lock:
        known = _claude["status"] if _claude["cli"] == cli_path else None
        fresh = known is not None and time.time() - _claude["checked"] < max_age
        start = not fresh and not wait and not _claude["running"]
        if start:
            _claude["running"] = True
    if fresh:
        return known
    if wait:
        return _check_claude(cli_path)
    if start:
        threading.Thread(target=_check_claude, args=(cli_path,), name="claude-status", daemon=True).start()
    return known


def _forget_claude_status() -> None:
    with _claude_lock:
        _claude.update(status=None, checked=0.0)


@st.fragment(run_every="3s")
def _wait_for_claude_login(tr, cli_path: str) -> None:
    """The user is signing in in another window: notice it and refresh the page.

    Signing in happens outside the page (a console window and the browser), so
    nothing tells Streamlit when it is done. While waiting, the status is asked
    again every few seconds in the background, and the whole page reruns as
    soon as Claude answers that it is signed in.
    """
    started = st.session_state.get(_LOGIN_WAITING)
    if not started:
        return
    status = _claude_status(cli_path, max_age=2)
    signed_in = bool(status and status["logged_in"])
    if signed_in or time.time() - started > _LOGIN_WAIT_SECONDS:
        st.session_state.pop(_LOGIN_WAITING, None)
        st.rerun(scope="app")
    st.caption(f":material/hourglass_top: {tr('Writer Claude Waiting')}")


def _provider_label(provider_id: str) -> str:
    provider = get_llm_provider(provider_id)
    return provider.default_label if provider else provider_id


def _set_writer() -> None:
    label = st.session_state.get("writer_pick")
    choice = st.session_state.get("_writer_labels", {}).get(label, "")
    config.app[llm.WRITER_PROVIDER_KEY] = choice
    config.save_config()
    st.session_state.pop("writer_test", None)


def writer_label() -> str:
    """The name of the model that writes scripts and stories right now."""
    return _provider_label(llm.writer_provider() or str(config.app.get("llm_provider") or ""))


def writer_ready() -> bool:
    """False only when the chosen writer is Claude by subscription and it is not signed in."""
    if llm.writer_provider() != "claude_code":
        return True
    status = _claude_status(str(config.app.get("claude_code_cli_path") or ""))
    return status is None or bool(status["installed"] and status["logged_in"])


def render_writer_model(tr) -> None:
    main = str(config.app.get("llm_provider") or "")
    labels = {}
    for choice in WRITER_CHOICES:
        if choice == main:
            continue
        if choice == "":
            labels[tr("Writer Same As Main").format(model=_provider_label(main))] = ""
        elif choice == "claude_code":
            labels[tr("Writer Claude Subscription")] = choice
        else:
            labels[_provider_label(choice)] = choice
    st.session_state["_writer_labels"] = labels
    current = llm.writer_provider()
    options = list(labels)
    index = next((i for i, label in enumerate(options) if labels[label] == current), 0)
    st.selectbox(tr("Writer Pick"), options, index=index, key="writer_pick", on_change=_set_writer,
                 help=tr("Writer Pick Help"))
    st.caption(tr("Writer Quick Tasks").format(model=_provider_label(main)))

    writer = llm.writer_provider()
    ready = True
    if writer == "claude_code":
        cli_path = str(config.app.get("claude_code_cli_path") or "")
        with st.spinner(tr("Writer Claude Checking")):
            status = _claude_status(cli_path, wait=True)
        if status["logged_in"]:
            st.session_state.pop(_LOGIN_WAITING, None)
        if not status["installed"]:
            ready = False
            st.warning(tr("Writer Claude Missing"))
            st.code("winget install Anthropic.ClaudeCode", language="bash")
        elif not status["logged_in"]:
            ready = False
            st.info(tr("Writer Claude Login Needed"))
            columns = st.columns(2)
            if columns[0].button(tr("Writer Claude Login"), key="writer_login", type="primary",
                                 use_container_width=True):
                # Signing in happens in another window: keep looking until it is done.
                st.session_state[_LOGIN_WAITING] = time.time()
                if not llm.open_claude_login():
                    st.session_state["writer_login_manual"] = True
            if columns[1].button(tr("Writer Claude Recheck"), key="writer_recheck", use_container_width=True):
                _forget_claude_status()
                st.rerun()
            if st.session_state.get("writer_login_manual"):
                st.code("claude auth login", language="bash")
            if st.session_state.get(_LOGIN_WAITING):
                _wait_for_claude_login(tr, cli_path)
        else:
            st.success(tr("Writer Claude Ready"))
    elif writer:
        provider = get_llm_provider(writer)
        key_name = provider.config_key("api_key")
        if provider.requires_api_key and not str(config.app.get(key_name) or "").strip():
            ready = False
            with st.form("writer_key", border=False, clear_on_submit=True):
                api_key = st.text_input(tr("Writer Api Key").format(model=provider.default_label),
                                        type="password", autocomplete="off")
                if provider.api_key_url:
                    st.caption(f"[{tr('Writer Get Key')}]({provider.api_key_url})")
                if st.form_submit_button(tr("Writer Save Key"), use_container_width=True):
                    if api_key.strip():
                        config.app[key_name] = api_key.strip()
                        config.save_config()
                        st.rerun()

    if writer and ready:
        if st.button(tr("Writer Test"), key="writer_test_button", use_container_width=True):
            with st.spinner(tr("Writer Testing")):
                started = time.perf_counter()
                reply = llm._generate_response(
                    "Reply with exactly: OK", app_config=llm.writer_config(config.app),
                    request_timeout=90, max_retries=0,
                )
                st.session_state["writer_test"] = (reply, time.perf_counter() - started)
        result = st.session_state.get("writer_test")
        if result:
            reply, seconds = result
            if reply and not reply.startswith("Error:"):
                st.success(tr("Writer Test Ok").format(seconds=f"{seconds:.1f}"))
            else:
                st.error(tr("Writer Test Failed").format(error=(reply or "")[:300]))


# --- memory ---------------------------------------------------------------------------------


def _add_past_episode(channel_id: str) -> None:
    title = (st.session_state.get("episode_title") or "").strip()
    summary = (st.session_state.get("episode_summary") or "").strip()
    if not summary:
        return
    channels.add_episode(channel_id, title or summary[:40], summary, "manual")
    st.session_state["episode_title"] = ""
    st.session_state["episode_summary"] = ""


def render_memory(tr, channel: dict) -> None:
    cid = channel["id"]
    listing, form = st.columns([1.5, 1], gap="large")
    with listing:
        episodes = list(reversed(channel.get("episodes") or []))
        if not episodes:
            note(tr("Channel Memory Empty"))
        kinds = {"story": "auto_stories", "video": "movie", "manual": "edit_note"}
        for episode in episodes[:40]:
            row = st.columns([8, 1], vertical_alignment="top")
            cast = f' · {html.escape(", ".join(episode["characters"]))}' if episode.get("characters") else ""
            row[0].markdown(
                f'<div class="mpt-episode"><b>{icons.svg(kinds.get(episode.get("kind"), "draft"))}'
                f'{html.escape(episode.get("title") or "")}</b><small>{cast}</small>'
                f'<p>{html.escape(episode.get("summary") or "")}</p></div>',
                unsafe_allow_html=True,
            )
            if row[1].button("", icon=":material/close:", key=f"episode-del-{episode['id']}",
                             help=tr("Channel Forget Episode")):
                channels.remove_episode(cid, episode["id"])
                st.rerun()
    with form:
        with st.container(border=True, key="memory_new"):
            card_title(tr("Channel Add Episode"))
            st.text_input(tr("Channel Episode Title"), key="episode_title")
            st.text_area(tr("Channel Episode Summary"), key="episode_summary", height=110)
            has_summary = bool((st.session_state.get("episode_summary") or "").strip())
            st.button(tr("Channel Episode Save"), key="episode_save", use_container_width=True,
                      disabled=not has_summary, on_click=_add_past_episode, args=(cid,))
