"""
analyze.py — CLI entrypoint for News Sentiment Mech (Phase 1).

Usage
-----
    python analyze.py "Brazil elections"
    python analyze.py "elecciones Brasil" --lang es
    python analyze.py "crypto market crash" --max-articles 30 --pretty
    python analyze.py "Fed interest rates" --output result.json
    python analyze.py "Trump tariffs" --no-cache      # bypass cache

Options
-------
    query           Required. The topic to analyse.
    --lang          "en" (default) or "es".
    --max-articles  Maximum headlines to scrape (default: 20).
    --pretty        Pretty-print JSON output (default: True).
    --output FILE   Save JSON result to FILE instead of stdout.
    --no-cache      Skip cache lookup and force a fresh analysis.
    --cache-stats   Print cache statistics and exit.
    --log-level     DEBUG | INFO | WARNING | ERROR (default: WARNING).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from dotenv import load_dotenv

from core.analyzer import analyze
from core.cache import result_cache
from core.scraper import fetch_articles
from core.security import (
    ValidationError,
    check_environment,
    default_limiter,
    validate_query,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _setup_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.WARNING)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
        datefmt="%H:%M:%S",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="analyze",
        description="News Sentiment Mech — Phase 1 CLI",
    )
    parser.add_argument("query", nargs="?", help="Topic to analyse (wrap in quotes)")
    parser.add_argument(
        "--lang", choices=["en", "es"], default="en",
        help="Language of feeds to scrape (default: en)",
    )
    parser.add_argument(
        "--max-articles", type=int, default=20, dest="max_articles",
        help="Maximum headlines to fetch (default: 20)",
    )
    parser.add_argument(
        "--pretty", action=argparse.BooleanOptionalAction, default=True,
        help="Pretty-print JSON output (default: --pretty)",
    )
    parser.add_argument(
        "--output", metavar="FILE", default=None,
        help="Save result to FILE (JSON). If omitted, prints to stdout.",
    )
    parser.add_argument(
        "--no-cache", action="store_true", dest="no_cache",
        help="Bypass cache and force a fresh analysis.",
    )
    parser.add_argument(
        "--cache-stats", action="store_true", dest="cache_stats",
        help="Print cache statistics and exit.",
    )
    parser.add_argument(
        "--log-level", default="WARNING", metavar="LEVEL",
        help="Logging verbosity: DEBUG | INFO | WARNING | ERROR (default: WARNING)",
    )
    return parser


def _abort(message: str, code: int = 1) -> int:
    print(f"✗  {message}", file=sys.stderr)
    return code


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    load_dotenv()

    parser = _build_parser()
    args = parser.parse_args()

    _setup_logging(args.log_level)
    logger = logging.getLogger("analyze")

    # ── Cache stats shortcut ──────────────────────────────────────────────────
    if args.cache_stats:
        stats = result_cache.stats()
        print(json.dumps(stats, indent=2))
        return 0

    if not args.query:
        parser.print_help()
        return 1

    # ── Security gate 1: environment check ───────────────────────────────────
    try:
        check_environment()
    except RuntimeError as exc:
        return _abort(str(exc))

    # ── Security gate 2: validate & sanitize query ────────────────────────────
    try:
        clean_query = validate_query(args.query)
    except ValidationError as exc:
        return _abort(f"Invalid query — {exc}")

    # ── Security gate 3: rate limit ───────────────────────────────────────────
    try:
        default_limiter.check()
    except RuntimeError as exc:
        return _abort(str(exc))

    logger.info("Security checks passed. query='%s' lang=%s", clean_query, args.lang)

    # ── Cache lookup ──────────────────────────────────────────────────────────
    if not args.no_cache:
        cached = result_cache.get(clean_query, args.lang)
        if cached:
            print("⚡ Served from cache (no API call made).", file=sys.stderr)
            cached.cached = True
            result = cached
            _output(result, args)
            return 1 if result.error else 0

    # ── Step 1: Scrape ────────────────────────────────────────────────────────
    print(f"[1/2] Scraping news feeds in parallel (lang={args.lang}) …", file=sys.stderr)
    articles = fetch_articles(
        query=clean_query,
        lang=args.lang,
        max_articles=args.max_articles,
    )

    google_count  = sum(1 for a in articles if a.from_google)
    static_count  = len(articles) - google_count

    print(
        f"      Found {len(articles)} article(s) "
        f"[{google_count} Google News + {static_count} static feeds].",
        file=sys.stderr,
    )

    if not articles:
        print("⚠  No relevant articles found. Try a different query or --lang.", file=sys.stderr)

    # ── Step 2: Analyse ───────────────────────────────────────────────────────
    print("[2/2] Running sentiment analysis with Claude …", file=sys.stderr)
    result = analyze(query=clean_query, articles=articles, lang=args.lang)

    # ── Cache store ───────────────────────────────────────────────────────────
    if not result.error and not args.no_cache:
        result_cache.set(clean_query, args.lang, result)

    # ── Output ────────────────────────────────────────────────────────────────
    _output(result, args)
    return 1 if result.error else 0


def _output(result, args) -> None:
    indent = 2 if args.pretty else None
    output_json = json.dumps(result.to_dict(), ensure_ascii=False, indent=indent)

    if args.output:
        out_path = Path(args.output)
        try:
            out_path.resolve().relative_to(Path.cwd())
        except ValueError:
            print("✗  Output path must be within the current directory.", file=sys.stderr)
            return
        out_path.write_text(output_json, encoding="utf-8")
        print(f"✓  Result saved to {out_path}", file=sys.stderr)
    else:
        print(output_json)


if __name__ == "__main__":
    sys.exit(main())
