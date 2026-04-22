"""
models.py — Dataclasses for News Sentiment Mech output.
Defines the canonical JSON structure returned by the agent.
"""

from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Optional
import json


@dataclass
class SentimentResult:
    """
    Canonical output of one sentiment analysis request.

    Fields
    ------
    query            : The original query string sent by the caller.
    sentiment        : One of "positive" | "neutral" | "negative".
    score            : Float in [-1.0, 1.0].  Negative = bearish/bad news.
    confidence       : Float in [0.0, 1.0].  Model self-reported confidence.
    bull_probability : Float in [0.0, 1.0].  Direct signal for prediction agents.
                       0.5 = uncertain, 1.0 = strongly bullish, 0.0 = strongly bearish.
                       Derived from score × confidence so uncertainty collapses to 0.5.
    sources          : List of domains scraped (e.g. ["bbc.com", "reuters.com"]).
    headlines        : Raw headline strings used in the analysis.
    summary          : Short human-readable explanation of the sentiment call.
    lang             : Language of the query / scraped content ("en" | "es").
    timestamp        : ISO-8601 UTC timestamp of when the analysis was run.
    cached           : True if this result was served from the in-memory cache.
    error            : Populated only when something went wrong; None otherwise.
    """

    query: str
    sentiment: str                        # "positive" | "neutral" | "negative"
    score: float                          # [-1.0, 1.0]
    confidence: float                     # [0.0, 1.0]
    bull_probability: float = 0.5         # [0.0, 1.0] — prediction market signal
    sources: list[str] = field(default_factory=list)
    headlines: list[str] = field(default_factory=list)
    summary: str = ""
    lang: str = "en"
    timestamp: str = field(
        default_factory=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    cached: bool = False
    error: Optional[str] = None

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    def __post_init__(self) -> None:
        valid_sentiments = {"positive", "neutral", "negative"}
        if self.sentiment not in valid_sentiments:
            raise ValueError(
                f"sentiment must be one of {valid_sentiments}, got '{self.sentiment}'"
            )
        if not (-1.0 <= self.score <= 1.0):
            raise ValueError(f"score must be in [-1.0, 1.0], got {self.score}")
        if not (0.0 <= self.confidence <= 1.0):
            raise ValueError(f"confidence must be in [0.0, 1.0], got {self.confidence}")
        if not (0.0 <= self.bull_probability <= 1.0):
            raise ValueError(
                f"bull_probability must be in [0.0, 1.0], got {self.bull_probability}"
            )

    # ------------------------------------------------------------------
    # Serialisation helpers
    # ------------------------------------------------------------------

    def to_dict(self) -> dict:
        """Return a plain dict (JSON-serialisable)."""
        return asdict(self)

    def to_json(self, indent: int = 2) -> str:
        """Return a pretty-printed JSON string."""
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    @classmethod
    def error_result(cls, query: str, error_msg: str, lang: str = "en") -> "SentimentResult":
        """
        Factory for error responses.
        Returns a neutral result with the error field populated so callers
        always receive a valid SentimentResult — never a raw exception.
        bull_probability = 0.5 on error (maximum uncertainty).
        """
        return cls(
            query=query,
            sentiment="neutral",
            score=0.0,
            confidence=0.0,
            bull_probability=0.5,
            sources=[],
            headlines=[],
            summary="Analysis failed — see 'error' field for details.",
            lang=lang,
            error=error_msg,
        )


def compute_bull_probability(score: float, confidence: float) -> float:
    """
    Map (score, confidence) → bull_probability ∈ [0.0, 1.0].

    Formula: weighted blend of the score-derived probability and 0.5 (uncertainty).

        bull_prob = base × confidence + 0.5 × (1 − confidence)

    where base = (score + 1) / 2  maps [-1, 1] → [0, 1]

    Key properties:
    - confidence = 0  → always returns 0.5  (complete uncertainty = coin flip)
    - confidence = 1  → returns (score + 1) / 2  (full conviction)
    - score = 0       → always returns 0.5  (neutral regardless of confidence)
    - score = 1, conf = 1  → 1.0  (max bullish)
    - score = -1, conf = 1 → 0.0  (max bearish)

    Examples:
    - score=-0.45, confidence=0.20  → 0.455  (slightly uncertain, lean bearish)
    - score=-0.70, confidence=0.85  → 0.202  (high confidence bearish)
    - score=+0.60, confidence=0.75  → 0.725  (confident bullish)
    """
    base = (score + 1.0) / 2.0
    prob = base * confidence + 0.5 * (1.0 - confidence)
    return round(max(0.0, min(1.0, prob)), 4)


@dataclass
class ScrapedArticle:
    """
    Lightweight container for a single scraped article / RSS item.
    Used internally between scraper.py and analyzer.py.
    """

    title: str
    source: str          # domain, e.g. "bbc.com"
    url: str
    summary: str = ""    # article body excerpt (may be empty for pure RSS items)
    lang: str = "en"
    published: str = ""  # raw date string from the feed; not normalised
    from_google: bool = False  # True = came from Google News (pre-filtered, high relevance)
