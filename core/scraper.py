"""
scraper.py — RSS feed fetcher for News Sentiment Mech.

Two source types:
  1. Google News RSS  — query-specific, dynamically built URL, very high coverage.
  2. Static RSS feeds — curated trusted outlets (BBC, Al Jazeera, NYT, El País…).

Both types are fetched IN PARALLEL via ThreadPoolExecutor, cutting total
scrape time from ~3-4s (sequential) to <1s (parallel).

Supported languages: English (en), Spanish (es).
"""

from __future__ import annotations

import logging
import re
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional

import feedparser

from core.models import ScrapedArticle

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

FETCH_TIMEOUT      = 10    # seconds per feed
MAX_ARTICLES       = 40    # hard cap on returned articles
MIN_RELEVANCE      = 0.05  # minimum keyword score to keep a static-feed article
MAX_PARALLEL       = 8     # concurrent feed fetchers

# ---------------------------------------------------------------------------
# Static feed registry  (url, source_domain, language)
# ---------------------------------------------------------------------------

STATIC_FEEDS: list[tuple[str, str, str]] = [
    # ── English ──────────────────────────────────────────────────────────────
    ("https://feeds.bbci.co.uk/news/world/rss.xml",            "bbc.com",       "en"),
    ("https://feeds.reuters.com/reuters/worldNews",             "reuters.com",   "en"),
    ("https://rss.ap.org/apf-topnews",                         "apnews.com",    "en"),
    ("https://www.aljazeera.com/xml/rss/all.xml",              "aljazeera.com", "en"),
    ("https://rss.nytimes.com/services/xml/rss/nyt/World.xml", "nytimes.com",   "en"),
    # ── Spanish ──────────────────────────────────────────────────────────────
    (
        "https://feeds.elpais.com/mrss-s/pages/ep/site/elpais.com/section/internacional/portada",
        "elpais.com", "es",
    ),
    ("https://www.bbc.com/mundo/index.xml",  "bbc.com/mundo", "es"),
    ("https://www.infobae.com/feeds/rss/",   "infobae.com",   "es"),
    ("https://rss.clarin.com/rss/internacionales.xml", "clarin.com", "es"),
]


# ---------------------------------------------------------------------------
# Google News RSS helpers
# ---------------------------------------------------------------------------

def _google_news_url(query: str, lang: str) -> str:
    """
    Build a query-specific Google News RSS URL.
    Returns pre-filtered results — much higher relevance than static feeds.
    """
    q = urllib.parse.quote(query)
    if lang == "es":
        return (
            f"https://news.google.com/rss/search?q={q}"
            f"&hl=es-419&gl=US&ceid=US:es-419"
        )
    return (
        f"https://news.google.com/rss/search?q={q}"
        f"&hl=en-US&gl=US&ceid=US:en"
    )


def _google_source_name(entry) -> str:
    """
    Extract the actual publisher name from a Google News RSS entry.
    Google aggregates content so the real source is inside entry.source.
    """
    src = getattr(entry, "source", None)
    if src:
        if isinstance(src, dict):
            return src.get("title", "googlenews.com")
        if hasattr(src, "title"):
            return src.title
    return "googlenews.com"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def fetch_articles(
    query: str,
    lang: str = "en",
    max_articles: int = MAX_ARTICLES,
    static_feeds: Optional[list[tuple[str, str, str]]] = None,
    include_google: bool = True,
) -> list[ScrapedArticle]:
    """
    Fetch and filter news articles relevant to *query*.

    Fetches Google News RSS + static feeds IN PARALLEL, then merges,
    deduplicates and sorts by relevance.

    Parameters
    ----------
    query          : Free-text query (e.g. "Trump tariffs trade war").
    lang           : "en" | "es".
    max_articles   : Hard cap on returned articles.
    static_feeds   : Override static feed list (useful for testing).
    include_google : Set False to skip Google News (e.g. in tests).

    Returns
    -------
    List of ScrapedArticle sorted by relevance (Google News first, then
    static feeds), capped at *max_articles*.
    """
    feeds = static_feeds if static_feeds is not None else STATIC_FEEDS
    target_static = [f for f in feeds if f[2] == lang]

    if not target_static and not include_google:
        logger.warning("No feeds for lang='%s'. Falling back to 'en'.", lang)
        target_static = [f for f in feeds if f[2] == "en"]

    keywords = _extract_keywords(query)
    logger.info(
        "Fetching feeds in parallel — query='%s' lang=%s keywords=%s",
        query, lang, keywords,
    )

    t_start = time.monotonic()

    # Build the full list of fetch tasks
    # Each task: (fetch_fn, args, is_google)
    tasks: list[tuple] = []

    if include_google:
        google_url = _google_news_url(query, lang)
        tasks.append(("google", google_url, lang))

    for url, source, feed_lang in target_static:
        tasks.append(("static", url, source, feed_lang))

    google_articles: list[ScrapedArticle] = []
    static_candidates: list[tuple[float, ScrapedArticle]] = []

    with ThreadPoolExecutor(max_workers=MAX_PARALLEL) as executor:
        future_map = {}

        for task in tasks:
            if task[0] == "google":
                _, url, feed_lang = task
                fut = executor.submit(_parse_google_feed, url, feed_lang)
                future_map[fut] = ("google", url)
            else:
                _, url, source, feed_lang = task
                fut = executor.submit(_parse_static_feed, url, source, feed_lang)
                future_map[fut] = ("static", url)

        for future in as_completed(future_map, timeout=FETCH_TIMEOUT + 2):
            feed_type, url = future_map[future]
            try:
                articles = future.result(timeout=1)
            except Exception as exc:
                logger.warning("Feed '%s' failed: %s", url, exc)
                continue

            if feed_type == "google":
                # Google News articles are already query-relevant — keep all
                google_articles.extend(articles)
                logger.info("Google News: %d articles fetched.", len(articles))
            else:
                # Static feed articles need relevance scoring
                for article in articles:
                    score = _relevance_score(article, keywords)
                    if score >= MIN_RELEVANCE:
                        static_candidates.append((score, article))

    elapsed = time.monotonic() - t_start
    logger.info("Parallel fetch completed in %.2fs.", elapsed)

    # Sort static candidates by relevance
    static_candidates.sort(key=lambda t: t[0], reverse=True)
    static_articles = [a for _, a in static_candidates]

    # Merge: Google News first (highest relevance), then static
    merged = google_articles + static_articles

    # Deduplicate by normalised title
    seen: set[str] = set()
    results: list[ScrapedArticle] = []
    for article in merged:
        norm = _normalise_title(article.title)
        if norm not in seen:
            seen.add(norm)
            results.append(article)
        if len(results) >= max_articles:
            break

    logger.info(
        "Total: %d articles (%d from Google News, %d from static feeds) after dedup.",
        len(results),
        sum(1 for a in results if a.from_google),
        sum(1 for a in results if not a.from_google),
    )
    return results


# ---------------------------------------------------------------------------
# Feed parsers
# ---------------------------------------------------------------------------

def _parse_google_feed(url: str, lang: str) -> list[ScrapedArticle]:
    """Parse a Google News RSS feed (query-specific)."""
    feed = feedparser.parse(
        url,
        request_headers={"User-Agent": "NewsSentimentMech/1.0"},
    )

    if feed.bozo and not feed.entries:
        raise RuntimeError(f"Google News feed error: {feed.bozo_exception}")

    articles: list[ScrapedArticle] = []
    for entry in feed.entries:
        title = _clean_text(getattr(entry, "title", ""))
        if not title:
            continue
        source    = _google_source_name(entry)
        link      = getattr(entry, "link", url)
        summary   = _clean_text(getattr(entry, "summary", ""))
        published = getattr(entry, "published", "")

        articles.append(
            ScrapedArticle(
                title=title,
                source=source,
                url=link,
                summary=summary[:500],
                lang=lang,
                published=published,
                from_google=True,
            )
        )
    return articles


def _parse_static_feed(url: str, source: str, lang: str) -> list[ScrapedArticle]:
    """Parse one static RSS feed."""
    feed = feedparser.parse(
        url,
        request_headers={"User-Agent": "NewsSentimentMech/1.0"},
    )

    if feed.bozo and not feed.entries:
        raise RuntimeError(f"Malformed feed or network error: {feed.bozo_exception}")

    articles: list[ScrapedArticle] = []
    for entry in feed.entries:
        title = _clean_text(getattr(entry, "title", ""))
        if not title:
            continue
        link      = getattr(entry, "link", url)
        summary   = _clean_text(getattr(entry, "summary", ""))
        published = getattr(entry, "published", "")

        articles.append(
            ScrapedArticle(
                title=title,
                source=source,
                url=link,
                summary=summary[:500],
                lang=lang,
                published=published,
                from_google=False,
            )
        )
    return articles


# ---------------------------------------------------------------------------
# Relevance scoring & text helpers
# ---------------------------------------------------------------------------

def _extract_keywords(query: str) -> list[str]:
    stopwords = {
        "the", "a", "an", "of", "in", "on", "at", "for", "and", "or",
        "is", "are", "was", "were", "be", "been", "about", "with",
        "el", "la", "los", "las", "de", "del", "en", "y", "o", "un",
        "una", "que", "por", "con", "sobre", "para", "es", "son",
    }
    tokens = re.findall(r"[a-záéíóúüñ]+", query.lower())
    return [t for t in tokens if t not in stopwords and len(t) > 2]


def _relevance_score(article: ScrapedArticle, keywords: list[str]) -> float:
    """Keyword-overlap score in [0, 1]. Title counts double."""
    if not keywords:
        return 1.0
    text = (article.title.lower() * 2 + " " + article.summary.lower())
    hits = sum(1 for kw in keywords if kw in text)
    return hits / len(keywords)


def _clean_text(raw: str) -> str:
    no_tags = re.sub(r"<[^>]+>", " ", raw)
    return re.sub(r"\s+", " ", no_tags).strip()


def _normalise_title(title: str) -> str:
    return re.sub(r"[^\w\s]", "", title.lower()).strip()
