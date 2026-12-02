"""Edit mode of the WebUI: change a finished video and render it again.

Layout: header with the render action; inspector for the selected clip |
monitor | subtitles, title and music; and an interactive timeline at the
bottom where clips are dragged to reorder and clicked to select.
"""

from __future__ import annotations

import html
import json
import os

import streamlit as st

from app.services import editor
from app.utils import utils
from webui import icons, media_picker

TIMELINE_PX_PER_SECOND = 56

_TIMELINE = st.components.v2.component(
    "mpt_timeline",
    html="""
        <div class="tl">
            <div class="tl-scroll">
                <div class="tl-tracks">
                    <div class="tl-ruler" title=""></div>
                    <div class="tl-row"><span class="tl-label">CLIPS</span><div class="tl-clips"></div></div>
                    <div class="tl-row"><span class="tl-label">TEXTO</span><div class="tl-subs"></div></div>
                    <div class="tl-playhead"><span class="tl-head"></span><span class="tl-time">0:00.0</span></div>
                </div>
            </div>
            <p class="tl-hint"></p>
        </div>
    """,
    css="""
        .tl { font-family: var(--st-font, Inter, sans-serif); color: #ededf0; user-select: none; }
        .tl-scroll {
            overflow-x: auto; padding: 0.3rem 0 0.6rem; border-radius: 14px;
            background: #0a0a0d; border: 1px solid rgba(255,255,255,0.08);
        }
        .tl-tracks { position: relative; width: max-content; min-width: 100%; padding-right: 32px; }
        .tl-ruler {
            position: relative; height: 24px; margin-left: 64px; cursor: col-resize;
            background: repeating-linear-gradient(90deg, rgba(255,255,255,0.10) 0 1px, transparent 1px var(--tick));
            background-size: var(--tick) 6px; background-repeat: repeat-x; background-position: 0 100%;
        }
        .tl-ruler span {
            position: absolute; top: 2px; font-size: 10px; color: #7a7a85;
            border-left: 1px solid rgba(255,255,255,0.18); padding-left: 3px; height: 20px;
        }
        .tl-row { display: flex; align-items: stretch; margin-top: 6px; }
        .tl-label {
            flex: 0 0 64px; display: grid; place-items: center; font-size: 9px;
            letter-spacing: 0.12em; color: #6c6c76; font-weight: 700;
        }
        .tl-clips { display: flex; gap: 0; }
        .tl-clip {
            position: relative; flex: 0 0 auto; height: 86px; margin-right: 3px; border-radius: 10px;
            background: #1b1b22 center / cover no-repeat; cursor: grab; overflow: hidden; box-sizing: border-box;
            border: 2px solid transparent; transition: transform .2s, border-color .2s, opacity .2s;
            box-shadow: inset 0 0 0 1px rgba(255,255,255,0.08);
        }
        .tl-clip:hover { transform: translateY(-2px); border-color: rgba(200,255,46,0.45); }
        .tl-clip.is-selected { border-color: #c8ff2e; box-shadow: 0 0 0 3px rgba(200,255,46,0.25); }
        .tl-clip.is-live:not(.is-selected) { border-color: rgba(255,255,255,0.55); }
        .tl-clip.is-dragging { opacity: 0.35; }
        .tl-clip.drop-before { box-shadow: -4px 0 0 0 #c8ff2e; }
        .tl-clip.drop-after { box-shadow: 4px 0 0 0 #c8ff2e; }
        .tl-clip::after {
            content: ""; position: absolute; inset: 0;
            background: linear-gradient(180deg, rgba(0,0,0,0.55), transparent 40%, transparent 60%, rgba(0,0,0,0.65));
        }
        .tl-num, .tl-dur {
            position: absolute; z-index: 1; font-size: 10px; font-weight: 700;
            padding: 1px 6px; border-radius: 999px;
        }
        .tl-num { top: 5px; left: 5px; background: rgba(0,0,0,0.6); color: #c8ff2e; }
        .tl-dur { bottom: 5px; right: 5px; background: rgba(0,0,0,0.6); color: #fff; }
        .tl-subs { position: relative; height: 34px; }
        .tl-sub {
            position: absolute; top: 0; height: 30px; padding: 0 8px; border-radius: 8px;
            background: rgba(123,97,255,0.22); border: 1px solid rgba(123,97,255,0.5);
            font-size: 11px; line-height: 30px; white-space: nowrap; overflow: hidden;
            text-overflow: ellipsis; box-sizing: border-box; cursor: pointer; transition: background .2s;
        }
        .tl-sub.is-live { background: rgba(123,97,255,0.45); color: #fff; }
        .tl-sub.is-selected { background: rgba(200,255,46,0.18); border-color: #c8ff2e; }
        .tl-playhead {
            position: absolute; top: 0; bottom: 0; left: 64px; width: 2px; margin-left: -1px;
            will-change: transform;
            background: #ff4d5e; box-shadow: 0 0 10px rgba(255,77,94,0.8); z-index: 5;
            cursor: col-resize; touch-action: none;
        }
        .tl-head {
            position: absolute; top: 0; left: 50%; width: 14px; height: 14px; transform: translateX(-50%);
            background: #ff4d5e; clip-path: polygon(0 0, 100% 0, 100% 55%, 50% 100%, 0 55%);
        }
        .tl-time {
            position: absolute; top: -1px; left: 10px; padding: 1px 6px; border-radius: 6px;
            background: #ff4d5e; color: #fff; font-size: 10px; font-weight: 700; white-space: nowrap;
            font-variant-numeric: tabular-nums;
        }
        .tl-hint { margin: 0.45rem 0 0; font-size: 12px; color: #8d8d98; }
    """,
    js="""
        export default function(component) {
            const { data, parentElement, setTriggerValue } = component;
            const pps = data.pxPerSecond;
            const labelWidth = 64;
            const overlap = data.overlap || 0;
            const scroller = parentElement.querySelector(".tl-scroll");
            const tracks = parentElement.querySelector(".tl-tracks");
            const clipsBox = parentElement.querySelector(".tl-clips");
            const subsBox = parentElement.querySelector(".tl-subs");
            const ruler = parentElement.querySelector(".tl-ruler");
            const playhead = parentElement.querySelector(".tl-playhead");
            const timeLabel = parentElement.querySelector(".tl-time");
            parentElement.querySelector(".tl-hint").textContent = data.hint;

            // Clip positions come from Python, the same ones the monitor plays.
            const starts = data.layout.map((item) => item.start);
            const last = data.layout[data.layout.length - 1];
            const cursor = last ? last.start + last.duration : 0;
            const total = Math.max(cursor, ...data.subtitles.map((cue) => cue.end), 1);

            ruler.replaceChildren();
            ruler.style.width = (total * pps) + "px";
            ruler.style.setProperty("--tick", pps + "px");
            for (let second = 0; second <= total; second += 5) {
                const tick = document.createElement("span");
                tick.style.left = (second * pps) + "px";
                tick.textContent = second + "s";
                ruler.appendChild(tick);
            }

            // One clock for the whole editor: the live monitor when it is on,
            // otherwise the player of the last render.
            const clock = () => {
                const live = window.__mptEditorClock;
                if (live && live.active) return live;
                const video = document.querySelector(".st-key-editor_monitor video");
                if (!video) return null;
                return {
                    time: () => video.currentTime || 0,
                    seek: (seconds) => { video.currentTime = seconds; },
                    playing: () => !video.paused,
                    pause: () => video.pause(),
                };
            };
            const seek = (seconds) => {
                const clamped = Math.max(0, Math.min(seconds, total));
                const current = clock();
                if (current) current.seek(clamped);
                place(clamped);
            };

            clipsBox.replaceChildren();
            let dragged = null;
            const clear = () => clipsBox.querySelectorAll(".tl-clip").forEach(
                (node) => node.classList.remove("drop-before", "drop-after"));
            const clipNodes = data.clips.map((clip, index) => {
                const node = document.createElement("div");
                const visible = clip.duration - (index < data.clips.length - 1 ? overlap : 0);
                node.className = "tl-clip" + (index === data.selected ? " is-selected" : "");
                node.style.width = Math.max(40, visible * pps - 3) + "px";
                if (clip.thumb) node.style.backgroundImage = "url(" + clip.thumb + ")";
                node.draggable = true;
                node.title = clip.label;
                node.innerHTML = '<span class="tl-num"></span><span class="tl-dur"></span>';
                node.querySelector(".tl-num").textContent = String(index + 1).padStart(2, "0");
                node.querySelector(".tl-dur").textContent = clip.duration.toFixed(1) + "s";
                node.addEventListener("click", () => {
                    // Show the selection at once; Python catches up in the background.
                    clipsBox.querySelectorAll(".tl-clip").forEach(
                        (other, i) => other.classList.toggle("is-selected", i === index));
                    seek(starts[index] + 0.05);
                    if (index !== data.selected) setTriggerValue("select", index);
                });
                node.addEventListener("dragstart", (event) => {
                    dragged = index;
                    node.classList.add("is-dragging");
                    event.dataTransfer.effectAllowed = "move";
                    event.dataTransfer.setData("text/plain", String(index));
                });
                node.addEventListener("dragend", () => { node.classList.remove("is-dragging"); clear(); });
                node.addEventListener("dragover", (event) => {
                    event.preventDefault();
                    clear();
                    const rect = node.getBoundingClientRect();
                    node.classList.add(event.clientX < rect.left + rect.width / 2 ? "drop-before" : "drop-after");
                });
                node.addEventListener("drop", (event) => {
                    event.preventDefault();
                    const rect = node.getBoundingClientRect();
                    const after = event.clientX >= rect.left + rect.width / 2;
                    clear();
                    if (dragged === null || dragged === index) return;
                    const order = data.clips.map((_, i) => i).filter((i) => i !== dragged);
                    order.splice(order.indexOf(index) + (after ? 1 : 0), 0, dragged);
                    setTriggerValue("reorder", order);
                });
                clipsBox.appendChild(node);
                return node;
            });

            subsBox.replaceChildren();
            subsBox.style.width = (total * pps) + "px";
            const subNodes = data.subtitles.map((cue, index) => {
                const node = document.createElement("div");
                node.className = "tl-sub" + (index === data.selectedSubtitle ? " is-selected" : "");
                node.style.left = (cue.start * pps) + "px";
                node.style.width = Math.max(24, (cue.end - cue.start) * pps - 2) + "px";
                node.textContent = cue.text;
                node.title = cue.text;
                node.addEventListener("click", () => {
                    subsBox.querySelectorAll(".tl-sub").forEach(
                        (other, i) => other.classList.toggle("is-selected", i === index));
                    seek(cue.start + 0.05);
                });
                subsBox.appendChild(node);
                return node;
            });

            const format = (seconds) => {
                const minutes = Math.floor(seconds / 60);
                return minutes + ":" + (seconds - minutes * 60).toFixed(1).padStart(4, "0");
            };
            let shownClip = -2, shownCue = -2, shownTime = -1;
            function place(seconds) {
                // Only touch the page when something visible changes.
                if (Math.abs(seconds - shownTime) < 0.02) return;
                shownTime = seconds;
                playhead.style.transform = "translateX(" + (seconds * pps) + "px)";
                timeLabel.textContent = format(seconds);
                const clip = starts.findLastIndex((start) => start <= seconds + 1e-3);
                if (clip !== shownClip) {
                    clipNodes[shownClip] && clipNodes[shownClip].classList.remove("is-live");
                    clipNodes[clip] && clipNodes[clip].classList.add("is-live");
                    shownClip = clip;
                }
                const cue = data.subtitles.findIndex((item) => item.start <= seconds && seconds < item.end);
                if (cue !== shownCue) {
                    subNodes[shownCue] && subNodes[shownCue].classList.remove("is-live");
                    subNodes[cue] && subNodes[cue].classList.add("is-live");
                    shownCue = cue;
                }
            }

            // Scrub: drag on the ruler or the playhead moves the video.
            let scrubbing = false;
            const secondsAt = (clientX) => {
                const rect = tracks.getBoundingClientRect();
                return (clientX - rect.left - labelWidth) / pps;
            };
            const startScrub = (event) => {
                scrubbing = true;
                event.target.setPointerCapture && event.target.setPointerCapture(event.pointerId);
                const current = clock();
                if (current && current.playing()) current.pause();
                seek(secondsAt(event.clientX));
            };
            const moveScrub = (event) => { if (scrubbing) seek(secondsAt(event.clientX)); };
            const endScrub = () => { scrubbing = false; };
            ruler.addEventListener("pointerdown", startScrub);
            playhead.addEventListener("pointerdown", startScrub);
            window.addEventListener("pointermove", moveScrub);
            window.addEventListener("pointerup", endScrub);

            // Follow the video while it plays; keep the playhead in view.
            let frame = 0;
            const follow = () => {
                const current = clock();
                if (current && !scrubbing) {
                    const seconds = current.time();
                    place(seconds);
                    if (current.playing()) {
                        const x = labelWidth + seconds * pps;
                        const left = scroller.scrollLeft;
                        if (x < left + 80 || x > left + scroller.clientWidth - 80) {
                            scroller.scrollLeft = Math.max(0, x - scroller.clientWidth / 3);
                        }
                    }
                }
                frame = requestAnimationFrame(follow);
            };
            place(0);
            frame = requestAnimationFrame(follow);

            return () => {
                cancelAnimationFrame(frame);
                window.removeEventListener("pointermove", moveScrub);
                window.removeEventListener("pointerup", endScrub);
            };
        }
    """,
)

# Live preview: plays the edited timeline in the browser, with no render.
# It owns the editor clock (window.__mptEditorClock); the timeline reads and
# moves that clock, so the playhead, the picture and the selection always
# agree with each other.
_MONITOR = st.components.v2.component(
    "mpt_monitor",
    html="""
        <div class="mon">
            <div class="mon-screen">
                <video class="mon-video a on" muted playsinline preload="auto"></video>
                <video class="mon-video b" muted playsinline preload="auto"></video>
                <div class="mon-cap"></div>
                <div class="mon-badge"></div>
            </div>
            <div class="mon-controls">
                <button class="mon-play" type="button" aria-label="Play">__PLAY__</button>
                <span class="mon-time">0:00.0</span>
                <div class="mon-bar"><i></i></div>
            </div>
            <audio class="mon-audio" preload="auto"></audio>
        </div>
    """.replace("__PLAY__", icons.svg("play_arrow", 1.5)),
    css="""
        .mon { display: flex; flex-direction: column; align-items: center; gap: 10px;
               font-family: var(--st-font, Inter, sans-serif); color: #ededf0; }
        .mon-screen { position: relative; height: min(56vh, 620px); aspect-ratio: var(--ratio, 9 / 16);
               max-width: 100%; border-radius: 14px; overflow: hidden; background: #000;
               box-shadow: 0 30px 60px -20px rgba(0,0,0,0.9), 0 0 0 1px rgba(255,255,255,0.08); }
        .mon-video { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover;
               opacity: 0; transition: opacity .12s linear; }
        .mon-video.on { opacity: 1; }
        .mon-cap { position: absolute; left: 6%; right: 6%; bottom: 22%; text-align: center;
               font-weight: 800; font-size: clamp(13px, 2.2vh, 20px); line-height: 1.25; color: #fff;
               text-shadow: 0 2px 0 #000, 0 0 8px rgba(0,0,0,.9); }
        .mon-badge { position: absolute; top: 10px; left: 10px; padding: 3px 9px; border-radius: 999px;
               background: rgba(200,255,46,.9); color: #0b0b0e; font-size: 11px; font-weight: 700; }
        .mon-controls { display: flex; align-items: center; gap: 10px; width: min(100%, 420px); }
        .mon-play { display: grid; place-items: center; width: 38px; height: 38px; padding: 0;
               border-radius: 50%; border: 0; cursor: pointer; background: #c8ff2e; color: #0b0b0e; }
        .mon-play svg { width: 24px; height: 24px; }
        .mon-time { font-size: 12px; font-variant-numeric: tabular-nums; color: #c4c4cc; min-width: 52px; }
        .mon-bar { position: relative; flex: 1; height: 6px; border-radius: 6px; cursor: pointer;
               background: rgba(255,255,255,.12); overflow: hidden; }
        .mon-bar i { position: absolute; inset: 0; background: #c8ff2e; transform-origin: left;
               transform: scaleX(0); }
    """,
    js="""
        export default function(component) {
            const { data, parentElement } = component;
            const root = parentElement.querySelector(".mon");
            const screen = root.querySelector(".mon-screen");
            const videos = [...root.querySelectorAll(".mon-video")];
            const audio = root.querySelector(".mon-audio");
            const caption = root.querySelector(".mon-cap");
            const playButton = root.querySelector(".mon-play");
            const ICON_PLAY = __PLAY_JSON__;
            const ICON_PAUSE = __PAUSE_JSON__;
            const timeLabel = root.querySelector(".mon-time");
            const bar = root.querySelector(".mon-bar");
            const fill = bar.querySelector("i");
            root.querySelector(".mon-badge").textContent = data.badge;
            screen.style.setProperty("--ratio", data.ratio);
            const clips = data.clips;
            const total = Math.max(0.1, data.total);
            if (audio.getAttribute("src") !== data.audio) audio.setAttribute("src", data.audio);

            // Survive reruns: an edit redraws the component but keeps the position.
            const saved = window.__mptMonitorState || {};
            let t = Math.min(saved.t || 0, total);
            let playing = false;
            let clockStart = 0, clockBase = 0;
            const loaded = [-1, -1];
            let active = 0;

            const now = () => playing ? Math.min(total, clockBase + (performance.now() - clockStart) / 1000) : t;
            const clipAt = (time) => Math.max(0, clips.findLastIndex((clip) => clip.start <= time + 1e-3));
            const format = (s) => Math.floor(s / 60) + ":" + (s % 60).toFixed(1).padStart(4, "0");

            function load(slot, index) {
                if (loaded[slot] === index || !clips[index]) return;
                loaded[slot] = index;
                videos[slot].src = clips[index].url;
                videos[slot].load();
            }
            function show(index, time) {
                if (!clips[index]) return;
                let slot = loaded.indexOf(index);
                if (slot < 0) { slot = 1 - active; load(slot, index); }
                if (slot !== active) {
                    videos[active].classList.remove("on");
                    videos[active].pause();
                    videos[slot].classList.add("on");
                    active = slot;
                }
                const video = videos[active];
                const local = Math.max(0, Math.min(time - clips[index].start, clips[index].duration - 0.04));
                if (Math.abs((video.currentTime || 0) - local) > 0.25 && video.readyState >= 1) {
                    try { video.currentTime = local; } catch (error) {}
                }
                if (playing && video.paused) video.play().catch(() => {});
                if (!playing && !video.paused) video.pause();
                const next = index + 1;
                if (next < clips.length && loaded[1 - active] !== next) load(1 - active, next);
            }
            function draw(time) {
                show(clipAt(time), time);
                const cue = data.subtitles.find((item) => item.start <= time && time < item.end);
                const text = cue ? cue.text : "";
                if (caption.textContent !== text) caption.textContent = text;
                timeLabel.textContent = format(time);
                fill.style.transform = "scaleX(" + (time / total) + ")";
            }
            function syncAudio() {
                const length = audio.duration || 0;
                if (t >= length) { if (!audio.paused) audio.pause(); return; }
                if (Math.abs(audio.currentTime - t) > 0.2) audio.currentTime = t;
                if (audio.paused) audio.play().catch(() => {});
            }
            function play() {
                if (t >= total - 0.05) t = 0;
                playing = true;
                clockBase = t;
                clockStart = performance.now();
                syncAudio();
                playButton.innerHTML = ICON_PAUSE;
            }
            function pause() {
                t = now();
                playing = false;
                audio.pause();
                videos.forEach((video) => video.pause());
                playButton.innerHTML = ICON_PLAY;
            }
            function seek(time) {
                t = Math.max(0, Math.min(time, total));
                if (playing) { clockBase = t; clockStart = performance.now(); syncAudio(); }
                else if (audio.duration && t < audio.duration) audio.currentTime = t;
                draw(t);
            }

            let frame = 0;
            const tick = () => {
                if (playing) {
                    t = now();
                    if (t >= total) { t = total; pause(); }
                    else syncAudio();
                }
                draw(t);
                window.__mptMonitorState = { t };
                frame = requestAnimationFrame(tick);
            };

            playButton.onclick = () => (playing ? pause() : play());
            bar.onclick = (event) => {
                const rect = bar.getBoundingClientRect();
                seek(((event.clientX - rect.left) / rect.width) * total);
            };
            const clock = {
                active: true,
                time: () => t,
                seek,
                playing: () => playing,
                pause,
            };
            window.__mptEditorClock = clock;
            load(0, clipAt(t));
            frame = requestAnimationFrame(tick);

            return () => {
                cancelAnimationFrame(frame);
                pause();
                if (window.__mptEditorClock === clock) window.__mptEditorClock = null;
            };
        }
    """.replace("__PLAY_JSON__", json.dumps(icons.svg("play_arrow", 1.5))).replace("__PAUSE_JSON__", json.dumps(icons.svg("pause", 1.5))),
)


def open_editor(task_id: str) -> None:
    st.session_state["editor_task_id"] = task_id
    st.session_state.pop("editor_project", None)
    st.session_state["editor_selected"] = 0


def close_editor() -> None:
    for key in ("editor_task_id", "editor_project", "editor_selected", "editor_subtitle"):
        st.session_state.pop(key, None)


def _project() -> dict:
    task_id = st.session_state["editor_task_id"]
    project = st.session_state.get("editor_project")
    if not project or project.get("task_id") != task_id:
        project = editor.load_project(task_id)
        st.session_state["editor_project"] = project
    return project


def _clip_label(clip: dict) -> str:
    return f"{os.path.basename(clip['source'])} · {clip['start']:.1f}s → {clip['end']:.1f}s"


def _save(project: dict) -> None:
    editor.save_project(project)
    st.session_state["editor_project"] = project


# --- callbacks ------------------------------------------------------------------
# Streamlit runs widget callbacks before the script, so every change below is
# already in place when the editor draws: one rerun per click, never two.


def _on_timeline_select() -> None:
    event = st.session_state.get("editor_timeline") or {}
    index = event.get("select") if hasattr(event, "get") else None
    project = st.session_state.get("editor_project")
    if project and isinstance(index, int) and 0 <= index < len(project["clips"]):
        st.session_state["editor_selected"] = index


def _on_timeline_reorder() -> None:
    event = st.session_state.get("editor_timeline") or {}
    order = event.get("reorder") if hasattr(event, "get") else None
    project = st.session_state.get("editor_project")
    if not project or not isinstance(order, list):
        return
    clips = project["clips"]
    if sorted(order) != list(range(len(clips))) or order == list(range(len(clips))):
        return
    selected = int(st.session_state.get("editor_selected", 0))
    project["clips"] = [clips[i] for i in order]
    if 0 <= selected < len(clips):
        st.session_state["editor_selected"] = order.index(selected)
    _save(project)


def _move_clip(offset: int) -> None:
    project = st.session_state["editor_project"]
    clips = project["clips"]
    selected = int(st.session_state.get("editor_selected", 0))
    target = selected + offset
    if 0 <= selected < len(clips) and 0 <= target < len(clips):
        clips[selected], clips[target] = clips[target], clips[selected]
        st.session_state["editor_selected"] = target
        _save(project)


def _duplicate_clip() -> None:
    project = st.session_state["editor_project"]
    selected = int(st.session_state.get("editor_selected", 0))
    if 0 <= selected < len(project["clips"]):
        project["clips"].insert(selected + 1, dict(project["clips"][selected]))
        st.session_state["editor_selected"] = selected + 1
        _save(project)


def _delete_clip() -> None:
    project = st.session_state["editor_project"]
    selected = int(st.session_state.get("editor_selected", 0))
    if len(project["clips"]) > 1 and 0 <= selected < len(project["clips"]):
        project["clips"].pop(selected)
        st.session_state["editor_selected"] = max(0, selected - 1)
        _save(project)


def _replace_clip(source: str) -> None:
    project = st.session_state["editor_project"]
    selected = int(st.session_state.get("editor_selected", 0))
    if not 0 <= selected < len(project["clips"]):
        return
    current = project["clips"][selected]
    duration = max(editor.MIN_CLIP_SECONDS, current["end"] - current["start"])
    length = editor.source_duration(source) or duration
    project["clips"][selected] = {"source": source, "start": 0.0, "end": round(min(duration, length), 3)}
    _save(project)


def _trim_clip(selected: int, start_key: str, duration_key: str) -> None:
    project = st.session_state["editor_project"]
    if not 0 <= selected < len(project["clips"]):
        return
    clip = project["clips"][selected]
    start = round(float(st.session_state[start_key]), 3)
    end = round(start + float(st.session_state[duration_key]), 3)
    if (start, end) != (clip["start"], clip["end"]):
        clip["start"], clip["end"] = start, end
        _save(project)


def _start_render() -> None:
    project = st.session_state["editor_project"]
    _save(project)
    # The service ignores repeated clicks and renders with no changes.
    editor.start_render(project)


# --- panels -----------------------------------------------------------------------


def _render_header(project: dict, tr) -> None:
    """Drawn after the panels, so it reflects the edits made in this same run."""
    running = editor.render_status(project["task_id"]).get("state") == "running"
    has_video = bool(editor.final_video(project["task_id"], project["index"]))
    changed = editor.has_changes(project) or not has_video
    if running:
        label, help_text = tr("Editor Rendering"), None
    elif changed:
        label, help_text = tr("Editor Render"), None
    else:
        label, help_text = tr("Editor No Changes"), tr("Editor No Changes Help")
    with st.container(key="editor_header", horizontal=True, vertical_alignment="center"):
        st.button(
            tr("Editor Back"), key="editor_back", icon=":material/arrow_back:",
            on_click=close_editor, width="content",
        )
        st.markdown(
            '<div class="mpt-editor-title"><span class="mpt-tag">EDIT</span>'
            f"<b>{html.escape(project['subject'] or project['task_id'])}</b></div>",
            unsafe_allow_html=True,
        )
        # Every edit is saved as it happens, so there is no Save button.
        st.markdown(
            f'<span class="mpt-tag mpt-tag--ghost">{icons.svg("check_circle", 1.05)}{html.escape(tr("Editor Saved Auto"))}</span>',
            unsafe_allow_html=True,
        )
        st.button(
            label, key="editor_render", type="primary", icon=":material/movie:",
            disabled=running or not changed, help=help_text,
            on_click=_start_render, width="content",
        )


def _render_clip_inspector(project: dict, tr) -> None:
    clips = project["clips"]
    if not clips:
        st.info(tr("Editor No Clips"))
        return
    selected = min(int(st.session_state.get("editor_selected", 0)), len(clips) - 1)
    clip = clips[selected]
    st.markdown(
        f'<div class="mpt-panel-head"><span class="mpt-panel-head__num">{selected + 1:02d}</span>'
        f'<span class="mpt-panel-head__title">{tr("Editor Clip")}</span>'
        '<span class="mpt-panel-head__line"></span></div>',
        unsafe_allow_html=True,
    )
    thumb = editor.thumbnail(project["task_id"], clip["source"], clip["start"] + 0.3, 320)
    if thumb:
        st.image(thumb, use_container_width=True)
    st.caption(_clip_label(clip))

    length = editor.source_duration(clip["source"]) or clip["end"]
    # Keys carry the clip identity so the inputs reset when another clip is selected.
    identity = f"{selected}_{abs(hash((clip['source'], clip['start'], clip['end']))) % 10**8}"
    start_key, duration_key = f"editor_start_{identity}", f"editor_duration_{identity}"
    columns = st.columns(2)
    columns[0].number_input(
        tr("Editor Clip Start"), 0.0, max(0.0, length - editor.MIN_CLIP_SECONDS),
        float(clip["start"]), 0.5, key=start_key,
        on_change=_trim_clip, args=(selected, start_key, duration_key),
    )
    columns[1].number_input(
        tr("Editor Clip Duration"), editor.MIN_CLIP_SECONDS,
        max(editor.MIN_CLIP_SECONDS, length - clip["start"]),
        float(min(clip["end"] - clip["start"], max(editor.MIN_CLIP_SECONDS, length - clip["start"]))),
        0.5, key=duration_key,
        on_change=_trim_clip, args=(selected, start_key, duration_key),
    )

    actions = st.columns(4)
    actions[0].button("", key="editor_left", icon=":material/arrow_back:", help=tr("Editor Move Left"),
                      disabled=selected == 0, use_container_width=True, on_click=_move_clip, args=(-1,))
    actions[1].button("", key="editor_right", icon=":material/arrow_forward:", help=tr("Editor Move Right"),
                      disabled=selected >= len(clips) - 1, use_container_width=True,
                      on_click=_move_clip, args=(1,))
    actions[2].button("", key="editor_duplicate", icon=":material/content_copy:", help=tr("Editor Duplicate"),
                      use_container_width=True, on_click=_duplicate_clip)
    actions[3].button("", key="editor_delete", icon=":material/delete:", help=tr("Editor Delete"),
                      disabled=len(clips) <= 1, use_container_width=True, on_click=_delete_clip)

    st.markdown(f"**{tr('Editor Replace')}**")
    candidates = [source for source in editor.candidate_sources(project) if source != clip["source"]]
    grid = st.columns(3)
    for position, source in enumerate(candidates[:12]):
        with grid[position % 3]:
            image = editor.thumbnail(project["task_id"], source, 0.5, 200)
            if image:
                st.image(image, use_container_width=True)
            st.button(tr("Editor Use"), key=f"editor_use_{position}", use_container_width=True,
                      on_click=_replace_clip, args=(source,))

    source = editor.clip_source(project, clip)
    if source.get("license"):
        media_picker.credit(tr, source)
    query = source.get("search_term") or project["subject"].partition("\n")[0]
    media = media_picker.pick(tr, f"editor_media_{project['task_id']}_{selected}", query)
    if media:
        path, credit = media
        try:
            path = editor.prepare_replacement(project["task_id"], path, clip["end"] - clip["start"])
            if credit:
                credit["local_file"] = os.path.basename(path)
                project["material_sources"] = [*(project.get("material_sources") or []), credit]
            _replace_clip(path)
            st.rerun()
        except (OSError, RuntimeError, ValueError) as exc:
            st.error(tr("Media Import Failed").format(error=str(exc)))

    with st.expander(tr("Editor Stock Videos")):
        with st.form("editor_search", border=False):
            term = st.text_input(tr("Editor Search Footage"), placeholder="coffee beans roasting")
            searched = st.form_submit_button(tr("Editor Search"), icon=":material/search:", use_container_width=True)
    if searched and term.strip():
        params = project.get("params", {})
        with st.spinner(tr("Editor Searching")):
            try:
                found = editor.search_footage(
                    term, params.get("video_source") or "pixabay", params.get("video_aspect") or "9:16"
                )
            except Exception as exc:
                st.error(str(exc))
                found = []
        if found:
            project["extra_sources"] = list(dict.fromkeys(found + list(project.get("extra_sources") or [])))
            st.session_state["editor_project"] = project
            st.rerun()
        else:
            st.warning(tr("Editor Nothing Found"))


@st.fragment(run_every="2s")
def _poll_render(task_id: str, tr) -> None:
    """Polls every 2 s, and only exists while a render runs.

    A poll that lands together with a click makes Streamlit drop the click, so
    nothing may poll while the user is just editing.
    """
    _show_render_status(task_id, tr)


def _render_render_status(task_id: str, tr) -> None:
    if editor.render_status(task_id).get("state") == "running":
        _poll_render(task_id, tr)
    else:
        _show_render_status(task_id, tr)


def _show_render_status(task_id: str, tr) -> None:
    status = editor.render_status(task_id)
    state = status.get("state")
    if state == "running":
        stage = {"clips": tr("Editor Stage Clips"), "subtitles": tr("Editor Stage Final"),
                 "final": tr("Editor Stage Final")}.get(status.get("message"), tr("Editor Rendering"))
        st.progress(min(1.0, float(status.get("progress") or 0.0)), text=stage)
    elif state == "failed":
        st.error(f"{tr('Editor Render Failed')}: {status.get('error')}")
    elif state == "done" and not st.session_state.get(f"editor_seen_{status.get('finished')}"):
        st.session_state[f"editor_seen_{status.get('finished')}"] = True
        st.session_state.pop("editor_project", None)
        st.rerun(scope="app")


def _media_url(path: str, mimetype: str, coordinates: str) -> str:
    """Serve a local file to the browser through Streamlit's media store."""
    from streamlit import runtime

    return runtime.get_instance().media_file_mgr.add(path, mimetype, coordinates)


def _layout(project: dict) -> list[dict]:
    durations = [{"duration": clip["end"] - clip["start"]} for clip in project["clips"]]
    return editor.timeline_layout(project["clips"], _crossfade_overlap(project, durations))


def _proxies(project: dict) -> list[str]:
    """Preview copies of every clip, made in parallel the first time only."""
    from concurrent.futures import ThreadPoolExecutor

    aspect = project.get("params", {}).get("video_aspect") or "9:16"
    jobs = [(clip["source"], clip["start"], clip["end"]) for clip in project["clips"]]
    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(
            pool.map(lambda job: editor.proxy(project["task_id"], job[0], job[1], job[2], aspect), jobs)
        )


def _render_live_preview(project: dict, tr) -> None:
    folder = os.path.join(utils.task_dir(), project["task_id"])
    with st.spinner(tr("Editor Preparing Preview")):
        proxies = _proxies(project)
    layout = _layout(project)
    clips = [
        {
            "url": _media_url(path, "video/mp4", f"editor-proxy-{index}") if path else "",
            "start": place["start"],
            "duration": place["duration"],
        }
        for index, (path, place) in enumerate(zip(proxies, layout))
    ]
    narration = os.path.join(folder, "audio.mp3")
    subtitles = project.get("subtitles") or []
    total = max(
        (clips[-1]["start"] + clips[-1]["duration"]) if clips else 0,
        max((cue["end"] for cue in subtitles), default=0),
    )
    aspect = project.get("params", {}).get("video_aspect") or "9:16"
    width, height = (int(part) for part in aspect.split(":")) if ":" in aspect else (9, 16)
    _MONITOR(
        key="editor_live",
        data={
            "clips": clips,
            "audio": _media_url(narration, "audio/mpeg", "editor-narration") if os.path.isfile(narration) else "",
            "subtitles": subtitles,
            "total": total,
            "ratio": f"{width} / {height}",
            "badge": tr("Editor Live Badge"),
        },
    )


def _render_monitor(project: dict, tr) -> None:
    st.markdown(
        '<div class="mpt-monitor-head"><span class="mpt-rec"></span>'
        f'<span class="mpt-monitor-head__title">{tr("Monitor Title")}</span></div>',
        unsafe_allow_html=True,
    )
    live, rendered = tr("Editor Mode Live"), tr("Editor Mode Render")
    mode = st.segmented_control(
        tr("Monitor Title"), [live, rendered], default=live,
        key="editor_monitor_mode", label_visibility="collapsed",
    )
    if mode != rendered:
        # What you see is the timeline as it is now, edits included.
        _render_live_preview(project, tr)
        _render_render_status(project["task_id"], tr)
        return

    final = editor.final_video(project["task_id"], project["index"])
    versions = editor.versions(project["task_id"], project["index"])
    if editor.has_changes(project):
        st.caption(tr("Editor Render Outdated"))
    # One player only: the current render, or the version picked below.
    playing = st.session_state.get("editor_version")
    source = playing if playing in versions else final
    with st.container(key="monitor_stage"):
        if source:
            st.video(source)
        else:
            st.caption(tr("Monitor Empty"))
    _render_render_status(project["task_id"], tr)
    if versions:
        labels = [tr("Editor Current")] + [os.path.basename(path) for path in versions]
        choice = st.selectbox(tr("Editor Versions"), labels, key="editor_version_pick")
        st.session_state["editor_version"] = (
            versions[labels.index(choice) - 1] if choice in labels[1:] else None
        )


def _render_side(project: dict, tr) -> None:
    tabs = st.tabs(
        [f":material/subtitles: {tr('Inspector Captions')}", f":material/title: {tr('Editor Title Music')}"],
        key="editor_side_tabs",
    )
    with tabs[0]:
        cues = project.get("subtitles") or []
        if not cues:
            st.caption(tr("Editor No Subtitles"))
        else:
            st.caption(tr("Editor Subtitles Help"))
            edited = st.data_editor(
                [{"start": cue["start"], "end": cue["end"], "text": cue["text"]} for cue in cues],
                key="editor_subtitles",
                use_container_width=True,
                num_rows="dynamic",
                height=min(560, 38 + 35 * (len(cues) + 1)),
                column_config={
                    "start": st.column_config.NumberColumn(tr("Editor From"), format="%.2f s", step=0.05, width="small"),
                    "end": st.column_config.NumberColumn(tr("Editor To"), format="%.2f s", step=0.05, width="small"),
                    "text": st.column_config.TextColumn(tr("Editor Text"), width="large"),
                },
            )
            rows = [
                {"start": float(row.get("start") or 0), "end": float(row.get("end") or 0), "text": str(row.get("text") or "")}
                for row in (edited if isinstance(edited, list) else [])
            ]
            if rows and rows != cues:
                project["subtitles"] = rows
                _save(project)
    with tabs[1]:
        before = {key: project.get(key) for key in ("hook_title_enabled", "hook_title", "bgm_file", "bgm_volume", "bgm_ducking")}
        project["hook_title_enabled"] = st.checkbox(
            tr("Hook Title"), value=project.get("hook_title_enabled", False), key="editor_hook_enabled"
        )
        project["hook_title"] = st.text_input(
            tr("Hook Title Text"), value=project.get("hook_title", ""), max_chars=120,
            key="editor_hook_text", disabled=not project["hook_title_enabled"],
        )
        songs = _songs()
        # Options are the visible labels; the song folder turns them back into paths.
        labels = [tr("Editor Music Same")] + songs
        current = os.path.basename(project.get("bgm_file") or "")
        chosen = st.selectbox(
            tr("Editor Music"), labels,
            index=labels.index(current) if current in songs else 0, key="editor_music",
        )
        project["bgm_file"] = os.path.join(utils.song_dir(), chosen) if chosen in songs else ""
        project["bgm_volume"] = st.slider(
            tr("Background Music Volume"), 0.0, 1.0, float(project.get("bgm_volume", 0.2)), 0.05, key="editor_volume"
        )
        project["bgm_ducking"] = st.checkbox(
            tr("Music Ducking"), value=project.get("bgm_ducking", False), key="editor_ducking"
        )
        if any(project.get(key) != value for key, value in before.items()):
            _save(project)


@st.cache_data(ttl=60, show_spinner=False)
def _songs() -> list[str]:
    return sorted(
        name for name in os.listdir(utils.song_dir()) if name.lower().endswith((".mp3", ".m4a", ".wav", ".ogg"))
    )


def _crossfade_overlap(project: dict, clips: list[dict]) -> float:
    """Seconds each join overlaps in the rendered video (0 without crossfade)."""
    from app.services import video

    transition = project.get("params", {}).get("video_transition_mode")
    if transition != "Crossfade" or len(clips) < 2:
        return 0.0
    return video._crossfade_overlap([clip["duration"] for clip in clips])


def _render_timeline(project: dict, tr) -> None:
    data_clips = [
        {
            "thumb": editor.thumbnail_data_uri(project["task_id"], clip["source"], clip["start"] + 0.3, 160),
            "duration": round(clip["end"] - clip["start"], 2),
            "label": _clip_label(clip),
        }
        for clip in project["clips"]
    ]
    subtitles = project.get("subtitles") or []
    _TIMELINE(
        key="editor_timeline",
        data={
            "clips": data_clips,
            "subtitles": subtitles,
            "selected": int(st.session_state.get("editor_selected", 0)),
            "selectedSubtitle": int(st.session_state.get("editor_subtitle", -1)),
            "total": max(
                sum(item["duration"] for item in data_clips),
                max((cue["end"] for cue in subtitles), default=0),
            ),
            "overlap": _crossfade_overlap(project, data_clips),
            "layout": _layout(project),
            "pxPerSecond": TIMELINE_PX_PER_SECOND,
            "hint": tr("Editor Timeline Hint"),
        },
        on_select_change=_on_timeline_select,
        on_reorder_change=_on_timeline_reorder,
    )


@st.fragment
def _workspace(tr) -> None:
    """
    The whole editor reruns on its own.

    Clicks, drags and edits inside it rerun only this fragment, not the rest of
    the WebUI page.
    """
    if not st.session_state.get("editor_task_id"):
        # "Back" was pressed: the studio must be drawn by a full rerun.
        st.rerun(scope="app")
    try:
        project = _project()
    except editor.EditorError as exc:
        st.error(str(exc))
        st.button(tr("Editor Back"), on_click=close_editor)
        return
    # The header sits on top but is filled last, after the panels applied this
    # run's edits; otherwise "Render" would lag one click behind.
    header = st.container()
    left, middle, right = st.columns([1.0, 1.05, 1.25], gap="medium")
    with left:
        with st.container(border=True, key="editor_inspector"):
            _render_clip_inspector(project, tr)
    with middle:
        with st.container(border=True, key="editor_monitor"):
            _render_monitor(project, tr)
    with right:
        with st.container(border=True, key="editor_side"):
            _render_side(project, tr)
    with st.container(border=True, key="editor_timeline_pane"):
        _render_timeline(project, tr)
    with header:
        _render_header(project, tr)


def render_editor(tr) -> None:
    """Full-width edit mode for ``st.session_state['editor_task_id']``."""
    _workspace(tr)
