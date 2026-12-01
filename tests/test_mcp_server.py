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
    "briefs_search",
    "briefs_search_reports",
    "briefs_read_newsletter",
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
async def test_mcp_date_windows_issues_only_and_attachment_metadata(tmp_path: Path) -> None:
    import base64

    from signal_briefs.models import MailAttachment

    settings, store, curated = _seed_store(tmp_path)
    # Seed a second run on an earlier date with a failed delivery and an attachment.
    r_old = store.claim_scheduled_run(curated.id, "2026-10-15:slot_b")
    assert r_old is not None
    store.finish_run(
        r_old,
        state="completed",
        subject="Compute watch — LOOSE ↓ · 2026-10-15 · Old pricing",
        brief_json=json.dumps(
            {
                "gauge": {
                    "state": "loose",
                    "direction": "easing",
                    "one_line": "October GPU spot prices fell 12%.",
                },
                "tickers": ["$NVDA", "$AMD"],
            }
        ),
        rendered_html="<p>old</p>",
        rendered_md="October GPU spot prices fell 12% for $NVDA.",
        gauge_state="loose",
        gauge_direction="easing",
        n_new=4,
    )
    with store.connect(immediate=True) as conn:
        conn.execute(
            "UPDATE runs SET created_at = '2026-10-15T12:00:00+00:00' WHERE run_id = ?",
            (r_old,),
        )
    store.record_delivery_intent(
        run_id=r_old,
        person_sub="alice",
        recipient_email="alice@example.com",
        delivery_key=f"{r_old}:alice",
    )
    store.finalize_delivery(delivery_key=f"{r_old}:alice", state="failed", error="smtp 550")
    store.save_run_attachments(
        r_old,
        [
            MailAttachment(
                filename="report.pdf",
                content_type="application/pdf",
                content_base64=base64.b64encode(b"%PDF-1.4").decode("ascii"),
            )
        ],
    )

    mcp = create_mcp(settings, store)
    tok = person_context.set("alice")
    try:
        async with Client(mcp) as client:
            # Date window narrows to October only and returns enriched fields.
            oct_res = json.loads(
                (
                    await client.call_tool(
                        "briefs_recent_reports",
                        {"since": "2026-10-01", "until": "2026-10-31"},
                    )
                )
                .content[0]
                .text
            )
            assert oct_res["count"] == 1
            rep = oct_res["reports"][0]
            assert rep["run_id"] == r_old
            assert rep["delivery_state"] == "failed"
            assert rep["lead_headline"] == "October GPU spot prices fell 12%."
            assert rep["tickers"] == ["$NVDA", "$AMD"]
            assert rep["attachment_count"] == 1

            # issues_only returns only the failed delivery run.
            iss = json.loads(
                (await client.call_tool("briefs_recent_reports", {"issues_only": True}))
                .content[0]
                .text
            )
            assert [r["run_id"] for r in iss["reports"]] == [r_old]

            # briefs_read_report exposes persisted attachment metadata.
            read_res = json.loads(
                (await client.call_tool("briefs_read_report", {"run_id": r_old})).content[0].text
            )
            assert len(read_res["attachments"]) == 1
            assert read_res["attachments"][0]["filename"] == "report.pdf"

            # briefs_search_reports honors since/until date bounds.
            search_oct = json.loads(
                (
                    await client.call_tool(
                        "briefs_search_reports",
                        {"query": "October", "since": "2026-10-01", "until": "2026-10-31"},
                    )
                )
                .content[0]
                .text
            )
            assert search_oct["count"] == 1
            search_nov = json.loads(
                (
                    await client.call_tool(
                        "briefs_search_reports",
                        {"query": "October", "since": "2026-11-01"},
                    )
                )
                .content[0]
                .text
            )
            assert search_nov["count"] == 0
    finally:
        person_context.reset(tok)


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


@pytest.mark.asyncio
async def test_mcp_and_web_source_parity(tmp_path: Path) -> None:
    from signal_briefs.models import NEWSCLIP_PROVIDER_GROUPS, SOURCE_KIND_META

    settings, store, _curated = _seed_store(tmp_path)
    mcp = create_mcp(settings, store)
    app = create_app(
        settings,
        store,
        identity_override=lambda req: (
            {
                "sub": req.headers.get("X-Test-Sub") or "alice",
                "email": "alice@example.com",
                "label": "Alice",
            }
            if req.headers.get("X-Test-Sub")
            else None
        ),
    )
    web_client = TestClient(app)

    tok = person_context.set("alice")
    try:
        async with Client(mcp) as client:
            # 1. briefs_settings exposes quotas & person_id_present for pre-flight checks.
            st = json.loads((await client.call_tool("briefs_settings", {})).content[0].text)
            assert st["quotas"]["max_queries_per_brief"] == settings.quotas.max_queries_per_brief
            assert st["quotas"]["max_handles_per_brief"] == settings.quotas.max_handles_per_brief
            assert st["person_id_present"] is False

            # 2. briefs_create supports run_preview=True and jargon_audience, and returns preview_run_id.
            created = json.loads(
                (
                    await client.call_tool(
                        "briefs_create",
                        {
                            "title": "MCP Parity Multi",
                            "description": "Initial desc",
                            "archetype": "topic",
                            "jargon_audience": "Semiconductor analysts; skip DRAM/GPU.",
                            "sources": [
                                {
                                    "kind": "newsclip",
                                    "providers": ["ft", "reuters"],
                                    "queries": [{"key": "q1", "query": "TSMC capex"}],
                                },
                                {
                                    "kind": "xai_web",
                                    "queries": [{"key": "q2", "query": "CoWoS supply"}],
                                },
                            ],
                            "run_preview": True,
                        },
                    )
                )
                .content[0]
                .text
            )
            assert created["ok"] is True
            assert created["brief"]["editorial"]["jargon_audience"] == (
                "Semiconductor analysts; skip DRAM/GPU."
            )
            assert created.get("preview_run_id")
            assert store.get_run(created["preview_run_id"], viewer_sub="alice") is not None

            # 2b. briefs_update supports description, archetype, and jargon_audience (100% Web UI parity).
            updated = json.loads(
                (
                    await client.call_tool(
                        "briefs_update",
                        {
                            "slug": created["brief"]["slug"],
                            "description": "Updated gauge desc",
                            "archetype": "gauge",
                            "jargon_audience": "Generalist investors; decode CoWoS and HBM4.",
                        },
                    )
                )
                .content[0]
                .text
            )
            assert updated["ok"] is True
            assert updated["brief"]["description"] == "Updated gauge desc"
            assert updated["brief"]["archetype"] == "gauge"
            assert updated["brief"]["editorial"]["jargon_audience"] == (
                "Generalist investors; decode CoWoS and HBM4."
            )

            # 3. Every personal_allowed source kind in SOURCE_KIND_META is advertised on
            #    both /?view=new and briefs_create tool schema, and all Newsclip providers match.
            new_html = web_client.get("/?view=new", headers={"X-Test-Sub": "alice"}).text
            tools = {t.name: t for t in await client.list_tools()}
            create_schema_str = json.dumps(tools["briefs_create"].input_schema)
            update_props = set((tools["briefs_update"].input_schema or {}).get("properties", {}))
            create_props = set((tools["briefs_create"].input_schema or {}).get("properties", {}))
            for field_name in ("jargon_audience", "description", "archetype"):
                assert field_name in create_props
                assert field_name in update_props
            for kind, meta in SOURCE_KIND_META.items():
                if meta.get("personal_allowed"):
                    assert f'data-source-tile="{kind}"' in new_html
                    assert kind in create_schema_str
            for group_providers in NEWSCLIP_PROVIDER_GROUPS.values():
                for key, _label in group_providers:
                    assert f'data-newsclip-provider="{key}"' in new_html
                    assert key in create_schema_str
    finally:
        person_context.reset(tok)


@pytest.mark.asyncio
async def test_mcp_multiterm_search_and_subscribed_only_parity(tmp_path: Path) -> None:
    """MCP briefs_recent_reports and briefs_search_reports support multi-term AND and subscribed_only."""
    settings, store, gauge_brief = _seed_store(tmp_path)
    second = store.sync_curated_briefs(
        [
            gauge_brief,
            BriefDefinition(
                slug="semi-watch",
                title="Semi Watch",
                visibility=Visibility.CURATED,
                archetype=Archetype.TOPIC,
                sources=SourceSpec(
                    kind="x_topics",
                    queries=[TopicQuerySpec(key="semi", query="TSMC capex")],
                ),
            ),
        ]
    )[1]
    r2 = store.claim_scheduled_run(second.id, "2026-11-28:slot_a")
    assert r2 is not None
    store.finish_run(
        r2,
        state="completed",
        subject="Semi Watch — 2026-11-28",
        rendered_md="TSMC Arizona fab ramps smoothly; 2027 capex guidance hiked.",
        n_new=2,
    )
    # Alice subscribes only to `semi-watch`, not `compute-watch`.
    store.upsert_subscription(second.id, "alice", enabled=True)

    mcp = create_mcp(settings, store)
    tok = person_context.set("alice")
    try:
        async with Client(mcp) as client:
            all_reps = json.loads(
                (await client.call_tool("briefs_recent_reports", {})).content[0].text
            )
            assert all_reps["count"] == 2

            sub_reps = json.loads(
                (await client.call_tool("briefs_recent_reports", {"subscribed_only": True}))
                .content[0]
                .text
            )
            assert sub_reps["count"] == 1
            assert sub_reps["reports"][0]["brief_slug"] == "semi-watch"

            # Multi-term AND search matches non-adjacent words ("TSMC" and "hiked").
            multi = json.loads(
                (await client.call_tool("briefs_search_reports", {"query": "TSMC hiked"}))
                .content[0]
                .text
            )
            assert multi["count"] == 1
            assert multi["hits"][0]["brief_slug"] == "semi-watch"
            assert "TSMC" in multi["hits"][0]["excerpt"]

            # subscribed_only excludes unsubscribed compute-watch from search results.
            unsub_hit = json.loads(
                (
                    await client.call_tool(
                        "briefs_search_reports",
                        {"query": "B200", "subscribed_only": True},
                    )
                )
                .content[0]
                .text
            )
            assert unsub_hit["count"] == 0
    finally:
        person_context.reset(tok)
