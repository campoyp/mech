"""
analyzer.py — Sentiment analysis via Claude API (claude-sonnet-4-6).

Takes a list of ScrapedArticle objects and a query, sends a structured
prompt to Claude, and returns a validated SentimentResult.

Security hardening
------------------
- API key loaded through security.get_api_key() (validates format, never logged)
- HTTP timeout enforced on every Claude API call
- Claude response sanitized before returning (no secret leakage)
- Error messages never expose the API key or internal stack details
"""

from __future__ import annotations

import json
import logging
import re
from typing import Optional

import anthropic

from core.models import ScrapedArticle, SentimentResult, compute_bull_probability
from core.security import get_api_key, mask_api_key, sanitize_output

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

MODEL = "claude-haiku-4-5-20251001"
MAX_TOKENS = 1024
API_TIMEOUT_SECS = 30       # hard timeout per Claude request

# Maximum headlines sent to Claude (controls token cost per request)
MAX_HEADLINES_IN_PROMPT = 20


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def analyze(
    query: str,
    articles: list[ScrapedArticle],
    lang: str = "en",
    client: Optional[anthropic.Anthropic] = None,
) -> SentimentResult:
    """
    Run sentiment analysis on *articles* for *query*.

    Parameters
    ----------
    query    : The original user/agent query (already validated by security layer).
    articles : Scraped articles from scraper.py.
    lang     : "en" | "es" — controls prompt language.
    client   : Optional pre-built Anthropic client (useful for testing/mocking).

    Returns
    -------
    SentimentResult — always, even on failure (error field will be set).
    The API key is NEVER present in any returned value.
    """
    if not articles:
        logger.warning("No articles provided to analyzer; returning neutral result.")
        return SentimentResult.error_result(
            query=query,
            error_msg="No articles were scraped — cannot analyse sentiment.",
            lang=lang,
        )

    if client is None:
        try:
            api_key = get_api_key()   # validated + format-checked
        except RuntimeError as exc:
            # Safe error — exc message never contains the key value
            return SentimentResult.error_result(
                query=query,
                error_msg=str(exc),
                lang=lang,
            )
        logger.debug("Using API key: %s", mask_api_key(api_key))
        client = anthropic.Anthropic(
            api_key=api_key,
            timeout=API_TIMEOUT_SECS,   # enforce hard timeout
        )

    # Trim to token budget
    selected  = articles[:MAX_HEADLINES_IN_PROMPT]
    headlines = [a.title for a in selected]
    sources   = list(dict.fromkeys(a.source for a in selected))  # unique, ordered

    prompt = _build_prompt(query=query, articles=selected, lang=lang)

    logger.info(
        "Sending %d headline(s) to Claude for query='%s'",
        len(selected), query,
    )

    try:
        response = client.messages.create(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            messages=[{"role": "user", "content": prompt}],
        )
        raw_text = response.content[0].text
        # Log only a short excerpt — never the full response to avoid
        # accidentally logging anything sensitive in edge cases
        logger.debug("Claude response (first 200 chars): %s", raw_text[:200])

    except anthropic.APITimeoutError:
        logger.error("Claude API request timed out after %ds.", API_TIMEOUT_SECS)
        return SentimentResult.error_result(
            query=query,
            error_msg=f"Request timed out after {API_TIMEOUT_SECS}s.",
            lang=lang,
        )
    except anthropic.AuthenticationError:
        # Never log the key — just report that auth failed
        logger.error("Claude API authentication failed. Check your API key.")
        return SentimentResult.error_result(
            query=query,
            error_msg="API authentication failed. Check your .env configuration.",
            lang=lang,
        )
    except anthropic.RateLimitError:
        logger.error("Claude API rate limit hit.")
        return SentimentResult.error_result(
            query=query,
            error_msg="Upstream API rate limit reached. Retry in a few seconds.",
            lang=lang,
        )
    except anthropic.APIError as exc:
        # Log a safe version of the error (no key in message)
        logger.error("Anthropic API error (status %s): %s", getattr(exc, 'status_code', '?'), type(exc).__name__)
        return SentimentResult.error_result(
            query=query,
            error_msg=f"API error ({type(exc).__name__}). Check logs for details.",
            lang=lang,
        )

    parsed = _parse_response(raw_text)
    if parsed is None:
        return SentimentResult.error_result(
            query=query,
            error_msg="Could not parse model response. Try again.",
            lang=lang,
        )

    try:
        score      = float(parsed["score"])
        confidence = float(parsed["confidence"])
        bull_prob  = compute_bull_probability(score, confidence)

        result = SentimentResult(
            query=query,
            sentiment=parsed["sentiment"],
            score=score,
            confidence=confidence,
            bull_probability=bull_prob,
            sources=sources,
            headlines=headlines,
            summary=parsed.get("summary", ""),
            lang=lang,
        )
    except (KeyError, ValueError, TypeError) as exc:
        logger.error("Invalid fields in parsed response: %s", exc)
        return SentimentResult.error_result(
            query=query,
            error_msg="Model returned unexpected field values. Try again.",
            lang=lang,
        )

    # Final sanitization pass — ensure no secrets slipped into any field
    safe_dict = sanitize_output(result.to_dict())

    logger.info(
        "Analysis complete — sentiment=%s score=%.2f confidence=%.2f bull_prob=%.4f",
        result.sentiment, result.score, result.confidence, result.bull_probability,
    )

    # Rebuild from sanitized dict to keep the return type consistent
    return SentimentResult(**{
        k: safe_dict[k]
        for k in SentimentResult.__dataclass_fields__
    })


# ---------------------------------------------------------------------------
# Prompt builder
# ---------------------------------------------------------------------------

def _build_prompt(query: str, articles: list[ScrapedArticle], lang: str) -> str:
    """
    Build the user message sent to Claude.
    The prompt instructs Claude to return ONLY a JSON block — no prose.
    """
    headlines_block = "\n".join(
        f"{i+1}. [{a.source}] {a.title}"
        + (f"\n   Context: {a.summary}" if a.summary else "")
        for i, a in enumerate(articles)
    )

    if lang == "es":
        instruction = (
            "Eres un analista de sentimiento de noticias financiero/político experto. "
            "Analiza los siguientes titulares de noticias en relación con la consulta dada "
            "y devuelve ÚNICAMENTE un objeto JSON válido con estos campos exactos:\n\n"
            '{\n'
            '  "sentiment": "positive" | "neutral" | "negative",\n'
            '  "score": <float entre -1.0 y 1.0>,\n'
            '  "confidence": <float entre 0.0 y 1.0>,\n'
            '  "summary": "<1-3 oraciones explicando el sentimiento>"\n'
            '}\n\n'
            "Reglas:\n"
            "- score -1.0 = muy negativo, 0.0 = neutro, +1.0 = muy positivo\n"
            "- confidence refleja cuántos titulares son directamente relevantes\n"
            "- Responde SOLO con el JSON, sin texto adicional antes ni después\n"
            "- No uses markdown, no uses ```json\n\n"
        )
        query_label    = "Consulta"
        headlines_label = "Titulares"
    else:
        instruction = (
            "You are an expert financial/political news sentiment analyst. "
            "Analyse the following news headlines in relation to the given query "
            "and return ONLY a valid JSON object with these exact fields:\n\n"
            '{\n'
            '  "sentiment": "positive" | "neutral" | "negative",\n'
            '  "score": <float between -1.0 and 1.0>,\n'
            '  "confidence": <float between 0.0 and 1.0>,\n'
            '  "summary": "<1-3 sentences explaining the sentiment>"\n'
            '}\n\n'
            "Rules:\n"
            "- score -1.0 = very negative, 0.0 = neutral, +1.0 = very positive\n"
            "- confidence reflects how many headlines are directly relevant\n"
            "- Reply ONLY with the JSON — no text before or after\n"
            "- No markdown, no ```json fences\n\n"
        )
        query_label    = "Query"
        headlines_label = "Headlines"

    return (
        f"{instruction}"
        f"{query_label}: {query}\n\n"
        f"{headlines_label}:\n{headlines_block}"
    )


# ---------------------------------------------------------------------------
# Response parser
# ---------------------------------------------------------------------------

def _parse_response(text: str) -> Optional[dict]:
    """
    Extract the JSON object from Claude's response.

    Tries strict JSON first; falls back to regex extraction in case Claude
    wrapped the response in markdown fences despite the instruction.
    """
    text = text.strip()

    # Attempt 1: direct parse
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    # Attempt 2: extract first {...} block
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match:
        try:
            return json.loads(match.group())
        except json.JSONDecodeError:
            pass

    logger.error("Could not extract JSON from response (first 200 chars): %s", text[:200])
    return None
