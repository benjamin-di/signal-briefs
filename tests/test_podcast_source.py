"""Tests for PodcastAdapter and curated/personal podcast briefs."""

from __future__ import annotations

import json

import httpx
import pytest

from signal_briefs.config import PodcastSettings
from signal_briefs.models import (
    Archetype,
    BriefDefinition,
    DateWindow,
    SourceSpec,
    TopicQuerySpec,
    Visibility,
)
from signal_briefs.sources.base import filter_sources
from signal_briefs.sources.podcast import PodcastAdapter


@pytest.mark.asyncio
async def test_podcast_adapter_fetches_all_recent_and_dedups_by_guid() -> None:
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/episodes/recent"
        assert request.headers.get("authorization") == "Bearer test-podcast-token"
        captured.append(json.loads(request.content.decode()))
        return httpx.Response(
            200,
            json={
                "ok": True,
                "available": True,
                "count": 2,
                "episodes": [
                    {
                        "guid": "ep-1",
                        "show": "Odd Lots",
                        "title": "Freight Pricing",
                        "published_at": "2026-11-27T01:00:00+00:00",
                        "duration_seconds": 3000,
                        "url": "https://cdn.example/oddlots-1.mp3",
                        "summary": "Freight volumes rose 12% in Q4.",
                    },
                    {
                        "guid": "ep-bad",
                        "show": "Insecure Show",
                        "title": "HTTP only",
                        "published_at": "2026-11-27T01:00:00+00:00",
                        "duration_seconds": 900,
                        "url": "http://insecure.example/ep.mp3",
                        "summary": "Should be skipped.",
                    },
                ],
            },
        )

    adapter = PodcastAdapter(
        PodcastSettings(url="http://podcast-digest-mcp:8000", bearer_token="test-podcast-token"),
        transport=httpx.MockTransport(handler),
    )
    brief = BriefDefinition(
        slug="podcast-daily",
        title="Podcast Daily",
        visibility=Visibility.CURATED,
        archetype=Archetype.TOPIC,
        sources=SourceSpec(kind="podcast"),
    )
    assert brief.estimated_calls() == 1

    res = await adapter.fetch(
        brief.primary_source, DateWindow(from_date="2026-11-26", to_date="2026-11-27")
    )
    assert len(res) == 1
    assert len(res[0].items) == 1
    assert res[0].items[0].url == "https://cdn.example/oddlots-1.mp3"
    assert "Odd Lots · Freight Pricing (50m)" in (res[0].items[0].title or "")
    assert captured[0]["from_date"] == "2026-11-26"

    first = filter_sources(res, set())
    assert first.n_new == 1
    second = filter_sources(res, set(first.new_item_keys))
    assert second.n_new == 0


@pytest.mark.asyncio
async def test_podcast_adapter_supports_shows_and_topic_queries() -> None:
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode()))
        return httpx.Response(200, json={"ok": True, "available": True, "count": 0, "episodes": []})

    adapter = PodcastAdapter(
        PodcastSettings(url="http://podcast-digest-mcp:8000", bearer_token="tok"),
        transport=httpx.MockTransport(handler),
    )
    spec = SourceSpec(
        kind="podcast",
        shows=["Odd Lots", "Latent Space"],
        queries=[TopicQuerySpec(key="ai", query="agents inference")],
    )
    res = await adapter.fetch(spec, DateWindow(from_date="2026-11-26", to_date="2026-11-27"))
    assert res[0].error == "no_results"
    assert captured[0]["shows"] == ["Odd Lots", "Latent Space"]
    assert captured[0]["query"] == "agents inference"


@pytest.mark.asyncio
async def test_filter_sources_strips_seen_items_from_summary() -> None:
    """Dropped/seen episodes must be removed from summary so synthesis never cites disallowed URLs."""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ok": True,
                "available": True,
                "count": 2,
                "episodes": [
                    {
                        "guid": "ep-old",
                        "show": "Old Show",
                        "title": "Already Seen Episode",
                        "published_at": "2026-11-26T01:00:00+00:00",
                        "duration_seconds": 1800,
                        "url": "https://cdn.example/old.mp3",
                        "summary": "Old narrative that was already emailed.",
                    },
                    {
                        "guid": "ep-new",
                        "show": "New Show",
                        "title": "Fresh Episode",
                        "published_at": "2026-11-27T01:00:00+00:00",
                        "duration_seconds": 2400,
                        "url": "https://cdn.example/new.mp3",
                        "summary": "Fresh data points from today.",
                    },
                ],
            },
        )

    adapter = PodcastAdapter(
        PodcastSettings(url="http://podcast-digest-mcp:8000", bearer_token="tok"),
        transport=httpx.MockTransport(handler),
    )
    res = await adapter.fetch(
        SourceSpec(kind="podcast"), DateWindow(from_date="2026-11-20", to_date="2026-11-27")
    )
    old_key = res[0].items[0].item_key
    filtered = filter_sources(res, {old_key})
    assert filtered.n_new == 1
    assert filtered.n_dropped == 1
    assert filtered.allowed_urls == {"https://cdn.example/new.mp3"}
    # The summary passed to the LLM must contain ONLY the kept episode, never the dropped one.
    assert "Fresh Episode" in filtered.results[0].summary
    assert "Already Seen Episode" not in filtered.results[0].summary
    assert "https://cdn.example/old.mp3" not in filtered.results[0].summary
