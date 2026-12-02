"""Trend sources parsed from canned feeds: no network."""
import datetime
import json
import unittest
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from streamlit.testing.v1 import AppTest

from app.config import config
from app.services import llm, trends

GOOGLE_TRENDS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss xmlns:ht="https://trends.google.com/trending/rss" version="2.0"><channel><title>Daily Search Trends</title>
<item><title>pumas - tigres</title><ht:approx_traffic>10000+</ht:approx_traffic>
<ht:news_item><ht:news_item_title>Pumas gana en casa</ht:news_item_title><ht:news_item_url>https://news.test/a</ht:news_item_url></ht:news_item>
</item>
<item><title>ola de fr&#237;o</title><ht:approx_traffic>500+</ht:approx_traffic></item>
</channel></rss>"""

REDDIT = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>top</title>
<entry><title>TIFU by mistaking sawdust for snow</title><link href="https://reddit.test/1"/><category term="tifu" label="r/tifu"/>
<content type="html">&lt;p&gt;It was not snow.&lt;/p&gt;</content></entry>
</feed>"""

WIKIPEDIA = json.dumps({"items": [{"articles": [
    {"article": "Main_Page", "views": 9}, {"article": "Special:Search", "views": 8},
    {"article": "León_XIV", "views": 67085},
]}]}).encode()


class FakeResponse:
    def __init__(self, body, status=200):
        self.status_code = status
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def iter_content(self, chunk_size):
        yield self.body


def fake_get(url, **kwargs):
    if "trends.google.com" in url:
        return FakeResponse(GOOGLE_TRENDS)
    if "reddit.com" in url:
        return FakeResponse(REDDIT)
    if "wikimedia.org" in url:
        return FakeResponse(WIKIPEDIA)
    return FakeResponse(b"", 503)


class TestTrendSources(unittest.TestCase):
    def setUp(self):
        trends._cache.clear()

    def test_google_trends_reads_traffic_and_news(self):
        with patch.object(trends.requests, "get", side_effect=fake_get):
            items, error = trends.fetch("google_trends", "MX")
        self.assertEqual(error, "")
        self.assertEqual(items[0].title, "pumas - tigres")
        self.assertEqual(items[0].detail, "10000+")
        self.assertEqual(items[0].context, ["Pumas gana en casa"])
        self.assertEqual(items[1].title, "ola de frío")

    def test_reddit_and_wikipedia(self):
        with patch.object(trends.requests, "get", side_effect=fake_get):
            reddit, _ = trends.fetch("reddit", "tifu")
            wiki, _ = trends.fetch("wikipedia", "es")
        self.assertEqual(reddit[0].context, ["It was not snow."])
        self.assertEqual([item.title for item in wiki], ["León XIV"])  # no portal pages

    def test_failures_never_raise_and_results_are_cached(self):
        with patch.object(trends.requests, "get", return_value=FakeResponse(b"", 503)):
            items, error = trends.fetch("google_news", "MX")
        self.assertEqual((items, error), ([], "HTTP 503"))
        with patch.object(trends.requests, "get", side_effect=fake_get) as get:
            trends.fetch("google_trends", "ES")
            trends.fetch("google_trends", "ES")
        self.assertEqual(get.call_count, 1)

    def test_documents_with_entities_are_refused(self):
        evil = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><rss><channel><item><title>&a;</title></item></channel></rss>'
        with patch.object(trends.requests, "get", return_value=FakeResponse(evil)):
            items, error = trends.fetch("google_trends", "US")
        self.assertEqual(items, [])
        self.assertIn("document type", error)

    def test_genre_feed_combines_communities_by_period(self):
        with patch.object(trends.requests, "get", side_effect=fake_get) as get:
            items, error = trends.fetch("genre", "comedy:month")
        self.assertEqual(error, "")
        url = get.call_args.args[0]
        self.assertIn("/r/tifu+MaliciousCompliance+funny+ContagiousLaughter/top/.rss?t=month", url)
        self.assertEqual(items[0].detail, "r/tifu")

    def test_rate_limit_is_reported_plainly(self):
        with patch.object(trends.requests, "get", return_value=FakeResponse(b"", 429)):
            items, error = trends.fetch("genre", "terror:day")
        self.assertEqual((items, error), ([], "rate limited"))

    def test_news_and_searches_filter_on_real_rss_dates(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        fresh = format_datetime(now - datetime.timedelta(hours=1))
        recent = format_datetime(now - datetime.timedelta(days=5))
        old = format_datetime(now - datetime.timedelta(days=40))
        body = f"""<rss><channel>
        <item><title>Hoy - Diario</title><source>Diario</source><pubDate>{fresh}</pubDate></item>
        <item><title>Esta semana</title><pubDate>{recent}</pubDate></item>
        <item><title>Fuera del período</title><pubDate>{old}</pubDate></item>
        <item><title>Fecha desconocida</title></item>
        </channel></rss>""".encode()
        with patch.object(trends.requests, "get", return_value=FakeResponse(body)):
            today, error = trends.fetch("google_news", "EC", period="day")
            week, _ = trends.fetch("google_news", "EC", period="week")
            searches, _ = trends.fetch("google_trends", "EC", period="month")
        self.assertEqual(error, "")
        self.assertEqual([item.title for item in today], ["Hoy"])
        self.assertEqual([item.title for item in week], ["Hoy", "Esta semana"])
        self.assertEqual([item.title for item in searches], ["Hoy - Diario", "Esta semana"])

    def test_genre_queries_use_language_country_and_period_and_keep_partial_results(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        date = format_datetime(now - datetime.timedelta(days=2))
        google = (
            f"<rss><channel><item><title>Una leyenda</title><pubDate>{date}</pubDate>"
            "</item></channel></rss>"
        ).encode()
        gdelt = json.dumps({"articles": [
            {"title": "Otro misterio", "language": "Spanish"},
            {"title": "English headline", "language": "English"},
        ]}).encode()

        def get_source(url, **kwargs):
            if "news.google.com" in url:
                return FakeResponse(google)
            if "api.gdeltproject.org" in url:
                return FakeResponse(gdelt)
            return FakeResponse(b"", 429)

        with patch.object(trends.requests, "get", side_effect=get_source) as get:
            items, errors = trends.genre_results("terror", "month", "es", "EC")
        urls = [urlsplit(call.args[0]) for call in get.call_args_list]
        google_query = parse_qs(next(url.query for url in urls if url.netloc == "news.google.com"))
        gdelt_query = parse_qs(next(url.query for url in urls if url.netloc == "api.gdeltproject.org"))
        self.assertEqual(google_query["gl"], ["EC"])
        self.assertEqual(google_query["hl"], ["es-419"])
        self.assertIn('"historias de terror"', google_query["q"][0])
        self.assertIn("when:30d", google_query["q"][0])
        self.assertIn("sourcelang:spanish sourcecountry:ecuador", gdelt_query["query"][0])
        self.assertEqual(gdelt_query["timespan"], ["30d"])
        self.assertTrue(any("/r/HistoriasDeTerror+nosleepespanol/" in url.path for url in urls))
        self.assertEqual([item.title for item in items], ["Una leyenda", "Otro misterio"])
        self.assertEqual(errors, {"reddit": "rate limited"})

    def test_ideas_keep_the_genre(self):
        prompt = trends.ideas_prompt([trends.Trend("a", "reddit")], "story", "español", 3, [], "Terror")
        self.assertIn("Genre and tone: Terror", prompt)

    def test_ideas_prompt_and_parsing(self):
        items = [trends.Trend("sawdust snow", "reddit", context=["It was not snow."])]
        reply = '[{"title": "Nieve falsa", "premise": "Pituzo cree que nieva, pero es serrín."}]'
        with patch.object(llm, "_generate_response", return_value=reply) as model:
            ideas = trends.ideas(items, mode="story", language="español", cast=["Pituzo (8-year-old boy)"])
        self.assertEqual(ideas[0]["title"], "Nieve falsa")
        prompt = model.call_args.args[0]
        self.assertIn("Pituzo (8-year-old boy)", prompt)
        self.assertIn("titles included, in español", prompt)


def test_use_fills_the_studio_subject():
    entry = Path(__file__).resolve().parents[2] / "webui" / "Main.py"
    canned = [trends.Trend("ola de frío", "google_trends", "500+")]
    with patch.object(config, "try_save_config", return_value=True), \
            patch.object(trends, "fetch", return_value=(canned, "")):
        app = AppTest.from_file(str(entry), default_timeout=60)
        app.session_state["ui_language"] = "en"
        app.run()
        next(toggle for toggle in app.toggle if toggle.key == "trends_on_video_subject").set_value(True).run()
        assert not app.exception
        next(button for button in app.button if button.key == "trends_use_video_subject_0").click().run()
        assert next(area for area in app.text_area if area.key == "video_subject").value == "ola de frío"
        # A subject now exists, so Generate is available.
        assert not next(button for button in app.button if button.key == "generate_video_button").disabled


def test_picker_keeps_selected_period_for_news_and_passes_genre_filters():
    script = """
import streamlit as st
from webui.trends_view import render_trends_picker

st.session_state["ui_language"] = "es"
render_trends_picker(lambda key: key, "topic")
"""
    with (
        patch.object(config, "ui", {"trends_geo": "MX"}),
        patch.object(trends, "fetch", return_value=([], "")) as fetch,
        patch.object(trends, "genre_results", return_value=([], {})) as genres,
    ):
        app = AppTest.from_string(script).run()
        app.toggle(key="trends_on_topic").set_value(True).run()
        app.segmented_control(key="trends_period_topic").set_value("month").run()
        app.segmented_control(key="trends_source_topic").set_value("google_news").run()
        app.selectbox(key="trends_geo_topic_es").set_value("EC").run()
        assert app.segmented_control(key="trends_period_topic").value == "month"
        fetch.assert_called_with("google_news", "EC", period="month")

        app.pills(key="trends_category_topic").set_value("terror").run()
        assert app.selectbox(key="trends_language_topic").value == "es"
        genres.assert_called_with("terror", "month", "es", "EC", "all")
        app.selectbox(key="trends_genre_source_topic").set_value("gdelt").run()
        genres.assert_called_with("terror", "month", "es", "EC", "gdelt")
        assert not app.exception
