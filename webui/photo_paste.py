"""Paste an image with Ctrl+V into the photos of a character.

Streamlit's file uploader takes files by browsing or dragging only; a copied
image (a screenshot, "Copy image" in a web page, a file copied in Explorer)
could not be pasted. This component listens to the page's ``paste`` event while
it is on screen and also has a button that reads the clipboard, and sends the
images to Python, which checks them and saves them on the chosen side.

Text pasted into any field is never touched: the event is taken only when the
clipboard holds an image, and not at all when it also holds text and the
cursor is in a text field.
"""

from __future__ import annotations

import base64
import binascii
import functools

import streamlit as st

from app.services import characters
from webui import icons

MAX_PER_PASTE = 6
# Base64 is 4/3 of the bytes; anything longer than this cannot be a valid image.
_MAX_BASE64 = characters.MAX_IMAGE_BYTES * 4 // 3 + 16

_ICON = icons.svg("content_paste", 1.4)
_ICON_BUTTON = icons.svg("content_paste", 1.2)

_COMPONENT = st.components.v2.component(
    "mpt_photo_paste",
    html="""
        <div class="pz" tabindex="0">
            <span class="pz-icon">__ICON__</span>
            <span class="pz-text"><b class="pz-title"></b><span class="pz-hint"></span><i class="pz-status"></i></span>
            <button class="pz-button" type="button">__ICON_BUTTON__<span></span></button>
        </div>
    """.replace("__ICON_BUTTON__", _ICON_BUTTON).replace("__ICON__", _ICON),
    css="""
        .pz { display: flex; align-items: center; gap: 14px; padding: 12px 14px; box-sizing: border-box;
              border: 1px dashed rgba(255,255,255,.22); border-radius: 14px; outline: none;
              background: rgba(255,255,255,.02); color: #c4c4cc; font-family: inherit;
              transition: border-color .2s, background .2s; }
        .pz:focus-visible, .pz[data-over="1"] { border-color: #c8ff2e; background: rgba(200,255,46,.06); }
        .pz[data-state="ok"] { border-color: #c8ff2e; }
        .pz[data-state="error"] { border-color: #ff8a4c; }
        .pz-icon { display: grid; place-items: center; flex: none; width: 38px; height: 38px;
              border-radius: 50%; background: rgba(200,255,46,.12); color: #c8ff2e; }
        .pz-icon svg { width: 22px; height: 22px; }
        .pz-text { display: grid; gap: 2px; flex: 1; min-width: 0; font-size: 13px; line-height: 1.35; }
        .pz-title { color: #ededf0; font-size: 14px; }
        .pz-hint { color: #8d8d98; }
        .pz-status { min-height: 1.2em; font-style: normal; color: #c8ff2e; }
        .pz[data-state="error"] .pz-status { color: #ff8a4c; }
        .pz-button { display: inline-flex; align-items: center; gap: 6px; flex: none; padding: 8px 14px;
              border: 1px solid rgba(255,255,255,.2); border-radius: 999px; background: transparent;
              color: #ededf0; font: inherit; font-size: 13px; font-weight: 600; cursor: pointer; }
        .pz-button:hover { border-color: #c8ff2e; color: #c8ff2e; }
        .pz-button svg { width: 18px; height: 18px; }
    """,
    js="""
        export default function (component) {
            const { data, parentElement, setTriggerValue } = component;
            const zone = parentElement.querySelector(".pz");
            const status = parentElement.querySelector(".pz-status");
            const button = parentElement.querySelector(".pz-button");
            parentElement.querySelector(".pz-title").textContent = data.title;
            parentElement.querySelector(".pz-hint").textContent = data.hint;
            button.querySelector("span").textContent = data.button;
            const MAX_BYTES = data.maxBytes;
            let timer = 0;

            const say = (text, state) => {
                status.textContent = text;
                zone.dataset.state = text ? state : "";
                clearTimeout(timer);
                if (text) timer = setTimeout(() => say("", ""), 6000);
            };
            const toBase64 = (file) => new Promise((resolve, reject) => {
                const reader = new FileReader();
                reader.onload = () => resolve(String(reader.result).split(",")[1] || "");
                reader.onerror = reject;
                reader.readAsDataURL(file);
            });
            const imagesIn = (files) => [...files].filter((file) => file.type.startsWith("image/"));
            const send = async (files) => {
                const items = [];
                for (const file of files.slice(0, data.maxFiles)) {
                    if (file.size > MAX_BYTES) { say(data.tooBig, "error"); continue; }
                    items.push({ name: file.name || "pegada", type: file.type, data: await toBase64(file) });
                }
                if (!items.length) return;
                say(data.received, "ok");
                // A new id every time, so pasting the same picture twice is two events.
                setTriggerValue("photos", { id: Date.now() + "-" + Math.random(), items });
            };

            const onPaste = (event) => {
                const clip = event.clipboardData;
                if (!clip) return;
                const files = imagesIn(clip.files || []);
                if (!files.length) return;                  // plain text: leave it alone
                const editable = event.target && event.target.closest
                    && event.target.closest("input, textarea, [contenteditable='true']");
                if (editable && clip.getData("text/plain")) return;   // text for a text field
                event.preventDefault();
                send(files);
            };
            document.addEventListener("paste", onPaste, true);

            button.onclick = async () => {
                try {
                    const files = [];
                    for (const item of await navigator.clipboard.read()) {
                        const type = item.types.find((name) => name.startsWith("image/"));
                        if (type) files.push(new File([await item.getType(type)], "pegada." + type.split("/")[1], { type }));
                    }
                    if (!files.length) { say(data.empty, "error"); return; }
                    await send(files);
                } catch (error) {
                    say(data.blocked, "error");   // the browser asked for permission and it was refused
                }
            };

            zone.ondragover = (event) => { event.preventDefault(); zone.dataset.over = "1"; };
            zone.ondragleave = () => { zone.dataset.over = ""; };
            zone.ondrop = (event) => {
                event.preventDefault();
                zone.dataset.over = "";
                const files = imagesIn(event.dataTransfer ? event.dataTransfer.files : []);
                if (files.length) send(files); else say(data.empty, "error");
            };

            return () => {
                clearTimeout(timer);
                document.removeEventListener("paste", onPaste, true);
            };
        }
    """,
)


def _decode(item: object) -> bytes:
    """The bytes of one pasted image, or an error the user can read."""
    data = item.get("data") if isinstance(item, dict) else None
    if not isinstance(data, str) or not data:
        raise characters.CharacterError("the image is empty")
    if len(data) > _MAX_BASE64:
        raise characters.CharacterError("the image is too large (max 15 MB)")
    try:
        return base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise characters.CharacterError("that is not a valid image") from None


def save_pasted(character_id: str, items: object, view: str) -> tuple[int, str]:
    """Save pasted images. The first takes ``view``'s side, the rest are extra references.

    Returns how many were saved and the first problem found ("" when none).
    """
    if not isinstance(items, list):
        return 0, "that is not a valid image"
    saved, problem = 0, ""
    for item in items[:MAX_PER_PASTE]:
        try:
            characters.add_image(character_id, _decode(item), view if saved == 0 else "")
            saved += 1
        except characters.CharacterError as exc:
            problem = problem or str(exc)
    return saved, problem


def key_for(character_id: str) -> str:
    return f"photo-paste-{character_id}"


def _on_paste(character_id: str, side_labels: dict, side_key_of, nonce_key: str) -> None:
    event = st.session_state.get(key_for(character_id))
    payload = event.get("photos") if hasattr(event, "get") else None
    if not isinstance(payload, dict) or payload.get("id") == st.session_state.get(f"photo-paste-seen-{character_id}"):
        return
    st.session_state[f"photo-paste-seen-{character_id}"] = payload.get("id")
    label = st.session_state.get(side_key_of())
    saved, problem = save_pasted(character_id, payload.get("items"), side_labels.get(label, ""))
    st.session_state["photo_paste_result"] = (character_id, saved, label, problem)
    if saved:
        # A new key for the side selector and the uploader: the selector moves on to the next free side.
        st.session_state[nonce_key] = st.session_state.get(nonce_key, 0) + 1


def render(tr, character_id: str, side_labels: dict, side_key_of, nonce_key: str) -> None:
    """The paste zone. ``side_labels`` maps a side's label to its name; ``side_key_of()`` gives the
    session key of the side selector, whose current value says where the photo goes."""
    _COMPONENT(
        key=key_for(character_id),
        data={
            "title": tr("Story Paste Title"),
            "hint": tr("Story Paste Hint"),
            "button": tr("Story Paste Button"),
            "received": tr("Story Paste Received"),
            "empty": tr("Story Paste Empty"),
            "blocked": tr("Story Paste Blocked"),
            "tooBig": tr("Story Paste Too Big"),
            "maxBytes": characters.MAX_IMAGE_BYTES,
            "maxFiles": MAX_PER_PASTE,
        },
        on_photos_change=functools.partial(_on_paste, character_id, side_labels, side_key_of, nonce_key),
    )
    result = st.session_state.pop("photo_paste_result", None)
    if result and result[0] == character_id:
        _, saved, label, problem = result
        if saved:
            st.toast(tr("Story Pasted").format(side=label, count=saved), icon=":material/check_circle:")
        if problem:
            st.error(tr("Story Paste Invalid").format(reason=problem))
