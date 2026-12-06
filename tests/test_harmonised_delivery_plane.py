"""Behavioral tests for Slices 1-3: 3-state mail sink, grace-window recovery,
centralized gating, filesystem attachments, decoupled delivery loop, and UI/MCP parity.
"""

from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastmcp import Client
from starlette.testclient import TestClient

from signal_briefs.config import MailSettings, PublisherSettings, ServeSettings, Settings
from signal_briefs.delivery import MCPMailSink, MailNotSent, NoopSink, SendOutcomeUnknown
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
from signal_briefs.store import Store
from signal_briefs.web import create_app
from signal_briefs.worker import BriefWorker

_PUB_TOKEN = "p" * 40


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path,
        serve=ServeSettings(
            public_url="https://briefs.example.test",
            allowed_hosts=("briefs.example.test", "testserver", "localhost"),
            mcp_bearer_token="m" * 40,
        ),
        publishers=(
            PublisherSettings(
                name="ext-pub",
                bearer_token=_PUB_TOKEN,
                allowed_slugs=("ext-brief",),
            ),
        ),
    )


@pytest.mark.asyncio
async def test_mcp_mail_sink_three_state_classification_and_sent_reconciliation() -> None:
    # 1. code == "send_outcome_unknown" with isError=True MUST raise SendOutcomeUnknown (never MailNotSent)
    def unknown_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": "1",
                "result": {
                    "isError": True,
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps({"status": "error", "code": "send_outcome_unknown"}),
                        }
                    ],
                },
            },
        )

    sink_unknown = MCPMailSink(
        MailSettings(sink="mcp_mail", mcp_url="http://mail.test/mcp", mcp_bearer_token="t"),
        transport=httpx.MockTransport(unknown_handler),
    )
    with pytest.raises(SendOutcomeUnknown):
        await sink_unknown.send(
            to="a@example.test", subject="S", html_body="<p>x</p>", delivery_key="r1:u1"
        )

    # 2. explicit not_submitted or HTTP 429 MUST raise MailNotSent (safe to retry)
    def not_sub_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": "1",
                "result": {
                    "isError": True,
                    "structuredContent": {
                        "submission_state": "not_submitted",
                        "code": "rate_limited",
                    },
                },
            },
        )

    sink_not_sub = MCPMailSink(
        MailSettings(sink="mcp_mail", mcp_url="http://mail.test/mcp", mcp_bearer_token="t"),
        transport=httpx.MockTransport(not_sub_handler),
    )
    with pytest.raises(MailNotSent):
        await sink_not_sub.send(
            to="a@example.test", subject="S", html_body="<p>x</p>", delivery_key="r2:u1"
        )

    # 3. SentItems reconciliation promotes `possibly_sent` -> `sent`
    wire_key = MCPMailSink._wire_delivery_key("r3:u1")

    def search_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": "1",
                "result": {
                    "structuredContent": {
                        "messages": [
                            {
                                "internet_message_id": "<msg-reconciled@test>",
                                "headers": {"X-Agent-Delivery-Key": wire_key},
                            }
                        ]
                    }
                },
            },
        )

    sink_reconcile = MCPMailSink(
        MailSettings(sink="mcp_mail", mcp_url="http://mail.test/mcp", mcp_bearer_token="t"),
        transport=httpx.MockTransport(search_handler),
    )
    found = await sink_reconcile.lookup_sent(delivery_key="r3:u1")
    assert found == "<msg-reconciled@test>"


def test_reap_stale_running_frees_uncommitted_slot_but_preserves_started_deliveries(
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / "briefs.db")
    store.upsert_person("alice", email="alice@example.test")
    brief = store.sync_curated_briefs(
        [
            BriefDefinition(
                slug="x-daily",
                title="X Daily",
                visibility=Visibility.CURATED,
                archetype=Archetype.PEOPLE_THEMES,
                sources=[SourceSpec(kind="x_handles", handles=["alice"])],
            )
        ]
    )[0]

    # Case A: orphaned scheduled run with ZERO delivery rows -> slot_key freed on reap
    r1 = store.claim_scheduled_run(brief.id, "2026-11-28:slot_a")
    assert r1 is not None
    reaped_runs, _ = store.reap_stale_running(max_age_minutes=0)
    assert reaped_runs == 1
    r1_reclaimed = store.claim_scheduled_run(brief.id, "2026-11-28:slot_a")
    assert r1_reclaimed is not None and r1_reclaimed != r1

    # Case B: orphaned scheduled run WITH an existing delivery row -> slot_key NOT freed
    assert store.record_delivery_intent(
        run_id=r1_reclaimed,
        person_sub="alice",
        recipient_email="alice@example.test",
        delivery_key=f"{r1_reclaimed}:alice",
    )
    reaped_runs2, _ = store.reap_stale_running(max_age_minutes=0)
    assert reaped_runs2 == 1
    assert store.claim_scheduled_run(brief.id, "2026-11-28:slot_a") is None


@pytest.mark.asyncio
async def test_external_attachments_gating_delivery_status_and_retry_backoff(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    store = Store(settings.db_path)
    brief = store.sync_curated_briefs(
        [
            BriefDefinition(
                slug="ext-brief",
                title="External Brief",
                visibility=Visibility.CURATED,
                archetype=Archetype.TOPIC,
                sources=[SourceSpec(kind="external", per_person=True)],
                schedule=ScheduleConfig(
                    timezone="UTC",
                    mode="slots",
                    slots=[ScheduleSlot(key="slot_a", hour=7, minute=0, label="AM")],
                    schedule_label="07:00 your time",
                    cadence_labels={"all": "All", "slot_a": "Est", "slot_b": "Final"},
                ),
            )
        ]
    )[0]
    store.upsert_person("alice", email="alice@example.test", display_name="Alice")
    store.upsert_subscription(brief.id, "alice", enabled=True, slot_mode=SlotMode.SLOT_A)

    app = create_app(settings, store, identity_override=lambda _req: None)
    client = TestClient(app, base_url="https://briefs.example.test")

    # /subscribers returns pre-evaluated eligibility and schedule_hour
    sub_a = client.get(
        "/internal/external/ext-brief/subscribers?slot=slot_a",
        headers={"Authorization": f"Bearer {_PUB_TOKEN}"},
    ).json()["subscribers"]
    assert sub_a[0]["eligible"] is True
    assert sub_a[0]["schedule_hour"] == 7

    sub_b = client.get(
        "/internal/external/ext-brief/subscribers?slot=slot_b",
        headers={"Authorization": f"Bearer {_PUB_TOKEN}"},
    ).json()["subscribers"]
    assert sub_b[0]["eligible"] is False
    assert sub_b[0]["reason"] == "slot_filtered"

    # Publish with attachment + matching slot -> pending
    pdf_b64 = base64.b64encode(b"%PDF-1.4 sample report").decode("ascii")
    pub = client.post(
        "/internal/external/ext-brief/publish",
        headers={"Authorization": f"Bearer {_PUB_TOKEN}"},
        json={
            "person_sub": "alice",
            "item_key": "2026-11-28:est",
            "subject": "Daily Report",
            "rendered_html": "<p>Report</p>",
            "slot": "slot_a",
            "deliver": True,
            "attachments": [
                {
                    "filename": "report.pdf",
                    "content_type": "application/pdf",
                    "content_base64": pdf_b64,
                }
            ],
        },
    )
    assert pub.status_code == 200
    body = pub.json()
    assert body["delivery_queued"] is True
    dkey = body["delivery_key"]

    # First attempt fails with MailNotSent -> retryable=True
    class _FlakySink(NoopSink):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def send(self, *, to, subject, html_body, delivery_key, attachments=None):
            self.calls += 1
            if self.calls == 1:
                raise MailNotSent("temporary 429 before send")
            return await super().send(
                to=to,
                subject=subject,
                html_body=html_body,
                delivery_key=delivery_key,
                attachments=attachments,
            )

    flaky = _FlakySink()
    worker = BriefWorker(settings, store, mail_sink=flaky)
    assert await worker.drain_one_pending_external_delivery() is True

    st1 = client.get(
        f"/internal/external/ext-brief/deliveries/{dkey}",
        headers={"Authorization": f"Bearer {_PUB_TOKEN}"},
    ).json()
    assert st1["state"] == "failed"
    assert st1["retryable"] is True

    # Retry before backoff elapses -> skipped; after backoff -> succeeds WITH attachment!
    assert await worker.drain_one_retryable_delivery(datetime.now(timezone.utc)) is False
    future = datetime.now(timezone.utc) + timedelta(minutes=5)
    assert await worker.drain_one_retryable_delivery(future) is True
    assert len(flaky.sent) == 1
    assert flaky.sent[0]["attachments"] == ["report.pdf"]

    st2 = client.get(
        f"/internal/external/ext-brief/deliveries/{dkey}",
        headers={"Authorization": f"Bearer {_PUB_TOKEN}"},
    ).json()
    assert st2["state"] == "sent"


@pytest.mark.asyncio
async def test_mcp_parity_and_ui_source_fields(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = Store(settings.db_path)
    store.upsert_person("alice", email="alice@example.test", display_name="Alice")
    ext = store.sync_curated_briefs(
        [
            BriefDefinition(
                slug="ext-brief",
                title="External Brief",
                description="External desc",
                visibility=Visibility.CURATED,
                archetype=Archetype.TOPIC,
                sources=[SourceSpec(kind="external", per_person=True)],
                schedule=ScheduleConfig(
                    schedule_label="07:00 your time",
                    cadence_labels={"all": "All", "slot_a": "Est", "slot_b": "Final"},
                ),
            )
        ]
    )[0]
    store.upsert_brief_sample(ext.id, subject="Sample Subject", rendered_html="<p>Sample</p>")

    mcp = create_mcp(settings, store)
    tok = person_context.set("alice")
    try:
        async with Client(mcp) as client:
            listed = json.loads((await client.call_tool("briefs_list", {})).content[0].text)
            row = listed["briefs"][0]
            assert row["schedule_label"] == "07:00 your time"
            assert row["cadence_labels"] == {"all": "All", "slot_a": "Est", "slot_b": "Final"}
            assert row["has_sample"] is True

            # Sample fallback in briefs_read_report
            sample_read = json.loads(
                (await client.call_tool("briefs_read_report", {"slug": "ext-brief"}))
                .content[0]
                .text
            )
            assert sample_read["is_sample"] is True
            assert sample_read["subject"] == "Sample Subject"

            # Create personal brief with multi-slot minutes, lookback_days, gauge_labels
            created = json.loads(
                (
                    await client.call_tool(
                        "briefs_create",
                        {
                            "title": "My Gauge",
                            "archetype": "gauge",
                            "source_kind": "x_topics",
                            "queries": [{"key": "q1", "query": "GPU supply"}],
                            "slots": [{"hour": 8, "minute": 30}, {"hour": 20, "minute": 15}],
                            "lookback_days": 5,
                            "gauge_labels": ["hot", "warm", "cold"],
                        },
                    )
                )
                .content[0]
                .text
            )
            slug = created["brief"]["slug"]
            assert created["brief"]["lookback_days"] == 5
            assert created["brief"]["editorial"]["gauge_labels"] == ["hot", "warm", "cold"]
            assert created["brief"]["schedule"]["slots"][0]["minute"] == 30

            # Trigger manual run via MCP
            trig = json.loads(
                (await client.call_tool("briefs_trigger", {"slug": slug})).content[0].text
            )
            assert trig["ok"] is True
            assert trig["state"] == "queued"
    finally:
        person_context.reset(tok)

    # Web UI editor renders multi-source composer tiles for all personal adapters
    app = create_app(
        settings,
        store,
        identity_override=lambda _req: {"sub": "alice", "email": "alice@example.test"},
    )
    web = TestClient(app, base_url="https://briefs.example.test")
    editor = web.get("/?view=new")
    assert editor.status_code == 200
    assert 'data-source-tile="newsclip"' in editor.text
    assert 'data-source-tile="xai_web"' in editor.text
    assert 'data-source-tile="podcast"' in editor.text
    assert 'data-source-tile="x_topics"' in editor.text
    assert 'data-source-tile="x_handles"' in editor.text
    assert "data-composer-config=" in editor.text


@pytest.mark.asyncio
async def test_review_hardening_invariants(tmp_path: Path) -> None:
    """Regression proofs for P1 review findings: atomic attachments, strict 3-state sink,
    list+mail_get SentItems reconciliation, and personal-only rate-limited briefs_trigger.
    """
    settings = _settings(tmp_path)
    store = Store(settings.db_path)
    store.upsert_person("alice", email="alice@example.test", display_name="Alice")
    ext = store.sync_curated_briefs(
        [
            BriefDefinition(
                slug="ext-brief",
                title="External Brief",
                visibility=Visibility.CURATED,
                archetype=Archetype.TOPIC,
                sources=[SourceSpec(kind="external", per_person=True)],
            ),
            BriefDefinition(
                slug="curated-x",
                title="Curated X",
                visibility=Visibility.CURATED,
                archetype=Archetype.PEOPLE_THEMES,
                sources=[SourceSpec(kind="x_handles", handles=["alice"])],
            ),
        ]
    )[0]
    store.upsert_subscription(ext.id, "alice", enabled=True)

    # 1. Invalid attachment rejects atomically without poisoning slot_key
    app = create_app(settings, store, identity_override=lambda _req: None)
    client = TestClient(app, base_url="https://briefs.example.test")
    bad = client.post(
        "/internal/external/ext-brief/publish",
        headers={"Authorization": f"Bearer {_PUB_TOKEN}"},
        json={
            "person_sub": "alice",
            "item_key": "2026-11-28:atomic",
            "subject": "Bad Att",
            "rendered_html": "<p>x</p>",
            "deliver": True,
            "attachments": [
                {
                    "filename": "bad.pdf",
                    "content_type": "application/pdf",
                    "content_base64": "!!!not-base64!!!",
                }
            ],
        },
    )
    assert bad.status_code == 400
    assert store.list_runs_for_person("alice", brief_slug="ext-brief") == []

    # Corrected publish with the same item_key succeeds cleanly
    good = client.post(
        "/internal/external/ext-brief/publish",
        headers={"Authorization": f"Bearer {_PUB_TOKEN}"},
        json={
            "person_sub": "alice",
            "item_key": "2026-11-28:atomic",
            "subject": "Good Att",
            "rendered_html": "<p>x</p>",
            "deliver": True,
            "attachments": [
                {
                    "filename": "good.pdf",
                    "content_type": "application/pdf",
                    "content_base64": base64.b64encode(b"%PDF-1.4 ok").decode("ascii"),
                }
            ],
        },
    )
    assert good.status_code == 200
    assert good.json()["delivery_queued"] is True

    # 2. HTTP 500 and graph_unavailable without not_submitted MUST raise SendOutcomeUnknown
    for resp_obj in (
        httpx.Response(500, text="boom"),
        httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": "1",
                "result": {
                    "isError": True,
                    "structuredContent": {"status": "error", "code": "graph_unavailable"},
                },
            },
        ),
    ):
        sink = MCPMailSink(
            MailSettings(sink="mcp_mail", mcp_url="http://mail.test/mcp", mcp_bearer_token="t"),
            transport=httpx.MockTransport(lambda _r, r=resp_obj: r),
        )
        with pytest.raises(SendOutcomeUnknown):
            await sink.send(
                to="a@example.test", subject="S", html_body="<p>x</p>", delivery_key="k1"
            )

    # 3. lookup_sent_batch handles list mail_search + strict mail_get args + camelCase internetMessageId
    wire_key = MCPMailSink._wire_delivery_key("r9:u1")
    get_arg_keys: list[set[str]] = []

    def search_and_get(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode())
        name = body["params"]["name"]
        if name == "mail_sent_delivery_keys":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "isError": True,
                        "content": [
                            {"type": "text", "text": "Unknown tool: mail_sent_delivery_keys"}
                        ],
                    },
                },
            )
        if name == "mail_search":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "content": [{"type": "text", "text": json.dumps([{"id": "msg-42"}])}]
                    },
                },
            )
        get_arg_keys.append(set(body["params"]["arguments"].keys()))
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {
                    "structuredContent": {
                        "id": "msg-42",
                        "internetMessageId": "<msg-42@test>",
                        "delivery_key": wire_key,
                    }
                },
            },
        )

    sink_get = MCPMailSink(
        MailSettings(sink="mcp_mail", mcp_url="http://mail.test/mcp", mcp_bearer_token="t"),
        transport=httpx.MockTransport(search_and_get),
    )
    assert await sink_get.lookup_sent_batch(delivery_keys=["r9:u1", "r9:missing"]) == {
        "r9:u1": "<msg-42@test>"
    }
    assert get_arg_keys == [{"mailbox", "message_id"}]

    # 4. briefs_trigger refuses curated briefs (personal-only)
    mcp = create_mcp(settings, store)
    tok = person_context.set("alice")
    try:
        async with Client(mcp) as mclient:
            with pytest.raises(Exception, match="personal"):
                await mclient.call_tool("briefs_trigger", {"slug": "curated-x"})
    finally:
        person_context.reset(tok)


@pytest.mark.asyncio
async def test_audit_fixes_narrow_reconcile_post_send_invariant_and_pause_dates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typing import Any

    from signal_briefs.store.database import StoreError

    store = Store(tmp_path / "audit.db")
    store.upsert_person(subject="alice", email="alice@example.test", default_timezone="UTC")
    brief = BriefDefinition(
        slug="ext-audit",
        title="Audit",
        visibility=Visibility.CURATED,
        sources=[SourceSpec(kind="external", per_person=True)],
        schedule=ScheduleConfig(mode="immediate"),
    )
    store.sync_curated_briefs([brief])
    stored = store.get_brief_by_slug("ext-audit")
    assert stored is not None
    store.upsert_subscription(stored.id, "alice", enabled=True)

    # 1. Narrow mail_sent_delivery_keys primary path
    wk = MCPMailSink._wire_delivery_key("r10:alice")
    seen_tools: list[str] = []

    def narrow_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode())
        seen_tools.append(body["params"]["name"])
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"structuredContent": {"found": {wk: "<narrow@test>"}}},
            },
        )

    sink = MCPMailSink(
        MailSettings(sink="mcp_mail", mcp_url="http://mail.test/mcp", mcp_bearer_token="t"),
        transport=httpx.MockTransport(narrow_handler),
    )
    assert await sink.lookup_sent_batch(delivery_keys=["r10:alice"]) == {
        "r10:alice": "<narrow@test>"
    }
    assert seen_tools == ["mail_sent_delivery_keys"]

    # 2. Post-send finalize_delivery error & unclassified send error preserve `possibly_sent`
    pub1 = store.publish_external_run(
        brief_id=stored.id,
        person_sub="alice",
        recipient_email="alice@example.test",
        item_key="k-postsend",
        subject="S1",
        rendered_html="<p>1</p>",
        deliver=True,
    )
    settings = Settings(data_dir=tmp_path, mail=MailSettings(sink="noop"))
    worker = BriefWorker(settings, store, mail_sink=NoopSink())
    real_finalize = store.finalize_delivery

    def fail_on_sent(*, delivery_key: str, state: str, **kwargs: Any) -> None:
        if state == "sent":
            raise RuntimeError("sqlite database is locked")
        real_finalize(delivery_key=delivery_key, state=state, **kwargs)

    monkeypatch.setattr(store, "finalize_delivery", fail_on_sent)
    assert await worker.drain_one_pending_external_delivery() is True
    st1 = store.get_external_delivery_status(stored.id, pub1["delivery_key"])
    assert st1 is not None and st1["state"] == "possibly_sent"

    monkeypatch.setattr(store, "finalize_delivery", real_finalize)

    class _ExplodingSink:
        async def send(self, **_kwargs: Any) -> str:
            raise RuntimeError("unexpected post-send boom")

    pub2 = store.publish_external_run(
        brief_id=stored.id,
        person_sub="alice",
        recipient_email="alice@example.test",
        item_key="k-unclassified",
        subject="S2",
        rendered_html="<p>2</p>",
        deliver=True,
    )
    worker2 = BriefWorker(settings, store, mail_sink=_ExplodingSink())  # type: ignore[arg-type]
    assert await worker2.drain_one_pending_external_delivery() is True
    st2 = store.get_external_delivery_status(stored.id, pub2["delivery_key"])
    assert st2 is not None and st2["state"] == "possibly_sent"

    # 3. Strict YYYY-MM-DD validation on pause_until / global_pause_until + defensive evaluation
    from signal_briefs.models import subscriber_should_receive

    with pytest.raises(StoreError, match="pause_until"):
        store.upsert_subscription(stored.id, "alice", enabled=True, pause_until="tomorrow")
    with pytest.raises(StoreError, match="pause_until"):
        store.upsert_subscription(stored.id, "alice", enabled=True, pause_until="2026-02-30")
    with pytest.raises(StoreError, match="global_pause_until"):
        store.update_person_settings("alice", timezone_name="UTC", global_pause_until="next week")

    ok, reason = subscriber_should_receive(
        {"enabled": True, "email": "alice@example.test", "pause_until": "tomorrow"},
        slot_key_name="all",
        now_utc=datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc),
        is_quiet=False,
    )
    assert ok is True and reason == ""


@pytest.mark.asyncio
async def test_reconcile_aged_unsent_draft_requeues_and_logs_timeout_type(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    store = Store(tmp_path / "reconcile_drafts.db")
    store.upsert_person(subject="alice", email="alice@example.test", default_timezone="UTC")
    brief = BriefDefinition(
        slug="ext-draft-heal",
        title="Draft Heal",
        visibility=Visibility.CURATED,
        sources=[SourceSpec(kind="external", per_person=True)],
        schedule=ScheduleConfig(mode="immediate"),
    )
    store.sync_curated_briefs([brief])
    stored = store.get_brief_by_slug("ext-draft-heal")
    assert stored is not None
    store.upsert_subscription(stored.id, "alice", enabled=True)

    # Publish 3 items and put all 3 into possibly_sent aged 10 minutes ago
    now = datetime.now(timezone.utc)
    ten_min_ago = (now - timedelta(minutes=10)).isoformat()
    fresh_draft_ts = (now - timedelta(seconds=30)).isoformat()
    aged_draft_ts = (now - timedelta(minutes=5)).isoformat()

    keys: list[str] = []
    for idx in range(3):
        pub = store.publish_external_run(
            brief_id=stored.id,
            person_sub="alice",
            recipient_email="alice@example.test",
            item_key=f"item-{idx}",
            subject=f"S{idx}",
            rendered_html=f"<p>{idx}</p>",
            deliver=True,
        )
        dk = f"{pub['run_id']}:alice"
        keys.append(dk)
        with store.connect(immediate=True) as conn:
            conn.execute(
                "UPDATE deliveries SET state = 'possibly_sent', created_at = ? WHERE delivery_key = ?",
                (ten_min_ago, dk),
            )

    k_aged, k_fresh, k_absent = keys
    wk_aged = MCPMailSink._wire_delivery_key(k_aged)
    wk_fresh = MCPMailSink._wire_delivery_key(k_fresh)

    sent_retries: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode())
        name = body["params"]["name"]
        if name == "mail_sent_delivery_keys":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "structuredContent": {
                            "found": {},
                            "unsent_drafts": {
                                wk_aged: {"created_at": aged_draft_ts},
                                wk_fresh: {"created_at": fresh_draft_ts},
                            },
                        }
                    },
                },
            )
        if name == "mail_send":
            sent_retries.append(body["params"]["arguments"]["delivery_key"])
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "structuredContent": {
                            "status": "sent",
                            "internet_message_id": "<healed@test>",
                        }
                    },
                },
            )
        raise AssertionError(f"unexpected tool {name}")

    sink = MCPMailSink(
        MailSettings(sink="mcp_mail", mcp_url="http://mail.test/mcp", mcp_bearer_token="t"),
        transport=httpx.MockTransport(handler),
    )
    settings = Settings(data_dir=tmp_path)
    worker = BriefWorker(settings, store, mail_sink=sink)

    reconciled = await worker.reconcile_possibly_sent(now_utc=now)
    assert reconciled == 1

    # Aged draft transitioned to failed+retryable; fresh draft and absent stay possibly_sent
    def _row(dk: str) -> dict[str, object]:
        with store.connect() as conn:
            r = conn.execute(
                "SELECT state, retryable FROM deliveries WHERE delivery_key = ?", (dk,)
            ).fetchone()
            assert r is not None
            return dict(r)

    assert _row(k_aged) == {"state": "failed", "retryable": 1}
    assert _row(k_fresh)["state"] == "possibly_sent"
    assert _row(k_absent)["state"] == "possibly_sent"

    # Retry drain sends the aged draft cleanly
    assert await worker.drain_one_retryable_delivery(now_utc=now) is True
    assert sent_retries == [wk_aged]
    assert _row(k_aged)["state"] == "sent"

    # Transport timeout logs exception class name (never blank err=)
    def timeout_handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("")

    timeout_sink = MCPMailSink(
        MailSettings(sink="mcp_mail", mcp_url="http://mail.test/mcp", mcp_bearer_token="t"),
        transport=httpx.MockTransport(timeout_handler),
    )
    with caplog.at_level(logging.WARNING, logger="signal_briefs.delivery.mail"):
        found, drafts = await timeout_sink.reconcile_batch(delivery_keys=[k_fresh])
    assert (found, drafts) == ({}, {})
    assert any("ReadTimeout" in rec.message for rec in caplog.records)
