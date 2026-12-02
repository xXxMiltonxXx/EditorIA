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


def _country(tr, target_key: str, language: str) -> str:
    countries = [
        code for code, (locale, _) in trends.COUNTRIES.items()
        if locale.split("-")[0] == language
    ]
    voice = str(config.ui.get("voice_name") or "")
    parts = voice.split("-")
    code = parts[1].upper() if len(parts) > 2 else ""
    saved = str(config.ui.get("trends_geo") or "")
    default = next(
        country for country in (saved, code, trends.DEFAULT_COUNTRIES[language])
        if country in countries
    )
    option = st.selectbox(
        tr("Trends Country"), countries, index=countries.index(default),
        format_func=lambda country: f"{country} · {trends.COUNTRIES[country][1]}",
        key=f"trends_geo_{target_key}_{language}",
    )
    config.ui["trends_geo"] = option
    return option


def _use(target_key: str, text: str) -> None:
    # Runs before the page script, so the text area shows the new value at once.
    st.session_state[target_key] = text


def _trend_text(item: trends.Trend, mode: str, tr) -> str:
    if mode == "story":
        context = f" ({item.context[0][:220]})" if item.context and item.context[0] else ""
        return f"{tr('Trends Story About')}: {item.title}{context}"
    return item.title


def render_trends_picker(tr, target_key: str, mode: str = "video", cast: list[str] | None = None) -> None:
    """Toggle + panel with what is trending; "Use" fills ``target_key``."""
    if not st.toggle(f":material/trending_up: {tr('Trends Toggle')}", key=f"trends_on_{target_key}",
                     help=tr("Trends Feeds Help")):
        return
    with st.container(border=True, key=f"trends_panel_{target_key}"):
        categories = {
            name: f":material/{icon}: {tr('Genre ' + name)}"
            for name, (icon, _) in trends.GENRES.items()
        }
        categories[NEWS] = f":material/newspaper: {tr('Genre news')}"
        default = "viral" if mode == "story" else NEWS
        category = st.pills(
            tr("Trends Category"), list(categories), default=default,
            format_func=categories.get, key=f"trends_category_{target_key}",
        ) or default

        source_labels = {
            "all": tr("Trends All Sources"),
            "google_trends": tr("Trends Google"),
            "google_news": tr("Trends News"),
            "gdelt": "GDELT",
            "reddit": "Reddit",
            "wikipedia": "Wikipedia",
        }
        if category == NEWS:
            source = st.segmented_control(
                tr("Trends Source"), ["google_trends", "google_news", "wikipedia"],
                format_func=source_labels.get, default="google_trends", key=f"trends_source_{target_key}",
            ) or "google_trends"
        else:
            source = st.selectbox(
                tr("Trends Source"), ["all", "google_news", "gdelt", "reddit"],
                format_func=source_labels.get, key=f"trends_genre_source_{target_key}",
            )

        periods = {
            "day": tr("Trends Last 24 Hours"),
            "week": tr("Trends Last 7 Days"),
            "month": tr("Trends Last 30 Days"),
        }
        period = st.segmented_control(
            tr("Trends Date Range"), list(periods), default="week", format_func=periods.get,
            key=f"trends_period_{target_key}", disabled=source == "wikipedia",
        ) or "week"
        language_labels = {"es": "Español", "en": "English", "pt": "Português"}
        ui_language = str(st.session_state.get("ui_language", "es")).split("-")[0]
        language = st.selectbox(
            tr("Trends Language"), list(language_labels), format_func=language_labels.get,
            index=list(language_labels).index(ui_language) if ui_language in language_labels else 0,
            key=f"trends_language_{target_key}",
        )
        country = _country(tr, target_key, language) if source not in ("reddit", "wikipedia") else ""
        if source in ("google_trends", "wikipedia"):
            st.caption(tr("Trends Google Coverage" if source == "google_trends" else "Trends Wiki Coverage"))

        with st.spinner(tr("Trends Loading")):
            if category == NEWS:
                items, error = trends.fetch(source, language if source == "wikipedia" else country, period=period)
                errors = {source: error} if error else {}
            else:
                items, errors = trends.genre_results(category, period, language, country, source)
        for failed_source, error in errors.items():
            message = tr("Trends Source Rate Limited") if error == "rate limited" else tr("Trends Unavailable")
            st.warning(f"{source_labels[failed_source]} · {message} ({error})")
        if not items:
            if not errors:
                st.caption(tr("Trends Empty"))
            return

        ideas_key = f"trend_ideas_{target_key}_{category}_{source}_{language}_{country}_{period}"
        if st.button(tr("Trends Generate Ideas"), key=f"trends_ideas_btn_{target_key}", icon=":material/lightbulb:",
                     use_container_width=True, help=tr("Trends Generate Ideas Help")):
            with st.spinner(tr("Trends Thinking")):
                try:
                    st.session_state[ideas_key] = trends.ideas(
                        items, mode=mode, language=language_labels[language], count=5, cast=cast,
                        genre_name=tr("Genre " + category) if category != NEWS else "",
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
                detail = html.escape(" · ".join(filter(None, (source_labels.get(item.source), item.detail))))
                row[0].markdown(
                    f'<div class="mpt-trend"><b>{html.escape(item.title)}</b><span>{detail}</span></div>',
                    unsafe_allow_html=True,
                )
                row[1].button(tr("Trends Use"), key=f"trends_use_{target_key}_{index}",
                              on_click=_use, args=(target_key, _trend_text(item, mode, tr)),
                              use_container_width=True)
