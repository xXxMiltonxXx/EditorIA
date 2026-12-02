"""
The farm screen, for the admin: turn the door on, invite people, see everything they do.

Nobody shares a password. Each person gets an invitation link that works once; opening it gives their
computer its own key, which can be taken away here at any time. Nothing on this screen is paid: the clips
come from the subscriptions of the people who make them.
"""

from __future__ import annotations

import html
import os
import time

import streamlit as st

from app import farm_hub
from app.services import farm, farm_notify, farm_server, farm_tunnel, production, story
from webui import jobs
from webui import story_view as view

_ICONS = {farm.QUEUED: "schedule", farm.CLAIMED: "movie_filter", farm.DONE: "check_circle",
          farm.FAILED: "error", farm.HUMAN: "front_hand"}


def _render_door(tr) -> None:
    hub = farm_hub.status()
    with st.container(border=True, key="farm_door"):
        view.card_title(tr("Farm Door"), "hub")
        if hub["alive"]:
            st.success(tr("Farm Hub On").format(port=hub.get("port", "")), icon=":material/check_circle:")
            for note in (hub.get("notes") or {}).values():
                if isinstance(note, str) and note and note not in ("up", "named tunnel up"):
                    st.caption(f":material/info: {note}")
        else:
            st.info(tr("Farm Hub Off"), icon=":material/power_settings_new:")
        if farm_hub.managed():
            # A server runs and watches the hub, and has its own public address: nothing to switch or open here.
            st.caption(tr("Farm Managed"))
            public = farm.public_url()
            if public:
                st.markdown(f"**{tr('Farm Public')}**")
                st.code(public, language=None)
            else:
                st.warning(tr("Farm No Public"), icon=":material/warning:")
            return
        row = st.columns(2)
        if row[0].button(tr("Farm Turn Off") if hub["alive"] else tr("Farm Turn On"), key="farm_power",
                         type="secondary" if hub["alive"] else "primary", use_container_width=True,
                         icon=":material/stop_circle:" if hub["alive"] else ":material/play_arrow:"):
            farm_hub.stop() if hub["alive"] else farm_hub.start_detached()
            st.rerun()
        installed = farm_hub.autostart_installed()
        if os.name == "nt" and row[1].toggle(tr("Farm Autostart"), value=installed, key="farm_autostart",
                                              help=tr("Farm Autostart Help")) != installed:
            (farm_hub.remove_autostart if installed else farm_hub.install_autostart)()
            st.rerun()
        st.caption(tr("Farm Independent"))
        rules = farm.settings()
        modes = {"quick": tr("Farm Tunnel Quick"), "named": tr("Farm Tunnel Named"), "none": tr("Farm Tunnel None")}
        label = st.radio(tr("Farm Tunnel Mode"), list(modes.values()), horizontal=True, key="farm_tunnel_mode",
                         index=list(modes).index(rules["tunnel"] if rules["tunnel"] in modes else "quick"),
                         help=tr("Farm Tunnel Mode Help"))
        mode = next(key for key, value in modes.items() if value == label)
        if mode != rules["tunnel"]:
            farm.update_settings(tunnel=mode)
        public = farm.public_url()
        if public:
            st.markdown(f"**{tr('Farm Public')}**")
            st.code(public, language=None)
        else:
            st.warning(tr("Farm No Public"), icon=":material/warning:")
        if not farm_tunnel.find() and mode != "none":
            st.caption(tr("Farm Tunnel Missing"))
            st.code(farm_tunnel.INSTALL_HELP, language="bash")
        if mode == "named":
            st.caption(tr("Farm Named Help"))
            token = st.text_input(tr("Farm Named Token"), type="password", key="farm_named_token",
                                  placeholder="eyJhIjoi…" if rules["tunnel_token"] else "")
            if token and token != rules["tunnel_token"]:
                farm.update_settings(tunnel_token=token.strip())
                st.success(tr("Farm Saved"), icon=":material/check:")
            st.caption(tr("Farm Token Saved") if rules["tunnel_token"] else tr("Farm Token Missing"))
        typed = st.text_input(tr("Farm Own Address"), value=public, key="farm_address", placeholder="https://granja.midominio.com",
                              help=tr("Farm Own Address Help"))
        if typed.strip() != public and st.button(tr("Farm Save Address"), key="farm_save_address", use_container_width=True):
            try:
                farm.set_public_url(typed)
                st.rerun()
            except farm.FarmError as exc:
                st.error(str(exc))


def _render_care(tr) -> None:
    """Messages to the admin, and keeping the disk from filling."""
    rules = farm.settings()
    with st.container(border=True, key="farm_care"):
        view.card_title(tr("Farm Care"), "notifications")
        st.markdown(f"**{tr('Farm Notify')}**")
        st.caption(tr("Farm Notify Help"))
        url = st.text_input(tr("Farm Notify Url"), type="password", key="farm_notify_url",
                            placeholder="https://ntfy.sh/mi-granja-secreta" if not rules["notify_url"] else "••••••••")
        telegram = st.columns(2)
        token = telegram[0].text_input(tr("Farm Telegram Token"), type="password", key="farm_tg_token")
        chat = telegram[1].text_input(tr("Farm Telegram Chat"), key="farm_tg_chat", value=rules["notify_telegram_chat"])
        every = st.toggle(tr("Farm Notify Done"), value=rules["notify_on_done"], key="farm_notify_done")
        if st.button(tr("Farm Notify Save"), key="farm_notify_save", use_container_width=True):
            farm.update_settings(notify_url=url or rules["notify_url"], notify_telegram_token=token or rules["notify_telegram_token"],
                                 notify_telegram_chat=chat.strip(), notify_on_done=bool(every))
            st.session_state["farm_notify_flash"] = True
            st.rerun()
        if st.session_state.pop("farm_notify_flash", False):
            st.success(tr("Farm Saved"), icon=":material/check:")
        if farm_notify.configured() and st.button(tr("Farm Notify Test"), key="farm_notify_test", use_container_width=True):
            if farm_notify.send(tr("Farm Notify Test Text")):
                st.success(tr("Farm Notify Sent"), icon=":material/send:")
            else:
                st.error(tr("Farm Notify Failed"), icon=":material/error:")
        st.markdown(f"**{tr('Farm Disk')}**")
        days = st.columns(3)
        previous = days[0].number_input(tr("Farm Keep Previous"), 0, 365, int(rules["keep_previous_days"]), key="farm_keep_prev",
                                        help=tr("Farm Keep Previous Help"))
        parts = days[1].number_input(tr("Farm Keep Parts"), 0, 60, int(rules["keep_parts_days"]), key="farm_keep_parts")
        published = days[2].number_input(tr("Farm Delete Published"), 0, 365, int(rules["delete_published_days"]),
                                         key="farm_delete_pub", help=tr("Farm Delete Published Help"))
        if (previous, parts, published) != (rules["keep_previous_days"], rules["keep_parts_days"], rules["delete_published_days"]):
            farm.update_settings(keep_previous_days=int(previous), keep_parts_days=int(parts), delete_published_days=int(published))
        preview = farm.cleanup(dry_run=True)
        st.caption(tr("Farm Clean Preview").format(size=_size(preview["freed"]), count=len(preview["files"])))
        if st.button(tr("Farm Clean Now"), key="farm_clean", use_container_width=True, disabled=not preview["files"],
                     icon=":material/cleaning_services:"):
            done = farm.cleanup()
            st.session_state["farm_flash"] = tr("Farm Cleaned").format(size=_size(done["freed"]))
            st.rerun()


def _render_people(tr) -> None:
    with st.container(border=True, key="farm_people"):
        view.card_title(tr("Farm People"), "group")
        base = farm_server.base_url() or ""
        row = st.columns([2, 1.2], vertical_alignment="bottom")
        name = row[0].text_input(tr("Farm Person Name"), key="farm_person", placeholder="Camila",
                                 help=tr("Farm Person Name Help"))
        if row[1].button(tr("Farm Invite"), key="farm_invite", type="primary", use_container_width=True,
                         disabled=not name.strip(), icon=":material/person_add:"):
            try:
                code = farm.create_invite(name)
                st.session_state["farm_invite_link"] = (name.strip(), f"{base or 'http://' + farm_server.local_address() + ':' + str(farm_server.status()['port'] or farm_server.DEFAULT_PORT)}/join/{code}",
                                                        bool(base))
            except farm.FarmError as exc:
                st.error(str(exc))
        shown = st.session_state.get("farm_invite_link")
        if shown:
            st.success(tr("Farm Invite Made").format(name=shown[0], hours=farm.INVITE_HOURS), icon=":material/link:")
            st.code(shown[1], language=None)
            if not shown[2]:
                st.warning(tr("Farm Invite Local"), icon=":material/warning:")
            st.caption(tr("Farm Invite Help"))
        for person, info in farm.workers().items():
            line = st.columns([2.2, 2.6, 1.2], vertical_alignment="center")
            ago = int(time.time() - info["last_seen"]) if info["last_seen"] else None
            line[0].markdown(f":material/computer: **{html.escape(person)}**"
                             + (f" · {tr('Farm Person Revoked')}" if info["revoked"] else ""))
            line[1].caption(tr("Farm Worker Seen").format(seconds=ago, done=info["done"]) if ago is not None
                            else tr("Farm Worker Never").format(done=info["done"]))
            if not info["revoked"]:
                rule = info.get("limits") or {}
                caps = st.columns([1.2, 1.2, 2])
                cap = caps[0].number_input(tr("Farm Daily Max"), 0, 500, int(rule.get("daily_max") or 0), key=f"farm-cap-{person}",
                                           help=tr("Farm Daily Max Help"))
                again = caps[1].number_input(tr("Farm At Once"), 1, 5, int(rule.get("at_once") or 1), key=f"farm-once-{person}")
                paused = caps[2].toggle(tr("Farm Pause Person"), value=bool(rule.get("paused")), key=f"farm-pause-{person}")
                if (cap, again, paused) != (int(rule.get("daily_max") or 0), int(rule.get("at_once") or 1), bool(rule.get("paused"))):
                    farm.set_limits(person, daily_max=int(cap), at_once=int(again), paused=bool(paused))
                caps[2].caption(tr("Farm Today").format(count=info.get("today", 0)))
                with line[2].popover(tr("Farm Revoke"), use_container_width=True):
                    st.caption(tr("Farm Revoke Help"))
                    if st.button(tr("Farm Revoke Confirm"), key=f"farm-revoke-{person}", use_container_width=True):
                        farm.revoke(person)
                        st.rerun()


def _save_upload(upload) -> str:
    """A file the admin attached, kept where the workers can be given it."""
    import os
    import uuid

    from app.utils import utils

    folder = os.path.join(utils.library_dir("farm"), "files", uuid.uuid4().hex[:8])
    os.makedirs(folder, exist_ok=True)
    name = os.path.basename(upload.name).replace(" ", "_")
    path = os.path.join(folder, name)
    with open(path, "wb") as handle:
        handle.write(upload.getbuffer())
    return path


def _render_episodes(tr, channel: dict) -> None:
    """Whole episodes made on the workers' computers: the admin gives the idea and the files, they do the rest."""
    from app.config import config
    from app.services import characters

    with st.container(border=True, key="farm_episodes"):
        view.card_title(tr("Farm Episodes"), "movie")
        st.caption(tr("Farm Episodes Help"))
        text = st.text_area(tr("Farm Episode Ideas"), key="farm_ideas", height=130, placeholder=tr("Queue Ideas Placeholder"))
        ideas = production.ideas_from(text)
        columns = st.columns(3)
        seconds = columns[0].selectbox(tr("Video Duration Target"), list(view.SECONDS), index=3, key="farm_seconds",
                                       format_func=lambda value: f"{value} s")
        aspects = view._aspect_labels(tr)
        aspect_label = columns[1].selectbox(tr("Story Aspect"), list(aspects.values()), key="farm_aspect")
        aspect = next(key for key, label in aspects.items() if label == aspect_label)
        tellers = {"narrator": tr("Story Speech Narrator"), "characters": tr("Story Speech Characters")}
        told = columns[2].selectbox(tr("Story Speech"), list(tellers.values()), index=1, key="farm_speech")
        speech = next(key for key, label in tellers.items() if label == told)
        style = st.text_input(tr("Story Style"), value=view.DEFAULT_STYLE, key="farm_style")
        library = characters.list_characters(channel["id"])
        cast = st.multiselect(tr("Story Cast"), [item["id"] for item in library], default=[item["id"] for item in library],
                              format_func=lambda cid: next((i["name"] for i in library if i["id"] == cid), cid), key="farm_cast")
        notes = st.text_area(tr("Farm Notes"), key="farm_notes", height=90, placeholder=tr("Farm Notes Placeholder"),
                             help=tr("Farm Notes Help"))
        links = st.text_area(tr("Farm Links"), key="farm_links", height=70, placeholder="https://www.youtube.com/shorts/...",
                             help=tr("Farm Links Help"))
        modes = {"find": tr("Farm Music Find"), "attached": tr("Farm Music Attached"), "none": tr("Farm Music None")}
        music_label = st.radio(tr("Farm Music"), list(modes.values()), key="farm_music", horizontal=True,
                               help=tr("Farm Music Help"))
        music_mode = next(key for key, label in modes.items() if label == music_label)
        st.markdown(f"**{tr('Farm Attach')}**")
        files = st.columns(3)
        reference = files[0].file_uploader(tr("Farm Attach Video"), type=["mp4", "mov", "webm", "mkv"], key="farm_att_video",
                                           accept_multiple_files=True)
        music = files[1].file_uploader(tr("Farm Attach Music"), type=["mp3", "wav", "m4a", "ogg"], key="farm_att_music",
                                       accept_multiple_files=True)
        thumb = files[2].file_uploader(tr("Farm Attach Thumbnail"), type=["png", "jpg", "jpeg", "webp"], key="farm_att_thumb",
                                       accept_multiple_files=True)
        more = st.file_uploader(tr("Farm Attach More"), key="farm_att_more", accept_multiple_files=True,
                                help=tr("Farm Attach More Help"))
        st.caption(tr("Farm Min Quality").format(pixels=farm.min_short_side()))
        if st.button(tr("Farm Send Episodes").format(count=len(ideas)), key="farm_send_episodes", type="primary",
                     use_container_width=True, disabled=not ideas,
                     icon=":material/send:"):
            attachments = [{"role": role, "path": _save_upload(upload)}
                           for role, group in (("reference_video", reference), ("music", music),
                                               ("thumbnail_reference", thumb), ("other", more))
                           for upload in group or []]
            made = [farm.create_episode(channel["id"], idea, {
                "seconds": seconds, "aspect": aspect, "speech": speech, "style": style, "notes": notes,
                "links": [line for line in links.splitlines() if line.strip()], "music": music_mode,
                "language": config.ui.get("video_language") or ""}, cast, attachments) for idea in ideas]
            st.session_state["farm_flash"] = tr("Farm Episodes Sent").format(count=len(made))
            st.rerun()
        if st.session_state.get("farm_flash"):
            st.success(st.session_state.pop("farm_flash"))


def _render_new_jobs(tr, channel: dict) -> None:
    stories = view._channel_stories(channel)
    with st.container(border=True, key="farm_new"):
        view.card_title(tr("Farm Make Jobs"), "playlist_add")
        if not stories:
            st.caption(tr("Farm No Stories"))
            return
        labels = {item["id"]: item["title"] + (f"  ·  {tr('Story Speech Characters')}" if story.speaks(item) else "")
                  for item in stories}
        picked = st.selectbox(tr("Farm Story"), list(labels), format_func=labels.get, key="farm_story")
        current = story.get(picked)
        waiting = [scene for scene in current["scenes"] if not scene.get("video")]
        st.caption(tr("Farm Make Jobs Help").format(count=len(waiting), total=len(current["scenes"])))
        if st.button(tr("Farm Make Jobs Button").format(count=len(waiting)), key="farm_make", type="primary",
                     use_container_width=True, disabled=not waiting, icon=":material/playlist_add:"):
            made = farm.create_for_story(picked)
            st.session_state["farm_flash"] = tr("Farm Made").format(count=len(made))
            st.rerun()
        if st.session_state.get("farm_flash"):
            st.success(st.session_state.pop("farm_flash"))
        if not waiting:
            _render_assemble(tr, current)


def _render_assemble(tr, current: dict) -> None:
    """Every shot has its clip: the video is made from them (free)."""
    story_id = current["id"]
    key = f"render-{story_id}"
    if st.button(tr("Story Render"), key=f"farm-render-{story_id}", icon=":material/movie:", type="primary",
                 use_container_width=True, disabled=jobs.any_running(key)):
        params = view._base_params()
        tell = view._progress(tr)
        jobs.start_job(key, tr("Story Rendering"), lambda report: story.render(story_id, params, tell(report)))
        st.rerun()
    jobs.render_jobs(key, tr)
    if current.get("task_id"):
        view._render_finished_video(tr, current)


def _size(value: int) -> str:
    return f"{value / 1024 ** 3:.1f} GB" if value >= 1024 ** 3 else f"{value / 1024 ** 2:.0f} MB"


@st.fragment(run_every="5s")
def _render_jobs(tr) -> None:
    counts = farm.counts()
    st.caption(tr("Farm Counts").format(**counts))
    room = farm.storage()
    st.caption(f":material/storage: {tr('Farm Storage').format(used=_size(room['used']), free=_size(room['free']))}")
    ordered = sorted(farm.list_jobs(), key=lambda job: (job["state"] == farm.DONE, -job.get("created_at", 0)))
    for job in ordered[:80]:
        row = st.columns([0.5, 2.6, 1.6, 1.2], vertical_alignment="center")
        row[0].markdown("**" + (str(job["number"]) if job.get("kind") != "episode" else "•") + "**")
        row[1].markdown(html.escape(job["title"][:40]) + (f" · {html.escape(job['speaker'])}" if job["speaker"] else ""))
        row[2].markdown(f":material/{_ICONS.get(job['state'], 'schedule')}: {tr('Farm State ' + job['state'])}"
                        + (f" · {html.escape(job['worker'])}" if job["worker"] else ""))
        if job["state"] in (farm.HUMAN, farm.FAILED, farm.CLAIMED):
            row[3].button(tr("Farm Resume"), key=f"farm-resume-{job['id']}", use_container_width=True,
                          on_click=farm.resume, args=(job["id"],), help=tr("Farm Resume Help"))
        elif job["state"] != farm.DONE:
            row[3].button(tr("Farm Remove"), key=f"farm-remove-{job['id']}", use_container_width=True,
                          on_click=farm.delete, args=(job["id"],))
        if job.get("note") and job["state"] in (farm.HUMAN, farm.FAILED):
            st.caption(f":material/front_hand: {job['note']}")
        if job.get("kind") == "episode" and job.get("revision") and job["state"] != farm.DONE:
            st.caption(f":material/edit_note: {tr('Farm Changing').format(what=tr('Farm Change ' + job['revision']['what']), note=job['revision']['note'][:120])}")
        if job.get("kind") == "episode" and job["state"] == farm.DONE and job.get("clip") and os.path.isfile(job["clip"]):
            with st.expander(tr("Farm Episode Done").format(title=job["title"]), icon=":material/play_circle:"):
                for flag in job.get("flags") or []:
                    st.warning(tr("Farm Flag").format(flag=flag), icon=":material/flag:")
                show = st.columns([1, 1.4])
                # A heavy video is only loaded when asked for: fifty of them would swamp the page.
                if show[0].toggle(tr("Farm Watch"), key=f"farm-watch-{job['id']}"):
                    show[0].video(job["clip"])
                if job.get("thumbnail") and os.path.isfile(job["thumbnail"]):
                    show[1].image(job["thumbnail"], width=160, caption=tr("Farm Thumbnail"))
                show[1].caption(job.get("summary") or "")
                if job.get("credits"):
                    show[1].caption(f":material/music_note: {job['credits']}")
                show[1].caption(tr("Farm File Where"))
                show[1].code(job["clip"], language=None, wrap_lines=True)
                approved = job.get("review") == "approved"
                gate = st.columns(2)
                if approved:
                    gate[0].success(tr("Farm Approved"), icon=":material/verified:")
                elif gate[0].button(tr("Farm Approve"), key=f"farm-approve-{job['id']}", type="primary",
                                    use_container_width=True, icon=":material/verified:"):
                    farm.approve(job["id"])
                    st.rerun()
                if job.get("published"):
                    gate[1].success(tr("Farm Published").format(where=", ".join(job["published"]["platforms"])), icon=":material/send:")
                elif approved:
                    with gate[1].popover(tr("Farm Publish"), use_container_width=True, icon=":material/send:"):
                        st.caption(tr("Farm Publish Help"))
                        where = st.multiselect(tr("Farm Publish Where"), ["tiktok", "instagram", "youtube"], key=f"farm-where-{job['id']}")
                        if st.button(tr("Farm Publish Confirm").format(where=", ".join(where) or "…"), key=f"farm-publish-{job['id']}",
                                     type="primary", use_container_width=True, disabled=not where):
                            try:
                                farm.publish(job["id"], where)
                                st.rerun()
                            except Exception as exc:
                                st.error(str(exc))
                if st.button(tr("Farm Open Editor"), key=f"farm-editor-{job['id']}", use_container_width=True,
                             icon=":material/edit:", help=tr("Farm Open Editor Help")):
                    try:
                        with st.spinner(tr("Farm Editor Preparing")):
                            task_id = farm.editor_task(job["id"])
                        from webui import editor_view

                        editor_view.open_editor(task_id)
                        st.rerun(scope="app")
                    except (farm.FarmError, OSError) as exc:
                        st.error(str(exc))
                with st.popover(tr("Farm Ask Changes"), use_container_width=True, icon=":material/edit_note:"):
                    options = {"thumbnail": tr("Farm Change thumbnail"), "video": tr("Farm Change video"),
                               "both": tr("Farm Change both")}
                    chosen = st.radio(tr("Farm Change What"), list(options.values()), key=f"farm-what-{job['id']}")
                    note = st.text_area(tr("Farm Change Note"), key=f"farm-note-{job['id']}", placeholder=tr("Farm Change Placeholder"))
                    if st.button(tr("Farm Change Send"), key=f"farm-change-{job['id']}", type="primary",
                                 use_container_width=True, disabled=not note.strip()):
                        farm.request_changes(job["id"], next(k for k, v in options.items() if v == chosen), note)
                        st.rerun()


def render(tr, channel: dict) -> None:
    left, right = st.columns([1, 1], gap="large")
    with left:
        _render_door(tr)
        _render_people(tr)
        _render_care(tr)
    with right:
        _render_episodes(tr, channel)
        _render_new_jobs(tr, channel)
    st.markdown(f"#### {tr('Farm Queue')}")
    _render_jobs(tr)
