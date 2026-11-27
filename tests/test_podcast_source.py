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
    assert brief.sources.estimated_calls() == 1

    res = await adapter.fetch(
        brief.sources, DateWindow(from_date="2026-11-26", to_date="2026-11-27")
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
