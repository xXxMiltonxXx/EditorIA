"""
The production queue screen: many ideas in, many episodes out, within a budget.

One idea per line and one set of choices for all of them. The queue shows
what it would cost before it starts and never spends more than the limit set
here. With review on, it stops each episode once its pictures are drawn, so
the expensive step (animating) only runs on what was looked at.
"""

from __future__ import annotations

import html
import time

import streamlit as st

from app.config import config
from app.services import characters, higgsfield, production, story
from webui import channels_view, jobs
from webui import story_view as view

_STATE_ICONS = {
    production.WAITING: "schedule", production.WRITING: "edit_note", production.DRAWING: "image",
    production.REVIEW: "visibility", production.ANIMATING: "movie_filter", production.RENDERING: "movie",
    production.DONE: "check_circle", production.FAILED: "error",
}


def _open_story(story_id: str) -> None:
    st.session_state["story_id"] = story_id
    st.session_state[view.SECTION] = "stories"


def _episode_price(scenes: int, image_price, clip_price) -> float | None:
    if image_price is None or clip_price is None:
        return None
    return round((image_price + clip_price) * scenes, 3)


def _render_new(tr, channel: dict) -> None:
    """The form of a new queue, with what it would cost and the most it may spend."""
    cid = channel["id"]
    if st.session_state.pop("queue_started", False):
        st.session_state["queue_ideas"] = ""  # before the box is drawn: its ideas are in the queue now
    connected = higgsfield.is_configured()
    prices = view._model_prices(higgsfield.key_hint()) if connected else {"image": {}, "video": {}}
    library = characters.list_characters(cid)
    form, summary = st.columns([1.75, 1], gap="large")
    with form:
        view._step(1, tr("Queue Step Ideas"), tr("Queue Step Ideas Help"))
        text = st.text_area(tr("Queue Ideas"), height=190, key="queue_ideas", label_visibility="collapsed",
                            placeholder=tr("Queue Ideas Placeholder"))
        ideas = production.ideas_from(text)
        view._step(2, tr("Episode Step Format"), tr("Queue Step Format Help"))
        tellers = {"narrator": tr("Story Speech Narrator"), "characters": tr("Story Speech Characters")}
        if st.session_state.get("queue_speech") not in tellers.values():
            st.session_state["queue_speech"] = tellers["characters"]
        told_by = st.radio(tr("Story Speech"), list(tellers.values()), key="queue_speech", horizontal=True,
                           help=tr("Story Speech Help"))
        speech = next(name for name, label in tellers.items() if label == told_by)
        spoken = speech == "characters"
        columns = st.columns([1, 1.6, 2])
        if st.session_state.get("queue_seconds") not in view.SECONDS:
            st.session_state["queue_seconds"] = 60
        seconds = columns[0].selectbox(tr("Video Duration Target"), list(view.SECONDS), key="queue_seconds",
                                       format_func=lambda value: f"{value} s")
        aspect = view._pick_aspect(tr, columns[1])
        st.session_state.setdefault("story_style", view.DEFAULT_STYLE)
        style = columns[2].text_input(tr("Story Style"), key="story_style")
        image_model = view._pick_model(tr, "image", higgsfield.IMAGE_MODELS, prices["image"], tr("Story Per Image"),
                                       higgsfield.DEFAULT_IMAGE_MODEL)
        animated = True
        if spoken:
            st.caption(tr("Story Speech Animated"))
        else:
            animated = st.toggle(tr("Story Animate"), key="queue_animated", help=tr("Story Animate Help"))
        video_model = higgsfield.DEFAULT_VIDEO_MODEL
        if animated:
            video_model = view._pick_model(tr, "video", higgsfield.VIDEO_MODELS, prices["video"], tr("Story Per Clip"),
                                           higgsfield.DEFAULT_VIDEO_MODEL, only=view._voiced_models() if spoken else None)
        view._step(3, tr("Queue Step Limits"), tr("Queue Step Limits Help"))
        limits = st.columns([1, 1, 1.6], vertical_alignment="bottom")
        budget = limits[0].number_input(tr("Queue Budget"), min_value=0.0, max_value=500.0, value=10.0, step=1.0,
                                        key="queue_budget", help=tr("Queue Budget Help"))
        at_once = limits[1].selectbox(tr("Queue At Once"), list(range(1, production.MAX_AT_ONCE + 1)), index=1,
                                      key="queue_at_once", help=tr("Queue At Once Help"))
        review = limits[2].toggle(tr("Queue Review"), value=True, key="queue_review", help=tr("Queue Review Help"))

    scenes = story.shot_count_for(int(seconds)) if spoken else story.scene_count_for(int(seconds))
    image_price = prices["image"].get(image_model, (None, True))[0]
    clip_price = prices["video"].get(video_model, (None, True))[0] if animated else 0.0
    if spoken and connected:
        endpoint, request = story.spoken_clip_request(video_model, aspect)
        clip_price = view._cached_estimate(endpoint, f"{video_model}|{aspect}|spoken", request)
    shots = None
    if spoken:
        with form:
            scenes, shots = view._shots_for_budget(tr, scenes, image_price, clip_price, "queue_video_budget")
    each = _episode_price(scenes, image_price, clip_price) if connected else None
    total = round(each * len(ideas), 2) if each is not None else None
    drawing = round(image_price * scenes * len(ideas), 2) if image_price is not None else None
    writer_ok = channels_view.writer_ready()

    with summary:
        with st.container(border=True, key="queue_summary"):
            channels_view.card_title(tr("Queue Summary"))
            rows = [
                (tr("Queue Row Ideas"), str(len(ideas))),
                (tr("Episode Row Writer"), channels_view.writer_label()),
                (tr("Story Speech"), told_by),
                (tr("Episode Row Length"), tr("Episode Length Value").format(seconds=int(seconds), scenes=scenes)),
                (tr("Queue Row Each"), view._price(each) if connected else tr("Episode Price Unknown")),
                (tr("Queue Row Drawing"), view._price(drawing) if connected else tr("Episode Price Unknown")),
                (tr("Queue Row All"), view._price(total) if connected else tr("Episode Price Unknown")),
            ]
            st.markdown(
                '<div class="mpt-summary">' + "".join(
                    f"<div><span>{html.escape(label)}</span><b>{html.escape(str(value))}</b></div>"
                    for label, value in rows
                ) + (f'<div class="is-total"><span>{html.escape(tr("Queue Budget"))}</span>'
                     f'<b>{html.escape(view._money(float(budget)))}</b></div>') + "</div>",
                unsafe_allow_html=True,
            )
            reason = None
            if not ideas:
                reason = tr("Queue Needs Ideas")
            elif len(ideas) > production.MAX_IDEAS:
                reason = tr("Queue Too Many").format(count=production.MAX_IDEAS)
            elif not connected:
                reason = tr("Story Needs Connection")
            elif not writer_ok:
                reason = tr("Story Rewrite Needs Writer")
            elif budget <= 0:
                reason = tr("Queue Needs Budget")
            if total is not None and budget > 0 and total > budget:
                st.warning(tr("Queue Over Budget").format(total=view._price(total), budget=view._money(float(budget))),
                           icon=":material/warning:")
            if st.button(tr("Queue Start").format(count=len(ideas), budget=view._money(float(budget))),
                         key="queue_start", type="primary", use_container_width=True, disabled=bool(reason),
                         help=reason or tr("Queue Start Help"), icon=":material/playlist_play:"):
                queue = production.create(cid, ideas, {
                    "seconds": int(seconds), "speech": speech, "language": config.ui.get("video_language") or "",
                    "style": style, "aspect": aspect, "image_model": image_model, "video_model": video_model,
                    "characters": [item["id"] for item in library], "animated": animated, "shots": shots,
                }, budget, review=review, at_once=at_once)
                _start(tr, queue["id"], finish=False)
                st.session_state["queue_started"] = True
                st.rerun()
            if reason:
                st.caption(reason)


def _start(tr, queue_id: str, finish: bool) -> None:
    params = view._base_params()
    tell = view._progress(tr)
    jobs.forget(f"queue-{queue_id}")
    jobs.start_job(f"queue-{queue_id}", tr("Queue Running"),
                   lambda report: production.run(queue_id, params, finish=finish, progress=tell(report))["id"])


def _finish_cost(queue: dict) -> float | None:
    """What animating the reviewed episodes would cost (free estimates, cached per story)."""
    total = 0.0
    for item in queue["items"]:
        if item["state"] != production.REVIEW or not item.get("story_id") or not queue["settings"]["animated"]:
            continue
        try:
            current = story.get(item["story_id"])
        except story.StoryError:
            continue
        missing = [scene for scene in current["scenes"] if not scene.get("video")]
        cost = view._animation_cost(
            current["id"], f"{current.get('video_model')}|{len(missing)}|{sum(len(s['narration']) for s in missing)}",
            current)
        if not cost or cost.get("total") is None:
            return None
        total += cost["total"]
    return round(total, 2)


def _render_items(tr, queue: dict) -> None:
    for number, item in enumerate(queue["items"], start=1):
        row = st.columns([0.35, 3.2, 1.5, 0.9], vertical_alignment="center")
        row[0].markdown(f"**{number}**")
        title = item.get("title") or item["idea"]
        row[1].markdown(html.escape(title[:110]))
        if item.get("error"):
            row[1].caption(f":material/warning: {item['error'][:220]}")
        row[2].markdown(f":material/{_STATE_ICONS.get(item['state'], 'schedule')}: {tr('Queue State ' + item['state'])}")
        if item.get("story_id"):
            row[3].button(tr("Queue Open"), key=f"queue-open-{queue['id']}-{item['id']}", use_container_width=True,
                          on_click=_open_story, args=(item["story_id"],))


@st.fragment(run_every="5s")
def _watch(tr, queue_id: str) -> None:
    """A running queue, read again every few seconds: its ideas change state while this tab only looks."""
    try:
        queue = production.get(queue_id)
    except production.QueueError:
        return
    _render_items(tr, queue)
    if not jobs.any_running(f"queue-{queue_id}"):
        st.rerun(scope="app")


def _render_queue(tr, queue: dict) -> None:
    queue_id = queue["id"]
    running = jobs.any_running(f"queue-{queue_id}")
    states = [item["state"] for item in queue["items"]]
    with st.container(border=True, key=f"queue-{queue_id}"):
        head = st.columns([3, 2], vertical_alignment="center")
        head[0].markdown(f"**{tr('Queue Title').format(when=time.strftime('%d/%m %H:%M', time.localtime(queue['created_at'])), count=len(states))}**")
        head[1].caption(tr("Queue Spent").format(spent=view._money(queue["spent"]), budget=view._money(queue["budget"]),
                                                 done=states.count(production.DONE), total=len(states)))
        st.progress(min(1.0, queue["spent"] / queue["budget"]) if queue["budget"] else 0.0)
        if queue.get("note") and not running:
            st.warning(tr("Queue Paused").format(reason=queue["note"]), icon=":material/pause_circle:")
        jobs.render_jobs(f"queue-{queue_id}", tr)
        if running:
            _watch(tr, queue_id)
        else:
            _render_items(tr, queue)
        actions = st.columns(3)
        if running:
            actions[0].button(tr("Queue Stop"), key=f"queue-stop-{queue_id}", icon=":material/stop_circle:",
                              use_container_width=True, on_click=production.stop, args=(queue_id,),
                              help=tr("Queue Stop Help"))
            return
        connected = higgsfield.is_configured()
        waiting = len(production.pending(queue))
        if actions[0].button(tr("Queue Resume").format(count=waiting), key=f"queue-resume-{queue_id}",
                             icon=":material/play_arrow:", use_container_width=True,
                             disabled=not waiting or not connected, help=tr("Queue Resume Help")):
            _start(tr, queue_id, finish=False)
            st.rerun()
        reviewed = states.count(production.REVIEW)
        cost = _finish_cost(queue) if reviewed and connected else None
        left = round(queue["budget"] - queue["spent"], 2)
        with actions[1].popover(tr("Queue Finish").format(count=reviewed) + (f" {view._price(cost)}" if reviewed else ""),
                                icon=":material/movie_filter:", use_container_width=True,
                                disabled=not reviewed or not connected):
            st.markdown(tr("Queue Finish Cost").format(count=reviewed, total=view._price(cost), left=view._money(max(0.0, left))))
            if cost is not None and cost > left:
                st.warning(tr("Queue Finish Short"), icon=":material/warning:")
            st.caption(tr("Queue Finish Help"))
            if st.button(tr("Queue Finish Confirm").format(total=view._price(cost)), key=f"queue-finish-{queue_id}",
                         type="primary", use_container_width=True, icon=":material/movie_filter:"):
                _start(tr, queue_id, finish=True)
                st.rerun()
        with actions[2].popover(tr("Queue Delete"), icon=":material/delete:", use_container_width=True):
            st.caption(tr("Queue Delete Help"))
            if st.button(tr("Queue Delete Confirm"), key=f"queue-delete-{queue_id}", use_container_width=True):
                production.delete(queue_id)
                jobs.forget(f"queue-{queue_id}")
                st.rerun()


def render(tr, channel: dict) -> None:
    _render_new(tr, channel)
    queues = production.list_queues(channel["id"])
    if queues:
        st.markdown(f"#### {tr('Queue List')}")
    for queue in queues:
        _render_queue(tr, queue)
