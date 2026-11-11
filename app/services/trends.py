"""What people are talking about right now, from free public feeds (no API keys).

Sources:
- Google Trends daily searches per country (RSS).
- Google News top headlines per country and language (RSS).
- Reddit top posts of the day (RSS; the JSON API refuses unauthenticated calls).
- Wikipedia most-read articles of yesterday (Wikimedia REST API).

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
from dataclasses import asdict, dataclass, field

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
GENRE_CACHE_SECONDS = 60 * 60

_cache: dict[str, tuple[float, list]] = {}
_cache_lock = threading.Lock()


@dataclass
class Trend:
    title: str
    source: str
    detail: str = ""
    url: str = ""
    context: list[str] = field(default_factory=list)


class TrendsError(RuntimeError):
    pass


def _get(url: str) -> bytes:
    try:
        response = requests.get(url, headers=_HEADERS, timeout=_TIMEOUT, stream=True)
    except requests.RequestException as exc:
        raise TrendsError(f"{type(exc).__name__}") from exc
    if response.status_code == 429:
        raise TrendsError("rate limited")
    if response.status_code != 200:
        raise TrendsError(f"HTTP {response.status_code}")
    data = response.raw.read(_MAX_BYTES + 1, decode_content=True)
    if len(data) > _MAX_BYTES:
        raise TrendsError("response too large")
    return data


def _xml(data: bytes) -> ET.Element:
    # Feeds never need DTDs; refusing them rules out entity expansion tricks.
    if b"<!DOCTYPE" in data[:2048] or b"<!ENTITY" in data:
        raise TrendsError("unexpected document type")
    return ET.fromstring(data)


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text or ""))).strip()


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


def google_trends(geo: str = "MX") -> list[Trend]:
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
                               url or "", [n for n in news if n][:3]))
        return items

    return _cached(f"google_trends:{geo}", load)


def google_news(geo: str = "MX") -> list[Trend]:
    geo = geo if geo in COUNTRIES else "MX"
    language = COUNTRIES[geo][0]
    ceid_language = language.split("-")[0] if geo not in ("MX", "AR", "CO", "CL", "PE", "EC", "VE") else "es-419"

    def load():
        url = f"https://news.google.com/rss?hl={language}&gl={geo}&ceid={geo}:{ceid_language}"
        root = _xml(_get(url))
        items = []
        for item in root.iter("item"):
            title = _clean(item.findtext("title"))
            source = _clean(item.findtext("source"))
            if title:
                # Google News appends " - Outlet"; the outlet goes to detail.
                if source and title.endswith(f" - {source}"):
                    title = title[: -len(source) - 3]
                items.append(Trend(title, "google_news", source, item.findtext("link") or ""))
        return items

    return _cached(f"google_news:{geo}", load)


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


def _reddit_feed(subreddits: tuple[str, ...], period: str) -> list[Trend]:
    """Top posts of several communities at once (Reddit "multireddit" RSS)."""
    period = period if period in PERIODS else "week"
    names = "+".join(re.sub(r"[^A-Za-z0-9_]", "", name) for name in subreddits)
    root = _xml(_get(f"https://www.reddit.com/r/{names}/top/.rss?t={period}&limit=25"))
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


def genre(name: str = "viral", period: str = "week") -> list[Trend]:
    """What is hitting now in one genre (terror, comedy, drama...)."""
    name = name if name in GENRES else "viral"
    period = period if period in PERIODS else "week"
    # Reddit throttles bursts of requests; genre feeds change slowly, keep them an hour.
    return _cached(
        f"genre:{name}:{period}", lambda: _reddit_feed(GENRES[name][1], period), GENRE_CACHE_SECONDS
    )


def wikipedia(language: str = "es") -> list[Trend]:
    language = re.sub(r"[^a-z-]", "", (language or "es").lower())[:8] or "es"

    def load():
        day = datetime.date.today() - datetime.timedelta(days=1)
        url = (
            "https://wikimedia.org/api/rest_v1/metrics/pageviews/top/"
            f"{language}.wikipedia/all-access/{day:%Y/%m/%d}"
        )
        data = json.loads(_get(url))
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


def fetch(source: str, option: str) -> tuple[list[Trend], str]:
    """Trends from one source; never raises, returns (items, error message)."""
    loader = SOURCES.get(source)
    if loader is None:
        return [], "unknown source"
    try:
        return loader(option), ""
    except (TrendsError, ET.ParseError, KeyError, ValueError, IndexError) as exc:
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
    return [asdict(item) for item in items]
