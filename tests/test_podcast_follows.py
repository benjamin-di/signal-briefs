"""Tests for follow-aware podcast briefs, person_id MCP persistence, per-person podcast-daily, and UI pills."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient

from signal_briefs.config import PodcastSettings, ServeSettings, Settings
from signal_briefs.models import (
    Archetype,
    BriefCitation,
    BriefDefinition,
    ScheduleConfig,
    ScheduleSlot,
    SourceSpec,
    Tone,
    TopSignal,
    TopicBrief,
    Visibility,
)
from signal_briefs.sources import PodcastAdapter, SourceRegistry
from signal_briefs.store import Store
from signal_briefs.web import create_app
from signal_briefs.worker import BriefWorker


class _RecordingMailSink:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send(
        self,
        *,
        to: str,
        subject: str,
        html_body: str,
        delivery_key: str,
        attachments: Any = None,
    ) -> str:
        self.sent.append(
            {
                "to": to,
                "subject": subject,
                "html_body": html_body,
                "delivery_key": delivery_key,
                "attachments": attachments,
            }
        )
        return f"mail-{len(self.sent)}"


class _CountingLLM:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        schema: type[TopicBrief],
    ) -> tuple[TopicBrief, str, bool]:
        self.calls.append({"system": system_prompt, "user": user_prompt})
        # Extract the first https:// URL from the prompt so verify_citations keeps it.
        import re

        m = re.search(r"https://cdn\.example/[A-Za-z0-9._-]+", user_prompt)
        url = m.group(0) if m else "https://cdn.example/default.mp3"
        brief = TopicBrief(
            executive_summary=f"Call #{len(self.calls)} synthesis",
            top_signal=[
                TopSignal(
                    headline=f"Signal from call {len(self.calls)}",
                    rationale="Grounded in podcast summary.",
                    citation=BriefCitation(author="Podcast", url=url, tone=Tone.NEUTRAL),
                )
            ],
            subject_themes=["podcasts"],
        )
        return brief, "mock-llm", False


def _make_podcast_daily() -> BriefDefinition:
    return BriefDefinition(
        slug="podcast-daily",
        title="Podcast Daily",
        description="Daily digest of your followed podcasts.",
        visibility=Visibility.CURATED,
        archetype=Archetype.TOPIC,
        sources=SourceSpec(kind="podcast"),
        schedule=ScheduleConfig(
            timezone="UTC",
            mode="slots",
            slots=[ScheduleSlot(key="slot_a", hour=8, minute=0, label="AM")],
        ),
        lookback_days=7,
    )


def _make_podcast_episodes() -> BriefDefinition:
    return BriefDefinition(
        slug="podcast-episodes",
        title="Podcast Episodes",
        description="Per-episode podcast summaries as they finish.",
        visibility=Visibility.CURATED,
        archetype=Archetype.TOPIC,
        sources=SourceSpec(kind="podcast"),
        schedule=ScheduleConfig(
            mode="immediate",
            poll_interval_minutes=5,
            attach_transcript=False,
        ),
        lookback_days=7,
    )


def test_mcp_persists_person_id_and_active_subscribers_returns_it(tmp_path: Path) -> None:
    store = Store(tmp_path / "briefs.db")
    brief = store.sync_curated_briefs([_make_podcast_daily()])[0]
    token = "t" * 40
    settings = Settings(
        data_dir=tmp_path,
        serve=ServeSettings(
            public_url="http://localhost:8080",
            allowed_hosts=("localhost", "127.0.0.1", "testserver"),
            mcp_bearer_token=token,
            mcp_person_header="X-Fleet-Person",
        ),
    )
    app = create_app(settings, store)

    with TestClient(app, base_url="http://localhost") as client:
        # 1. MCP call with X-Fleet-Person persists person_id on people table.
        resp = client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {token}",
                "X-Fleet-Subject": "sub-alice",
                "X-Fleet-Person": "person-alice",
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "briefs_list", "arguments": {}},
            },
        )
        assert resp.status_code == 200
        person = store.get_person("sub-alice")
        assert person is not None
        assert person["person_id"] == "person-alice"

        # 2. Subsequent MCP call WITHOUT X-Fleet-Person must NOT clobber non-empty person_id.
        resp2 = client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {token}",
                "X-Fleet-Subject": "sub-alice",
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "briefs_list", "arguments": {}},
            },
        )
        assert resp2.status_code == 200
        person_after = store.get_person("sub-alice")
        assert person_after is not None
        assert person_after["person_id"] == "person-alice"

    store.upsert_person("sub-alice", email="alice@example.com")
    store.upsert_subscription(brief.id, "sub-alice", enabled=True)
    subs = store.active_subscribers(brief.id)
    assert len(subs) == 1
    assert subs[0]["person_sub"] == "sub-alice"
    assert subs[0]["person_id"] == "person-alice"


@pytest.mark.asyncio
async def test_podcast_episodes_follow_filtered_and_fails_closed(tmp_path: Path) -> None:
    store = Store(tmp_path / "briefs.db")
    store.upsert_person("sub-a", email="a@example.com", person_id="pid-a")
    store.upsert_person("sub-b", email="b@example.com", person_id="pid-b")
    brief = store.sync_curated_briefs([_make_podcast_episodes()])[0]
    store.upsert_subscription(brief.id, "sub-a", enabled=True)
    store.upsert_subscription(brief.id, "sub-b", enabled=True)

    # Seed watermark so new episodes are delivered immediately.
    store.record_seen_keys(brief.id, ["podcast:watermark"])

    fail_followers = {"flag": False}
    episodes_payload = [
        {
            "guid": "ep-show-2",
            "feed_url": "https://feeds.example/show2.rss",
            "show": "Show Two",
            "title": "Episode Two",
            "published_at": "2026-11-29T02:00:00+00:00",
            "emailed_at": "2026-11-29T02:30:00+00:00",
            "duration_seconds": 1800,
            "url": "https://cdn.example/show2.mp3",
            "summary": "",
        },
        {
            "guid": "ep-show-1",
            "feed_url": "https://feeds.example/show1.rss",
            "show": "Show One",
            "title": "Episode One",
            "published_at": "2026-11-29T01:00:00+00:00",
            "emailed_at": "2026-11-29T01:30:00+00:00",
            "duration_seconds": 1800,
            "url": "https://cdn.example/show1.mp3",
            "summary": "",
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        if request.url.path == "/api/episodes/recent":
            return httpx.Response(200, json={"ok": True, "episodes": episodes_payload})
        if request.url.path == "/api/episodes/followers":
            if fail_followers["flag"]:
                return httpx.Response(503, text="upstream unavailable")
            if body["show"] == "Show One":
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "follows_enabled": True,
                        # pid-b follows too, but starred other shows only.
                        "followers": ["pid-a", "pid-b"],
                        "email_followers": ["pid-a"],
                        "matched_feed_id": "feed-1",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "follows_enabled": True,
                    "followers": ["pid-b"],
                    "matched_feed_id": "feed-2",
                },
            )
        if request.url.path == "/api/episodes/envelope":
            guid = body["guid"]
            show = "Show One" if guid == "ep-show-1" else "Show Two"
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "found": True,
                    "show": show,
                    "title": f"Title {guid}",
                    "guid": guid,
                    "feed_url": body["feed_url"],
                    "url": f"https://cdn.example/{guid}.mp3",
                    "published_at": "2026-11-29T01:00:00+00:00",
                    "duration_seconds": 1800,
                    "subject": f"[Podcast] {show} — {guid}",
                    "body_html": f"<p>{show}</p>",
                    "summary_text": f"{show} summary",
                    "attachments": [],
                },
            )
        raise AssertionError(f"unexpected path: {request.url.path}")

    registry = SourceRegistry()
    registry.register(
        PodcastAdapter(
            PodcastSettings(url="http://podcast.local", bearer_token="tok"),
            transport=httpx.MockTransport(handler),
        )
    )
    mail_sink = _RecordingMailSink()
    worker = BriefWorker(Settings(data_dir=tmp_path), store, registry=registry, mail_sink=mail_sink)

    # 1. Network/HTTP error on /api/episodes/followers must fail closed: 0 runs claimed, 0 seen recorded, 0 mail.
    fail_followers["flag"] = True
    t0 = datetime(2026, 11, 29, 10, 5, tzinfo=timezone.utc)
    assert await worker.tick_scheduled(t0) == 0
    assert mail_sink.sent == []
    assert store.list_runs_for_person("sub-a") == []
    assert store.load_seen_keys(brief.id, 30) == {"podcast:watermark"}

    # 2. Recovery: Show One goes only to A, Show Two goes only to B.
    fail_followers["flag"] = False
    t1 = datetime(2026, 11, 29, 10, 10, tzinfo=timezone.utc)
    assert await worker.tick_scheduled(t1) == 2
    assert len(mail_sink.sent) == 2
    by_to = {m["to"]: m["subject"] for m in mail_sink.sent}
    assert by_to == {
        "a@example.com": "[Podcast] Show One — ep-show-1",
        "b@example.com": "[Podcast] Show Two — ep-show-2",
    }

    # 3. Shared History (recipient_sub=None) is browsable by both, while scope=emailed stays clean (no suppressed rows!).
    runs_b = store.list_runs_for_person("sub-b")
    assert len(runs_b) == 2
    show1_run = next(r for r in runs_b if "Show One" in r["subject"])
    assert store.get_delivery_for_run(show1_run["run_id"], "sub-b") is None
    emailed_b, _ = store.list_history_runs("sub-b", scope="emailed")
    assert len(emailed_b) == 1
    assert "Show Two" in emailed_b[0]["subject"]


@pytest.mark.asyncio
async def test_podcast_daily_per_person_llm_dedup_isolation_and_seen_migration(
    tmp_path: Path,
) -> None:
    # Also verify schema migration from legacy idx_runs_scheduled_slot (without recipient_sub).
    db_path = tmp_path / "briefs.db"
    store = Store(db_path)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("DROP INDEX idx_runs_scheduled_slot")
        conn.execute(
            "CREATE UNIQUE INDEX idx_runs_scheduled_slot ON runs (brief_id, slot_key) WHERE trigger = 'scheduled'"
        )
    # Re-open Store -> should migrate idx_runs_scheduled_slot to include recipient_sub.
    store = Store(db_path)

    store.upsert_person("sub-a", email="a@example.com", person_id="pid-a")
    store.upsert_person("sub-b", email="b@example.com", person_id="pid-b")
    store.upsert_person("sub-c", email="c@example.com", person_id="pid-c")
    store.upsert_person("sub-zero", email="zero@example.com", person_id="pid-zero")
    brief = store.sync_curated_briefs([_make_podcast_daily()])[0]
    for sub in ("sub-a", "sub-b", "sub-c", "sub-zero"):
        store.upsert_subscription(brief.id, sub, enabled=True)

    # Pre-seed legacy brief-level seen_items with an already-sent episode to verify no 7-day cold-start flood.
    from signal_briefs.sources.podcast import _podcast_item_key

    legacy_key = _podcast_item_key("ep-legacy", "https://cdn.example/legacy.mp3")
    store.record_seen_keys(brief.id, [legacy_key])

    recent_calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/follows/summary":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "follows_enabled": True,
                    "total_library": 10,
                    "by_person": {
                        "pid-a": {"followed_count": 2, "feed_ids": ["f1", "f2"]},
                        "pid-b": {"followed_count": 2, "feed_ids": ["f1", "f2"]},
                        "pid-c": {"followed_count": 1, "feed_ids": ["f3"]},
                        "pid-zero": {"followed_count": 0, "feed_ids": []},
                    },
                    "podcasts_url": "https://podcasts.example",
                },
            )
        if request.url.path == "/api/episodes/recent":
            body = json.loads(request.content.decode())
            recent_calls.append(body)
            fb = body.get("followed_by")
            if fb in {"pid-a", "pid-b"}:
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "follow_fingerprint": "fp-ab",
                        "followed_count": 2,
                        "total_library_count": 10,
                        "episodes": [
                            {
                                "guid": "ep-legacy",
                                "show": "Show One",
                                "title": "Legacy Already Seen",
                                "url": "https://cdn.example/legacy.mp3",
                                "summary": "Should be filtered out by migrated seen_items.",
                            },
                            {
                                "guid": "ep-ab-1",
                                "show": "Show One",
                                "title": "Fresh AB Episode",
                                "url": "https://cdn.example/ab1.mp3",
                                "summary": "Fresh insights for A and B.",
                            },
                        ],
                    },
                )
            if fb == "pid-c":
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "follow_fingerprint": "fp-c",
                        "followed_count": 1,
                        "total_library_count": 10,
                        "episodes": [
                            {
                                "guid": "ep-c-1",
                                "show": "Show Three",
                                "title": "Fresh C Episode",
                                "url": "https://cdn.example/c1.mp3",
                                "summary": "Fresh insights for C only.",
                            },
                        ],
                    },
                )
            raise AssertionError(f"unexpected followed_by={fb!r}")
        raise AssertionError(f"unexpected path: {request.url.path}")

    registry = SourceRegistry()
    registry.register(
        PodcastAdapter(
            PodcastSettings(url="http://podcast.local", bearer_token="tok"),
            transport=httpx.MockTransport(handler),
        )
    )
    llm = _CountingLLM()
    mail_sink = _RecordingMailSink()
    worker = BriefWorker(
        Settings(data_dir=tmp_path),
        store,
        registry=registry,
        llm=llm,  # type: ignore[arg-type]
        mail_sink=mail_sink,
    )

    due_time = datetime(2026, 11, 29, 8, 0, tzinfo=timezone.utc)
    ran = await worker.tick_scheduled(due_time)
    assert ran == 3  # A, B, C ran; zero-follows skipped cleanly!

    # A & B shared 1 LLM call, C got 1 LLM call -> 2 LLM calls total!
    assert len(llm.calls) == 2
    # Legacy episode was NOT sent to LLM (migrated seen_items prevented cold-start flood).
    assert all("Legacy Already Seen" not in c["user"] for c in llm.calls)

    # Each of A, B, C got exactly 1 email; sub-zero got 0.
    recipients = sorted(m["to"] for m in mail_sink.sent)
    assert recipients == ["a@example.com", "b@example.com", "c@example.com"]

    # Runs are strictly isolated per recipient_sub and slot_key retains `:slot_a`!
    runs_a = store.list_runs_for_person("sub-a")
    runs_b = store.list_runs_for_person("sub-b")
    runs_c = store.list_runs_for_person("sub-c")
    runs_zero = store.list_runs_for_person("sub-zero")
    assert len(runs_a) == 1 and runs_a[0]["slot_key"] == "2026-11-29:slot_a"
    assert len(runs_b) == 1 and runs_b[0]["slot_key"] == "2026-11-29:slot_a"
    assert len(runs_c) == 1 and runs_c[0]["slot_key"] == "2026-11-29:slot_a"
    assert runs_zero == []
    assert len({runs_a[0]["run_id"], runs_b[0]["run_id"], runs_c[0]["run_id"]}) == 3

    # Re-running the same slot is idempotent (0 new runs).
    assert await worker.tick_scheduled(due_time) == 0

    # Live Preview of curated podcast-daily passes requester's person_id as followed_by.
    preview_id = store.enqueue_preview_run(brief.id, "sub-c")
    assert await worker.process_one_preview() is True
    assert recent_calls[-1]["followed_by"] == "pid-c"
    preview_run = store.get_run(preview_id, viewer_sub="sub-c")
    assert preview_run is not None and preview_run["state"] == "completed"


@pytest.mark.asyncio
async def test_personal_podcast_brief_follows_when_shows_empty(tmp_path: Path) -> None:
    store = Store(tmp_path / "briefs.db")
    store.upsert_person("sub-alice", email="alice@example.com", person_id="pid-alice")

    brief_empty_shows = store.create_personal_brief(
        "sub-alice",
        BriefDefinition(
            slug="my-podcasts-followed",
            title="My Followed Podcasts",
            owner_sub="sub-alice",
            visibility=Visibility.PERSONAL,
            archetype=Archetype.TOPIC,
            sources=SourceSpec(kind="podcast", shows=[]),
        ),
    )
    brief_explicit_shows = store.create_personal_brief(
        "sub-alice",
        BriefDefinition(
            slug="my-podcasts-explicit",
            title="Explicit Shows",
            owner_sub="sub-alice",
            visibility=Visibility.PERSONAL,
            archetype=Archetype.TOPIC,
            sources=SourceSpec(kind="podcast", shows=["Show Alpha"]),
        ),
    )

    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode()))
        return httpx.Response(200, json={"ok": True, "episodes": []})

    registry = SourceRegistry()
    registry.register(
        PodcastAdapter(
            PodcastSettings(url="http://podcast.local", bearer_token="tok"),
            transport=httpx.MockTransport(handler),
        )
    )
    worker = BriefWorker(
        Settings(data_dir=tmp_path),
        store,
        registry=registry,
        llm=_CountingLLM(),  # type: ignore[arg-type]
        mail_sink=_RecordingMailSink(),
    )

    now = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
    r1 = store.claim_scheduled_run(brief_empty_shows.id, "2026-11-29:slot_a")
    assert r1 is not None
    await worker.execute_brief_run(brief_empty_shows, run_id=r1, label="AM", now_utc=now)
    assert captured[-1].get("followed_by") == "pid-alice"
    assert "shows" not in captured[-1]

    r2 = store.claim_scheduled_run(brief_explicit_shows.id, "2026-11-29:slot_a")
    assert r2 is not None
    await worker.execute_brief_run(brief_explicit_shows, run_id=r2, label="AM", now_utc=now)
    assert captured[-1].get("shows") == ["Show Alpha"]
    assert "followed_by" not in captured[-1]


def test_briefs_ui_renders_podcast_follow_pills(tmp_path: Path) -> None:
    store = Store(tmp_path / "briefs.db")
    store.upsert_person("sub-a", email="a@example.com", display_name="Alice", person_id="pid-a")
    store.upsert_person(
        "sub-zero", email="z@example.com", display_name="Zero", person_id="pid-zero"
    )
    store.sync_curated_briefs([_make_podcast_daily(), _make_podcast_episodes()])

    def summary_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/follows/summary"
        return httpx.Response(
            200,
            json={
                "ok": True,
                "follows_enabled": True,
                "total_library": 12,
                "by_person": {
                    "pid-a": {"followed_count": 4, "feed_ids": ["f1", "f2", "f3", "f4"]},
                    "pid-zero": {"followed_count": 0, "feed_ids": []},
                },
                "podcasts_url": "https://podcasts.example/library",
            },
        )

    settings = Settings(
        data_dir=tmp_path,
        podcast=PodcastSettings(
            url="http://podcast.local",
            bearer_token="tok",
            public_url="https://fallback.example",
        ),
    )

    # User A (4 of 12 shows followed) -> neutral pill with Manage podcasts link.
    app_a = create_app(
        settings,
        store,
        identity_override=lambda _req: {
            "sub": "sub-a",
            "email": "a@example.com",
            "name": "Alice",
            "person_id": "pid-a",
        },
        podcast_transport=httpx.MockTransport(summary_handler),
    )
    resp_a = TestClient(app_a, base_url="http://localhost").get("/?view=briefs")
    assert resp_a.status_code == 200
    assert "Following 4 of 12 shows" in resp_a.text
    assert 'href="https://podcasts.example/library"' in resp_a.text
    assert "Manage podcasts ↗" in resp_a.text
    assert "won&#x27;t email until you follow a show" not in resp_a.text

    # User Zero (0 of 12 shows followed) -> amber warning pill.
    app_zero = create_app(
        settings,
        store,
        identity_override=lambda _req: {
            "sub": "sub-zero",
            "email": "z@example.com",
            "name": "Zero",
            "person_id": "pid-zero",
        },
        podcast_transport=httpx.MockTransport(summary_handler),
    )
    resp_z = TestClient(app_zero, base_url="http://localhost").get("/?view=briefs")
    assert resp_z.status_code == 200
    assert "badge warn signal-follow-pill" in resp_z.text
    assert "Following 0 of 12 shows — won't email until you follow a show" in resp_z.text
    assert "Manage podcasts ↗" in resp_z.text


@pytest.mark.asyncio
async def test_podcast_daily_fails_closed_on_summary_error_and_manual_run_scopes_to_requester(
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / "briefs.db")
    store.upsert_person("sub-a", email="a@example.com", display_name="Alice", person_id="pid-a")
    store.upsert_person("sub-b", email="b@example.com", display_name="Bob", person_id="pid-b")
    store.sync_curated_briefs([_make_podcast_daily()])
    brief = store.get_brief_by_slug("podcast-daily")
    assert brief is not None
    store.upsert_subscription(brief.id, "sub-a", enabled=True)
    store.upsert_subscription(brief.id, "sub-b", enabled=True)

    # 1. Fail-closed on tick_scheduled when /api/follows/summary returns 503
    def err_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/follows/summary":
            return httpx.Response(503, json={"ok": False})
        raise AssertionError(f"unexpected call {request.url.path}")

    reg_err = SourceRegistry()
    reg_err.register(
        PodcastAdapter(
            PodcastSettings(url="http://podcast.local", bearer_token="tok"),
            transport=httpx.MockTransport(err_handler),
        )
    )
    mail_err = _RecordingMailSink()
    llm_err = _CountingLLM()
    worker_err = BriefWorker(
        Settings(data_dir=tmp_path),
        store,
        registry=reg_err,
        llm=llm_err,  # type: ignore[arg-type]
        mail_sink=mail_err,
    )
    ran = await worker_err.tick_scheduled(datetime(2026, 11, 29, 0, 0, tzinfo=timezone.utc))
    assert ran == 0
    assert llm_err.calls == []
    assert mail_err.sent == []

    # 2. Manual run scopes to requester's followed shows and delivers ONLY to requester
    recent_calls: list[dict[str, Any]] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/follows/summary":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "follows_enabled": True,
                    "total_library": 2,
                    "by_person": {"pid-a": {"followed_count": 1, "feed_ids": ["f1"]}},
                },
            )
        if request.url.path == "/api/episodes/recent":
            body = json.loads(request.content.decode())
            recent_calls.append(body)
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "follow_fingerprint": "fp-a",
                    "episodes": [
                        {
                            "guid": "g1",
                            "feed_url": "https://feeds.example.com/a.xml",
                            "show": "Show Alpha",
                            "title": "Ep 1",
                            "url": "https://cdn.example/ep1",
                            "summary": "Summary 1",
                        }
                    ],
                },
            )
        raise AssertionError(f"unexpected path {request.url.path}")

    reg_ok = SourceRegistry()
    reg_ok.register(
        PodcastAdapter(
            PodcastSettings(url="http://podcast.local", bearer_token="tok"),
            transport=httpx.MockTransport(ok_handler),
        )
    )
    mail_ok = _RecordingMailSink()
    llm_ok = _CountingLLM()
    worker_ok = BriefWorker(
        Settings(data_dir=tmp_path),
        store,
        registry=reg_ok,
        llm=llm_ok,  # type: ignore[arg-type]
        mail_sink=mail_ok,
    )
    with store.connect(immediate=True) as conn:
        conn.execute(
            """
            INSERT INTO runs (
                run_id, brief_id, slot_key, trigger, requested_by, recipient_sub,
                state, subject, created_at
            ) VALUES (?, ?, 'manual:test', 'manual', 'sub-a', 'sub-a', 'queued', '', ?)
            """,
            ("run-manual-1", brief.id, datetime.now(timezone.utc).isoformat()),
        )
    processed = await worker_ok.process_one_manual_run()
    assert processed is True
    assert recent_calls and recent_calls[0].get("followed_by") == "pid-a"
    assert [m["to"] for m in mail_ok.sent] == ["a@example.com"]
