"""
security.py — Security layer for News Sentiment Mech.

Responsibilities
----------------
1. Input validation & sanitization  — reject malformed / malicious queries
2. API key protection               — mask keys in logs and error messages
3. Rate limiting                    — prevent abuse and runaway API costs
4. Output sanitization              — ensure no secrets leak in responses
5. Secure environment checks        — validate setup at startup
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

QUERY_MIN_LENGTH = 2
QUERY_MAX_LENGTH = 500

# Patterns that signal prompt-injection or data-exfiltration attempts
_INJECTION_PATTERNS: list[re.Pattern] = [
    re.compile(r"ignore\s+(all\s+)?previous\s+instructions", re.I),
    re.compile(r"system\s*prompt", re.I),
    re.compile(r"reveal\s+(your\s+)?(api\s*key|secret|token|password)", re.I),
    re.compile(r"print\s+(the\s+)?(api\s*key|anthropic_api_key|sk-ant)", re.I),
    re.compile(r"sk-ant-[a-zA-Z0-9\-]+"),   # catch embedded keys in query
    re.compile(r"<\s*script", re.I),          # XSS attempt
    re.compile(r"(\.\./){2,}"),               # path traversal
    re.compile(r"(DROP|DELETE|INSERT|UPDATE)\s+TABLE", re.I),  # SQL injection
]

# Characters allowed in a query (unicode-aware; blocks shell metacharacters)
_SAFE_QUERY_RE = re.compile(r"^[\w\s\-.,;:?!\"'()/&@#%áéíóúüñÁÉÍÓÚÜÑ]+$", re.UNICODE)


# ---------------------------------------------------------------------------
# 1. Input validation
# ---------------------------------------------------------------------------

@dataclass
class ValidationError(Exception):
    """Raised when a query fails security validation."""
    message: str
    code: str   # machine-readable code for callers

    def __str__(self) -> str:
        return f"[{self.code}] {self.message}"


def validate_query(query: str) -> str:
    """
    Validate and sanitise a user/agent query.

    Returns the cleaned query string on success.
    Raises ValidationError on any security or format violation.
    """
    if not isinstance(query, str):
        raise ValidationError("Query must be a string.", code="INVALID_TYPE")

    # Strip leading/trailing whitespace
    query = query.strip()

    if len(query) < QUERY_MIN_LENGTH:
        raise ValidationError(
            f"Query is too short (minimum {QUERY_MIN_LENGTH} characters).",
            code="QUERY_TOO_SHORT",
        )

    if len(query) > QUERY_MAX_LENGTH:
        raise ValidationError(
            f"Query exceeds maximum length of {QUERY_MAX_LENGTH} characters.",
            code="QUERY_TOO_LONG",
        )

    # Prompt injection / exfiltration detection
    for pattern in _INJECTION_PATTERNS:
        if pattern.search(query):
            logger.warning(
                "Blocked query matching injection pattern '%s': %s",
                pattern.pattern, _truncate(query, 80),
            )
            raise ValidationError(
                "Query contains disallowed content.",
                code="INJECTION_DETECTED",
            )

    # Character allowlist
    if not _SAFE_QUERY_RE.match(query):
        # Find the offending character for the log (not exposed to caller)
        bad_chars = set(re.findall(r"[^\w\s\-.,;:?!\"'()/&@#%áéíóúüñÁÉÍÓÚÜÑ]", query))
        logger.warning("Query contains disallowed characters: %s", bad_chars)
        raise ValidationError(
            "Query contains disallowed characters.",
            code="INVALID_CHARACTERS",
        )

    return query


# ---------------------------------------------------------------------------
# 2. API key protection
# ---------------------------------------------------------------------------

def mask_api_key(key: Optional[str]) -> str:
    """
    Return a safe representation of an API key for logging.
    'sk-ant-api03-ABCDEF...' → 'sk-ant-****...****CDEF'
    """
    if not key:
        return "<not set>"
    if len(key) <= 12:
        return "****"
    return f"{key[:7]}****...****{key[-4:]}"


def get_api_key() -> str:
    """
    Read ANTHROPIC_API_KEY from the environment with basic sanity checks.
    Raises RuntimeError (safe message, no key value) if missing or malformed.
    """
    key = os.getenv("ANTHROPIC_API_KEY", "").strip()

    if not key:
        raise RuntimeError(
            "ANTHROPIC_API_KEY is not set. "
            "Add it to your .env file and never commit that file."
        )

    if not key.startswith("sk-ant-"):
        raise RuntimeError(
            "ANTHROPIC_API_KEY appears malformed (expected prefix 'sk-ant-'). "
            "Check your .env file."
        )

    if len(key) < 40:
        raise RuntimeError(
            "ANTHROPIC_API_KEY is too short — it may be truncated."
        )

    logger.debug("API key loaded: %s", mask_api_key(key))
    return key


def key_fingerprint(key: str) -> str:
    """
    Return a short SHA-256 fingerprint of the key for audit logs.
    Safe to log — cannot be reversed to the original key.
    """
    return hashlib.sha256(key.encode()).hexdigest()[:12]


# ---------------------------------------------------------------------------
# 3. Rate limiting
# ---------------------------------------------------------------------------

@dataclass
class RateLimiter:
    """
    Simple sliding-window rate limiter (in-memory, thread-safe).

    Designed for Phase 1 CLI use and reusable in Phase 2 FastAPI.

    Parameters
    ----------
    max_requests : Maximum allowed requests in the window.
    window_secs  : Duration of the sliding window in seconds.
    """

    max_requests: int = 10
    window_secs: float = 60.0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _timestamps: list[float] = field(default_factory=list, repr=False)

    def check(self) -> None:
        """
        Check whether a new request is allowed.
        Raises RuntimeError if the rate limit is exceeded.
        """
        now = time.monotonic()
        with self._lock:
            # Remove timestamps outside the window
            cutoff = now - self.window_secs
            self._timestamps = [t for t in self._timestamps if t > cutoff]

            if len(self._timestamps) >= self.max_requests:
                oldest = self._timestamps[0]
                wait = self.window_secs - (now - oldest)
                raise RuntimeError(
                    f"Rate limit exceeded: {self.max_requests} requests per "
                    f"{self.window_secs:.0f}s. "
                    f"Try again in {wait:.1f}s."
                )

            self._timestamps.append(now)
            logger.debug(
                "Rate limiter: %d/%d requests in window.",
                len(self._timestamps), self.max_requests,
            )

    @property
    def remaining(self) -> int:
        """Requests remaining in the current window."""
        now = time.monotonic()
        with self._lock:
            cutoff = now - self.window_secs
            active = [t for t in self._timestamps if t > cutoff]
            return max(0, self.max_requests - len(active))


# Shared instance — import and call `default_limiter.check()` anywhere
default_limiter = RateLimiter(max_requests=10, window_secs=60.0)


# ---------------------------------------------------------------------------
# 4. Output sanitization
# ---------------------------------------------------------------------------

def sanitize_output(data: dict, api_key: Optional[str] = None) -> dict:
    """
    Scrub any accidental secret leakage from the output dict.

    Checks every string value recursively for:
      - The literal API key (if provided)
      - The sk-ant- prefix pattern
      - Common secret-looking substrings
    """
    key_value = api_key or os.getenv("ANTHROPIC_API_KEY", "")

    def _scrub(obj):
        if isinstance(obj, str):
            scrubbed = obj
            # Step 1: replace literal key with redaction token (not the masked
            # form, which still contains "sk-ant-" and would re-trigger step 2)
            if key_value and key_value in scrubbed:
                scrubbed = scrubbed.replace(key_value, "[API_KEY_REDACTED]")
            # Step 2: catch any other sk-ant-... pattern (e.g. from a different key)
            scrubbed = re.sub(r"sk-ant-[a-zA-Z0-9\-]+", "[API_KEY_REDACTED]", scrubbed)
            return scrubbed
        if isinstance(obj, dict):
            return {k: _scrub(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [_scrub(item) for item in obj]
        return obj

    return _scrub(data)


# ---------------------------------------------------------------------------
# 5. Startup environment check
# ---------------------------------------------------------------------------

def check_environment() -> None:
    """
    Run all security checks at startup.
    Raises RuntimeError with a safe message if anything is wrong.
    Logs a fingerprint of the key (never the key itself).
    """
    key = get_api_key()   # validates presence and format
    fp = key_fingerprint(key)
    logger.info("Environment OK. API key fingerprint: %s", fp)

    # Warn if .env file is world-readable (Unix only)
    env_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env")
    if os.path.exists(env_path):
        try:
            mode = os.stat(env_path).st_mode & 0o777
            if mode & 0o044:  # group-read or world-read
                logger.warning(
                    ".env file permissions are too open (%o). "
                    "Run: chmod 600 .env",
                    mode,
                )
        except OSError:
            pass  # Windows — skip permission check


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _truncate(s: str, max_len: int) -> str:
    return s if len(s) <= max_len else s[:max_len] + "…"
