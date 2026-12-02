"""Keep each browser tab's workspace across reloads.

Streamlit forgets a session when the page reloads. Everything a tab needs to
come back lives in its URL:

- ``ws=<id>``: the tab's workspace. Its drafts (topic, script, keywords, story
  premise, cast, length, style) are saved to ``storage/workspaces/<id>.json``
  as they change. A reload keeps the id and restores them; a fresh visit to the
  app gets a new id and starts clean, and two tabs never overwrite each other.
- ``mode``, ``section``, ``story`` and ``edit``: the view (studio or the channel
  workspace), the workspace section shown, the open story
  and the video open in the editor.

Restore runs once per session, before any widget exists; persist runs at the
end of every full page run and writes only when something changed.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid

import streamlit as st

from app.utils import utils

DRAFT_KEYS = (
    "video_subject",
    "video_script",
    "video_terms",
    "story_premise",
    "story_cast",
    "story_seconds",
    "story_style",
    "story_speech",
    "active_channel",
)
KEEP_DAYS = 30
_ID = re.compile(r"^[a-f0-9]{12}$")
_RESTORED = "_workspace_restored"
_SAVED = "_workspace_saved"
_WORKSPACE = "_workspace_id"
RESTORE_MODE = "_workspace_restore_mode"
# Views kept in the URL; the studio is the default and keeps a clean URL.
VIEW_MODES = ("stories",)
# Channels had their own view for a while; old links open the channel workspace.
LEGACY_MODES = ("channels",)
SECTION = "workspace_section"
_SECTION = re.compile(r"^[a-z]{3,20}$")


def _folder() -> str:
    # MPT_WORKSPACE_DIR lets the test suite keep its drafts away from the user's.
    folder = os.environ.get("MPT_WORKSPACE_DIR", "").strip() or os.path.join(
        utils.storage_dir(create=True), "workspaces"
    )
    os.makedirs(folder, exist_ok=True)
    return folder


def _file(workspace_id: str) -> str:
    return os.path.join(_folder(), f"{workspace_id}.json")


def _load(workspace_id: str) -> dict:
    try:
        with open(_file(workspace_id), encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(workspace_id: str, data: dict) -> None:
    path = _file(workspace_id)
    temporary = f"{path}.tmp"
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=1)
        os.replace(temporary, path)
    except OSError:
        pass  # a draft that fails to save must never break the page


def _prune() -> None:
    """Forget workspaces nobody has opened for a month."""
    limit = time.time() - KEEP_DAYS * 86400
    try:
        for name in os.listdir(_folder()):
            path = os.path.join(_folder(), name)
            if name.endswith(".json") and os.path.getmtime(path) < limit:
                os.remove(path)
    except OSError:
        pass


def _valid_story(story_id: str) -> bool:
    from app.services import story

    try:
        story.get(story_id)
        return True
    except Exception:
        return False


def _valid_edit(task_id: str) -> bool:
    from app.services import editor

    return editor.has_timeline(task_id)


def restore() -> None:
    """Bring back this tab's drafts and view after a reload (once per session)."""
    if st.session_state.get(_RESTORED):
        return
    st.session_state[_RESTORED] = True
    params = st.query_params
    workspace_id = params.get("ws", "")
    drafts = {}
    if _ID.fullmatch(workspace_id or ""):
        drafts = _load(workspace_id)
    else:
        # A fresh visit: new workspace, nothing to restore.
        workspace_id = uuid.uuid4().hex[:12]
        _prune()
    st.session_state[_WORKSPACE] = workspace_id
    for key in DRAFT_KEYS:
        if key in drafts and drafts[key] not in (None, "") and key not in st.session_state:
            st.session_state[key] = drafts[key]
    st.session_state[_SAVED] = drafts

    if params.get("mode") in VIEW_MODES + LEGACY_MODES:
        st.session_state[RESTORE_MODE] = "stories"
    section = params.get("section") or ""
    if _SECTION.fullmatch(section):
        st.session_state.setdefault(SECTION, section)  # the view checks it is a real section
    story_id = params.get("story")
    if story_id and _valid_story(story_id):
        st.session_state.setdefault("story_id", story_id)
    edit = params.get("edit")
    if edit and _valid_edit(edit):
        st.session_state.setdefault("editor_task_id", edit)


# Typed values that must survive while their widget is not on screen.
KEEP_KEYS = DRAFT_KEYS + ("story_animated", "episode_title", "episode_summary", "video_script_prompt")
KEEP_PREFIXES = ("bible-", "channel-preview-")


def keep_alive() -> None:
    """Keep what the user typed while another view or section is open.

    Streamlit forgets a widget's value when the widget is not drawn in a run:
    switching from the new-episode form to the bible would empty the idea
    typed there. A value assigned again is ordinary session state and stays.
    """
    for key in list(st.session_state.keys()):
        if isinstance(key, str) and (key in KEEP_KEYS or key.startswith(KEEP_PREFIXES)):
            st.session_state[key] = st.session_state[key]


def persist(mode: str) -> None:
    """Mirror the view in the URL and save this tab's drafts if they changed."""
    workspace_id = st.session_state.get(_WORKSPACE) or uuid.uuid4().hex[:12]
    st.session_state[_WORKSPACE] = workspace_id
    navigation = {
        "ws": workspace_id,
        "mode": mode if mode in VIEW_MODES else None,
        # The first section is the default and keeps the URL short.
        "section": (st.session_state.get(SECTION) if mode in VIEW_MODES
                    and st.session_state.get(SECTION) not in (None, "", "episode") else None),
        "story": st.session_state.get("story_id") or None,
        "edit": st.session_state.get("editor_task_id") or None,
    }
    for key, value in navigation.items():
        if value:
            if st.query_params.get(key) != value:
                st.query_params[key] = value
        elif key in st.query_params:
            del st.query_params[key]

    drafts = {key: st.session_state.get(key) for key in DRAFT_KEYS if key in st.session_state}
    if drafts != st.session_state.get(_SAVED):
        _save(workspace_id, drafts)
        st.session_state[_SAVED] = drafts
