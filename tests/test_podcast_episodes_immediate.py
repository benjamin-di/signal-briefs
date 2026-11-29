"""End-to-end tests for immediate per-episode podcast passthrough delivery."""

from __future__ import annotations

import base64
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient

from signal_briefs.config import MailSettings, PodcastSettings, Settings
from signal_briefs.delivery.mail import MAX_ATTACHMENTS_BYTES, MCPMailSink, MailNotSent
from signal_briefs.models import (
    Archetype,
    BriefDefinition,
    MailAttachment,
    ScheduleConfig,
    SourceSpec,
    Visibility,
)
from signal_briefs.sources import PodcastAdapter, SourceRegistry
from signal_briefs.store import Store
from signal_briefs.web import create_app
from signal_briefs.worker import BriefWorker


def _make_immediate_brief(
    shows: list[str] | None = None, attach_transcript: bool = True
) -> BriefDefinition:
    return BriefDefinition(
        slug="podcast-episodes",
        title="Podcast Episodes",
        description="Individual podcast episodes in classic format as soon as they finish.",
        visibility=Visibility.CURATED,
        archetype=Archetype.TOPIC,
        sources=SourceSpec(kind="podcast", shows=shows or []),
        schedule=ScheduleConfig(
            mode="immediate",
            poll_interval_minutes=5,
            attach_transcript=attach_transcript,
        ),
        lookback_days=7,
    )


def test_schedule_config_backward_compat_and_immediate_validation() -> None:
    # Old 0.8.x schedule_json without mode/poll_interval_minutes/attach_transcript loads cleanly.
    legacy = ScheduleConfig.model_validate_json(
        '{"timezone":"Asia/Hong_Kong","slots":[{"key":"slot_a","hour":8,"minute":0,"label":"AM"}],"day_pattern":"daily"}'
    )
    assert legacy.mode == "slots"
    assert legacy.poll_interval_minutes == 5
    assert legacy.attach_transcript is True

    # Immediate mode requires a single podcast or external source.
    with pytest.raises(ValueError, match="single podcast or external source"):
        BriefDefinition(
            slug="bad-immediate",
            title="Bad Immediate",
            visibility=Visibility.PERSONAL,
            archetype=Archetype.TOPIC,
            sources=SourceSpec(kind="x_handles", handles=["alice"]),
            schedule=ScheduleConfig(mode="immediate"),
        )


@pytest.mark.asyncio
async def test_mcp_mail_sink_forwards_attachments_and_enforces_size_cap() -> None:
    sent_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent_payloads.append(json.loads(request.content.decode()))
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": "1",
                "result": {"structuredContent": {"ok": True, "internet_message_id": "<msg-1>"}},
            },
        )

    sink = MCPMailSink(
        MailSettings(sink="mcp_mail", mcp_url="http://ben365-mcp:8000/mcp", mcp_bearer_token="tok"),
        transport=httpx.MockTransport(handler),
    )
    small_b64 = base64.b64encode(b"# Clean transcript\n").decode("ascii")
    huge_b64 = base64.b64encode(b"x" * (MAX_ATTACHMENTS_BYTES + 1024)).decode("ascii")

    await sink.send(
        to="reader@example.com",
        subject="[Podcast] Show — Ep 1 (30m)",
        html_body="<p>Summary</p>",
        delivery_key="run1:sub1",
        attachments=[
            MailAttachment(
                filename="ep1.md",
                content_type="text/markdown; charset=utf-8",
                content_base64=small_b64,
            ),
        ],
    )
    args = sent_payloads[0]["params"]["arguments"]
    assert len(args["attachments"]) == 1
    assert args["attachments"][0]["filename"] == "ep1.md"
    assert args["attachments"][0]["content_base64"] == small_b64

    with pytest.raises(MailNotSent, match="exceeds total limit"):
        await sink.send(
            to="reader@example.com",
            subject="[Podcast] Show — Ep 1 (30m)",
            html_body="<p>Summary</p>",
            delivery_key="run1:sub2",
            attachments=[
                MailAttachment(
                    filename="ep1.md",
                    content_type="text/markdown; charset=utf-8",
                    content_base64=small_b64,
                ),
                MailAttachment(
                    filename="huge.md",
                    content_type="text/markdown; charset=utf-8",
                    content_base64=huge_b64,
                ),
            ],
        )
    assert len(sent_payloads) == 1


@pytest.mark.asyncio
async def test_immediate_worker_watermark_fanout_dedup_resend_and_preview(tmp_path: Path) -> None:
    store = Store(tmp_path / "briefs.db")
    store.upsert_person("sub-alice", email="alice@example.com", display_name="Alice")
    synced = store.sync_curated_briefs([_make_immediate_brief()])
    brief = synced[0]
    store.upsert_subscription(brief.id, "sub-alice", enabled=True)

    # Mutable state for mocked podcast-digest-mcp
    recent_episodes: list[dict[str, Any]] = [
        {
            "guid": "ep-existing",
            "feed_url": "https://feeds.example/show.rss",
            "show": "Alpha Show",
            "title": "Already Archived",
            "published_at": "2026-11-26T10:00:00+00:00",
            "emailed_at": "2026-11-26T12:00:00+00:00",
            "duration_seconds": 1800,
            "url": "https://cdn.example/existing.mp3",
            "summary": "",
        }
    ]
    envelopes: dict[str, dict[str, Any]] = {
        "ep-existing": {
            "ok": True,
            "found": True,
            "show": "Alpha Show",
            "title": "Already Archived",
            "guid": "ep-existing",
            "feed_url": "https://feeds.example/show.rss",
            "url": "https://cdn.example/existing.mp3",
            "published_at": "2026-11-26T10:00:00+00:00",
            "emailed_at": "2026-11-26T12:00:00+00:00",
            "duration_seconds": 1800,
            "subject": "[Podcast] Alpha Show — Already Archived (30m)",
            "body_html": "<!DOCTYPE html><html><body><div class='pd-wrap'>Archived HTML</div></body></html>",
            "summary_text": "Archived summary",
            "attachments": [],
        },
        "ep-new-1": {
            "ok": True,
            "found": True,
            "show": "Alpha Show",
            "title": "First Fresh Episode",
            "guid": "ep-new-1",
            "feed_url": "https://feeds.example/show.rss",
            "url": "https://cdn.example/new1.mp3",
            "published_at": "2026-11-27T01:00:00+00:00",
            "emailed_at": "2026-11-27T02:00:00+00:00",
            "duration_seconds": 1920,
            "subject": "[Podcast] Alpha Show — First Fresh Episode (32m)",
            "body_html": "<!DOCTYPE html><html><body><div class='pd-wrap'>Fresh 1 HTML</div></body></html>",
            "summary_text": "Fresh 1 summary",
            "attachments": [
                {
                    "filename": "alpha-fresh-1.md",
                    "content_type": "text/markdown; charset=utf-8",
                    "content_base64": base64.b64encode(b"# Transcript 1\n").decode("ascii"),
                }
            ],
        },
        "ep-new-2": {
            "ok": True,
            "found": True,
            "show": "Beta Show",
            "title": "Second Fresh Episode",
            "guid": "ep-new-2",
            "feed_url": "https://feeds.example/beta.rss",
            "url": "https://cdn.example/new2.mp3",
            "published_at": "2026-11-27T03:00:00+00:00",
            "emailed_at": "2026-11-27T04:00:00+00:00",
            "duration_seconds": 2700,
            "subject": "[Podcast] Beta Show — Second Fresh Episode (45m)",
            "body_html": "<!DOCTYPE html><html><body><div class='pd-wrap'>Fresh 2 HTML</div></body></html>",
            "summary_text": "Fresh 2 summary",
            "attachments": [
                {
                    "filename": "beta-fresh-2.md",
                    "content_type": "text/markdown; charset=utf-8",
                    "content_base64": base64.b64encode(b"# Transcript 2\n").decode("ascii"),
                }
            ],
        },
    }

    recent_calls: list[dict[str, Any]] = []

    def podcast_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        if request.url.path == "/api/episodes/recent":
            recent_calls.append(body)
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "available": True,
                    "count": len(recent_episodes),
                    "episodes": recent_episodes,
                },
            )
        if request.url.path == "/api/episodes/followers":
            return httpx.Response(
                200,
                json={"ok": True, "follows_enabled": False, "followers": [], "matched_feed_id": ""},
            )
        if request.url.path == "/api/episodes/envelope":
            env = envelopes.get(body["guid"])
            if env is None:
                return httpx.Response(404, json={"ok": False, "found": False, "error": "not found"})
            out = dict(env)
            if not body.get("include_attachments", True):
                out["attachments"] = []
            return httpx.Response(200, json=out)
        raise AssertionError(f"unexpected path: {request.url.path}")

    mail_calls: list[dict[str, Any]] = []
    fail_next_mail = {"flag": False}

    def mail_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode())
        mail_calls.append(payload["params"]["arguments"])
        if fail_next_mail["flag"]:
            fail_next_mail["flag"] = False
            return httpx.Response(429, text="temporary rate limit before send")
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": "1",
                "result": {"structuredContent": {"ok": True, "internet_message_id": "<ok>"}},
            },
        )

    settings = Settings(data_dir=tmp_path)
    registry = SourceRegistry()
    registry.register(
        PodcastAdapter(
            PodcastSettings(url="http://podcast-digest-mcp:8000", bearer_token="tok"),
            transport=httpx.MockTransport(podcast_handler),
        )
    )
    mail_sink = MCPMailSink(
        MailSettings(
            sink="mcp_mail", mcp_url="http://ben365-mcp:8000/mcp", mcp_bearer_token="mtok"
        ),
        transport=httpx.MockTransport(mail_handler),
    )
    worker = BriefWorker(settings, store, registry=registry, mail_sink=mail_sink)

    # 1. Non-interval minute (:03) does not poll
    t_skip = datetime(2026, 11, 27, 10, 3, tzinfo=timezone.utc)
    assert await worker.tick_scheduled(t_skip) == 0
    assert len(recent_calls) == 0

    # 2. First poll (:05) seeds watermark and sends 0 emails (no flood!)
    t0 = datetime(2026, 11, 27, 10, 5, tzinfo=timezone.utc)
    assert await worker.tick_scheduled(t0) == 0
    assert len(mail_calls) == 0
    assert recent_calls[-1]["delivered_only"] is True
    assert recent_calls[-1]["include_summary"] is False
    assert store.list_runs_for_person("sub-alice") == []

    # 3. Empty subsequent poll creates 0 runs and 0 emails
    t1 = datetime(2026, 11, 27, 10, 10, tzinfo=timezone.utc)
    assert await worker.tick_scheduled(t1) == 0
    assert store.list_runs_for_person("sub-alice") == []

    # 4. Two new episodes arrive (newest-first from API) -> delivered oldest-first!
    recent_episodes.insert(
        0,
        {
            "guid": "ep-new-1",
            "feed_url": "https://feeds.example/show.rss",
            "show": "Alpha Show",
            "title": "First Fresh Episode",
            "published_at": "2026-11-27T01:00:00+00:00",
            "emailed_at": "2026-11-27T02:00:00+00:00",
            "duration_seconds": 1920,
            "url": "https://cdn.example/new1.mp3",
            "summary": "",
        },
    )
    recent_episodes.insert(
        0,
        {
            "guid": "ep-new-2",
            "feed_url": "https://feeds.example/beta.rss",
            "show": "Beta Show",
            "title": "Second Fresh Episode",
            "published_at": "2026-11-27T03:00:00+00:00",
            "emailed_at": "2026-11-27T04:00:00+00:00",
            "duration_seconds": 2700,
            "url": "https://cdn.example/new2.mp3",
            "summary": "",
        },
    )
    # Force first delivery to fail so we can test `resend_failed_deliveries` re-attaching transcript
    fail_next_mail["flag"] = True
    t2 = datetime(2026, 11, 27, 10, 15, tzinfo=timezone.utc)
    assert await worker.tick_scheduled(t2) == 2
    assert len(mail_calls) == 2
    assert mail_calls[0]["subject"] == "[Podcast] Alpha Show — First Fresh Episode (32m)"
    assert mail_calls[0]["attachments"][0]["filename"] == "alpha-fresh-1.md"
    assert mail_calls[1]["subject"] == "[Podcast] Beta Show — Second Fresh Episode (45m)"
    assert mail_calls[1]["attachments"][0]["filename"] == "beta-fresh-2.md"

    # 5. Re-running tick sends 0 duplicates (idempotent via seen_items + item:<key> unique index)
    assert await worker.tick_scheduled(datetime(2026, 11, 27, 10, 20, tzinfo=timezone.utc)) == 0
    assert len(mail_calls) == 2

    # 6. Resend failed delivery re-fetches and sends the transcript attachment
    runs = store.list_runs_for_person("sub-alice")
    failed_run = next(r for r in runs if "First Fresh Episode" in r["subject"])
    resend_summary = await worker.resend_failed_deliveries(failed_run["run_id"])
    assert resend_summary == {"attempted": 1, "sent": 1, "unknown": 0, "failed": 0}
    assert len(mail_calls) == 3
    assert mail_calls[2]["attachments"][0]["filename"] == "alpha-fresh-1.md"

    # 7. Live Preview renders newest episode verbatim without sending mail
    preview_run_id = store.enqueue_preview_run(brief.id, "sub-alice")
    assert await worker.process_one_preview() is True
    preview_run = store.get_run(preview_run_id, viewer_sub="sub-alice")
    assert preview_run is not None
    assert preview_run["state"] == "completed"
    assert preview_run["subject"] == "[Podcast] Beta Show — Second Fresh Episode (45m)"
    assert "Fresh 2 HTML" in str(preview_run["rendered_html"])
    assert len(mail_calls) == 3


def test_web_ui_immediate_brief_card_hides_cadence_radios(tmp_path: Path) -> None:
    store = Store(tmp_path / "briefs.db")
    store.upsert_person("sub-bob", email="bob@example.com", display_name="Bob")
    store.sync_curated_briefs([_make_immediate_brief()])
    settings = Settings(data_dir=tmp_path)
    app = create_app(
        settings,
        store,
        identity_override=lambda _req: {
            "sub": "sub-bob",
            "email": "bob@example.com",
            "name": "Bob",
        },
    )
    client = TestClient(app, base_url="http://localhost")
    resp = client.get("/connections/?view=briefs")
    assert resp.status_code == 200
    assert "Podcast Episodes" in resp.text
    assert "As episodes finish (every 5 min)" in resp.text
    assert "<legend>Cadence</legend>" not in resp.text
    assert "skip empty emails on quiet windows" not in resp.text
