"""End-to-end tests for per-person external passthrough briefs and fail-closed isolation."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

from starlette.testclient import TestClient

from signal_briefs.config import PublisherSettings, ServeSettings, Settings, load_settings
from signal_briefs.delivery import NoopSink, SendOutcomeUnknown
from signal_briefs.mcp_server import create_mcp, person_context
from signal_briefs.models import (
    Archetype,
    BriefDefinition,
    ScheduleConfig,
    ScheduleSlot,
    SlotMode,
    SourceSpec,
    Visibility,
)
from signal_briefs.store import PermissionDeniedError, Store
from signal_briefs.web.app import create_app
from signal_briefs.worker.runner import BriefWorker

_TOKEN_PN = "p" * 40
_TOKEN_EARN = "e" * 40
_TOKEN_MCP = "m" * 40


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path,
        serve=ServeSettings(
            public_url="https://briefs.example.test",
            allowed_hosts=("briefs.example.test", "testserver", "localhost"),
            mcp_bearer_token=_TOKEN_MCP,
        ),
        publishers=(
            PublisherSettings(
                name="portfolio-news",
                bearer_token=_TOKEN_PN,
                allowed_slugs=("portfolio-news",),
            ),
            PublisherSettings(
                name="earnings",
                bearer_token=_TOKEN_EARN,
                allowed_slugs=("earnings-brief", "earnings-alerts"),
            ),
        ),
    )


def _seed_external_briefs(store: Store) -> tuple[BriefDefinition, BriefDefinition]:
    pn = BriefDefinition(
        slug="portfolio-news",
        title="Portfolio News",
        description="Twice-daily news digest for your tracked companies.",
        visibility=Visibility.CURATED,
        archetype=Archetype.TOPIC,
        sources=[SourceSpec(kind="external", per_person=True)],
        schedule=ScheduleConfig(
            timezone="UTC",
            mode="slots",
            slots=[
                ScheduleSlot(key="slot_a", hour=23, minute=30, label="AM"),
                ScheduleSlot(key="slot_b", hour=11, minute=30, label="PM"),
            ],
        ),
    )
    alerts = BriefDefinition(
        slug="earnings-alerts",
        title="Earnings Alerts",
        description="Immediate results and urgent date changes.",
        visibility=Visibility.CURATED,
        archetype=Archetype.TOPIC,
        sources=[SourceSpec(kind="external", per_person=True)],
        schedule=ScheduleConfig(timezone="UTC", mode="immediate"),
    )
    store.sync_curated_briefs([pn, alerts])
    saved_pn = store.get_brief_by_slug("portfolio-news")
    saved_alerts = store.get_brief_by_slug("earnings-alerts")
    assert saved_pn is not None and saved_alerts is not None
    return saved_pn, saved_alerts


def test_publisher_config_loading_and_slug_scoping(tmp_path: Path, monkeypatch) -> None:
    cfg_file = tmp_path / "signal-briefs.toml"
    cfg_file.write_text(
        """
[paths]
data_dir = "/tmp/data"

[publishers.portfolio-news]
token_env = "TEST_PUB_PN"
allowed_slugs = ["portfolio-news"]

[publishers.earnings]
token_env = "TEST_PUB_EARN"
allowed_slugs = ["earnings-brief", "earnings-alerts"]
""".strip(),
        encoding="utf-8",
    )
    monkeypatch.setenv("TEST_PUB_PN", _TOKEN_PN)
    monkeypatch.setenv("TEST_PUB_EARN", _TOKEN_EARN)
    loaded = load_settings(cfg_file)
    by_name = {p.name: p for p in loaded.publishers}
    assert by_name["portfolio-news"].bearer_token == _TOKEN_PN
    assert by_name["portfolio-news"].allowed_slugs == ("portfolio-news",)
    assert by_name["earnings"].allowed_slugs == ("earnings-brief", "earnings-alerts")

    # Empty allowed_slugs list is valid and ignored; string allowed_slugs raises ValueError
    empty_cfg = tmp_path / "empty-pub.toml"
    empty_cfg.write_text(
        '[publishers.noop]\ntoken_env = "TEST_PUB_PN"\nallowed_slugs = []\n',
        encoding="utf-8",
    )
    assert load_settings(empty_cfg).publishers == ()

    bad_cfg = tmp_path / "bad-pub.toml"
    bad_cfg.write_text(
        '[publishers.bad]\ntoken_env = "TEST_PUB_PN"\nallowed_slugs = "portfolio-news"\n',
        encoding="utf-8",
    )
    try:
        load_settings(bad_cfg)
        raise AssertionError("expected ValueError for non-list allowed_slugs")
    except ValueError:
        pass


def test_publisher_auth_subscribers_and_idempotent_publish(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = Store(settings.db_path)
    pn, _alerts = _seed_external_briefs(store)

    store.upsert_person("alice", email="alice@example.test", display_name="Alice")
    store.update_person_settings(
        "alice",
        timezone_name="Asia/Hong_Kong",
        global_pause_until="",
    )
    store.upsert_subscription(
        pn.id,
        "alice",
        enabled=True,
        slot_mode=SlotMode.SLOT_A,
        weekdays_only=True,
        pause_until="2099-12-01",
        skip_quiet=True,
    )
    store.upsert_person("bob", email="bob@example.test", display_name="Bob")
    store.upsert_subscription(pn.id, "bob", enabled=False)

    app = create_app(settings, store, identity_override=lambda _req: None)
    client = TestClient(app, base_url="https://briefs.example.test")

    # Missing / invalid bearer -> 401
    assert client.get("/internal/external/portfolio-news/subscribers").status_code == 401
    assert (
        client.get(
            "/internal/external/portfolio-news/subscribers",
            headers={"Authorization": "Bearer short"},
        ).status_code
        == 401
    )

    # Wrong publisher for slug -> 403
    assert (
        client.get(
            "/internal/external/earnings-alerts/subscribers",
            headers={"Authorization": f"Bearer {_TOKEN_PN}"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/internal/external/earnings-alerts/publish",
            headers={"Authorization": f"Bearer {_TOKEN_PN}"},
            json={
                "person_sub": "alice",
                "item_key": "k1",
                "subject": "S",
                "rendered_html": "<p>x</p>",
            },
        ).status_code
        == 403
    )

    # Authorized subscribers read
    resp = client.get(
        "/internal/external/portfolio-news/subscribers",
        headers={"Authorization": f"Bearer {_TOKEN_PN}"},
    )
    assert resp.status_code == 200
    subs = resp.json()["subscribers"]
    assert len(subs) == 1
    assert subs[0]["person_sub"] == "alice"
    assert subs[0]["timezone"] == "Asia/Hong_Kong"
    assert subs[0]["slot_mode"] == "slot_a"
    assert subs[0]["weekdays_only"] is True
    assert subs[0]["pause_until"] == "2099-12-01"
    assert subs[0]["eligible"] is False
    assert subs[0]["reason"] == "paused"

    # Paused subscriber is suppressed authoritatively by server-side gating
    paused_resp = client.post(
        "/internal/external/portfolio-news/publish",
        headers={"Authorization": f"Bearer {_TOKEN_PN}"},
        json={
            "person_sub": "alice",
            "item_key": "2026-11-28:paused",
            "subject": "Paused Portfolio news",
            "rendered_html": "<html><body>Paused</body></html>",
            "deliver": True,
        },
    )
    assert paused_resp.status_code == 200
    assert paused_resp.json()["delivery_queued"] is False
    assert paused_resp.json()["delivery_state"] == "suppressed"
    assert paused_resp.json()["reason"] == "paused"

    # Unpause Alice (and disable weekdays_only so test is day-of-week independent)
    store.upsert_subscription(
        pn.id,
        "alice",
        enabled=True,
        slot_mode=SlotMode.SLOT_A,
        weekdays_only=False,
        pause_until="",
        skip_quiet=True,
    )

    # Idempotent publish
    payload = {
        "person_sub": "alice",
        "item_key": "2026-11-28:slot_a",
        "subject": "Portfolio news AM — Alice holdings",
        "rendered_html": "<html><body><h1>Alice Secret Holdings</h1></body></html>",
        "rendered_md": "# Alice Secret Holdings",
        "n_new": 4,
        "deliver": True,
    }
    first = client.post(
        "/internal/external/portfolio-news/publish",
        headers={"Authorization": f"Bearer {_TOKEN_PN}"},
        json=payload,
    )
    assert first.status_code == 200
    body1 = first.json()
    assert body1["created"] is True
    assert body1["delivery_queued"] is True

    second = client.post(
        "/internal/external/portfolio-news/publish",
        headers={"Authorization": f"Bearer {_TOKEN_PN}"},
        json=payload,
    )
    assert second.status_code == 200
    body2 = second.json()
    assert body2["run_id"] == body1["run_id"]
    assert body2["created"] is False
    assert body2["delivery_queued"] is False

    # Delivery rows exist (newest is pending for the unpaused publish)
    deliveries = store.recent_deliveries_for_person("alice")
    assert len(deliveries) == 2
    assert deliveries[0]["state"] == "pending"
    assert deliveries[1]["state"] == "suppressed"


def test_recipient_sub_fail_closed_isolation_web_and_mcp(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = Store(settings.db_path)
    pn, _alerts = _seed_external_briefs(store)
    store.upsert_person("alice", email="alice@example.test", display_name="Alice")
    store.upsert_person("bob", email="bob@example.test", display_name="Bob")

    res = store.publish_external_run(
        brief_id=pn.id,
        person_sub="alice",
        recipient_email="alice@example.test",
        item_key="2026-11-28:slot_a",
        subject="Alice Private Portfolio Digest",
        rendered_html="<html><body>Alice Confidential Holding XYZ</body></html>",
        rendered_md="Alice Confidential Holding XYZ",
        n_new=2,
        deliver=False,
    )
    alice_run_id = res["run_id"]

    # Store-level isolation
    assert store.get_run(alice_run_id, viewer_sub="alice") is not None
    try:
        store.get_run(alice_run_id, viewer_sub="bob")
        raise AssertionError("expected PermissionDeniedError for bob")
    except PermissionDeniedError:
        pass
    assert store.latest_run_for_brief(pn.id, viewer_sub="alice") is not None
    assert store.latest_run_for_brief(pn.id, viewer_sub="bob") is None
    assert store.latest_run_for_brief(pn.id, viewer_sub=None) is None
    assert len(store.list_runs_for_person("alice", brief_slug="portfolio-news")) == 1
    assert store.list_runs_for_person("bob", brief_slug="portfolio-news") == []
    assert len(store.search_runs_for_person("alice", "Confidential")) == 1
    assert store.search_runs_for_person("bob", "Confidential") == []

    # Web UI isolation (Bob cannot open Alice's run or iframe content)
    bob_app = create_app(
        settings,
        store,
        identity_override=lambda _req: {"sub": "bob", "email": "bob@example.test", "name": "Bob"},
    )
    bob_client = TestClient(bob_app, base_url="https://briefs.example.test")
    assert bob_client.get(f"/connections/runs/{alice_run_id}").status_code == 403
    assert bob_client.get(f"/connections/runs/{alice_run_id}/content").status_code == 403
    bob_home = bob_client.get("/")
    assert bob_home.status_code == 200
    assert "Alice Private Portfolio Digest" not in bob_home.text
    assert "Alice Confidential Holding XYZ" not in bob_home.text

    # Alice can open her own run and iframe content
    alice_app = create_app(
        settings,
        store,
        identity_override=lambda _req: {
            "sub": "alice",
            "email": "alice@example.test",
            "name": "Alice",
        },
    )
    alice_client = TestClient(alice_app, base_url="https://briefs.example.test")
    assert alice_client.get(f"/connections/runs/{alice_run_id}").status_code == 200
    content_resp = alice_client.get(f"/connections/runs/{alice_run_id}/content")
    assert content_resp.status_code == 200
    assert "Alice Confidential Holding XYZ" in content_resp.text

    # MCP isolation
    mcp = create_mcp(settings, store)
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    assert "briefs_list" in tools

    tok_bob = person_context.set("bob")
    try:
        bob_list = asyncio.run(mcp.call_tool("briefs_list", {}))
        assert "Alice Private Portfolio Digest" not in str(bob_list)
        bob_recent = asyncio.run(mcp.call_tool("briefs_recent_reports", {"slug": "portfolio-news"}))
        assert "Alice Private Portfolio Digest" not in str(bob_recent)
        bob_search = asyncio.run(mcp.call_tool("briefs_search_reports", {"query": "Confidential"}))
        assert "Alice Confidential" not in str(bob_search)
        # Bob reading Alice's run_id or slug via MCP must fail closed
        try:
            asyncio.run(mcp.call_tool("briefs_read_report", {"run_id": alice_run_id}))
            raise AssertionError("expected ToolError for bob reading alice run_id")
        except Exception as exc:  # noqa: BLE001
            assert "cannot view" in str(exc).lower() or "not found" in str(exc).lower()
        try:
            asyncio.run(mcp.call_tool("briefs_read_report", {"slug": "portfolio-news"}))
            raise AssertionError("expected ToolError for bob reading portfolio-news slug")
        except Exception as exc:  # noqa: BLE001
            assert "not found" in str(exc).lower()
    finally:
        person_context.reset(tok_bob)

    tok_alice = person_context.set("alice")
    try:
        alice_read = asyncio.run(mcp.call_tool("briefs_read_report", {"slug": "portfolio-news"}))
        assert "Alice Confidential Holding XYZ" in str(alice_read)
    finally:
        person_context.reset(tok_alice)


def test_hardening_guards_and_validation(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = Store(settings.db_path)
    pn, _alerts = _seed_external_briefs(store)
    store.upsert_person("alice", email="alice@example.test", display_name="Alice")
    store.upsert_person("inactive", email="inactive@example.test", active=False)

    # Personal external briefs are rejected by model validation
    try:
        BriefDefinition(
            slug="personal-ext",
            title="Bad External",
            visibility=Visibility.PERSONAL,
            archetype=Archetype.TOPIC,
            sources=[SourceSpec(kind="external")],
        )
        raise AssertionError("expected ValueError for personal external brief")
    except ValueError:
        pass

    # Preview enqueueing is rejected for external briefs
    try:
        store.enqueue_preview_run(pn.id, "alice")
        raise AssertionError("expected StoreError for preview on external brief")
    except Exception as exc:  # noqa: BLE001
        assert "external" in str(exc).lower()

    app = create_app(settings, store, identity_override=lambda _req: None)
    client = TestClient(app, base_url="https://briefs.example.test")

    # Non-bool deliver ("false") rejected with 400
    resp_bad_deliver = client.post(
        "/internal/external/portfolio-news/publish",
        headers={"Authorization": f"Bearer {_TOKEN_PN}"},
        json={
            "person_sub": "alice",
            "item_key": "k-bad-bool",
            "subject": "S",
            "rendered_html": "<p>x</p>",
            "deliver": "false",
        },
    )
    assert resp_bad_deliver.status_code == 400

    # Unknown or inactive person rejected with 403 (prevents open email relay)
    for sub in ("unknown-user", "inactive"):
        resp_denied = client.post(
            "/internal/external/portfolio-news/publish",
            headers={"Authorization": f"Bearer {_TOKEN_PN}"},
            json={
                "person_sub": sub,
                "recipient_email": "attacker@evil.test",
                "item_key": f"k-{sub}",
                "subject": "S",
                "rendered_html": "<p>x</p>",
                "deliver": True,
            },
        )
        assert resp_denied.status_code == 403

    # Pocket ID email on `people` is authoritative over payload recipient_email
    store.upsert_subscription(pn.id, "alice", enabled=True)
    resp_auth_email = client.post(
        "/internal/external/portfolio-news/publish",
        headers={"Authorization": f"Bearer {_TOKEN_PN}"},
        json={
            "person_sub": "alice",
            "recipient_email": "spoofed@evil.test",
            "item_key": "k-email-auth",
            "subject": "Authoritative Email Test",
            "rendered_html": "<p>ok</p>",
            "deliver": True,
        },
    )
    assert resp_auth_email.status_code == 200
    assert store.recent_deliveries_for_person("alice")[0]["recipient_email"] == "alice@example.test"

    # Oversized payload (> 5 MiB) rejected with 413
    oversized = "x" * (5 * 1024 * 1024 + 1024)
    resp_413 = client.post(
        "/internal/external/portfolio-news/publish",
        headers={"Authorization": f"Bearer {_TOKEN_PN}"},
        json={
            "person_sub": "alice",
            "item_key": "k-big",
            "subject": "Big",
            "rendered_html": oversized,
        },
    )
    assert resp_413.status_code == 413

    # gauge_history isolates recipient_sub fail-closed
    with store.connect(immediate=True) as conn:
        conn.execute(
            """
            INSERT INTO runs (
                run_id, brief_id, slot_key, trigger, recipient_sub, state,
                subject, gauge_state, gauge_direction, created_at
            ) VALUES ('g-alice', ?, 'ext:g1', 'scheduled', 'alice', 'completed', 'G', 'tight', 'stable', '2026-11-28T00:00:00Z')
            """,
            (pn.id,),
        )
    assert len(store.gauge_history(pn.id, viewer_sub="alice")) == 1
    assert store.gauge_history(pn.id, viewer_sub="bob") == []
    assert store.gauge_history(pn.id, viewer_sub=None) == []


def test_worker_atomic_pending_to_possibly_sent_and_no_replay(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = Store(settings.db_path)
    pn, _alerts = _seed_external_briefs(store)
    store.upsert_person("alice", email="alice@example.test", display_name="Alice")
    store.upsert_subscription(pn.id, "alice", enabled=True)
    observed_states: list[str] = []

    class _SpySink(NoopSink):
        async def send(self, *, to, subject, html_body, delivery_key, attachments=None):
            rows = store.recent_deliveries_for_person("alice")
            observed_states.append(rows[0]["state"])
            return await super().send(
                to=to,
                subject=subject,
                html_body=html_body,
                delivery_key=delivery_key,
            )

    store.publish_external_run(
        brief_id=pn.id,
        person_sub="alice",
        recipient_email="alice@example.test",
        item_key="k-ok",
        subject="Digest OK",
        rendered_html="<p>OK</p>",
        deliver=True,
    )
    spy = _SpySink()
    worker = BriefWorker(settings, store, mail_sink=spy)
    assert asyncio.run(worker.drain_one_pending_external_delivery()) is True
    assert observed_states == ["possibly_sent"]
    assert len(spy.sent) == 1
    assert store.recent_deliveries_for_person("alice")[0]["state"] == "sent"
    # Second drain finds nothing
    assert asyncio.run(worker.drain_one_pending_external_delivery()) is False

    # 2. Verify SendOutcomeUnknown leaves `possibly_sent` and never replays
    class _UnknownSink(NoopSink):
        async def send(self, *, to, subject, html_body, delivery_key, attachments=None):
            raise SendOutcomeUnknown("gateway 504")

    store.publish_external_run(
        brief_id=pn.id,
        person_sub="alice",
        recipient_email="alice@example.test",
        item_key="k-unknown",
        subject="Digest Unknown",
        rendered_html="<p>Unknown</p>",
        deliver=True,
    )
    unknown_worker = BriefWorker(settings, store, mail_sink=_UnknownSink())
    assert asyncio.run(unknown_worker.drain_one_pending_external_delivery()) is True
    latest_del = store.recent_deliveries_for_person("alice")[0]
    assert latest_del["state"] == "possibly_sent"
    # Never re-claimed
    assert asyncio.run(unknown_worker.drain_one_pending_external_delivery()) is False


def test_legacy_db_migrates_recipient_sub_cleanly(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    # Create a minimal pre-0.11.0 runs table without recipient_sub
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE runs (
            run_id TEXT PRIMARY KEY,
            brief_id TEXT NOT NULL,
            slot_key TEXT NOT NULL,
            trigger TEXT NOT NULL,
            requested_by TEXT,
            state TEXT NOT NULL,
            subject TEXT NOT NULL DEFAULT '',
            brief_json TEXT,
            rendered_html TEXT,
            rendered_md TEXT,
            gauge_state TEXT,
            gauge_direction TEXT,
            n_new INTEGER NOT NULL DEFAULT 0,
            n_dropped INTEGER NOT NULL DEFAULT 0,
            source_calls INTEGER NOT NULL DEFAULT 0,
            synth_provider TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            finished_at TEXT
        )
        """
    )
    conn.commit()
    conn.close()

    store = Store(db_path)
    with store.connect() as c:
        cols = {row[1] for row in c.execute("PRAGMA table_info(runs)").fetchall()}
    assert "recipient_sub" in cols


def test_legacy_db_migrates_person_id_and_preserves_rows(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_people.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE people (
            subject TEXT PRIMARY KEY,
            email TEXT NOT NULL DEFAULT '',
            display_name TEXT NOT NULL DEFAULT '',
            timezone TEXT NOT NULL DEFAULT 'UTC',
            global_pause_until TEXT NOT NULL DEFAULT '',
            revision INTEGER NOT NULL DEFAULT 1,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        INSERT INTO people (subject, email, display_name, created_at, updated_at)
        VALUES ('sub-alice', 'alice@example.test', 'Alice', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
        """
    )
    conn.commit()
    conn.close()

    store = Store(db_path)
    with store.connect() as c:
        cols = {row[1] for row in c.execute("PRAGMA table_info(people)").fetchall()}
    assert "person_id" in cols
    person = store.get_person("sub-alice")
    assert person is not None
    assert person["email"] == "alice@example.test"
    assert person["person_id"] == ""


def test_oidc_person_id_persists_without_clobber_and_exposes_to_subscribers(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    store = Store(settings.db_path)
    pn, _alerts = _seed_external_briefs(store)

    current_ident: dict[str, object] = {
        "sub": "sub-alice-uuid",
        "label": "Alice",
        "claims": {"email": "alice@example.test", "person_id": "alice"},
    }
    app = create_app(settings, store, identity_override=lambda _req: current_ident)
    client = TestClient(app, base_url="https://briefs.example.test")

    # First sign-in captures person_id from OIDC claims
    assert client.get("/").status_code == 200
    person = store.get_person("sub-alice-uuid")
    assert person is not None
    assert person["person_id"] == "alice"

    # Subsequent sign-in omitting person_id must not clobber stored person_id
    current_ident = {
        "sub": "sub-alice-uuid",
        "label": "Alice Updated",
        "claims": {"email": "alice@example.test"},
    }
    assert client.get("/").status_code == 200
    person_after = store.get_person("sub-alice-uuid")
    assert person_after is not None
    assert person_after["person_id"] == "alice"
    assert person_after["display_name"] == "Alice Updated"

    # Subscribe and verify /internal/external/{slug}/subscribers includes person_id
    store.upsert_subscription(pn.id, "sub-alice-uuid", enabled=True)
    resp = client.get(
        "/internal/external/portfolio-news/subscribers",
        headers={"Authorization": f"Bearer {_TOKEN_PN}"},
    )
    assert resp.status_code == 200
    subs = resp.json()["subscribers"]
    assert len(subs) == 1
    assert subs[0]["person_sub"] == "sub-alice-uuid"
    assert subs[0]["person_id"] == "alice"
    assert subs[0]["enabled"] is True


def test_external_subscribers_include_disabled_flag(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = Store(settings.db_path)
    pn, _alerts = _seed_external_briefs(store)

    store.upsert_person("alice", email="alice@example.test", display_name="Alice")
    store.upsert_person("bob", email="bob@example.test", display_name="Bob")
    store.upsert_person("carol", email="carol@example.test", display_name="Carol")
    store.upsert_person("inactive", email="inactive@example.test", active=False)

    store.upsert_subscription(pn.id, "alice", enabled=True, slot_mode=SlotMode.SLOT_A)
    store.upsert_subscription(pn.id, "bob", enabled=False, slot_mode=SlotMode.SLOT_B)
    store.upsert_subscription(pn.id, "inactive", enabled=False, slot_mode=SlotMode.ALL)
    # carol has no subscription row at all

    app = create_app(settings, store, identity_override=lambda _req: None)
    client = TestClient(app, base_url="https://briefs.example.test")
    headers = {"Authorization": f"Bearer {_TOKEN_PN}"}

    # Default omits disabled rows and includes enabled=True
    default_resp = client.get("/internal/external/portfolio-news/subscribers", headers=headers)
    assert default_resp.status_code == 200
    default_subs = default_resp.json()["subscribers"]
    assert [s["person_sub"] for s in default_subs] == ["alice"]
    assert default_subs[0]["enabled"] is True

    # ?include_disabled=1 returns enabled=True and enabled=False for active people with subscriptions
    all_resp = client.get(
        "/internal/external/portfolio-news/subscribers?include_disabled=1",
        headers=headers,
    )
    assert all_resp.status_code == 200
    by_sub = {s["person_sub"]: s for s in all_resp.json()["subscribers"]}
    assert set(by_sub.keys()) == {"alice", "bob"}
    assert by_sub["alice"]["enabled"] is True
    assert by_sub["alice"]["slot_mode"] == "slot_a"
    assert by_sub["bob"]["enabled"] is False
    assert by_sub["bob"]["slot_mode"] == "slot_b"


def test_schedule_config_custom_ux_and_validation(tmp_path: Path) -> None:
    # Validation: trims keys/values and schedule_label
    cfg = ScheduleConfig(
        schedule_label="  Daily close + Sunday recap  ",
        cadence_labels={" slot_b ": " Weekly recap only ", "all": "Daily + Weekly"},
        show_weekdays_only=False,
        show_skip_quiet=False,
    )
    assert cfg.schedule_label == "Daily close + Sunday recap"
    assert list(cfg.cadence_labels.items()) == [
        ("slot_b", "Weekly recap only"),
        ("all", "Daily + Weekly"),
    ]
    assert cfg.show_weekdays_only is False
    assert cfg.show_skip_quiet is False

    # Validation: rejects empty/whitespace-only cadence labels
    for bad_label in ("", "   "):
        try:
            ScheduleConfig(cadence_labels={"all": bad_label})
            raise AssertionError(f"expected ValueError for cadence_labels label={bad_label!r}")
        except ValueError:
            pass

    # Validation: rejects cadence labels > 100 chars
    try:
        ScheduleConfig(cadence_labels={"slot_a": "x" * 101})
        raise AssertionError("expected ValueError for overly long cadence label")
    except ValueError:
        pass

    # Validation: rejects unknown cadence key
    try:
        ScheduleConfig.model_validate({"cadence_labels": {"slot_c": "Invalid"}})
        raise AssertionError("expected ValueError for unknown cadence_labels key")
    except ValueError:
        pass

    # Backward compatibility: legacy schedule_json without new fields parses with defaults
    legacy = ScheduleConfig.model_validate_json('{"timezone":"UTC","mode":"slots"}')
    assert legacy.schedule_label == ""
    assert legacy.cadence_labels == {}
    assert legacy.show_weekdays_only is True
    assert legacy.show_skip_quiet is True

    # End-to-end Web UI rendering and subscription save
    settings = _make_settings(tmp_path)
    store = Store(settings.db_path)
    custom_brief = BriefDefinition(
        slug="market-recap",
        title="Market Recap",
        description="End-of-day and weekly performance summary.",
        visibility=Visibility.CURATED,
        archetype=Archetype.TOPIC,
        sources=[SourceSpec(kind="external", per_person=True)],
        schedule=ScheduleConfig(
            timezone="UTC",
            mode="slots",
            slots=[ScheduleSlot(key="slot_a", hour=22, minute=0, label="Daily")],
            schedule_label="Daily after close + Sunday weekly recap",
            cadence_labels={
                "all": "Daily + Weekly recap",
                "slot_a": "Daily close only",
                "slot_b": "Weekly recap only",
            },
            show_weekdays_only=False,
            show_skip_quiet=False,
        ),
    )
    store.sync_curated_briefs([custom_brief])
    saved = store.get_brief_by_slug("market-recap")
    assert saved is not None

    store.upsert_person("alice", email="alice@example.test", display_name="Alice")
    store.publish_external_run(
        brief_id=saved.id,
        person_sub="alice",
        recipient_email="alice@example.test",
        item_key="2026-11-28:daily",
        subject="Market Recap — +1.4% today",
        rendered_html="<html><body><p>Summary</p></body></html>",
        n_new=1,
        deliver=False,
    )

    app = create_app(
        settings,
        store,
        identity_override=lambda _req: {
            "sub": "alice",
            "email": "alice@example.test",
            "name": "Alice",
        },
    )
    client = TestClient(app, base_url="https://briefs.example.test")

    home = client.get("/")
    assert home.status_code == 200
    body = home.text
    # schedule_label renders truthfully
    assert "Daily after close + Sunday weekly recap" in body
    # External slots brief shows real subject headline instead of "N new items"
    assert "+1.4% today" in body
    assert "1 new items" not in body
    # Custom cadence_labels render in declared order
    idx_all = body.index("Daily + Weekly recap")
    idx_a = body.index("Daily close only")
    idx_b = body.index("Weekly recap only")
    assert idx_all < idx_a < idx_b
    # show_weekdays_only=False omits weekdays_only checkbox
    assert 'name="weekdays_only"' not in body
    # show_skip_quiet=False renders hidden input instead of checkbox
    assert '<input type="hidden" name="skip_quiet" value="on">' in body
    assert "Only email when there are new items" not in body

    # Saving subscription with slot_mode=slot_b persists and re-renders checked
    save_resp = client.post(
        "/connections/subscription",
        headers={
            "Origin": "https://briefs.example.test",
            "Accept": "application/json",
        },
        data={
            "brief_id": saved.id,
            "enabled": "on",
            "slot_mode": "slot_b",
            "skip_quiet": "on",
        },
    )
    assert save_resp.status_code == 200
    assert save_resp.json()["ok"] is True

    subs = store.list_external_subscribers("market-recap")
    assert len(subs) == 1
    assert subs[0]["slot_mode"] == "slot_b"
    assert subs[0]["weekdays_only"] is False
    assert subs[0]["skip_quiet"] is True

    home_after = client.get("/")
    assert 'value="slot_b" checked' in home_after.text


def test_external_sample_preview_api_viewer_gating_and_fallback(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = Store(settings.db_path)
    pn, _alerts = _seed_external_briefs(store)
    gated = BriefDefinition(
        slug="earnings-brief",
        title="Gated External",
        description="Group-restricted external brief.",
        visibility=Visibility.CURATED,
        archetype=Archetype.TOPIC,
        required_group="vip-group",
        sources=[SourceSpec(kind="external", per_person=True)],
        schedule=ScheduleConfig(timezone="UTC", mode="immediate"),
    )
    store.sync_curated_briefs([pn, _alerts, gated])
    saved_gated = store.get_brief_by_slug("earnings-brief")
    assert saved_gated is not None

    store.upsert_person("alice", email="alice@example.test", display_name="Alice")
    store.upsert_person("bob", email="bob@example.test", display_name="Bob")

    alice_app = create_app(
        settings,
        store,
        identity_override=lambda _req: {
            "sub": "alice",
            "email": "alice@example.test",
            "name": "Alice",
            "groups": ["vip-group"],
        },
    )
    alice_client = TestClient(alice_app, base_url="https://briefs.example.test")

    bob_app = create_app(
        settings,
        store,
        identity_override=lambda _req: {
            "sub": "bob",
            "email": "bob@example.test",
            "name": "Bob",
            "groups": [],
        },
    )
    bob_client = TestClient(bob_app, base_url="https://briefs.example.test")

    # Before sample exists: no Preview link on external card, /sample returns 404
    home_empty = alice_client.get("/")
    assert home_empty.status_code == 200
    assert f"/connections/briefs/{pn.id}/sample" not in home_empty.text
    assert alice_client.get(f"/connections/briefs/{pn.id}/sample").status_code == 404
    assert alice_client.get(f"/connections/briefs/{pn.id}/sample/content").status_code == 404

    # Auth & validation guards on PUT /internal/external/{slug}/sample
    assert alice_client.put("/internal/external/portfolio-news/sample", json={}).status_code == 401
    assert (
        alice_client.put(
            "/internal/external/earnings-brief/sample",
            headers={"Authorization": f"Bearer {_TOKEN_PN}"},
            json={"subject": "S", "rendered_html": "<p>x</p>"},
        ).status_code
        == 403
    )
    assert (
        alice_client.put(
            "/internal/external/portfolio-news/sample",
            headers={"Authorization": f"Bearer {_TOKEN_PN}"},
            json={"subject": "", "rendered_html": "<p>x</p>"},
        ).status_code
        == 400
    )
    assert (
        alice_client.put(
            "/internal/external/portfolio-news/sample",
            headers={"Authorization": f"Bearer {_TOKEN_PN}"},
            json={"subject": "Too big", "rendered_html": "x" * (2 * 1024 * 1024 + 10)},
        ).status_code
        == 413
    )

    # Valid sample upsert + overwrite idempotency
    put1 = alice_client.put(
        "/internal/external/portfolio-news/sample",
        headers={"Authorization": f"Bearer {_TOKEN_PN}"},
        json={
            "subject": "Sample Portfolio News v1",
            "rendered_html": "<html><body><h1>Synthetic Sample v1</h1></body></html>",
        },
    )
    assert put1.status_code == 200
    assert put1.json()["ok"] is True
    assert put1.json()["slug"] == "portfolio-news"

    put2 = alice_client.put(
        "/internal/external/portfolio-news/sample",
        headers={"Authorization": f"Bearer {_TOKEN_PN}"},
        json={
            "subject": "Sample Portfolio News v2",
            "rendered_html": "<html><body><h1>Synthetic Sample v2</h1></body></html>",
        },
    )
    assert put2.status_code == 200
    assert put2.json()["subject"] == "Sample Portfolio News v2"

    # Push sample for group-gated brief too
    put_gated = alice_client.put(
        "/internal/external/earnings-brief/sample",
        headers={"Authorization": f"Bearer {_TOKEN_EARN}"},
        json={
            "subject": "Sample Gated Brief",
            "rendered_html": "<html><body><p>VIP Synthetic Sample</p></body></html>",
        },
    )
    assert put_gated.status_code == 200

    # Card now shows Preview link to /sample, while still saying "No runs yet"
    home_with_sample = alice_client.get("/")
    assert home_with_sample.status_code == 200
    assert f'href="/connections/briefs/{pn.id}/sample">Preview</a>' in home_with_sample.text
    assert "No runs yet" in home_with_sample.text

    # Viewer renders Sample preview badge + sandboxed iframe; /content has _BRIEF_CONTENT_CSP
    viewer = alice_client.get(f"/connections/briefs/{pn.id}/sample")
    assert viewer.status_code == 200
    assert "Sample preview" in viewer.text
    assert 'sandbox="allow-popups allow-popups-to-escape-sandbox"' in viewer.text
    assert f"/connections/briefs/{pn.id}/sample/content" in viewer.text
    content = alice_client.get(f"/connections/briefs/{pn.id}/sample/content")
    assert content.status_code == 200
    assert "Synthetic Sample v2" in content.text
    assert "default-src 'none'" in content.headers.get("content-security-policy", "")
    assert content.headers.get("cache-control") == "no-store"
    assert content.headers.get("x-frame-options") == "SAMEORIGIN"

    # Unauthenticated access is rejected on both /sample and /sample/content
    anon_app = create_app(settings, store, identity_override=lambda _req: None)
    anon_client = TestClient(anon_app, base_url="https://briefs.example.test")
    assert anon_client.get(f"/connections/briefs/{pn.id}/sample").status_code == 401
    assert anon_client.get(f"/connections/briefs/{pn.id}/sample/content").status_code == 401

    # Non-external brief / whitespace HTML / invalid JSON rejected on PUT /sample
    assert (
        alice_client.put(
            "/internal/external/portfolio-news/sample",
            headers={"Authorization": f"Bearer {_TOKEN_PN}"},
            json={"subject": "S", "rendered_html": "   \n  "},
        ).status_code
        == 400
    )
    assert (
        alice_client.put(
            "/internal/external/portfolio-news/sample",
            headers={
                "Authorization": f"Bearer {_TOKEN_PN}",
                "Content-Type": "application/json",
            },
            content=b"{not-json",
        ).status_code
        == 400
    )
    assert (
        alice_client.put(
            "/internal/external/earnings-alerts/sample",
            headers={"Authorization": f"Bearer {_TOKEN_EARN}"},
            json={"subject": 123, "rendered_html": "<p>x</p>"},
        ).status_code
        == 400
    )

    # required_group gating fails closed with 404 (no existence oracle) for Bob
    assert alice_client.get(f"/connections/briefs/{saved_gated.id}/sample").status_code == 200
    assert bob_client.get(f"/connections/briefs/{saved_gated.id}/sample").status_code == 404
    assert bob_client.get(f"/connections/briefs/{saved_gated.id}/sample/content").status_code == 404

    # History, latest_run, and MCP report search remain completely unpolluted
    assert store.latest_run_for_brief(pn.id, viewer_sub="alice") is None
    assert store.list_runs_for_person("alice", brief_slug="portfolio-news") == []
    assert store.search_runs_for_person("alice", "Synthetic Sample") == []

    # Once a real run is published for Alice, card Preview switches from /sample to /runs/{run_id}
    real = store.publish_external_run(
        brief_id=pn.id,
        person_sub="alice",
        recipient_email="alice@example.test",
        item_key="2026-11-28:real",
        subject="Real Portfolio Digest",
        rendered_html="<html><body><p>Real Digest</p></body></html>",
        n_new=3,
        deliver=False,
    )
    home_with_real = alice_client.get("/")
    assert (
        f'href="/?view=history&amp;brief=portfolio-news&amp;run={real["run_id"]}">Read latest →</a>'
        in home_with_real.text
    )
    assert f'href="/connections/briefs/{pn.id}/sample">Preview</a>' not in home_with_real.text
    # Bob still has no real run, so Bob still sees the sample link
    bob_home = bob_client.get("/")
    assert f'href="/connections/briefs/{pn.id}/sample">Preview</a>' in bob_home.text

    # Return-path allowlist accepts /connections/briefs/{id}/sample
    from signal_briefs.web.app import _safe_return_path

    assert _safe_return_path(f"/connections/briefs/{pn.id}/sample") == (
        f"/connections/briefs/{pn.id}/sample"
    )
    assert _safe_return_path(f"/connections/briefs/{pn.id}/sample/content") is None
    assert _safe_return_path("//evil.example/connections/briefs/x/sample") is None
    assert _safe_return_path("/connections/briefs/../runs/x/sample") is None
    assert _safe_return_path(f"/connections/briefs/{pn.id}/sample?next=1") is None
    assert _safe_return_path(f"/connections/briefs/{pn.id}/sample\n") is None
