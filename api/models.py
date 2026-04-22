"""
api/models.py — Pydantic request and response schemas for the FastAPI server.

These are separate from core/models.py (dataclasses) so that FastAPI can
auto-generate OpenAPI docs and validate inputs at the HTTP layer.
"""

from __future__ import annotations

from typing import List, Optional
from pydantic import BaseModel, Field, field_validator


# ---------------------------------------------------------------------------
# Request
# ---------------------------------------------------------------------------

class AnalyzeRequest(BaseModel):
    """Body for POST /analyze"""

    query: str = Field(
        ...,
        min_length=2,
        max_length=500,
        description="Topic or question to analyse (e.g. 'Trump tariffs trade war').",
        examples=["Federal Reserve interest rates"],
    )
    lang: str = Field(
        default="en",
        description="Language of news feeds to scrape. 'en' or 'es'.",
        examples=["en"],
    )
    max_articles: int = Field(
        default=20,
        ge=1,
        le=40,
        description="Maximum number of articles to scrape before analysis (1–40).",
    )
    no_cache: bool = Field(
        default=False,
        description="If true, bypass the cache and force a fresh analysis.",
    )

    @field_validator("lang")
    @classmethod
    def validate_lang(cls, v: str) -> str:
        allowed = {"en", "es"}
        v = v.lower().strip()
        if v not in allowed:
            raise ValueError(f"lang must be one of {allowed}, got '{v}'")
        return v

    model_config = {"json_schema_extra": {
        "example": {
            "query": "Trump tariffs trade war",
            "lang": "en",
            "max_articles": 20,
            "no_cache": False,
        }
    }}


# ---------------------------------------------------------------------------
# Response
# ---------------------------------------------------------------------------

class AnalyzeResponse(BaseModel):
    """Response body for POST /analyze"""

    query: str
    sentiment: str = Field(description="'positive' | 'neutral' | 'negative'")
    score: float = Field(description="Sentiment score in [-1.0, 1.0]")
    confidence: float = Field(description="Model confidence in [0.0, 1.0]")
    bull_probability: float = Field(
        description=(
            "Direct signal for prediction agents. "
            "0.5 = uncertain, 1.0 = strongly bullish, 0.0 = strongly bearish."
        )
    )
    sources: List[str] = Field(description="News outlets scraped.")
    headlines: List[str] = Field(description="Headlines used in the analysis.")
    summary: str = Field(description="Human-readable explanation of the sentiment.")
    lang: str
    timestamp: str = Field(description="ISO-8601 UTC timestamp of the analysis.")
    cached: bool = Field(description="True if served from in-memory cache.")
    error: Optional[str] = Field(
        default=None,
        description="Populated only on failure; null on success.",
    )

    model_config = {"json_schema_extra": {
        "example": {
            "query": "Trump tariffs trade war",
            "sentiment": "negative",
            "score": -0.62,
            "confidence": 0.92,
            "bull_probability": 0.2148,
            "sources": ["Fortune", "CNBC", "Bloomberg.com", "Reuters"],
            "headlines": ["Trump tariffs dealt economic blows in all 50 states"],
            "summary": "Overwhelming negative coverage focused on economic damage.",
            "lang": "en",
            "timestamp": "2026-04-18T23:00:00Z",
            "cached": False,
            "error": None,
        }
    }}


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------

class HealthResponse(BaseModel):
    status: str = Field(description="'ok' or 'degraded'")
    version: str
    uptime_secs: float
    cache: dict = Field(description="Cache statistics.")


# ---------------------------------------------------------------------------
# Error
# ---------------------------------------------------------------------------

class ErrorResponse(BaseModel):
    detail: str
    code: str
