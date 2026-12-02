"""What people are talking about right now, from free public feeds (no API keys).

Sources:
- Google Trends daily searches per country (RSS).
- Google News headlines and searches (RSS) and GDELT news searches, by country.
- Reddit top posts, with communities selected by genre and language (RSS).
- Wikipedia most-read articles for the latest available day (Wikimedia REST API).

Each source is fetched at most once per ``CACHE_SECONDS`` for the same options,
and a failing source never breaks the others. Requests carry a generic user
agent and no user data.
"""

from __future__ import annotations

import datetime
import html
import json
import re
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from email.utils import parsedate_to_datetime
from itertools import zip_longest
from urllib.parse import urlencode

import requests
from loguru import logger

from app.services import llm

CACHE_SECONDS = 30 * 60
_MAX_BYTES = 3 * 1024 * 1024
_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; EditorIA trends reader/1.0)"}
_TIMEOUT = 15

COUNTRIES = {
    "MX": ("es-419", "México"), "ES": ("es", "España"), "US": ("en-US", "United States"),
    "AR": ("es-419", "Argentina"), "CO": ("es-419", "Colombia"), "CL": ("es-419", "Chile"),
    "PE": ("es-419", "Perú"), "EC": ("es-419", "Ecuador"), "VE": ("es-419", "Venezuela"),
    "GB": ("en-GB", "United Kingdom"), "BR": ("pt-BR", "Brasil"),
}
STORY_SUBREDDITS = ("tifu", "AskReddit", "nosleep", "pettyrevenge", "todayilearned")

# Genres for stories and videos: the Reddit communities whose top posts are
# real stories of that kind. Top posts already rank what is "hitting" now.
# The first item is the Material Symbols icon of the genre (Streamlit name).
GENRES = {
    "viral": ("local_fire_department", ("AskReddit", "tifu", "BestofRedditorUpdates", "AmItheAsshole", "MadeMeSmile")),
    # Fiction and first-person encounters; r/creepy mixes in real crime news.
    "terror": ("skull", ("nosleep", "shortscarystories", "TwoSentenceHorror", "LetsNotMeet")),
    "comedy": ("sentiment_very_satisfied", ("tifu", "MaliciousCompliance", "funny", "ContagiousLaughter")),
    "drama": ("heart_broken", ("AmItheAsshole", "BestofRedditorUpdates", "TrueOffMyChest", "relationship_advice")),
    "mystery": ("manage_search", ("UnresolvedMysteries", "Glitch_in_the_Matrix", "RBI")),
    "revenge": ("swords", ("pettyrevenge", "ProRevenge", "MaliciousCompliance")),
    "curiosities": ("lightbulb", ("todayilearned", "Damnthatsinteresting", "interestingasfuck")),
    "motivation": ("fitness_center", ("GetMotivated", "UpliftingNews", "MadeMeSmile")),
}
PERIODS = ("day", "week", "month")
PERIOD_DAYS = dict(zip(PERIODS, (1, 7, 30)))
GENRE_CACHE_SECONDS = 60 * 60
LANGUAGES = {"es": "Spanish", "en": "English", "pt": "Portuguese"}
DEFAULT_COUNTRIES = {"es": "MX", "en": "US", "pt": "BR"}
_GDELT_COUNTRIES = {
    "MX": "mexico", "ES": "spain", "US": "unitedstates", "AR": "argentina",
    "CO": "colombia", "CL": "chile", "PE": "peru", "EC": "ecuador",
    "VE": "venezuela", "GB": "unitedkingdom", "BR": "brazil",
}
_GENRE_TERMS = {
    "viral": (("se volvió viral", "video viral"), ("went viral", "viral video"), ("viralizou", "vídeo viral")),
    "terror": (("historias de terror", "leyendas urbanas"), ("horror stories", "urban legends"), ("histórias de terror", "lendas urbanas")),
    "comedy": (("humor", "anécdota graciosa"), ("comedy", "funny story"), ("humor", "história engraçada")),
    "drama": (("conflicto familiar", "drama familiar"), ("family conflict", "family drama"), ("conflito familiar", "drama familiar")),
    "mystery": (("misterio sin resolver", "fenómeno inexplicable"), ("unsolved mystery", "unexplained phenomenon"), ("mistério sem solução", "fenômeno inexplicável")),
    "revenge": (("venganza", "represalia"), ("revenge", "retaliation"), ("vingança", "retaliação")),
    "curiosities": (("dato curioso", "descubrimiento curioso"), ("fun fact", "unusual discovery"), ("fato curioso", "descoberta curiosa")),
    "motivation": (("historia de superación", "historia inspiradora"), ("overcoming adversity", "inspiring story"), ("história de superação", "história inspiradora")),
}
_REDDIT_COMMUNITIES = {
    "es": {
        "viral": ("HistoriasDeReddit", "PreguntasReddit"),
        "terror": ("HistoriasDeTerror", "nosleepespanol"),
        "comedy": ("SpanishMeme", "MemesESP"),
        "drama": ("Desahogo", "SoyElMalo"),
        "mystery": ("Misterios", "HistoriasDeTerror"),
        "revenge": ("HistoriasDeReddit",),
        "curiosities": ("DatosCuriosos", "ciencia"),
        "motivation": ("Motivacion",),
    },
    "pt": {
        "viral": ("PergunteReddit", "Conversas"),
        "terror": ("relatosdeterror",),
        "comedy": ("MemesBrasil", "eu_nvr"),
        "drama": ("desabafos", "EuSouOBabaca"),
        "mystery": ("relatosdeterror",),
        "revenge": ("EuSouOBabaca",),
        "curiosities": ("curiosidades",),
        "motivation": ("Conversas",),
    },
}

_cache: dict[str, tuple[float, list[Trend]]] = {}
_cache_lock = threading.Lock()


@dataclass
class Trend:
    title: str
    source: str
    detail: str = ""
    url: str = ""
    context: list[str] = field(default_factory=list)
    published: datetime.datetime | None = None


class TrendsError(RuntimeError):
    pass


def _get(url: str, timeout: int = _TIMEOUT) -> bytes:
    chunks = bytearray()
    try:
        response = requests.get(url, headers=_HEADERS, timeout=timeout, stream=True)
        with response:
            if response.status_code == 429:
                raise TrendsError("rate limited")
            if response.status_code != 200:
                raise TrendsError(f"HTTP {response.status_code}")
            for data in response.iter_content(chunk_size=64 * 1024):
                chunks.extend(data)
                if len(chunks) > _MAX_BYTES:
                    raise TrendsError("response too large")
    except requests.RequestException as exc:
        raise TrendsError(f"{type(exc).__name__}") from exc
    return bytes(chunks)


def _xml(data: bytes) -> ET.Element:
    # Feeds never need DTDs; refusing them rules out entity expansion tricks.
    if b"<!DOCTYPE" in data[:2048] or b"<!ENTITY" in data:
        raise TrendsError("unexpected document type")
    return ET.fromstring(data)


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text or ""))).strip()


def _rss_date(value: str | None) -> datetime.datetime | None:
    try:
        date = parsedate_to_datetime(value or "")
    except (ValueError, OverflowError):
        return None
    return date if date.tzinfo else date.replace(tzinfo=datetime.timezone.utc)


def _within_period(items: list[Trend], period: str) -> list[Trend]:
    days = PERIOD_DAYS.get(period)
    if not days:
        return items
    now = datetime.datetime.now(datetime.timezone.utc)
    cutoff = now - datetime.timedelta(days=days)
    return [item for item in items if item.published is not None and cutoff <= item.published <= now]


def _cached(key: str, loader, ttl: float = CACHE_SECONDS) -> list[Trend]:
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < ttl:
            return list(hit[1])
    items = loader()
    with _cache_lock:
        _cache[key] = (now, items)
    return list(items)


# --- sources -------------------------------------------------------------------------------


def google_trends(geo: str = "MX", period: str = "") -> list[Trend]:
    geo = geo if geo in COUNTRIES else "MX"

    def load():
        root = _xml(_get(f"https://trends.google.com/trending/rss?geo={geo}"))
        ns = {"ht": "https://trends.google.com/trending/rss"}
        items = []
        for item in root.iter("item"):
            title = _clean(item.findtext("title"))
            if not title:
                continue
            news = [_clean(node.findtext("ht:news_item_title", namespaces=ns)) for node in item.findall("ht:news_item", ns)]
            url = next((node.findtext("ht:news_item_url", namespaces=ns) for node in item.findall("ht:news_item", ns)), "")
            items.append(Trend(title, "google_trends", item.findtext("ht:approx_traffic", namespaces=ns) or "",
                               url or "", [n for n in news if n][:3], _rss_date(item.findtext("pubDate"))))
        return items

    return _within_period(_cached(f"google_trends:{geo}", load), period)


def google_news(geo: str = "MX", period: str = "", genre_name: str = "") -> list[Trend]:
    geo = geo if geo in COUNTRIES else "MX"
    locale = COUNTRIES[geo][0]
    language = locale.split("-")[0]
    edition_language = {"es-419": "es-419", "pt-BR": "pt-419"}.get(locale, language)
    query = ""
    if genre_name in _GENRE_TERMS:
        terms = _GENRE_TERMS[genre_name][tuple(LANGUAGES).index(language)]
        query = "(" + " OR ".join(f'intitle:"{term}"' for term in terms) + ")"
    elif period in ("week", "month"):
        query = {"es": "noticias", "en": "news", "pt": "notícias"}[language]

    def load():
        filters = {"hl": locale, "gl": geo, "ceid": f"{geo}:{edition_language}"}
        path = "/rss"
        if query:
            filters["q"] = f"{query} when:{PERIOD_DAYS.get(period, 7)}d"
            path += "/search"
        root = _xml(_get(f"https://news.google.com{path}?{urlencode(filters)}"))
        items = []
        for item in root.iter("item"):
            title = _clean(item.findtext("title"))
            source = _clean(item.findtext("source"))
            if title:
                # Google News appends " - Outlet"; the outlet goes to detail.
                if source and title.endswith(f" - {source}"):
                    title = title[: -len(source) - 3]
                items.append(Trend(
                    title, "google_news", source, item.findtext("link") or "",
                    published=_rss_date(item.findtext("pubDate")),
                ))
        return items

    cache_key = f"google_news:{geo}:{genre_name}:{period}" if query else f"google_news:{geo}"
    return _within_period(_cached(cache_key, load), period)


def _gdelt(geo: str, language: str, period: str, genre_name: str) -> list[Trend]:
    def load():
        terms = " OR ".join(f'"{term}"' for term in _GENRE_TERMS[genre_name][1])
        filters = {
            "query": (
                f"({terms}) sourcelang:{LANGUAGES[language].lower()} "
                f"sourcecountry:{_GDELT_COUNTRIES[geo]}"
            ),
            "timespan": f"{PERIOD_DAYS[period]}d",
            "mode": "artlist",
            "maxrecords": 30,
            "format": "json",
        }
        data = json.loads(_get(f"https://api.gdeltproject.org/api/v2/doc/doc?{urlencode(filters)}", timeout=7))
        return [
            Trend(_clean(article["title"]), "gdelt", article.get("domain", ""), article.get("url", ""))
            for article in data.get("articles", [])
            if _clean(article.get("title")) and article.get("language", "").lower() == LANGUAGES[language].lower()
        ]

    return _cached(f"gdelt:{geo}:{language}:{genre_name}:{period}", load)


def reddit(subreddit: str = "tifu") -> list[Trend]:
    subreddit = re.sub(r"[^A-Za-z0-9_]", "", subreddit or "tifu")[:40] or "tifu"

    def load():
        root = _xml(_get(f"https://www.reddit.com/r/{subreddit}/top/.rss?t=day"))
        atom = {"a": "http://www.w3.org/2005/Atom"}
        items = []
        for entry in root.findall("a:entry", atom):
            title = _clean(entry.findtext("a:title", namespaces=atom))
            link = entry.find("a:link", atom)
            body = _clean(entry.findtext("a:content", namespaces=atom))
            if title:
                items.append(Trend(title, "reddit", f"r/{subreddit}",
                                   link.get("href", "") if link is not None else "", [body[:400]] if body else []))
        return items

    return _cached(f"reddit:{subreddit}", load)


def _reddit_feed(
    subreddits: tuple[str, ...], period: str, terms: tuple[str, ...] = ()
) -> list[Trend]:
    """Top posts of several communities at once (Reddit "multireddit" RSS)."""
    period = period if period in PERIODS else "week"
    names = "+".join(re.sub(r"[^A-Za-z0-9_]", "", name) for name in subreddits)
    path = f"/r/{names}/top/.rss"
    filters = {"t": period, "limit": 25}
    if terms:
        path = f"/r/{names}/search.rss"
        filters.update(q=" OR ".join(f'"{term}"' for term in terms), restrict_sr="on", sort="top")
    root = _xml(_get(f"https://www.reddit.com{path}?{urlencode(filters)}"))
    atom = {"a": "http://www.w3.org/2005/Atom"}
    items = []
    for entry in root.findall("a:entry", atom):
        title = _clean(entry.findtext("a:title", namespaces=atom))
        if not title:
            continue
        link = entry.find("a:link", atom)
        category = entry.find("a:category", atom)
        body = _clean(entry.findtext("a:content", namespaces=atom))
        items.append(Trend(
            title, "reddit",
            f"r/{category.get('term')}" if category is not None and category.get("term") else "",
            link.get("href", "") if link is not None else "",
            [body[:500]] if body else [],
        ))
    return items


def genre(name: str = "viral", period: str = "week", language: str = "en") -> list[Trend]:
    """What is hitting now in one genre (terror, comedy, drama...)."""
    name = name if name in GENRES else "viral"
    period = period if period in PERIODS else "week"
    communities = _REDDIT_COMMUNITIES.get(language, {}).get(name) or GENRES[name][1]
    terms = ()
    if language in _REDDIT_COMMUNITIES and name in ("revenge", "motivation"):
        # These communities also publish stories on unrelated topics.
        terms = _GENRE_TERMS[name][tuple(LANGUAGES).index(language)]
    return _cached(
        f"genre:{name}:{period}:{language}",
        lambda: _reddit_feed(communities, period, terms),
        GENRE_CACHE_SECONDS,
    )


def genre_results(
    name: str, period: str, language: str, geo: str, source: str = "all"
) -> tuple[list[Trend], dict[str, str]]:
    """Search the selected genre sources independently and report partial failures."""
    loaders = {
        "google_news": lambda: google_news(geo, period, name),
        "gdelt": lambda: _gdelt(geo, language, period, name),
        "reddit": lambda: genre(name, period, language),
    }
    if source != "all":
        items, error = _load_source(source, loaders[source])
        return items, {source: error} if error else {}

    with ThreadPoolExecutor(max_workers=len(loaders)) as pool:
        results = list(pool.map(lambda key: _load_source(key, loaders[key]), loaders))

    errors = {key: error for key, (_, error) in zip(loaders, results) if error}
    seen = set()
    items = []
    for row in zip_longest(*(items for items, _ in results)):
        for item in row:
            if item is not None:
                key = item.title.casefold()
                if key not in seen:
                    items.append(item)
                    seen.add(key)
    return items, errors


def wikipedia(language: str = "es") -> list[Trend]:
    language = re.sub(r"[^a-z-]", "", (language or "es").lower())[:8] or "es"

    def load():
        day = datetime.datetime.now(datetime.timezone.utc).date() - datetime.timedelta(days=1)
        for days_back in range(3):
            current = day - datetime.timedelta(days=days_back)
            url = (
                "https://wikimedia.org/api/rest_v1/metrics/pageviews/top/"
                f"{language}.wikipedia/all-access/{current:%Y/%m/%d}"
            )
            try:
                data = json.loads(_get(url))
                break
            except TrendsError as exc:
                if str(exc) != "HTTP 404" or days_back == 2:
                    raise
        items = []
        for article in data["items"][0]["articles"]:
            name = article.get("article", "")
            if ":" in name or name in ("Main_Page", "Wikipedia:Portada", "Special:Search"):
                continue
            items.append(Trend(name.replace("_", " "), "wikipedia", f"{article.get('views', 0):,} views",
                               f"https://{language}.wikipedia.org/wiki/{name}"))
            if len(items) >= 30:
                break
        return items

    return _cached(f"wikipedia:{language}", load)


SOURCES = {
    "google_trends": google_trends,
    "google_news": google_news,
    "reddit": reddit,
    "wikipedia": wikipedia,
    # option is "<genre>:<period>", e.g. "terror:week"
    "genre": lambda option: genre(*(option.split(":", 1) if ":" in option else (option, "week"))),
}


def fetch(source: str, option: str, *, period: str = "") -> tuple[list[Trend], str]:
    """Trends from one source; never raises, returns (items, error message)."""
    loader = SOURCES.get(source)
    if loader is None:
        return [], "unknown source"
    if source in ("google_trends", "google_news"):
        return _load_source(source, lambda: loader(option, period))
    return _load_source(source, lambda: loader(option))


def _load_source(source: str, loader) -> tuple[list[Trend], str]:
    try:
        return loader(), ""
    except (TrendsError, ET.ParseError, KeyError, ValueError, IndexError, TypeError, AttributeError) as exc:
        logger.warning(f"trend source {source} failed: {exc}")
        return [], str(exc) or type(exc).__name__


# --- ideas -----------------------------------------------------------------------------------


def ideas_prompt(items: list[Trend], mode: str, language: str, count: int, cast: list[str],
                 genre_name: str = "") -> str:
    lines = []
    for item in items[:15]:
        extra = f" ({'; '.join(item.context)[:200]})" if item.context else ""
        lines.append(f"- {item.title}{extra}")
    tone = f" Genre and tone: {genre_name}; keep every idea in that genre." if genre_name else ""
    if mode == "story":
        goal = (
            f"Turn these trending topics into {count} premises for short narrated stories (30-60 s). "
            "Each premise: one or two sentences with a character, a goal and a twist."
        )
        if cast:
            goal += (
                " When it fits, star these recurring characters and respect who they are "
                f"(age, personality): {'; '.join(cast)}."
            )
    else:
        goal = (
            f"Turn these trending topics into {count} topics for short informative or curiosity videos "
            "that hook in the first second. Each topic: one short line, specific, not generic."
        )
    return f"""
# Role: Short-form content strategist

## Goal
{goal}{tone}

## Rules
1. Write everything, titles included, in {language or "Spanish"}.
2. Stay respectful: no tragedies used as entertainment, no real private people, no medical or financial advice.
3. Return only JSON: [{{"title": "max 8 words", "premise": "..."}}]

## Trending now
{chr(10).join(lines)}
""".strip()


def ideas(items: list[Trend], mode: str = "video", language: str = "", count: int = 5,
          cast: list[str] | None = None, genre_name: str = "") -> list[dict]:
    """Ask the configured LLM for content ideas based on the trends."""
    if not items:
        return []
    prompt = ideas_prompt(items, mode, language, count, cast or [], genre_name)
    response = llm._generate_response(prompt)
    if response.startswith("Error: "):
        raise TrendsError(response)
    text = llm._strip_code_fence(response)
    try:
        data = json.loads(text)
    except ValueError:
        data = llm._extract_embedded_json(text, "[")
    results = []
    for entry in data if isinstance(data, list) else []:
        if isinstance(entry, dict) and str(entry.get("premise") or "").strip():
            results.append({
                "title": str(entry.get("title") or "").strip()[:80],
                "premise": str(entry["premise"]).strip()[:600],
            })
    return results[:count]


def to_dict(items: list[Trend]) -> list[dict]:
    return [
        {**asdict(item), "published": item.published.isoformat() if item.published else None}
        for item in items
    ]
