"""Tests for pluggable SourceAdapters (x_handles, x_topics, xai_web) and dedup filtering."""

from __future__ import annotations

import json

import httpx
import pytest
from hypothesis import given, strategies as st

from signal_briefs.config import XAISettings
from signal_briefs.models import DateWindow, SourceItem, SourceResult, SourceSpec, TopicQuerySpec
from signal_briefs.sources import XAIWebAdapter, XHandlesAdapter, XTopicsAdapter, filter_sources


def _xai_response(text: str, urls: list[str]) -> dict:
    return {
        "output": [
            {
                "type": "message",
                "content": [
                    {
                        "type": "output_text",
                        "text": text,
                        "annotations": [
                            {"type": "url_citation", "url": u, "title": str(i)}
                            for i, u in enumerate(urls, start=1)
                        ],
                    }
                ],
            }
        ]
    }


@pytest.mark.asyncio
async def test_x_handles_adapter_retries_and_restricts_handles() -> None:
    calls: list[dict] = []
    attempts = {"alpha": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body)
        handle = body["tools"][0]["allowed_x_handles"][0]
        if handle == "alpha":
            attempts["alpha"] += 1
            if attempts["alpha"] == 1:
                return httpx.Response(503, json={"error": "transient"})
            return httpx.Response(
                200,
                json=_xai_response(
                    "Alpha posted new benchmark numbers.",
                    ["https://x.com/alpha/status/111111"],
                ),
            )
        return httpx.Response(200, json=_xai_response("No posts found.", []))

    adapter = XHandlesAdapter(
        XAISettings(api_key="test-key"),
        transport=httpx.MockTransport(handler),
        retry_delay=0.0,
    )
    spec = SourceSpec(kind="x_handles", handles=["alpha", "quiet_user"])
    results = await adapter.fetch(spec, DateWindow(from_date="2026-11-26", to_date="2026-11-27"))

    assert [r.key for r in results] == ["alpha", "quiet_user"]
    assert results[0].error is None
    assert results[0].items[0].item_key == "x:111111"
    assert results[1].error == "no_results"
    assert all(c["tools"][0]["type"] == "x_search" for c in calls)


@pytest.mark.asyncio
async def test_x_topics_adapter_always_excludes_grok() -> None:
    seen_tools: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_tools.append(body["tools"][0])
        return httpx.Response(
            200,
            json=_xai_response(
                "Pricing update observed.",
                ["https://x.com/vendor/status/222222"],
            ),
        )

    adapter = XTopicsAdapter(
        XAISettings(api_key="test-key"),
        transport=httpx.MockTransport(handler),
        retry_delay=0.0,
    )
    spec = SourceSpec(
        kind="x_topics",
        excluded_handles=["spam_bot"],
        queries=[
            TopicQuerySpec(key="prices", query="GPU rental prices $/hr"),
            TopicQuerySpec(key="easing", query="GPU scarcity easing", is_counter_evidence=True),
        ],
    )
    results = await adapter.fetch(spec, DateWindow(from_date="2026-11-26", to_date="2026-11-27"))
    assert len(results) == 2
    for tool in seen_tools:
        assert "grok" in [h.lower() for h in tool["excluded_x_handles"]]
        assert "spam_bot" in tool["excluded_x_handles"]


@pytest.mark.asyncio
async def test_xai_web_adapter_uses_web_search_and_url_keys() -> None:
    seen_tools: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_tools.append(body["tools"][0])
        return httpx.Response(
            200,
            json=_xai_response(
                "New chip foundry report.",
                ["https://example.org/reports/foundry-q4"],
            ),
        )

    adapter = XAIWebAdapter(
        XAISettings(api_key="test-key"),
        transport=httpx.MockTransport(handler),
        retry_delay=0.0,
    )
    spec = SourceSpec(
        kind="xai_web",
        queries=[TopicQuerySpec(key="foundry", query="Semiconductor foundry capex reports")],
    )
    results = await adapter.fetch(spec, DateWindow(from_date="2026-11-26", to_date="2026-11-27"))
    assert seen_tools[0]["type"] == "web_search"
    assert results[0].items[0].item_key.startswith("xai_web:")


def test_filter_sources_deduplicates_seen_and_overlapping_queries() -> None:
    r1 = SourceResult(
        key="procurement",
        summary="s1",
        items=[
            SourceItem(url="https://x.com/a/status/100"),
            SourceItem(url="https://x.com/b/status/200"),
        ],
    )
    r2 = SourceResult(
        key="easing",
        summary="s2",
        items=[
            SourceItem(url="https://x.com/b/status/200"),  # duplicate of r1
            SourceItem(url="https://x.com/c/status/300"),
        ],
    )
    r3 = SourceResult(key="failed_q", error="HTTPError: 500")

    filtered = filter_sources([r1, r2, r3], seen_keys={"x:100"})
    assert filtered.n_new == 2
    assert filtered.n_dropped == 2  # x:100 (seen) + x:200 (within-run dup)
    assert filtered.new_item_keys == ["x:200", "x:300"]
    assert filtered.results[0].item_keys == ["x:200"]
    assert filtered.results[1].item_keys == ["x:300"]
    assert filtered.failed_keys == ["failed_q"]
    assert filtered.allowed_urls == {
        "https://x.com/b/status/200",
        "https://x.com/c/status/300",
    }


@given(
    ids=st.lists(st.integers(min_value=1, max_value=50), max_size=25),
    seen=st.sets(st.integers(min_value=1, max_value=50), max_size=20),
)
def test_filter_sources_dedup_property(ids: list[int], seen: set[int]) -> None:
    res = SourceResult(
        key="q1",
        summary="ok",
        items=[SourceItem(url=f"https://x.com/u/status/{i}") for i in ids],
    )
    seen_keys = {f"x:{i}" for i in seen}
    filtered = filter_sources([res], seen_keys)
    expected_new = {f"x:{i}" for i in ids} - seen_keys
    assert set(filtered.new_item_keys) == expected_new
    assert filtered.n_new == len(expected_new)
    assert filtered.n_new + filtered.n_dropped == len(ids)
