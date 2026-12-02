"""Select a web result or a local file without leaving the current scene."""

from __future__ import annotations

import streamlit as st

from app.services import material_upload, web_media


def credit(tr, source: dict) -> None:
    creator = (source.get("creator") or {}).get("name")
    st.caption(" · ".join(filter(None, (source.get("title"), creator, source.get("license")))))
    links = []
    if source.get("source_page"):
        links.append(f"[{tr('Media Original')}]({source['source_page']})")
    if source.get("license_url"):
        links.append(f"[{tr('Media License')}]({source['license_url']})")
    if links:
        st.caption(" · ".join(links))


def pick(tr, key: str, query: str, *, image_only: bool = False, disabled: bool = False) -> tuple[str, dict] | None:
    label = tr("Media Picker Image" if image_only else "Media Picker")
    with st.popover(label, icon=":material/perm_media:", width="stretch", disabled=disabled):
        if disabled:
            return None
        web, local = st.tabs([tr("Media Web"), tr("Media Local")])
        with web:
            state_key = f"{key}_results"
            result_key = f"{key}_choice"
            term = st.text_input(tr("Media Query"), query[:200], max_chars=200, key=f"{key}_query").strip()
            if st.button(tr("Media Search"), key=f"{key}_search", icon=":material/search:", disabled=not term):
                st.session_state.pop(result_key, None)
                with st.spinner(tr("Media Searching")):
                    try:
                        st.session_state[state_key] = web_media.search(term, image_only=image_only)
                    except web_media.MediaSearchError:
                        st.session_state.pop(state_key, None)
                        st.error(tr("Media Search Failed"))
            if term and not image_only:
                st.link_button(tr("Media YouTube"), web_media.youtube_url(term), icon=":material/open_in_new:")
            if state_key in st.session_state:
                results = st.session_state[state_key]
                if image_only:
                    results = [item for item in results if item.kind == "image"]
                if not results:
                    st.info(tr("Media Empty"))
                else:
                    labels = [f"{tr('Media ' + item.kind)} · {item.title}" for item in results]
                    selected = st.selectbox(
                        tr("Media Results"), options=range(len(results)), key=result_key,
                        format_func=labels.__getitem__,
                    )
                    asset = results[selected]
                    if asset.preview:
                        st.image(asset.preview, width=240)
                    if asset.seconds:
                        st.caption(f"{asset.seconds:.0f} s")
                    credit(tr, asset.credit(""))
                    if st.button(tr("Media Use"), key=f"{key}_apply", icon=":material/check:"):
                        with st.spinner(tr("Media Importing")):
                            try:
                                path = web_media.import_result(asset)
                                return path, asset.credit(path)
                            except (OSError, ValueError, RuntimeError) as exc:
                                st.error(tr("Media Import Failed").format(error=str(exc)))

        with local:
            extensions = (
                material_upload.SUPPORTED_IMAGE_EXTENSIONS
                if image_only else material_upload.SUPPORTED_MATERIAL_EXTENSIONS
            )
            prompt = tr("Media Choose Image" if image_only else "Media Choose File")
            file = st.file_uploader(prompt, type=[ext[1:] for ext in extensions], key=f"{key}_file")
            if st.button(tr("Media Use File"), key=f"{key}_upload", disabled=file is None):
                with st.spinner(tr("Media Importing")):
                    try:
                        path = web_media.import_file(file.name, file)
                        return path, {}
                    except (OSError, ValueError, RuntimeError) as exc:
                        st.error(tr("Media Import Failed").format(error=str(exc)))
    return None
