"""
tests/test_models.py — Unit tests for core/models.py.

Run with: pytest tests/
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core.models import SentimentResult, ScrapedArticle


class TestSentimentResult:
    def test_valid_positive(self):
        r = SentimentResult(
            query="test", sentiment="positive", score=0.8, confidence=0.9
        )
        assert r.sentiment == "positive"
        assert r.score == 0.8

    def test_valid_negative(self):
        r = SentimentResult(
            query="test", sentiment="negative", score=-0.5, confidence=0.7
        )
        assert r.score == -0.5

    def test_invalid_sentiment_raises(self):
        with pytest.raises(ValueError, match="sentiment must be one of"):
            SentimentResult(query="test", sentiment="bad", score=0.0, confidence=0.5)

    def test_score_out_of_range_raises(self):
        with pytest.raises(ValueError, match="score must be in"):
            SentimentResult(query="test", sentiment="neutral", score=1.5, confidence=0.5)

    def test_confidence_out_of_range_raises(self):
        with pytest.raises(ValueError, match="confidence must be in"):
            SentimentResult(query="test", sentiment="neutral", score=0.0, confidence=1.1)

    def test_to_dict_is_serialisable(self):
        r = SentimentResult(
            query="q", sentiment="neutral", score=0.0, confidence=0.5,
            sources=["bbc.com"], headlines=["Headline one"]
        )
        d = r.to_dict()
        assert isinstance(d, dict)
        json.dumps(d)  # must not raise

    def test_to_json_is_valid(self):
        r = SentimentResult(query="q", sentiment="positive", score=0.3, confidence=0.6)
        parsed = json.loads(r.to_json())
        assert parsed["query"] == "q"

    def test_error_result_factory(self):
        r = SentimentResult.error_result(query="q", error_msg="network error")
        assert r.error == "network error"
        assert r.sentiment == "neutral"
        assert r.score == 0.0


class TestScrapedArticle:
    def test_basic(self):
        a = ScrapedArticle(title="Headline", source="bbc.com", url="https://bbc.com/1")
        assert a.lang == "en"
        assert a.summary == ""
