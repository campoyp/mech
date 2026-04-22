from __future__ import annotations
import json, logging, re, time, urllib.parse
from typing import Optional
import anthropic, requests

logger = logging.getLogger(__name__)
MODEL = "claude-sonnet-4-6"
MAX_TOKENS = 512
API_TIMEOUT_SECS = 30
MAX_HEADLINES = 15

def _google_news_url(query):
    q = urllib.parse.quote(query)
    return f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"

def _fetch_headlines(query):
    try:
        import feedparser
        feed = feedparser.parse(_google_news_url(query), request_headers={"User-Agent": "Mozilla/5.0"})
        return [e.title.strip() for e in feed.entries[:MAX_HEADLINES] if e.get("title")]
    except Exception as exc:
        logger.warning("RSS fallo: %s", exc)
        return []

def _extract_keywords(question):
    clean = re.split(r"␟", question)[0].strip()
    stop = {"will","the","a","an","in","on","at","by","of","to","be","is","was","are","were","for","and","or","that","this","with","from","have","has","had","any","all","its","publicly","announce","least","before","after"}
    words = [w for w in re.split(r"\W+", clean.lower()) if len(w) > 2 and w not in stop]
    return " ".join(words[:6])

SYSTEM_PROMPT = """You are an expert fact-checker and prediction market resolver.
Given a YES/NO question and recent news headlines, determine the correct answer.
Rules:
- Answer ONLY with valid JSON: {"answer": "YES" | "NO" | "UNCERTAIN", "confidence": <0.0-1.0>, "reasoning": "<1-2 sentences>"}
- Use UNCERTAIN if you cannot determine the answer with at least 70% confidence
- Base your answer ONLY on the provided headlines
- If headlines clearly confirm the event happened -> YES with high confidence
- If headlines clearly confirm it did NOT happen -> NO with high confidence
- If ambiguous or no relevant headlines -> UNCERTAIN"""

def _call_claude(prompt, api_key):
    try:
        client = anthropic.Anthropic(api_key=api_key, timeout=API_TIMEOUT_SECS)
        r = client.messages.create(model=MODEL, max_tokens=MAX_TOKENS, system=SYSTEM_PROMPT, messages=[{"role":"user","content":prompt}])
        raw = r.content[0].text.strip()
        try: return json.loads(raw)
        except:
            m = re.search(r"\{.*\}", raw, re.DOTALL)
            if m: return json.loads(m.group())
        return None
    except Exception as exc:
        logger.error("Claude error: %s", type(exc).__name__)
        return None

def research_question(question, api_key, min_confidence=0.90):
    from resolver.contracts import ANSWER_YES, ANSWER_NO
    keywords = _extract_keywords(question)
    headlines = _fetch_headlines(keywords)
    logger.info("Buscando: '%s' -> %d headlines", keywords, len(headlines))
    clean_q = re.split(r"␟", question)[0].strip()
    if headlines:
        hb = "\n".join(f"- {h}" for h in headlines)
        prompt = f"Question: {clean_q}\n\nRecent news headlines:\n{hb}"
    else:
        prompt = f"Question: {clean_q}\n\nNo relevant headlines found."
    result = _call_claude(prompt, api_key)
    if not result:
        return None, 0.0, "Claude no pudo analizar"
    claude_answer = result.get("answer","UNCERTAIN")
    confidence = float(result.get("confidence",0.0))
    reasoning = result.get("reasoning","")
    logger.info("Claude: %s (conf=%.2f) - %s", claude_answer, confidence, reasoning[:80])
    if claude_answer == "UNCERTAIN" or confidence < min_confidence:
        return None, confidence, reasoning
    on_chain = ANSWER_YES if claude_answer == "YES" else ANSWER_NO
    return on_chain, confidence, reasoning