"""Behavioral & security boundary tests for curated brief `required_group` gating."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from starlette.testclient import TestClient

from signal_briefs.config import ServeSettings, Settings, load_curated_briefs, load_settings
from signal_briefs.models import (
    Archetype,
    BriefDefinition,
    SlotMode,
    SourceSpec,
    TopicQuerySpec,
    Visibility,
)
from signal_briefs.store import PermissionDeniedError, Store
from signal_briefs.web import create_app


def _make_curated(
    slug: str,
    title: str,
    *,
    required_group: str = "",
    archetype: Archetype = Archetype.GAUGE,
) -> BriefDefinition:
    return BriefDefinition(
        slug=slug,
        title=title,
        visibility=Visibility.CURATED,
        archetype=archetype,
        required_group=required_group,
        sources=SourceSpec(
            kind="x_topics",
            queries=[TopicQuerySpec(key="signal", query="market signal updates")],
        ),
    )


def _seed_gated_env(
    tmp_path: Path, *, mcp_groups_header: str = "X-Fleet-Groups"
) -> tuple[Settings, Store, BriefDefinition, BriefDefinition, str, str]:
    settings = Settings(
        data_dir=tmp_path / "data",
        serve=ServeSettings(
            public_url="https://briefs.example.com",
            allowed_hosts=("testserver", "briefs.example.com"),
            mcp_bearer_token="t" * 40,
            mcp_groups_header=mcp_groups_header,
        ),
    )
    store = Store(settings.db_path)
    store.upsert_person("alice", email="alice@example.com")
    store.upsert_person("bob", email="bob@example.com")

    public_brief, gated_brief = store.sync_curated_briefs(
        [
            _make_curated("open-digest", "Open Digest", required_group=""),
            _make_curated("vip-digest", "VIP Digest", required_group="vip-readers"),
        ]
    )

    open_run = store.claim_scheduled_run(public_brief.id, "2026-11-28:slot_a")
    assert open_run is not None
    store.finish_run(
        open_run,
        state="completed",
        subject="Open Digest — 2026-11-28",
        brief_json=json.dumps(
            {
                "gauge": {
                    "state": "balanced",
                    "direction": "stable",
                    "one_line": "Open market balanced.",
                }
            }
        ),
        rendered_html="<html><body><h1>Open Digest Content</h1></body></html>",
        rendered_md="# Open Digest\n\nPublic keyword: OPEN_TOKEN_123.",
        gauge_state="balanced",
        gauge_direction="stable",
        n_new=2,
    )

    gated_run = store.claim_scheduled_run(gated_brief.id, "2026-11-28:slot_a")
    assert gated_run is not None
    store.finish_run(
        gated_run,
        state="completed",
        subject="VIP Digest — 2026-11-28 — SECRET_NEEDLE",
        brief_json=json.dumps(
            {
                "gauge": {
                    "state": "tight",
                    "direction": "tightening",
                    "one_line": "Confidential VIP reading.",
                }
            }
        ),
        rendered_html="<html><body><h1>VIP Secret HTML Payload</h1></body></html>",
        rendered_md="# VIP Digest\n\nConfidential keyword: SECRET_NEEDLE.",
        gauge_state="tight",
        gauge_direction="tightening",
        n_new=3,
    )

    # Record a historical delivery for alice on BOTH briefs (simulating prior access before group removal).
    assert store.record_delivery_intent(
        run_id=open_run,
        person_sub="alice",
        recipient_email="alice@example.com",
        delivery_key=f"{open_run}:alice",
    )
    store.finalize_delivery(delivery_key=f"{open_run}:alice", state="sent", mail_id="m-open")
    assert store.record_delivery_intent(
        run_id=gated_run,
        person_sub="alice",
        recipient_email="alice@example.com",
        delivery_key=f"{gated_run}:alice",
    )
    store.finalize_delivery(delivery_key=f"{gated_run}:alice", state="sent", mail_id="m-vip")

    return settings, store, public_brief, gated_brief, open_run, gated_run


def test_model_and_config_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Whitespace is stripped and valid tokens accepted on curated briefs.
    b = _make_curated("restricted-brief", "Restricted Brief", required_group="  vip-readers/v1:a  ")
    assert b.required_group == "vip-readers/v1:a"

    # Mutant: allowing invalid characters in required_group would permit header/SQL token confusion.
    with pytest.raises(ValidationError, match="invalid required_group"):
        _make_curated("bad-group", "Bad Group", required_group="bad group with spaces")

    with pytest.raises(ValidationError, match="invalid required_group"):
        _make_curated("too-long", "Too Long", required_group="g" * 65)

    # Mutant: allowing required_group on personal briefs would break visibility invariants.
    with pytest.raises(ValidationError, match="only allowed on curated briefs"):
        BriefDefinition(
            slug="personal-bad",
            title="Personal Bad",
            owner_sub="alice",
            visibility=Visibility.PERSONAL,
            archetype=Archetype.TOPIC,
            required_group="vip-readers",
            sources=SourceSpec(
                kind="x_topics",
                queries=[TopicQuerySpec(key="q1", query="some query")],
            ),
        )

    # Config loads default, TOML override, and env override for mcp_groups_header.
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        '[paths]\ndata_dir = "/tmp/sb-test"\n[serve]\nmcp_groups_header = "X-Custom-Groups"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("SIGNAL_BRIEFS_MCP_GROUPS_HEADER", raising=False)
    s_toml = load_settings(cfg_path)
    assert s_toml.serve.mcp_groups_header == "X-Custom-Groups"

    monkeypatch.setenv("SIGNAL_BRIEFS_MCP_GROUPS_HEADER", "X-Env-Groups")
    s_env = load_settings(cfg_path)
    assert s_env.serve.mcp_groups_header == "X-Env-Groups"

    monkeypatch.delenv("SIGNAL_BRIEFS_MCP_GROUPS_HEADER", raising=False)
    s_default = load_settings(tmp_path / "missing.toml")
    assert s_default.serve.mcp_groups_header == "X-Fleet-Groups"


def test_store_zero_group_cache_migration_and_sync(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    # Seed a legacy DB without briefs.required_group.
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE people (
            subject TEXT PRIMARY KEY, email TEXT NOT NULL DEFAULT '',
            display_name TEXT NOT NULL DEFAULT '', timezone TEXT NOT NULL DEFAULT 'UTC',
            global_pause_until TEXT NOT NULL DEFAULT '', revision INTEGER NOT NULL DEFAULT 1,
            active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE briefs (
            id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE, owner_sub TEXT,
            visibility TEXT NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
            archetype TEXT NOT NULL, sources_json TEXT NOT NULL, editorial_json TEXT NOT NULL,
            schedule_json TEXT NOT NULL, lookback_days INTEGER NOT NULL DEFAULT 2,
            archive_target TEXT, enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        """
    )
    conn.commit()
    conn.close()

    store = Store(db_path)
    # Re-running init_schema must remain idempotent.
    store.init_schema()

    # Mutant: adding a cached `groups` column to `people` would violate zero-group-cache invariant.
    with store.connect() as c:
        people_cols = {row[1] for row in c.execute("PRAGMA table_info(people)").fetchall()}
        brief_cols = {row[1] for row in c.execute("PRAGMA table_info(briefs)").fetchall()}
    assert "groups" not in people_cols
    assert "required_group" in brief_cols

    # Sync from curated.toml, then update required_group, then clear it.
    curated_toml = tmp_path / "curated.toml"
    curated_toml.write_text(
        """
[[briefs]]
slug = "gated-curated"
title = "Gated Curated"
archetype = "topic"
required_group = "restricted-group"

[[briefs.sources]]
kind = "x_topics"
queries = [{ key = "q1", query = "topic updates" }]
""",
        encoding="utf-8",
    )
    synced = store.sync_curated_briefs(load_curated_briefs(curated_toml))
    assert synced[0].required_group == "restricted-group"

    updated = store.sync_curated_briefs(
        [_make_curated("gated-curated", "Gated Curated", required_group="vip-readers")]
    )
    assert updated[0].required_group == "vip-readers"
    assert updated[0].id == synced[0].id

    cleared = store.sync_curated_briefs(
        [_make_curated("gated-curated", "Gated Curated", required_group="")]
    )
    assert cleared[0].required_group == ""


def test_store_fail_closed_across_viewer_methods(tmp_path: Path) -> None:
    _settings, store, public_brief, gated_brief, _open_run, gated_run = _seed_gated_env(tmp_path)

    no_groups: frozenset[str] = frozenset()
    wrong_groups = frozenset({"other-group"})
    ok_groups = frozenset({"members", "vip-readers"})

    for denied_groups in (no_groups, wrong_groups):
        # Mutant: omitting group filtering in list_briefs_for_person would expose gated briefs.
        listed_slugs = [
            e["brief"].slug
            for e in store.list_briefs_for_person("alice", viewer_groups=denied_groups)
        ]
        assert listed_slugs == [public_brief.slug]

        # Mutant: returning gated brief from get_brief would leak existence/config.
        assert (
            store.get_brief(gated_brief.id, viewer_sub="alice", viewer_groups=denied_groups) is None
        )
        assert store.get_run(gated_run, viewer_sub="alice", viewer_groups=denied_groups) is None
        assert (
            store.latest_run_for_brief(
                gated_brief.id, viewer_sub="alice", viewer_groups=denied_groups
            )
            is None
        )
        assert (
            store.latest_rendered_run_for_brief(
                gated_brief.id, viewer_sub="alice", viewer_groups=denied_groups
            )
            is None
        )
        assert (
            store.gauge_history(gated_brief.id, viewer_sub="alice", viewer_groups=denied_groups)
            == []
        )
        assert (
            store.list_runs_for_person(
                "alice", brief_slug="vip-digest", viewer_groups=denied_groups
            )
            == []
        )
        assert (
            store.search_runs_for_person("alice", "SECRET_NEEDLE", viewer_groups=denied_groups)
            == []
        )
        deliveries = store.recent_deliveries_for_person("alice", viewer_groups=denied_groups)
        assert [d["brief_id"] for d in deliveries] == [public_brief.id]

        with pytest.raises(PermissionDeniedError):
            store.upsert_subscription(
                gated_brief.id,
                "alice",
                enabled=True,
                slot_mode=SlotMode.ALL,
                viewer_groups=denied_groups,
            )
        with pytest.raises(PermissionDeniedError):
            store.enqueue_preview_run(gated_brief.id, "alice", viewer_groups=denied_groups)

    # Matching group grants access across all methods.
    assert [
        e["brief"].slug for e in store.list_briefs_for_person("alice", viewer_groups=ok_groups)
    ] == [public_brief.slug, gated_brief.slug]
    assert store.get_brief(gated_brief.id, viewer_sub="alice", viewer_groups=ok_groups) is not None
    assert store.get_run(gated_run, viewer_sub="alice", viewer_groups=ok_groups) is not None
    assert (
        store.latest_run_for_brief(gated_brief.id, viewer_sub="alice", viewer_groups=ok_groups)
        is not None
    )
    assert (
        store.latest_rendered_run_for_brief(
            gated_brief.id, viewer_sub="alice", viewer_groups=ok_groups
        )
        is not None
    )
    assert (
        len(store.gauge_history(gated_brief.id, viewer_sub="alice", viewer_groups=ok_groups)) == 1
    )
    assert len(store.search_runs_for_person("alice", "SECRET_NEEDLE", viewer_groups=ok_groups)) == 1
    assert len(store.recent_deliveries_for_person("alice", viewer_groups=ok_groups)) == 2
    store.upsert_subscription(
        gated_brief.id, "alice", enabled=True, slot_mode=SlotMode.ALL, viewer_groups=ok_groups
    )


def test_web_ui_enforces_required_group(tmp_path: Path) -> None:
    settings, store, _public_brief, gated_brief, open_run, gated_run = _seed_gated_env(tmp_path)

    def fake_identity(request: Any) -> dict[str, Any] | None:
        sub = request.headers.get("X-Test-Sub")
        if not sub:
            return None
        if request.headers.get("X-Test-Bad-Groups"):
            return {"sub": sub, "email": f"{sub}@example.com", "groups": "vip-readers"}
        raw = request.headers.get("X-Test-Groups", "")
        groups = [g.strip() for g in raw.split(",") if g.strip()]
        return {"sub": sub, "email": f"{sub}@example.com", "label": sub.title(), "groups": groups}

    app = create_app(settings, store, identity_override=fake_identity)
    client = TestClient(app, follow_redirects=False)

    # 1. Without required group (and with malformed non-list groups): fail closed everywhere.
    for hdrs in (
        {"X-Test-Sub": "alice"},
        {"X-Test-Sub": "alice", "X-Test-Groups": "other-group"},
        {"X-Test-Sub": "alice", "X-Test-Bad-Groups": "1"},
    ):
        home = client.get("/", headers=hdrs)
        assert home.status_code == 200
        assert "Open Digest" in home.text
        # Mutant: forgetting viewer_groups in _render_briefs_view would render the VIP card.
        assert "VIP Digest" not in home.text
        assert gated_brief.id not in home.text

        # Subscribe denied with 403.
        sub_resp = client.post(
            "/connections/subscription",
            headers={
                **hdrs,
                "Origin": "https://briefs.example.com",
                "Accept": "application/json",
            },
            data={"brief_id": gated_brief.id, "enabled": "on"},
        )
        # Mutant: catching PermissionDeniedError as 400 or allowing subscribe would fail this check.
        assert sub_resp.status_code == 403

        # Preview denied with 403.
        prev_resp = client.post(
            f"/connections/briefs/{gated_brief.id}/preview",
            headers={
                **hdrs,
                "Origin": "https://briefs.example.com",
                "Accept": "application/json",
            },
        )
        assert prev_resp.status_code == 403

        # Direct run & /content access returns 404 (does not leak run existence).
        # Mutant: skipping group check in get_run would return 200 and leak VIP HTML.
        assert client.get(f"/connections/runs/{gated_run}", headers=hdrs).status_code == 404
        assert client.get(f"/connections/runs/{gated_run}/content", headers=hdrs).status_code == 404
        # Ungated run still accessible.
        assert client.get(f"/connections/runs/{open_run}", headers=hdrs).status_code == 200

        # History hides gated gauge strips and historical deliveries.
        hist = client.get("/?view=history", headers=hdrs)
        assert hist.status_code == 200
        assert "Open Digest" in hist.text
        assert "VIP Digest" not in hist.text
        assert "SECRET_NEEDLE" not in hist.text

    # 2. With matching group: full access granted.
    vip_hdrs = {"X-Test-Sub": "alice", "X-Test-Groups": "members, vip-readers"}
    home_vip = client.get("/", headers=vip_hdrs)
    assert home_vip.status_code == 200
    assert "VIP Digest" in home_vip.text

    sub_ok = client.post(
        "/connections/subscription",
        headers={
            **vip_hdrs,
            "Origin": "https://briefs.example.com",
            "Accept": "application/json",
        },
        data={"brief_id": gated_brief.id, "enabled": "on"},
    )
    assert sub_ok.status_code == 200
    assert sub_ok.json()["ok"] is True

    run_ok = client.get(f"/connections/runs/{gated_run}", headers=vip_hdrs)
    assert run_ok.status_code == 200
    content_ok = client.get(f"/connections/runs/{gated_run}/content", headers=vip_hdrs)
    assert content_ok.status_code == 200
    assert "VIP Secret HTML Payload" in content_ok.text

    hist_vip = client.get("/?view=history", headers=vip_hdrs)
    assert hist_vip.status_code == 200
    assert "VIP Digest" in hist_vip.text
    assert "SECRET_NEEDLE" in hist_vip.text


def _mcp_call(
    client: TestClient,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    headers: dict[str, str],
) -> tuple[bool, Any]:
    resp = client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    result = body["result"]
    is_error = bool(result.get("isError"))
    text = result["content"][0]["text"]
    return is_error, text if is_error else json.loads(text)


def test_http_mcp_enforces_groups_header(tmp_path: Path) -> None:
    settings, store, _public_brief, gated_brief, _open_run, gated_run = _seed_gated_env(
        tmp_path, mcp_groups_header="X-Fleet-Groups"
    )
    app = create_app(settings, store)
    base_headers = {
        "Authorization": f"Bearer {'t' * 40}",
        "X-Fleet-Subject": "alice",
        "Accept": "application/json, text/event-stream",
    }
    wrong_headers = {**base_headers, "X-Fleet-Groups": "other-group, readers"}
    vip_headers = {**base_headers, "X-Fleet-Groups": " members , vip-readers , "}

    with TestClient(app, follow_redirects=False) as client:
        # 1. Missing or wrong X-Fleet-Groups header: denied/hidden across all MCP tools.
        for hdrs in (base_headers, wrong_headers):
            is_err, listed = _mcp_call(client, "briefs_list", {}, headers=hdrs)
            assert not is_err
            # Mutant: not wiring groups_context in briefs_list would expose vip-digest.
            assert [b["slug"] for b in listed["briefs"]] == ["open-digest"]

            is_err, _ = _mcp_call(client, "briefs_get", {"slug": "vip-digest"}, headers=hdrs)
            assert is_err
            is_err, _ = _mcp_call(client, "briefs_get", {"brief_id": gated_brief.id}, headers=hdrs)
            assert is_err

            is_err, _ = _mcp_call(
                client, "briefs_subscribe", {"slug": "vip-digest", "enabled": True}, headers=hdrs
            )
            assert is_err

            is_err, recent = _mcp_call(client, "briefs_recent_reports", {}, headers=hdrs)
            assert not is_err
            assert [r["brief_slug"] for r in recent["reports"]] == ["open-digest"]

            is_err, recent_vip = _mcp_call(
                client, "briefs_recent_reports", {"slug": "vip-digest"}, headers=hdrs
            )
            assert not is_err
            assert recent_vip["count"] == 0

            is_err, _ = _mcp_call(client, "briefs_read_report", {"run_id": gated_run}, headers=hdrs)
            assert is_err
            is_err, _ = _mcp_call(
                client, "briefs_read_report", {"slug": "vip-digest"}, headers=hdrs
            )
            assert is_err

            is_err, hits = _mcp_call(
                client, "briefs_search_reports", {"query": "SECRET_NEEDLE"}, headers=hdrs
            )
            assert not is_err
            # Mutant: missing viewer_groups in briefs_search_reports would leak confidential excerpts.
            assert hits["count"] == 0

            is_err, _ = _mcp_call(
                client, "briefs_gauge_history", {"slug": "vip-digest"}, headers=hdrs
            )
            assert is_err

            is_err, _ = _mcp_call(client, "briefs_preview", {"slug": "vip-digest"}, headers=hdrs)
            assert is_err

            is_err, settings_res = _mcp_call(
                client, "briefs_settings", {"include_deliveries": True}, headers=hdrs
            )
            assert not is_err
            assert [d["brief_title"] for d in settings_res["recent_deliveries"]] == ["Open Digest"]

        # 2. Matching X-Fleet-Groups header: allowed across all tools.
        is_err, listed_vip = _mcp_call(client, "briefs_list", {}, headers=vip_headers)
        assert not is_err
        assert {b["slug"] for b in listed_vip["briefs"]} == {"open-digest", "vip-digest"}

        is_err, got = _mcp_call(client, "briefs_get", {"slug": "vip-digest"}, headers=vip_headers)
        assert not is_err
        assert got["brief"]["required_group"] == "vip-readers"

        is_err, sub = _mcp_call(
            client, "briefs_subscribe", {"slug": "vip-digest", "enabled": True}, headers=vip_headers
        )
        assert not is_err
        assert sub["ok"] is True

        is_err, report = _mcp_call(
            client, "briefs_read_report", {"run_id": gated_run}, headers=vip_headers
        )
        assert not is_err
        assert "SECRET_NEEDLE" in report["markdown"]

        is_err, report_by_slug = _mcp_call(
            client, "briefs_read_report", {"slug": "vip-digest"}, headers=vip_headers
        )
        assert not is_err
        assert report_by_slug["run_id"] == gated_run

        is_err, hits_vip = _mcp_call(
            client, "briefs_search_reports", {"query": "SECRET_NEEDLE"}, headers=vip_headers
        )
        assert not is_err
        assert hits_vip["count"] == 1

        is_err, gauge_vip = _mcp_call(
            client, "briefs_gauge_history", {"slug": "vip-digest"}, headers=vip_headers
        )
        assert not is_err
        assert gauge_vip["count"] == 1

        is_err, prev_vip = _mcp_call(
            client, "briefs_preview", {"slug": "vip-digest"}, headers=vip_headers
        )
        assert not is_err
        assert prev_vip["state"] == "queued"

        is_err, settings_vip = _mcp_call(
            client, "briefs_settings", {"include_deliveries": True}, headers=vip_headers
        )
        assert not is_err
        assert len(settings_vip["recent_deliveries"]) == 2

        # 3. ContextVar reset check: follow-up request without X-Fleet-Groups must NOT inherit groups.
        # Mutant: forgetting groups_context.reset(gtok) in finally would leak groups to next call.
        is_err, listed_after = _mcp_call(client, "briefs_list", {}, headers=base_headers)
        assert not is_err
        assert [b["slug"] for b in listed_after["briefs"]] == ["open-digest"]

        # 4. Empty / whitespace / comma-only X-Fleet-Groups fail closed.
        for empty_val in ("", "   ", ",,,"):
            is_err, res = _mcp_call(
                client,
                "briefs_list",
                {},
                headers={**base_headers, "X-Fleet-Groups": empty_val},
            )
            assert not is_err
            assert [b["slug"] for b in res["briefs"]] == ["open-digest"]

        # 5. Repeated X-Fleet-Groups header lines merge cleanly per RFC 9110.
        raw_resp = client.post(
            "/mcp",
            headers=[
                ("Authorization", f"Bearer {'t' * 40}"),
                ("X-Fleet-Subject", "alice"),
                ("Accept", "application/json, text/event-stream"),
                ("X-Fleet-Groups", "vip-readers"),
                ("X-Fleet-Groups", "other-group"),
            ],
            json={
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {"name": "briefs_list", "arguments": {}},
            },
        )
        assert raw_resp.status_code == 200
        merged = json.loads(raw_resp.json()["result"]["content"][0]["text"])
        assert sorted(b["slug"] for b in merged["briefs"]) == ["open-digest", "vip-digest"]


def test_required_group_rejects_comma_and_sync_tightening_disables_subs(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        BriefDefinition(
            slug="bad-comma",
            title="Bad comma",
            visibility=Visibility.CURATED,
            archetype=Archetype.TOPIC,
            sources=[SourceSpec(kind="external", per_person=True)],
            required_group="vip,admin",
        )

    store = Store(tmp_path / "briefs.db")
    store.upsert_person("bob", email="bob@example.com", display_name="Bob")

    open_def = BriefDefinition(
        slug="alpha",
        title="Alpha",
        visibility=Visibility.CURATED,
        archetype=Archetype.TOPIC,
        sources=[SourceSpec(kind="external", per_person=True)],
        required_group="",
    )
    [synced] = store.sync_curated_briefs([open_def])
    store.upsert_subscription(synced.id, "bob", enabled=True)
    assert len(store.list_external_subscribers("alpha")) == 1

    # Re-syncing unchanged required_group keeps subscription active.
    store.sync_curated_briefs([open_def])
    assert len(store.list_external_subscribers("alpha")) == 1

    # Tightening required_group disables pre-existing active subscriptions.
    # Mutant: omitting subscription disable on required_group change would keep Bob subscribed.
    gated_def = open_def.model_copy(update={"required_group": "vip-readers"})
    store.sync_curated_briefs([gated_def])
    assert store.list_external_subscribers("alpha") == []
    assert store.active_subscribers(synced.id) == []

    # Re-subscribing with the new group succeeds, and clearing required_group keeps it active.
    store.upsert_subscription(
        synced.id, "bob", enabled=True, viewer_groups=frozenset({"vip-readers"})
    )
    assert len(store.list_external_subscribers("alpha")) == 1
    store.sync_curated_briefs([open_def])
    assert len(store.list_external_subscribers("alpha")) == 1
