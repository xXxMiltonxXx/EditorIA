"""Stories and characters: recurring characters, storyboard and render.

Paid steps (designing a character, drawing or animating scenes) always show
the Higgsfield estimate first and run only on an explicit click. Long work runs
in background threads; only the job status block polls, and only while a job
runs.
"""

from __future__ import annotations

import html
import os
import threading
import time

import streamlit as st

from app.config import config
from app.models.schema import VideoParams
from app.services import characters, higgsfield, story

# --- background jobs (shared across reruns and sessions) ------------------------------

_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()


def _job(key: str) -> dict:
    with _jobs_lock:
        return dict(_jobs.get(key, {}))


def _start_job(key: str, label: str, work) -> bool:
    """Run ``work(report)`` in a thread. False if that job is already running."""
    with _jobs_lock:
        if _jobs.get(key, {}).get("state") == "running":
            return False
        _jobs[key] = {"state": "running", "label": label, "progress": 0.0, "started": time.time()}

    def report(progress: float, message: str = "") -> None:
        with _jobs_lock:
            _jobs[key].update(progress=float(progress), message=message)

    def run():
        try:
            result = work(report)
            with _jobs_lock:
                _jobs[key].update(state="done", progress=1.0, result=result, finished=time.time())
        except Exception as exc:  # shown to the user as is; no secrets in these messages
            with _jobs_lock:
                _jobs[key].update(state="failed", error=str(exc), finished=time.time())

    threading.Thread(target=run, name=f"story-job-{key}", daemon=True).start()
    return True


def _any_running(prefix: str) -> bool:
    with _jobs_lock:
        return any(k.startswith(prefix) and v.get("state") == "running" for k, v in _jobs.items())


@st.fragment(run_every="2s")
def _poll_jobs(prefix: str, tr) -> None:
    _show_jobs(prefix, tr)
    if not _any_running(prefix):
        st.rerun(scope="app")


def _show_jobs(prefix: str, tr) -> None:
    with _jobs_lock:
        jobs = {k: dict(v) for k, v in _jobs.items() if k.startswith(prefix)}
    for key, job in jobs.items():
        if job.get("state") == "running":
            st.progress(min(1.0, job.get("progress", 0.0)), text=f"{job.get('label')} {job.get('message') or ''}")
        elif job.get("state") == "failed" and not st.session_state.get(f"seen-{key}-{job.get('finished')}"):
            st.error(f"{job.get('label')}: {job.get('error')}")
            if st.button(tr("Story Dismiss"), key=f"dismiss-{key}"):
                st.session_state[f"seen-{key}-{job.get('finished')}"] = True
                st.rerun()


def _render_jobs(prefix: str, tr) -> None:
    if _any_running(prefix):
        _poll_jobs(prefix, tr)
    else:
        _show_jobs(prefix, tr)


# --- helpers -------------------------------------------------------------------------------


def _price(value) -> str:
    return f"≈ ${value:.2f}" if isinstance(value, (int, float)) else "≈ ?"


@st.cache_data(ttl=600, show_spinner=False)
def _cached_estimate(endpoint: str, payload_key: str, _payload: dict) -> float | None:
    try:
        return higgsfield.Client().estimate(endpoint, _payload)
    except higgsfield.HiggsfieldError:
        return None


@st.cache_data(ttl=600, show_spinner=False)
def _story_estimate(story_id: str, images: int, videos: int, animate: bool, _story: dict):
    """Cached per story and pending counts: one estimate call, not one per rerun."""
    try:
        return story.estimate(_story, higgsfield.Client(), animate=animate)
    except higgsfield.HiggsfieldError:
        return None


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


# --- connection ----------------------------------------------------------------------------


def _render_connection(tr) -> None:
    connected = higgsfield.is_configured()
    st.markdown(
        f'<div class="mpt-panel-head"><span class="mpt-panel-head__num">{"✓" if connected else "!"}</span>'
        f'<span class="mpt-panel-head__title">Higgsfield</span><span class="mpt-panel-head__line"></span></div>',
        unsafe_allow_html=True,
    )
    with st.expander(tr("Story Connection") if not connected else tr("Story Connected"), expanded=not connected):
        st.caption(tr("Story Connection Help"))
        with st.form("higgsfield_keys", border=False):
            key_id = st.text_input("API Key ID", value=str(config.app.get("higgsfield_key_id") or ""))
            secret = st.text_input("API Key Secret", type="password", value=str(config.app.get("higgsfield_key_secret") or ""))
            if st.form_submit_button(tr("Story Save Keys"), use_container_width=True):
                config.app["higgsfield_key_id"] = key_id.strip()
                config.app["higgsfield_key_secret"] = secret.strip()
                config.save_config()
                st.rerun()


# --- characters ----------------------------------------------------------------------------


def _status_badge(character: dict, tr) -> str:
    labels = {
        characters.STATUS_READY: ("mpt-tag", tr("Story Status Ready")),
        characters.STATUS_TRAINING: ("mpt-tag mpt-tag--ghost", tr("Story Status Training")),
        characters.STATUS_FAILED: ("mpt-tag mpt-tag--ghost", tr("Story Status Failed")),
    }
    css, label = labels.get(character.get("status"), ("mpt-tag mpt-tag--ghost", tr("Story Status Draft")))
    return f'<span class="{css}">{html.escape(label)}</span>'


def _render_characters(tr) -> None:
    st.markdown(
        '<div class="mpt-panel-head"><span class="mpt-panel-head__num">01</span>'
        f'<span class="mpt-panel-head__title">{html.escape(tr("Story Characters"))}</span>'
        '<span class="mpt-panel-head__line"></span></div>',
        unsafe_allow_html=True,
    )
    connected = higgsfield.is_configured()
    library = characters.list_characters()
    with st.expander(tr("Story New Character"), expanded=not library):
        with st.form("new_character", border=False, clear_on_submit=True):
            name = st.text_input(tr("Story Character Name"), placeholder="Pituzo")
            description = st.text_area(
                tr("Story Character Description"), height=90,
                placeholder="8-year-old boy, curly brown hair, yellow t-shirt, mischievous smile",
                help=tr("Story Character Description Help"),
            )
            style = st.text_input(tr("Story Character Style"), placeholder="3D cartoon, Pixar style")
            if st.form_submit_button(tr("Story Create Character"), use_container_width=True):
                if name.strip():
                    created = characters.create(name, description, style)
                    st.session_state["story_character"] = created["id"]
                    st.rerun()
                st.warning(tr("Story Character Needs Name"))

    if not library:
        st.caption(tr("Story No Characters"))
        return
    ids = [item["id"] for item in library]
    names = {item["id"]: item["name"] for item in library}
    current = st.session_state.get("story_character")
    selected = st.radio(
        tr("Story Characters"), ids, index=ids.index(current) if current in ids else 0,
        format_func=lambda cid: names.get(cid, cid), key="story_character_pick",
        horizontal=True, label_visibility="collapsed",
    )
    st.session_state["story_character"] = selected
    character = characters.get(selected)
    if character.get("status") == characters.STATUS_TRAINING and connected:
        try:
            character = characters.refresh(selected)
        except higgsfield.HiggsfieldError as exc:
            st.caption(str(exc))
    st.markdown(
        f"**{html.escape(character['name'])}** {_status_badge(character, tr)}",
        unsafe_allow_html=True,
    )
    if character.get("error"):
        st.caption(character["error"])
    photos = characters.photo_paths(character)
    if photos:
        grid = st.columns(4)
        for index, path in enumerate(photos[:12]):
            grid[index % 4].image(path, use_container_width=True)
    uploads = st.file_uploader(
        tr("Story Character Photos"), type=["jpg", "jpeg", "png", "webp"],
        accept_multiple_files=True, key=f"photos-{selected}",
        help=tr("Story Character Photos Help"),
    )
    if uploads and st.button(tr("Story Add Photos"), key=f"add-photos-{selected}", use_container_width=True):
        for upload in uploads:
            characters.add_photo(selected, upload.name, upload.getvalue())
        st.rerun()

    designs_key = f"designs-{selected}"
    payload = characters.design_payload(character)
    design_price = _cached_estimate(higgsfield.SOUL_ENDPOINT, str(payload), payload) if connected else None
    if st.button(
        f"{tr('Story Design Character')} {_price(design_price) if connected else ''}",
        key=f"design-{selected}", use_container_width=True, disabled=not connected,
        help=None if connected else tr("Story Needs Connection"),
    ):
        _start_job(designs_key, tr("Story Designing"), lambda report: characters.design(selected))
        st.rerun()
    design_job = _job(designs_key)
    if design_job.get("state") == "done" and design_job.get("result"):
        st.caption(tr("Story Pick Designs"))
        grid = st.columns(4)
        for index, path in enumerate(design_job["result"]):
            with grid[index % 4]:
                st.image(path, use_container_width=True)
                if st.button(tr("Story Keep"), key=f"keep-{selected}-{index}", use_container_width=True):
                    characters.keep_design(selected, path)
                    st.rerun()

    can_train = connected and bool(photos) and character.get("status") != characters.STATUS_TRAINING
    reason = None if can_train else (tr("Story Needs Connection") if not connected else tr("Story Needs Photos"))
    if st.button(
        tr("Story Train") if character.get("status") != characters.STATUS_READY else tr("Story Retrain"),
        key=f"train-{selected}", type="primary", use_container_width=True,
        disabled=not can_train, help=reason,
    ):
        _start_job(f"train-{selected}", tr("Story Training"), lambda report: characters.train(selected))
        st.rerun()
    _render_jobs(f"train-{selected}", tr)
    _render_jobs(designs_key, tr)


# --- story ---------------------------------------------------------------------------------


def _render_writer(tr) -> None:
    st.markdown(
        '<div class="mpt-panel-head"><span class="mpt-panel-head__num">02</span>'
        f'<span class="mpt-panel-head__title">{html.escape(tr("Story Write"))}</span>'
        '<span class="mpt-panel-head__line"></span></div>',
        unsafe_allow_html=True,
    )
    library = characters.list_characters()
    # A restored draft may name a character deleted since: keep only real ones.
    if "story_cast" in st.session_state:
        known = {item["id"] for item in library}
        st.session_state["story_cast"] = [cid for cid in st.session_state["story_cast"] or [] if cid in known]
    premise = st.text_area(tr("Story Premise"), height=90, key="story_premise",
                           placeholder=tr("Story Premise Placeholder"))
    cast = st.multiselect(
        tr("Story Cast"), [item["id"] for item in library],
        format_func=lambda cid: next((i["name"] for i in library if i["id"] == cid), cid),
        key="story_cast",
    )
    from webui import trends_view

    cast_profiles = [
        f"{item['name']} ({item.get('description') or ''})".strip()
        for item in library if item["id"] in cast
    ]
    trends_view.render_trends_picker(tr, "story_premise", "story", cast_profiles)
    columns = st.columns(2)
    seconds = columns[0].selectbox(tr("Video Duration Target"), [15, 30, 45, 60, 90], index=1, key="story_seconds",
                                   format_func=lambda v: f"{v} s")
    style = columns[1].text_input(tr("Story Style"), value="3D cartoon, Pixar style, warm cinematic lighting",
                                  key="story_style")
    has_premise = bool(premise.strip())
    if st.button(
        tr("Story Write Button"), key="story_write", type="primary", use_container_width=True,
        disabled=not has_premise or _any_running("write"),
        help=None if has_premise else tr("Story Needs Premise"),
    ):
        language = config.ui.get("video_language") or ""

        def work(report):
            report(0.2, tr("Story Writing"))
            return story.write(premise, cast, int(seconds), language, style)["id"]

        _start_job("write", tr("Story Writing"), work)
        st.rerun()
    job = _job("write")
    if job.get("state") == "done" and job.get("result") and st.session_state.get("story_opened") != job["result"]:
        st.session_state["story_id"] = job["result"]
        st.session_state["story_opened"] = job["result"]
    _render_jobs("write", tr)


def _render_storyboard(tr) -> None:
    story_id = st.session_state.get("story_id")
    if not story_id:
        st.caption(tr("Story Empty Board"))
        return
    try:
        current = story.get(story_id)
    except story.StoryError:
        st.session_state.pop("story_id", None)
        return
    connected = higgsfield.is_configured()
    st.markdown(f"#### {html.escape(current['title'])}")
    if current.get("hook_title"):
        st.caption(f"{tr('Hook Title')}: {current['hook_title']}")
    if current.get("extras"):
        st.caption(tr("Story Extras") + ": " + "; ".join(f"{e['name']} ({e['description']})" for e in current["extras"]))

    animate = st.toggle(tr("Story Animate"), key=f"animate-{story_id}", help=tr("Story Animate Help"))
    estimate = _story_estimate(
        story_id,
        sum(1 for s in current["scenes"] if not s.get("image")),
        sum(1 for s in current["scenes"] if not s.get("video")),
        animate,
        current,
    ) if connected else None
    pending = [s for s in current["scenes"] if not s.get("image")]
    busy = _any_running(f"scenes-{story_id}") or _any_running(f"render-{story_id}")
    label = tr("Story Draw All").format(count=len(pending))
    if estimate:
        label += f" {_price(estimate.get('total'))}"
    actions = st.columns(2)
    if actions[0].button(
        label, key=f"draw-all-{story_id}", use_container_width=True,
        disabled=not connected or busy or (not pending and not animate),
        help=None if connected else tr("Story Needs Connection"),
    ):
        def work(report):
            scenes = story.get(story_id)["scenes"]
            for index, scene in enumerate(scenes):
                report(index / len(scenes), f"{index + 1}/{len(scenes)}")
                if not scene.get("image"):
                    story.generate_image(story_id, scene["id"])
                if animate and not story.get(story_id)["scenes"][index].get("video"):
                    story.animate(story_id, scene["id"])
            return story_id

        _start_job(f"scenes-{story_id}", tr("Story Drawing"), work)
        st.rerun()
    ready = all(s.get("image") or s.get("video") for s in current["scenes"])
    if actions[1].button(
        tr("Story Render"), key=f"render-{story_id}", type="primary", use_container_width=True,
        disabled=not ready or busy, help=None if ready else tr("Story Needs Images"),
    ):
        params = _base_params()
        _start_job(f"render-{story_id}", tr("Story Rendering"),
                   lambda report: story.render(story_id, params, report))
        st.rerun()
    _render_jobs(f"scenes-{story_id}", tr)
    _render_jobs(f"render-{story_id}", tr)

    if current.get("task_id"):
        from webui import editor_view

        st.success(tr("Story Done"))
        st.button(tr("Editor Open"), key=f"open-editor-{story_id}", icon=":material/edit:",
                  on_click=editor_view.open_editor, args=(current["task_id"],))

    for index, scene in enumerate(current["scenes"], start=1):
        with st.container(border=True, key=f"scene-{scene['id']}"):
            left, right = st.columns([1, 2.2])
            with left:
                media = scene.get("video") or scene.get("image")
                if scene.get("video") and os.path.isfile(scene["video"]):
                    st.video(scene["video"])
                elif media and os.path.isfile(media):
                    st.image(media, use_container_width=True)
                else:
                    st.markdown(f'<div class="mpt-scene-empty">{index:02d}</div>', unsafe_allow_html=True)
            with right:
                narration = st.text_area(tr("Story Narration"), scene["narration"], key=f"nar-{scene['id']}", height=70)
                visual = st.text_area(tr("Story Visual"), scene["visual"], key=f"vis-{scene['id']}", height=70)
                if (narration, visual) != (scene["narration"], scene["visual"]):
                    story.update_scene(story_id, scene["id"], narration=narration, visual=visual)
                buttons = st.columns(2)
                if buttons[0].button(
                    tr("Story Redraw") if scene.get("image") else tr("Story Draw"),
                    key=f"draw-{scene['id']}", use_container_width=True, disabled=not connected or busy,
                ):
                    _start_job(f"scenes-{story_id}-{scene['id']}", tr("Story Drawing"),
                               lambda report, sid=scene["id"], again=bool(scene.get("image")):
                               story.generate_image(story_id, sid, regenerate=again))
                    st.rerun()
                if buttons[1].button(
                    tr("Story Animate One"), key=f"anim-{scene['id']}", use_container_width=True,
                    disabled=not connected or busy or not scene.get("image"),
                ):
                    _start_job(f"scenes-{story_id}-{scene['id']}-v", tr("Story Animating"),
                               lambda report, sid=scene["id"]: story.animate(story_id, sid))
                    st.rerun()


def _render_saved(tr) -> None:
    saved = story.list_stories()
    if not saved:
        return
    st.markdown(f"**{tr('Story Saved')}**")
    for item in saved[:12]:
        if st.button(item["title"], key=f"open-story-{item['id']}", use_container_width=True):
            st.session_state["story_id"] = item["id"]
            st.rerun()


def render_stories(tr) -> None:
    left, middle, right = st.columns([1.0, 1.6, 0.9], gap="medium")
    with left:
        with st.container(border=True, key="story_characters"):
            _render_characters(tr)
    with middle:
        with st.container(border=True, key="story_board"):
            _render_writer(tr)
            _render_storyboard(tr)
    with right:
        with st.container(border=True, key="story_side"):
            _render_connection(tr)
            _render_saved(tr)
