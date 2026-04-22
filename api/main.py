"""
api/main.py — FastAPI server for News Sentiment Mech (Phase 2).

Run with:
    uvicorn api.main:app --reload --host 0.0.0.0 --port 8000

Endpoints
---------
    POST /analyze          — main sentiment analysis endpoint
    GET  /health           — server health + cache stats
    GET  /cache/stats      — detailed cache statistics
    DELETE /cache          — flush all cached results  (requires X-API-Key)

Security
--------
    - X-API-Key header required on POST /analyze and DELETE /cache
    - Input validated through core/security.py (injection detection, etc.)
    - Rate limiting: 10 requests / 60s per server instance
    - CORS configured for localhost dev; lock down origins for production
    - Anthropic API key never exposed in any response
"""

from __future__ import annotations

import logging
import os
import sys
import time
from pathlib import Path

# Ensure project root is importable when uvicorn runs from any directory
sys.path.insert(0, str(Path(__file__).parent.parent))

from dotenv import load_dotenv
load_dotenv()

from fastapi import FastAPI, Header, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from api.models import AnalyzeRequest, AnalyzeResponse, ErrorResponse, HealthResponse
from core.analyzer import analyze
from core.cache import result_cache
from core.scraper import fetch_articles
from core.security import (
    ValidationError,
    check_environment,
    default_limiter,
    validate_query,
)

logger = logging.getLogger("api")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    datefmt="%H:%M:%S",
)

# ---------------------------------------------------------------------------
# Startup validation
# ---------------------------------------------------------------------------

try:
    check_environment()
    logger.info("Environment check passed.")
except RuntimeError as exc:
    logger.critical("Startup failed: %s", exc)
    sys.exit(1)

_START_TIME = time.monotonic()
VERSION = "0.2.0"

# ---------------------------------------------------------------------------
# Auth helper
# ---------------------------------------------------------------------------

_MECH_API_KEY = os.getenv("MECH_API_KEY", "").strip()


def _require_api_key(x_api_key: str | None) -> None:
    """
    Verify the X-API-Key header.
    If MECH_API_KEY is not set in .env, auth is disabled (dev mode).
    """
    if not _MECH_API_KEY:
        logger.warning("MECH_API_KEY not set — auth disabled (dev mode).")
        return
    if x_api_key != _MECH_API_KEY:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-API-Key header.",
        )


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

app = FastAPI(
    title="News Sentiment Mech API",
    description=(
        "Sentiment analysis of live news for Olas Network prediction agents. "
        "Returns structured JSON with sentiment score, confidence, bull_probability, "
        "and the headlines used — ready to be consumed on-chain by Polystrat / Omenstrat."
    ),
    version=VERSION,
    docs_url="/docs",       # Swagger UI at http://localhost:8000/docs
    redoc_url="/redoc",
)

# CORS — allow all origins for local dev; tighten for production
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Exception handlers
# ---------------------------------------------------------------------------

@app.exception_handler(ValidationError)
async def validation_error_handler(request, exc: ValidationError):
    return JSONResponse(
        status_code=status.HTTP_400_BAD_REQUEST,
        content={"detail": str(exc), "code": exc.code},
    )


@app.exception_handler(Exception)
async def generic_error_handler(request, exc: Exception):
    logger.error("Unhandled exception: %s", exc, exc_info=True)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": "Internal server error.", "code": "INTERNAL_ERROR"},
    )


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.post(
    "/analyze",
    response_model=AnalyzeResponse,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid query"},
        401: {"model": ErrorResponse, "description": "Invalid API key"},
        429: {"model": ErrorResponse, "description": "Rate limit exceeded"},
        500: {"model": ErrorResponse, "description": "Internal error"},
    },
    summary="Analyse news sentiment for a query",
    tags=["Analysis"],
)
async def analyze_endpoint(
    body: AnalyzeRequest,
    x_api_key: str | None = Header(default=None),
) -> AnalyzeResponse:
    """
    Scrape live news and return a sentiment analysis result.

    **bull_probability** is the key field for prediction agents:
    - `0.5` = uncertain / no relevant news
    - `> 0.5` = bullish signal
    - `< 0.5` = bearish signal

    Results are cached for 5 minutes — identical queries within that window
    return instantly at zero token cost.
    """
    # ── Auth ────────────────────────────────────────────────────────────────
    _require_api_key(x_api_key)

    # ── Security: validate query ─────────────────────────────────────────────
    try:
        clean_query = validate_query(body.query)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )

    # ── Rate limit ───────────────────────────────────────────────────────────
    try:
        default_limiter.check()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(exc),
        )

    # ── Cache lookup ─────────────────────────────────────────────────────────
    if not body.no_cache:
        cached = result_cache.get(clean_query, body.lang)
        if cached:
            cached.cached = True
            logger.info("Cache HIT — returning cached result for '%s'.", clean_query)
            return AnalyzeResponse(**cached.to_dict())

    # ── Scrape ───────────────────────────────────────────────────────────────
    logger.info("Scraping feeds for query='%s' lang=%s", clean_query, body.lang)
    t0 = time.monotonic()

    articles = fetch_articles(
        query=clean_query,
        lang=body.lang,
        max_articles=body.max_articles,
    )

    scrape_secs = round(time.monotonic() - t0, 2)
    logger.info(
        "Scraped %d articles in %.2fs [%d Google + %d static].",
        len(articles),
        scrape_secs,
        sum(1 for a in articles if a.from_google),
        sum(1 for a in articles if not a.from_google),
    )

    # ── Analyse ──────────────────────────────────────────────────────────────
    result = analyze(query=clean_query, articles=articles, lang=body.lang)

    if result.error:
        # Still return 200 with error field populated — callers handle it
        logger.warning("Analysis returned error: %s", result.error)
    else:
        result_cache.set(clean_query, body.lang, result)

    return AnalyzeResponse(**result.to_dict())


@app.get(
    "/health",
    response_model=HealthResponse,
    summary="Server health check",
    tags=["Operations"],
)
async def health() -> HealthResponse:
    """
    Returns server status, uptime, and cache statistics.
    No authentication required — safe for load balancer probes.
    """
    return HealthResponse(
        status="ok",
        version=VERSION,
        uptime_secs=round(time.monotonic() - _START_TIME, 1),
        cache=result_cache.stats(),
    )


@app.get(
    "/cache/stats",
    summary="Detailed cache statistics",
    tags=["Operations"],
)
async def cache_stats() -> dict:
    """Return current cache statistics."""
    return result_cache.stats()


@app.delete(
    "/cache",
    summary="Flush all cached results",
    tags=["Operations"],
    responses={401: {"model": ErrorResponse}},
)
async def flush_cache(
    x_api_key: str | None = Header(default=None),
) -> dict:
    """
    Flush the entire in-memory cache.
    Requires X-API-Key header.
    """
    _require_api_key(x_api_key)
    size_before = result_cache.size
    result_cache.clear()
    logger.info("Cache flushed (%d entries removed).", size_before)
    return {"cleared": size_before, "message": "Cache flushed successfully."}
