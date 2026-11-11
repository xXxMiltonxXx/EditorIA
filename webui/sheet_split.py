"""Offer to split a photo that is a whole character sheet into one photo per side.

When a character's photo holds several views of it (front, back, profiles in
one image), a card says so and proposes to split it. The split runs in the
background: the figures are cut out on this computer and Claude, when it is
connected, says which side each one shows. Nothing is saved until the user
checks the sides and confirms.
"""

from __future__ import annotations

import html
import os

import streamlit as st

from app.services import character_sheet, characters
from webui import icons, jobs

_OTHER = ""


@st.cache_data(show_spinner=False, max_entries=200)
def _figure_count(path: str, modified: float, size: int) -> int:
    """How many figures a photo holds (cached per file version)."""
    try:
        with open(path, "rb") as handle:
            return len(character_sheet.find_figures(handle.read()))
    except (OSError, characters.CharacterError):
        return 0


def find_sheet(character: dict) -> tuple[str, int] | None:
    """The first photo of the character that is a sheet, and how many figures it has."""
    for path in characters.photo_paths(character):
        try:
            info = os.stat(path)
        except OSError:
            continue
        count = _figure_count(path, info.st_mtime, info.st_size)
        if count >= 2:
            return path, count
    return None


def _propose(path: str) -> dict:
    with open(path, "rb") as handle:
        cuts = character_sheet.split(handle.read())
    sides = character_sheet.classify(cuts) if cuts else []
    return {"photo": os.path.basename(path), "cuts": cuts, "sides": sides, "recognised": any(sides)}


def _save(character_id: str, job_key: str, prefix: str, proposal: dict, labels_to_side: dict) -> None:
    picked = [
        labels_to_side.get(st.session_state.get(f"{prefix}-side-{index}"), _OTHER)
        for index in range(len(proposal["cuts"]))
    ]
    characters.replace_with_cuts(
        character_id, proposal["photo"], list(zip(proposal["cuts"], character_sheet.assign(picked, spare=""))),
    )
    jobs.forget(job_key)
    _figure_count.clear()


def render(tr, character: dict, side_labels: dict) -> None:
    """The sheet card of a character: the proposal to split, its progress, or the review."""
    cid = character["id"]
    job_key = f"sheet-{cid}"
    job = jobs.job(job_key)
    proposal = job.get("result") if job.get("state") == "done" else None
    if proposal and proposal.get("cuts") and proposal["photo"] in character.get("photos", []):
        # A new split gets new selector keys, so an old choice never leaks into it.
        _render_review(tr, cid, job_key, f"{job_key}-{int(job.get('started', 0))}", proposal, side_labels)
        return
    sheet = find_sheet(character)
    if not sheet:
        return
    path, count = sheet
    with st.container(border=True, key=f"sheet-card-{cid}"):
        st.markdown(
            f'<div class="mpt-card-title">{icons.svg("auto_awesome", 1.2)}'
            f'{html.escape(tr("Sheet Found").format(count=count))}</div>',
            unsafe_allow_html=True,
        )
        st.caption(tr("Sheet Why"))
        if st.button(
            tr("Sheet Split").format(count=count), key=f"sheet-split-{cid}", type="primary",
            icon=":material/content_cut:", use_container_width=True, disabled=jobs.any_running(job_key),
        ):
            jobs.start_job(job_key, tr("Sheet Splitting"), lambda report: _propose(path))
            st.rerun()
        jobs.render_jobs(job_key, tr)


def _render_review(tr, character_id: str, job_key: str, prefix: str, proposal: dict, side_labels: dict) -> None:
    other = tr("Story Side Other")
    options = [side_labels[view] for view in characters.VIEWS] + [other]
    labels_to_side = {label: view for view, label in side_labels.items()}
    cuts = proposal["cuts"]
    with st.container(border=True, key=f"sheet-review-{character_id}"):
        st.markdown(
            f'<div class="mpt-card-title">{icons.svg("auto_awesome", 1.2)}'
            f'{html.escape(tr("Sheet Review").format(count=len(cuts)))}</div>',
            unsafe_allow_html=True,
        )
        st.caption(tr("Sheet Review Claude") if proposal.get("recognised") else tr("Sheet Review Manual"))
        grid = st.columns(min(len(cuts), 6))
        for index, (cut, side) in enumerate(zip(cuts, proposal["sides"])):
            with grid[index % len(grid)]:
                st.image(cut, use_container_width=True)
                key = f"{prefix}-side-{index}"
                st.session_state.setdefault(key, side_labels.get(side, other))
                st.selectbox(tr("Story Photo Side"), options, key=key, label_visibility="collapsed")
        actions = st.columns([2, 1])
        actions[0].button(
            tr("Sheet Save").format(count=len(cuts)), key=f"sheet-save-{character_id}", type="primary",
            icon=":material/check:", use_container_width=True, on_click=_save,
            args=(character_id, job_key, prefix, proposal, labels_to_side),
        )
        actions[1].button(tr("Sheet Discard"), key=f"sheet-discard-{character_id}", use_container_width=True,
                          on_click=jobs.forget, args=(job_key,))
