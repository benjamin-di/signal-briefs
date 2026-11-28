"""Tests for the multi-user Signal Briefs MCP server and HTTP /mcp auth boundary."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from starlette.testclient import TestClient

from signal_briefs.config import ServeSettings, Settings
from signal_briefs.mcp_server import create_mcp, person_context
from signal_briefs.models import (
    Archetype,
    BriefDefinition,
    SourceSpec,
    TopicQuerySpec,
    Visibility,
)
from signal_briefs.store import Store
from signal_briefs.web import create_app

EXPECTED_TOOLS = {
    "briefs_list",
    "briefs_get",
    "briefs_recent_reports",
    "briefs_read_report",
    "briefs_search_reports",
    "briefs_gauge_history",
    "briefs_subscribe",
    "briefs_create",
    "briefs_update",
    "briefs_delete",
    "briefs_preview",
    "briefs_trigger",
    "briefs_resend",
    "briefs_settings",
}


def _seed_store(tmp_path: Path) -> tuple[Settings, Store, BriefDefinition]:
    settings = Settings(
        data_dir=tmp_path / "data",
        serve=ServeSettings(
            public_url="https://briefs.example.com",
            allowed_hosts=("testserver", "briefs.example.com"),
            mcp_bearer_token="a" * 40,
        ),
    )
    store = Store(settings.db_path)
    store.upsert_person("alice", email="alice@example.com")
    store.upsert_person("bob", email="bob@example.com")
    curated = store.sync_curated_briefs(
        [
            BriefDefinition(
                slug="compute-watch",
                title="Compute Watch",
                visibility=Visibility.CURATED,
                archetype=Archetype.GAUGE,
                sources=SourceSpec(
                    kind="x_topics",
                    queries=[TopicQuerySpec(key="prices", query="GPU prices")],
                ),
            )
        ]
    )[0]
    run_id = store.claim_scheduled_run(curated.id, "2026-11-27:slot_b")
    assert run_id is not None
    store.finish_run(
        run_id,
        state="completed",
        subject="Compute Watch — TIGHT ↑ · 2026-11-27 · B200",
        brief_json=json.dumps(
            {
                "gauge": {
                    "state": "tight",
                    "direction": "tightening",
                    "one_line": "Zero B200 spot.",
                },
                "top_signal": [],
                "metric_bullets": [],
                "evidence_for": [],
                "evidence_against": [],
                "jargon": [],
                "tickers": ["$NVDA"],
                "subject_themes": ["B200"],
                "failed_sources": [],
                "n_new": 4,
            }
        ),
        rendered_md="# Compute Watch\n\nB200 rental spot remains tight at $5.60/hr.",
        gauge_state="tight",
        gauge_direction="tightening",
        n_new=4,
    )
    return settings, store, curated


@pytest.mark.asyncio
async def test_mcp_tool_surface_reports_and_crud(tmp_path: Path) -> None:
    settings, store, _curated = _seed_store(tmp_path)
    mcp = create_mcp(settings, store)

    tok = person_context.set("alice")
    try:
        async with Client(mcp) as client:
            tools = await client.list_tools()
            assert {t.name for t in tools} == EXPECTED_TOOLS
            # Verify lean schema strips Pydantic "title" noise.
            for t in tools:
                assert "title" not in (t.input_schema or {})

            # Read/search curated reports & gauge history.
            listed = json.loads((await client.call_tool("briefs_list", {})).content[0].text)
            assert listed["count"] == 1
            assert listed["briefs"][0]["slug"] == "compute-watch"

            hits = json.loads(
                (await client.call_tool("briefs_search_reports", {"query": "B200"})).content[0].text
            )
            assert hits["count"] == 1
            run_id = hits["hits"][0]["run_id"]

            report = json.loads(
                (await client.call_tool("briefs_read_report", {"run_id": run_id})).content[0].text
            )
            assert report["gauge_state"] == "tight"
            assert "$5.60/hr" in report["markdown"]

            gauge = json.loads(
                (await client.call_tool("briefs_gauge_history", {"slug": "compute-watch"}))
                .content[0]
                .text
            )
            assert gauge["count"] == 1
            assert gauge["points"][0]["one_line"] == "Zero B200 spot."

            # Subscribe & create/update/preview/delete personal brief.
            sub = json.loads(
                (
                    await client.call_tool(
                        "briefs_subscribe",
                        {"slug": "compute-watch", "enabled": True, "pause_until": ""},
                    )
                )
                .content[0]
                .text
            )
            assert sub["ok"] is True

            created = json.loads(
                (
                    await client.call_tool(
                        "briefs_create",
                        {
                            "title": "Alice AI Feeds",
                            "archetype": "people_themes",
                            "source_kind": "x_handles",
                            "handles": ["alpha", "beta"],
                            "timezone_name": "Europe/Berlin",
                            "fire_hours": [8, 20],
                            "day_pattern": "market_week",
                        },
                    )
                )
                .content[0]
                .text
            )
            alice_slug = created["brief"]["slug"]

            updated = json.loads(
                (
                    await client.call_tool(
                        "briefs_update",
                        {"slug": alice_slug, "handles": ["alpha", "beta", "gamma"]},
                    )
                )
                .content[0]
                .text
            )
            assert updated["brief"]["sources"][0]["handles"] == ["alpha", "beta", "gamma"]

            prev = json.loads(
                (await client.call_tool("briefs_preview", {"slug": alice_slug})).content[0].text
            )
            assert prev["state"] == "queued"

            # Deletion requires confirm=True.
            with pytest.raises(ToolError, match="confirm=True"):
                await client.call_tool("briefs_delete", {"slug": alice_slug})
    finally:
        person_context.reset(tok)

    # Bob cannot read, update, preview, or delete Alice's personal brief.
    tok_bob = person_context.set("bob")
    try:
        async with Client(mcp) as client:
            with pytest.raises(ToolError, match="cannot access"):
                await client.call_tool("briefs_get", {"slug": alice_slug})
            with pytest.raises(ToolError, match="cannot access"):
                await client.call_tool("briefs_update", {"slug": alice_slug, "title": "Hacked"})
            with pytest.raises(ToolError, match="cannot access"):
                await client.call_tool("briefs_delete", {"slug": alice_slug, "confirm": True})
    finally:
        person_context.reset(tok_bob)

    # Alice can delete with confirm=True.
    tok_a2 = person_context.set("alice")
    try:
        async with Client(mcp) as client:
            deleted = json.loads(
                (await client.call_tool("briefs_delete", {"slug": alice_slug, "confirm": True}))
                .content[0]
                .text
            )
            assert deleted["deleted_slug"] == alice_slug
    finally:
        person_context.reset(tok_a2)


def test_http_mcp_auth_boundary(tmp_path: Path) -> None:
    settings, store, _curated = _seed_store(tmp_path)
    app = create_app(settings, store)
    valid_headers = {
        "Authorization": f"Bearer {'a' * 40}",
        "X-Fleet-Subject": "alice",
        "Accept": "application/json, text/event-stream",
    }
    with TestClient(app, follow_redirects=False) as client:
        # Missing bearer -> 401 (no 307 redirect on exact /mcp)
        assert client.post("/mcp", json={}).status_code == 401
        assert client.post("/mcp/", json={}).status_code == 401
        # Wrong bearer -> 401
        assert (
            client.post(
                "/mcp",
                headers={"Authorization": "Bearer wrong", "X-Fleet-Subject": "alice"},
                json={},
            ).status_code
            == 401
        )
        # Valid bearer but missing X-Fleet-Subject -> 400
        assert (
            client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {'a' * 40}"},
                json={},
            ).status_code
            == 400
        )
        # Untrusted Host -> 400
        assert (
            client.post(
                "/mcp",
                headers={**valid_headers, "Host": "evil.example"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            ).status_code
            == 400
        )
        # Exact POST /mcp (and /mcp/) returns 200 JSON-RPC with all 11 tools, zero 307 redirects.
        for path in ("/mcp", "/mcp/"):
            resp = client.post(
                path,
                headers=valid_headers,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert resp.status_code == 200
            tools = resp.json()["result"]["tools"]
            assert {t["name"] for t in tools} == EXPECTED_TOOLS


@pytest.mark.asyncio
async def test_mcp_multisource_and_empty_email_warning(tmp_path: Path) -> None:
    settings, store, _curated = _seed_store(tmp_path)
    mcp = create_mcp(settings, store)

    # Charlie has never logged in via browser -> email is empty -> warning on subscribe.
    tok = person_context.set("charlie-no-email")
    try:
        async with Client(mcp) as client:
            sub = json.loads(
                (
                    await client.call_tool(
                        "briefs_subscribe",
                        {"slug": "compute-watch", "enabled": True},
                    )
                )
                .content[0]
                .text
            )
            assert sub["ok"] is True
            assert "warning" in sub and "No email" in sub["warning"]

            created = json.loads(
                (
                    await client.call_tool(
                        "briefs_create",
                        {
                            "title": "AI Investing Blend",
                            "archetype": "topic",
                            "sources": [
                                {"kind": "x_handles", "handles": ["alpha"]},
                                {"kind": "podcast", "shows": ["Acquired"]},
                            ],
                            "timezone_name": "Asia/Hong_Kong",
                            "fire_hours": [8],
                        },
                    )
                )
                .content[0]
                .text
            )
            slug = created["brief"]["slug"]
            assert len(created["brief"]["sources"]) == 2

            updated = json.loads(
                (
                    await client.call_tool(
                        "briefs_update",
                        {
                            "slug": slug,
                            "fire_hours": [9, 21],
                            "day_pattern": "weekdays",
                        },
                    )
                )
                .content[0]
                .text
            )
            assert [s["hour"] for s in updated["brief"]["schedule"]["slots"]] == [9, 21]
            assert updated["brief"]["schedule"]["day_pattern"] == "weekdays"
            assert len(updated["brief"]["sources"]) == 2

            # Empty or >5 sources in briefs_update must be rejected by BriefDefinition validation.
            with pytest.raises(ToolError):
                await client.call_tool("briefs_update", {"slug": slug, "sources": []})
            with pytest.raises(ToolError):
                await client.call_tool(
                    "briefs_update",
                    {"slug": slug, "sources": [{"kind": "podcast"}] * 6},
                )

            # briefs_settings: read Pocket ID timezone, update global pause, reject bad dates & timezone_name.
            s0 = json.loads((await client.call_tool("briefs_settings", {})).content[0].text)
            assert s0["timezone"] == "UTC"
            assert s0["daily_source_call_budget"] == settings.quotas.daily_source_call_budget

            s1 = json.loads(
                (
                    await client.call_tool(
                        "briefs_settings",
                        {
                            "global_pause_until": "2026-12-31",
                            "include_deliveries": True,
                        },
                    )
                )
                .content[0]
                .text
            )
            assert s1["timezone"] == "UTC"
            assert s1["global_pause_until"] == "2026-12-31"
            assert s1["recent_deliveries"] == []

            with pytest.raises(ToolError, match="YYYY-MM-DD"):
                await client.call_tool("briefs_settings", {"global_pause_until": "not-a-date"})

            with pytest.raises(ToolError, match="global_pause_until"):
                await client.call_tool("briefs_settings", {"global_pause_until": "2026-02-30"})

            with pytest.raises(ToolError):
                await client.call_tool("briefs_settings", {"timezone_name": "Asia/Hong_Kong"})
    finally:
        person_context.reset(tok)
