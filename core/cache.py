"""
cache.py — In-memory TTL cache for News Sentiment Mech.

Avoids redundant Claude API calls for identical queries within a time window.
Thread-safe. No external dependencies.

Usage
-----
    from core.cache import result_cache

    hit = result_cache.get("Trump tariffs", "en")
    if hit:
        return hit          # served from cache, zero token cost

    result = analyze(...)
    result_cache.set("Trump tariffs", "en", result)
"""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass
from threading import Lock
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from core.models import SentimentResult

logger = logging.getLogger(__name__)

# Default TTL: 5 minutes — long enough to avoid duplicates, short enough
# to stay fresh for fast-moving news events.
DEFAULT_TTL_SECS = 300


@dataclass
class _CacheEntry:
    result: "SentimentResult"
    expires_at: float


class TTLCache:
    """
    Thread-safe in-memory cache with per-entry TTL.

    Parameters
    ----------
    ttl_secs  : Time-to-live in seconds (default: 300 = 5 minutes).
    max_size  : Maximum number of entries before LRU eviction (default: 200).
    """

    def __init__(self, ttl_secs: float = DEFAULT_TTL_SECS, max_size: int = 200) -> None:
        self.ttl_secs = ttl_secs
        self.max_size = max_size
        self._store: dict[str, _CacheEntry] = {}
        self._access_order: list[str] = []   # for simple LRU eviction
        self._lock = Lock()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def get(self, query: str, lang: str) -> Optional["SentimentResult"]:
        """
        Return a cached SentimentResult or None if not found / expired.
        """
        key = self._make_key(query, lang)
        now = time.monotonic()

        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                logger.debug("Cache MISS for query='%s' lang=%s", query, lang)
                return None

            if now >= entry.expires_at:
                del self._store[key]
                self._access_order = [k for k in self._access_order if k != key]
                logger.debug("Cache EXPIRED for query='%s' lang=%s", query, lang)
                return None

            # Move to end (most recently used)
            self._access_order = [k for k in self._access_order if k != key]
            self._access_order.append(key)

        ttl_remaining = round(entry.expires_at - now)
        logger.info(
            "Cache HIT for query='%s' lang=%s (expires in %ds)",
            query, lang, ttl_remaining,
        )
        return entry.result

    def set(self, query: str, lang: str, result: "SentimentResult") -> None:
        """
        Store a result in the cache with TTL from now.
        Evicts the oldest entry if max_size is reached.
        """
        key = self._make_key(query, lang)
        expires_at = time.monotonic() + self.ttl_secs

        with self._lock:
            # Evict oldest if at capacity
            if len(self._store) >= self.max_size and key not in self._store:
                if self._access_order:
                    oldest = self._access_order.pop(0)
                    self._store.pop(oldest, None)
                    logger.debug("Cache evicted oldest entry (max_size=%d).", self.max_size)

            self._store[key] = _CacheEntry(result=result, expires_at=expires_at)
            if key in self._access_order:
                self._access_order.remove(key)
            self._access_order.append(key)

        logger.debug(
            "Cache SET for query='%s' lang=%s (TTL=%ds, size=%d)",
            query, lang, int(self.ttl_secs), self.size,
        )

    def invalidate(self, query: str, lang: str) -> bool:
        """Remove a specific entry. Returns True if it existed."""
        key = self._make_key(query, lang)
        with self._lock:
            existed = key in self._store
            self._store.pop(key, None)
            self._access_order = [k for k in self._access_order if k != key]
        return existed

    def clear(self) -> None:
        """Flush all entries."""
        with self._lock:
            self._store.clear()
            self._access_order.clear()
        logger.info("Cache cleared.")

    def purge_expired(self) -> int:
        """Remove all expired entries. Returns count removed."""
        now = time.monotonic()
        with self._lock:
            expired_keys = [k for k, e in self._store.items() if now >= e.expires_at]
            for k in expired_keys:
                del self._store[k]
            self._access_order = [k for k in self._access_order if k not in expired_keys]
        if expired_keys:
            logger.debug("Purged %d expired cache entries.", len(expired_keys))
        return len(expired_keys)

    # ------------------------------------------------------------------
    # Stats
    # ------------------------------------------------------------------

    @property
    def size(self) -> int:
        """Number of non-expired entries currently in cache."""
        now = time.monotonic()
        with self._lock:
            return sum(1 for e in self._store.values() if now < e.expires_at)

    def stats(self) -> dict:
        """Return cache diagnostics dict."""
        now = time.monotonic()
        with self._lock:
            total = len(self._store)
            alive = sum(1 for e in self._store.values() if now < e.expires_at)
        return {
            "total_entries": total,
            "alive_entries": alive,
            "expired_entries": total - alive,
            "max_size": self.max_size,
            "ttl_secs": self.ttl_secs,
        }

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    @staticmethod
    def _make_key(query: str, lang: str) -> str:
        """
        Deterministic cache key from (query, lang).
        Normalises case and whitespace so 'Trump tariffs' == 'trump tariffs'.
        """
        normalised = f"{query.lower().strip()}::{lang.lower()}"
        return hashlib.sha256(normalised.encode("utf-8")).hexdigest()[:32]


# ---------------------------------------------------------------------------
# Shared singleton — import and use directly
# ---------------------------------------------------------------------------

result_cache = TTLCache(ttl_secs=DEFAULT_TTL_SECS, max_size=200)
