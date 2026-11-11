"""Trend picker: fill a topic or story premise from what is hitting right now.

Pick a genre (viral, terror, comedy, drama...) and a period, or switch to
news and searches per country. Nothing is fetched until the picker is turned
on; the service caches every feed, so browsing costs nothing.
"""

from __future__ import annotations

import html

import streamlit as st

from app.config import config
from app.services import trends
from webui import icons

NEWS = "news"


def _default_country() -> str:
    voice = str(config.ui.get("voice_name") or "")
    parts = voice.split("-")
    code = parts[1].upper() if len(parts) > 2 else ""
    return code if code in trends.COUNTRIES else "MX"


def _use(target_key: str, text: str) -> None:
    # Runs before the page script, so the text area shows the new value at once.
    st.session_state[target_key] = text


def _trend_text(item: trends.Trend, mode: str, tr) -> str:
    if mode == "story":
        context = f" ({item.context[0][:220]})" if item.context and item.context[0] else ""
        return f"{tr('Trends Story About')}: {item.title}{context}"
    return item.title


def _categories(tr) -> dict[str, str]:
    labels = {name: f":material/{icon}: {tr('Genre ' + name)}" for name, (icon, _subs) in trends.GENRES.items()}
    labels[NEWS] = f":material/newspaper: {tr('Genre news')}"
    return labels


def _pick_news_source(tr, target_key: str) -> tuple[str, str]:
    labels = {
        "google_trends": tr("Trends Google"),
        "google_news": tr("Trends News"),
        "wikipedia": "Wikipedia",
    }
    picked = st.segmented_control(
        tr("Trends Source"), list(labels.values()), default=labels["google_trends"],
        key=f"trends_source_{target_key}", label_visibility="collapsed",
    ) or labels["google_trends"]
    source = next(key for key, label in labels.items() if label == picked)
    if source == "wikipedia":
        option = st.selectbox(tr("Trends Wiki Language"), ["es", "en", "pt"], key=f"trends_wiki_{target_key}")
        return source, option
    countries = list(trends.COUNTRIES)
    saved = str(config.ui.get("trends_geo") or _default_country())
    country_labels = [f"{code} · {trends.COUNTRIES[code][1]}" for code in countries]
    chosen = st.selectbox(
        tr("Trends Country"), country_labels,
        index=countries.index(saved) if saved in countries else 0, key=f"trends_geo_{target_key}",
    )
    option = chosen.split(" · ")[0]
    config.ui["trends_geo"] = option
    return source, option


def render_trends_picker(tr, target_key: str, mode: str = "video", cast: list[str] | None = None) -> None:
    """Toggle + panel with what is trending; "Use" fills ``target_key``."""
    if not st.toggle(f":material/trending_up: {tr('Trends Toggle')}", key=f"trends_on_{target_key}",
                     help=tr("Trends Help")):
        return
    with st.container(border=True, key=f"trends_panel_{target_key}"):
        categories = _categories(tr)
        default = categories["viral"] if mode == "story" else categories[NEWS]
        picked = st.pills(
            tr("Trends Category"), list(categories.values()), default=default,
            key=f"trends_category_{target_key}",
        ) or default
        category = next(key for key, label in categories.items() if label == picked)

        genre_label = ""
        if category == NEWS:
            source, option = _pick_news_source(tr, target_key)
        else:
            periods = {"day": tr("Period day"), "week": tr("Period week"), "month": tr("Period month")}
            period_label = st.segmented_control(
                tr("Trends Period"), list(periods.values()), default=periods["week"],
                key=f"trends_period_{target_key}",
            ) or periods["week"]
            period = next(key for key, label in periods.items() if label == period_label)
            source, option = "genre", f"{category}:{period}"
            genre_label = tr("Genre " + category)
            st.caption(
                tr("Trends Genre Sources") + ": "
                + ", ".join(f"r/{name}" for name in trends.GENRES[category][1])
            )

        with st.spinner(tr("Trends Loading")):
            items, error = trends.fetch(source, option)
        if error:
            message = tr("Trends Rate Limited") if "rate limited" in error else f"{tr('Trends Unavailable')} ({error})"
            st.warning(message)
            return
        if not items:
            st.caption(tr("Trends Empty"))
            return

        ideas_key = f"trend_ideas_{target_key}_{source}_{option}"
        if st.button(tr("Trends Ideas"), key=f"trends_ideas_btn_{target_key}", icon=":material/lightbulb:",
                     use_container_width=True, help=tr("Trends Ideas Help")):
            with st.spinner(tr("Trends Thinking")):
                try:
                    st.session_state[ideas_key] = trends.ideas(
                        items, mode=mode, language=config.ui.get("video_language") or "español",
                        count=5, cast=cast, genre_name=genre_label,
                    )
                except Exception as exc:  # the LLM provider explains its own failures
                    st.error(str(exc))
        for index, idea in enumerate(st.session_state.get(ideas_key) or []):
            row = st.columns([6, 1], vertical_alignment="center")
            row[0].markdown(
                f'<div class="mpt-trend mpt-trend--idea"><b>{icons.svg("lightbulb")}{html.escape(idea["title"])}</b>'
                f'<span>{html.escape(idea["premise"])}</span></div>',
                unsafe_allow_html=True,
            )
            row[1].button(tr("Trends Use"), key=f"trends_idea_use_{target_key}_{index}",
                          on_click=_use, args=(target_key, idea["premise"]), use_container_width=True)

        with st.container(height=320, border=False):
            for index, item in enumerate(items[:25]):
                row = st.columns([6, 1], vertical_alignment="center")
                detail = html.escape(item.detail) if item.detail else ""
                row[0].markdown(
                    f'<div class="mpt-trend"><b>{html.escape(item.title)}</b><span>{detail}</span></div>',
                    unsafe_allow_html=True,
                )
                row[1].button(tr("Trends Use"), key=f"trends_use_{target_key}_{index}",
                              on_click=_use, args=(target_key, _trend_text(item, mode, tr)),
                              use_container_width=True)
