"""Blog/RSS connector. Parses RSS 2.0 and Atom via feedparser; extracts article plaintext via trafilatura."""
from __future__ import annotations

import logging
from io import BytesIO
from typing import Any

import feedparser
import httpx
import trafilatura

from forven.research_sources._http import RateLimitExceeded, SourceHttpClient, UnsafeUrlError

log = logging.getLogger(__name__)

_SUMMARY_MAX = 500


def _client(*, rate_per_min: int = 30) -> SourceHttpClient:
    return SourceHttpClient(default_rate_per_min=rate_per_min)


def _error_code_for_status(status: int) -> str:
    if status == 429:
        return "rate_limited"
    return f"http_{status // 100}xx"


def _matches_query(text: str, query: str) -> bool:
    terms = [t.strip().lower() for t in query.split() if t.strip()]
    if not terms:
        return True
    blob = text.lower()
    return any(t in blob for t in terms)


def _feed_entries(client: SourceHttpClient, url: str) -> tuple[list[Any], str | None]:
    try:
        resp = client.get(url)
    except RateLimitExceeded:
        return [], "rate_limited"
    except (httpx.HTTPError, httpx.InvalidURL, UnsafeUrlError, OSError):
        # The shared client owns access checks, retries and per-host budgets.
        return [], "unavailable"
    if not 200 <= resp.status_code < 300:
        return [], _error_code_for_status(resp.status_code)

    # Give the parser only the bytes already fetched by the shared client.
    try:
        parsed = feedparser.parse(BytesIO(resp.content))
    except (ValueError, LookupError, OverflowError):
        return [], "parse"
    # Feedparser can recover real entries from imperfect XML. An HTML error
    # page or unparseable document is different from a valid empty feed.
    if not parsed.entries and (not parsed.get("version") or parsed.get("bozo")):
        return [], "parse"
    return parsed.entries, None


def search_blog_articles(
    query: str,
    *,
    feeds: list[str],
    limit: int = 10,
    client: SourceHttpClient | None = None,
) -> dict[str, Any]:
    if not query.strip():
        return {"ok": False, "error_code": "invalid_input", "error": "empty query"}
    if not feeds:
        return {"ok": False, "error_code": "invalid_input", "error": "no feeds configured"}
    client = client or _client()
    hits: list[dict[str, Any]] = []
    failures: list[str] = []
    for index, feed_url in enumerate(feeds, start=1):
        entries, error = _feed_entries(client, feed_url)
        if error:
            failures.append(error)
            log.warning("blog feed %d unavailable (%s)", index, error)
            continue
        for entry in entries:
            title = getattr(entry, "title", "") or ""
            summary = getattr(entry, "summary", "") or ""
            if not _matches_query(f"{title}\n{summary}", query):
                continue
            hits.append({
                "url": getattr(entry, "link", "") or "",
                "title": title,
                "feed": feed_url,
                "published": getattr(entry, "published", None),
                "summary": summary[:_SUMMARY_MAX],
            })
            if len(hits) >= limit:
                break
        if len(hits) >= limit:
            break
    if len(failures) == len(feeds):
        code = failures[0] if len(set(failures)) == 1 else "unavailable"
        return {"ok": False, "error_code": code, "error": f"No blog feed could be read ({code})."}
    return {
        "ok": True,
        "source": "blog",
        "query": query,
        "count": len(hits),
        "results": hits[:limit],
    }


def inspect_blog_article(url: str, *, client: SourceHttpClient | None = None) -> dict[str, Any]:
    if not url.strip():
        return {"ok": False, "error_code": "invalid_input", "error": "empty url"}
    client = client or _client()
    try:
        resp = client.get(url)
    except RateLimitExceeded as exc:
        return {"ok": False, "error_code": "rate_limited", "error": str(exc)}
    if resp.status_code >= 400:
        return {
            "ok": False,
            "error_code": _error_code_for_status(resp.status_code),
            "error": f"http {resp.status_code}",
        }
    html = resp.text
    extracted = trafilatura.extract(html, include_comments=False, favor_precision=True) or ""
    title = ""
    try:
        meta = trafilatura.extract_metadata(html)
        if meta is not None:
            title = getattr(meta, "title", "") or ""
    except Exception:
        title = ""
    return {
        "ok": True,
        "source": "blog",
        "url": url,
        "title": title,
        "content": extracted,
    }
