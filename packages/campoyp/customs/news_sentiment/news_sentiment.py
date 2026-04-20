# -*- coding: utf-8 -*-
"""
news_sentiment.py - Olas Mech Tool: News Sentiment Analysis for Prediction Markets
"""

from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FuturesTimeout
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus
from urllib.request import urlopen, Request

import anthropic

logger = logging.getLogger(__name__)

SUPPORTED_TOOLS = {
    "news-sentiment-analysis",
    "news_sentiment_analysis",
}

DEFAULT_MAX_ARTICLES  = 8
DEFAULT_TIMEOUT_SECS  = 15
CLAUDE_MODEL          = "claude-sonnet-4-6"
MAX_TOKENS            = 800

RSS_FEEDS = [
    "https://news.google.com/rss/search?q={query}&hl=en&gl=US&ceid=US:en",
    "https://cryptopanic.com/news/rss/?filter=hot",
]


@dataclass
class SentimentResult:
    question:         str
    bull_probability: float
    confidence:       float
    verdict:          str
    reasoning:        str
    sources_used:     int
    articles_sample:  List[str]


def _fetch_rss(url: str, timeout: int = DEFAULT_TIMEOUT_SECS) -> str:
    try:
        req = Request(url, headers={"User-Agent": "NewsSentimentMech/1.0"})
        with urlopen(req, timeout=timeout) as r:
            return r.read().decode("utf-8", errors="replace")
    except Exception as exc:
        logger.debug("RSS fetch error %s: %s", url, exc)
        return ""


def _parse_titles(xml: str, limit: int = 10) -> List[str]:
    titles = re.findall(r"<title><!\[CDATA\[(.+?)\]\]></title>", xml)
    if not titles:
        titles = re.findall(r"<title>(.+?)</title>", xml)
    return [t.strip() for t in titles if t.strip()][:limit]


def _fetch_articles(question: str, max_articles: int = DEFAULT_MAX_ARTICLES) -> List[str]:
    query = quote_plus(question[:100])
    urls  = [f.format(query=query) for f in RSS_FEEDS]
    headlines: List[str] = []
    with ThreadPoolExecutor(max_workers=len(urls)) as pool:
        futures = {pool.submit(_fetch_rss, u): u for u in urls}
        try:
            for fut in as_completed(futures, timeout=DEFAULT_TIMEOUT_SECS + 2):
                xml = fut.result()
                headlines.extend(_parse_titles(xml))
        except FuturesTimeout:
            pass
    seen: set = set()
    unique: List[str] = []
    for h in headlines:
        if h not in seen:
            seen.add(h)
            unique.append(h)
    return unique[:max_articles]


SYSTEM_PROMPT = """You are a prediction-market resolution expert. Given a binary yes/no question and
a list of recent news headlines, determine the most likely outcome.

Respond ONLY with a JSON object in this exact format (no extra text):
{
  "verdict": "YES" or "NO" or "UNCERTAIN",
  "bull_probability": 0.0,
  "confidence": 0.0,
  "reasoning": "one concise paragraph"
}

- bull_probability: probability the question resolves YES
- confidence: your confidence in the verdict given the evidence
- verdict: YES if bull_probability >= 0.60, NO if <= 0.40, else UNCERTAIN"""


def _analyse_with_claude(question: str, headlines: List[str], api_key: str) -> SentimentResult:
    headlines_text = "\n".join(f"- {h}" for h in headlines) if headlines else "(no recent news found)"
    user_msg = (
        f"Question: {question}\n\n"
        f"Recent news ({len(headlines)} articles):\n{headlines_text}\n\n"
        "Analyse and respond with the JSON."
    )
    client = anthropic.Anthropic(api_key=api_key)
    response = client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=MAX_TOKENS,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user_msg}],
    )
    raw = response.content[0].text.strip()
    m = re.search(r"\{.*\}", raw, re.DOTALL)
    if not m:
        raise ValueError(f"No JSON found in Claude response: {raw[:200]}")
    data = json.loads(m.group())
    return SentimentResult(
        question        = question,
        bull_probability= float(data.get("bull_probability", 0.5)),
        confidence      = float(data.get("confidence", 0.0)),
        verdict         = data.get("verdict", "UNCERTAIN"),
        reasoning       = data.get("reasoning", ""),
        sources_used    = len(headlines),
        articles_sample = headlines[:5],
    )


def run(api_keys: Any, prompt: str, tool: str, **kwargs: Any) -> Tuple[Optional[str], Optional[Dict[str, Any]], Any, Any]:
    if tool not in SUPPORTED_TOOLS:
        return (f"Unknown tool '{tool}'. Supported: {SUPPORTED_TOOLS}", None, None, None)
    anthropic_key: Optional[str] = None
    if isinstance(api_keys, (list, tuple)) and api_keys:
        anthropic_key = str(api_keys[0])
    elif isinstance(api_keys, dict):
        anthropic_key = api_keys.get("anthropic") or api_keys.get("ANTHROPIC_API_KEY")
    elif isinstance(api_keys, str):
        anthropic_key = api_keys
    if not anthropic_key:
        return ("Missing Anthropic API key", None, None, None)
    max_articles = int(kwargs.get("max_articles", DEFAULT_MAX_ARTICLES))
    try:
        headlines = _fetch_articles(prompt, max_articles)
    except Exception:
        headlines = []
    try:
        result = _analyse_with_claude(prompt, headlines, anthropic_key)
    except Exception as exc:
        return (f"Analysis error: {exc}", None, None, None)
    return (None, asdict(result), None, None)
