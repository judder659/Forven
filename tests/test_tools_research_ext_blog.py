from __future__ import annotations

from unittest.mock import patch

import httpx
import pytest

from forven.agents.tools_research import (
    _UNTRUSTED_PREFIX,
    _tool_discover_blog_articles,
    _tool_inspect_blog_article,
)
from forven.research_sources import blog

from tests.research_ext_utils import parse_tool_result as json_loads


def _all_pass_contract():
    return {
        "lane": "benchmarking",
        "external_sources_allowed": True,
        "allowed_external_source_types": ["blog"],
    }


def _with_registry(monkeypatch, cfg):
    monkeypatch.setattr("forven.agents.tools_research._current_research_contract", _all_pass_contract)
    monkeypatch.setattr("forven.agents.tools_research._resolve_source_registry", lambda t: cfg)


def test_discover_blocked_when_blog_not_allowed(monkeypatch):
    monkeypatch.setattr(
        "forven.agents.tools_research._current_research_contract",
        lambda: {"lane": "benchmarking", "external_sources_allowed": True, "allowed_external_source_types": ["youtube"]},
    )
    res = json_loads(_tool_discover_blog_articles({"query": "x"}))
    assert res["ok"] is False
    assert "blog" in res["error"]


def test_discover_blocked_when_registry_disabled(monkeypatch):
    _with_registry(monkeypatch, None)
    res = json_loads(_tool_discover_blog_articles({"query": "x"}))
    assert res["ok"] is False
    assert "disabled" in res["error"]


def test_discover_blocked_when_no_feeds(monkeypatch):
    _with_registry(monkeypatch, {"feeds": [], "rate_limit_per_min": 30})
    res = json_loads(_tool_discover_blog_articles({"query": "x"}))
    assert res["ok"] is False
    assert "no feeds" in res["error"]


def test_discover_happy_path(monkeypatch):
    _with_registry(monkeypatch, {"feeds": ["https://x/feed"], "rate_limit_per_min": 30})
    with patch("forven.research_sources.blog.search_blog_articles") as m:
        m.return_value = {"ok": True, "source": "blog", "query": "x", "count": 1, "results": [{"title": "a"}]}
        res = json_loads(_tool_discover_blog_articles({"query": "x", "limit": 5}))
    assert res["ok"] is True
    assert m.call_args.kwargs["feeds"] == ["https://x/feed"]
    assert m.call_args.kwargs["limit"] == 5


def test_discover_keeps_matches_on_both_sides_of_failed_feed(monkeypatch: pytest.MonkeyPatch) -> None:
    feeds = ["https://first.example/rss", "https://slow.example/rss", "https://last.example/rss"]
    _with_registry(monkeypatch, {"feeds": feeds, "rate_limit_per_min": 2})
    visited = []

    def respond(request: httpx.Request) -> httpx.Response:
        visited.append(str(request.url))
        if request.url.host == "slow.example":
            raise httpx.ReadTimeout("feed timeout", request=request)
        item = f"<item><title>Mean reversion</title><link>{request.url}/article</link></item>"
        return httpx.Response(200, text=f'<rss version="2.0"><channel>{item}</channel></rss>')

    with blog._client(rate_per_min=2) as client, patch.object(blog, "_client", return_value=client) as factory:
        client._transport = httpx.MockTransport(respond)
        raw = _tool_discover_blog_articles({"query": "mean"})
    factory.assert_called_once_with(rate_per_min=2)
    assert raw.startswith(_UNTRUSTED_PREFIX)
    result = json_loads(raw)
    assert visited == feeds
    assert result["ok"] is True and result["count"] == 2
    assert [hit["feed"] for hit in result["results"]] == [feeds[0], feeds[2]]


def test_discover_all_network_failures_are_not_empty_success(monkeypatch: pytest.MonkeyPatch) -> None:
    feeds = ["https://first.example/rss", "https://last.example/rss"]
    _with_registry(monkeypatch, {"feeds": feeds})
    with patch.object(blog, "_client") as factory:
        factory.return_value.get.side_effect = [httpx.ConnectError("offline"), httpx.ReadTimeout("timeout")]
        result = json_loads(_tool_discover_blog_articles({"query": "mean"}))
    assert factory.return_value.get.call_count == 2
    assert result["ok"] is False and result["error_code"] and result["error"]


def test_discover_feeds_override_registry(monkeypatch):
    _with_registry(monkeypatch, {"feeds": ["https://a/feed"], "rate_limit_per_min": 30})
    with patch("forven.research_sources.blog.search_blog_articles") as m:
        m.return_value = {"ok": True, "source": "blog", "query": "x", "count": 0, "results": []}
        json_loads(_tool_discover_blog_articles({"query": "x", "feeds": ["https://b/feed"]}))
    assert m.call_args.kwargs["feeds"] == ["https://b/feed"]


def test_discover_registry_error(monkeypatch):
    from forven.research_sources._registry import RegistryError
    monkeypatch.setattr("forven.agents.tools_research._current_research_contract", _all_pass_contract)
    def _raise(_t): raise RegistryError("feeds must be list[str]")
    monkeypatch.setattr("forven.agents.tools_research._resolve_source_registry", _raise)
    res = json_loads(_tool_discover_blog_articles({"query": "x"}))
    assert res["ok"] is False
    assert "blog registry error" in res["error"]


def test_inspect_happy_path(monkeypatch):
    _with_registry(monkeypatch, {"feeds": ["https://x/feed"], "rate_limit_per_min": 30})
    with patch("forven.research_sources.blog.inspect_blog_article") as m:
        m.return_value = {"ok": True, "source": "blog", "url": "u", "title": "T", "content": "body"}
        res = json_loads(_tool_inspect_blog_article({"url": "https://example.com/a"}))
    assert res["ok"] is True
    assert res["content"] == "body"


def test_inspect_blocked_when_not_benchmarking(monkeypatch):
    monkeypatch.setattr(
        "forven.agents.tools_research._current_research_contract",
        lambda: {"lane": "exploration", "external_sources_allowed": True, "allowed_external_source_types": ["blog"]},
    )
    res = json_loads(_tool_inspect_blog_article({"url": "https://x"}))
    assert res["ok"] is False


def test_inspect_blocked_when_registry_disabled(monkeypatch):
    _with_registry(monkeypatch, None)
    res = json_loads(_tool_inspect_blog_article({"url": "https://x"}))
    assert res["ok"] is False
    assert "disabled" in res["error"]
