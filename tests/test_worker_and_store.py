"""Tests for SQLite store isolation, quotas, scheduling, fan-out, durable delivery, and worker jobs."""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from signal_briefs.config import LLMSettings, MailSettings, PodcastSettings, Settings, XAISettings
from signal_briefs.delivery import MCPMailSink, NoopSink, SendOutcomeUnknown
from signal_briefs.llm import LLMClient
from signal_briefs.models import (
    Archetype,
    BriefDefinition,
    DayPattern,
    ScheduleConfig,
    ScheduleSlot,
    SlotMode,
    SourceSpec,
    TopicQuerySpec,
    Visibility,
)
from signal_briefs.sources import default_registry
from signal_briefs.store import PermissionDeniedError, QuotaExceededError, Store
from signal_briefs.worker import BriefWorker


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        archive_root=tmp_path / "archive",
        xai=XAISettings(api_key="test-xai"),
        llm=LLMSettings(api_key="test-llm", model="test-model"),
    )


def _mock_xai_transport() -> httpx.MockTransport:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "B200 availability remains tight at $5.50/hr.",
                                "annotations": [
                                    {
                                        "type": "url_citation",
                                        "url": "https://x.com/operator/status/777777",
                                        "title": "1",
                                    }
                                ],
                            }
                        ],
                    }
                ]
            },
        )

    return httpx.MockTransport(handler)


def _mock_gauge_llm_transport() -> httpx.MockTransport:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "output_text": json.dumps(
                    {
                        "gauge": {
                            "state": "tight",
                            "direction": "stable",
                            "one_line": "B200 spot at $5.50/hr.",
                        },
                        "top_signal": [
                            {
                                "headline": "B200 $5.50/hr",
                                "rationale": "Direct operator print",
                                "citation": {
                                    "author": "operator",
                                    "url": "https://x.com/operator/status/777777",
                                    "tone": "bullish",
                                },
                            }
                        ],
                        "metric_bullets": [],
                        "evidence_for": [],
                        "evidence_against": [],
                        "jargon": [],
                        "tickers": ["$NVDA"],
                        "subject_themes": ["B200"],
                        "failed_sources": [],
                        "n_new": 1,
                    }
                )
            },
        )

    return httpx.MockTransport(handler)


def test_idle_queue_queries_skip_completed_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(tmp_path / "test.db")
    store.init_schema()
    statements: list[str] = []
    transactions: list[bool] = []
    connect = store.connect

    @contextmanager
    def traced_connect(*, immediate: bool = False):
        transactions.append(immediate)
        with connect(immediate=immediate) as conn:
            conn.set_trace_callback(statements.append)
            yield conn

    monkeypatch.setattr(store, "connect", traced_connect)
    assert not store.has_queued_scheduler_work()
    assert transactions == [False]
    assert store.claim_next_builder_job() is None
    assert store.claim_next_queued_preview() is None
    assert store.claim_next_queued_manual() is None
    assert store.claim_next_pending_external_delivery() is None
    assert store.claim_next_retryable_delivery() is None
    with connect() as conn:
        plans = [
            " ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql))
            for sql in statements
            if sql.strip().startswith("SELECT")
        ]
    assert len(plans) == 6
    assert "idx_builder_jobs_queued" in plans[0] and "idx_runs_queued" in plans[0]
    assert "idx_builder_jobs_queued" in plans[1]
    assert all("idx_runs_queued" in plan for plan in plans[2:4])
    assert "idx_deliveries_pending" in plans[4]
    assert "idx_deliveries_retryable" in plans[5]


def test_scheduler_checks_each_queue_without_claiming(tmp_path: Path) -> None:
    store = Store(tmp_path / "test.db")
    store.upsert_person("reader")
    brief = store.create_personal_brief(
        "reader",
        BriefDefinition(
            slug="updates",
            title="Updates",
            archetype=Archetype.PEOPLE_THEMES,
            sources=SourceSpec(kind="x_handles", handles=["h1"]),
        ),
    )
    assert not store.has_queued_scheduler_work()
    for enqueue, claim in (
        (lambda: store.enqueue_builder_job("reader", "Draft"), store.claim_next_builder_job),
        (lambda: store.enqueue_preview_run(brief.id, "reader"), store.claim_next_queued_preview),
        (lambda: store.enqueue_manual_run(brief.id, "reader"), store.claim_next_queued_manual),
    ):
        enqueue()
        assert store.has_queued_scheduler_work()
        assert claim() is not None
        assert not store.has_queued_scheduler_work()


@pytest.mark.parametrize("queued", [False, True])
async def test_scheduler_poll_preserves_order_and_housekeeping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, queued: bool
) -> None:
    settings = _make_settings(tmp_path)
    store = Store(settings.db_path)
    if queued:
        store.upsert_person("reader")
        store.enqueue_builder_job("reader", "Draft")
    worker = BriefWorker(settings, store, mail_sink=NoopSink())
    stop = asyncio.Event()
    calls = []

    def record(name: str):
        async def process() -> bool:
            calls.append(name)
            return True

        return process

    for job in ("builder_job", "preview", "manual_run"):
        monkeypatch.setattr(worker, f"process_one_{job}", record(job))

    async def scheduled(now: datetime, *, include_immediate: bool) -> int:
        calls.append("scheduled")
        stop.set()
        return 0

    monkeypatch.setattr(worker, "tick_scheduled", scheduled)
    await worker._scheduler_loop(stop, poll_seconds=1)
    expected = ["builder_job", "preview", "manual_run"] if queued else []
    assert calls == [*expected, "scheduled"]


def test_multi_user_isolation_and_quotas(tmp_path: Path) -> None:
    store = Store(tmp_path / "test.db")
    store.upsert_person("sub-a", email="a@example.com", display_name="Alice")
    store.upsert_person("sub-b", email="b@example.com", display_name="Bob")

    defn = BriefDefinition(
        slug="alice-brief",
        title="Alice Brief",
        archetype=Archetype.PEOPLE_THEMES,
        sources=SourceSpec(kind="x_handles", handles=["h1", "h2"]),
    )
    created = store.create_personal_brief("sub-a", defn, max_personal_briefs=1)

    # Bob cannot read, edit, delete, or preview Alice's personal brief.
    with pytest.raises(PermissionDeniedError):
        store.get_brief(created.id, viewer_sub="sub-b")
    with pytest.raises(PermissionDeniedError):
        store.delete_personal_brief("sub-b", created.id)
    with pytest.raises(PermissionDeniedError):
        store.enqueue_preview_run(created.id, "sub-b")

    # Alice hits personal brief cap.
    defn2 = BriefDefinition(
        slug="alice-brief-2",
        title="Alice Brief 2",
        archetype=Archetype.PEOPLE_THEMES,
        sources=SourceSpec(kind="x_handles", handles=["h3"]),
    )
    with pytest.raises(QuotaExceededError):
        store.create_personal_brief("sub-a", defn2, max_personal_briefs=1)


@pytest.mark.asyncio
async def test_shared_brief_fanout_and_possibly_sent_never_replays(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = Store(settings.db_path)
    store.upsert_person("sub-alice", email="alice@example.com")
    store.upsert_person("sub-bob", email="bob@example.com")
    store.upsert_person("sub-carol", email="carol@example.com")

    curated = store.sync_curated_briefs(
        [
            BriefDefinition(
                slug="compute-gauge",
                title="Compute Gauge",
                visibility=Visibility.CURATED,
                archetype=Archetype.GAUGE,
                sources=SourceSpec(
                    kind="x_topics",
                    queries=[TopicQuerySpec(key="prices", query="GPU prices")],
                ),
                schedule=ScheduleConfig(
                    timezone="UTC",
                    slots=[ScheduleSlot(key="slot_b", hour=19, minute=0, label="PM")],
                    day_pattern=DayPattern.DAILY,
                ),
                archive_target="x-compute-briefs",
            )
        ]
    )[0]

    # Alice receives normally; Bob is paused; Carol's send hits SendOutcomeUnknown.
    store.upsert_subscription(curated.id, "sub-alice", enabled=True, slot_mode=SlotMode.ALL)
    store.upsert_subscription(curated.id, "sub-bob", enabled=True, pause_until="2099-01-01")
    store.upsert_subscription(curated.id, "sub-carol", enabled=True, slot_mode=SlotMode.ALL)

    class FlakySink(NoopSink):
        async def send(
            self, *, to: str, subject: str, html_body: str, delivery_key: str
        ) -> str | None:
            if to == "carol@example.com":
                raise SendOutcomeUnknown("timeout after submit")
            return await super().send(
                to=to, subject=subject, html_body=html_body, delivery_key=delivery_key
            )

    sink = FlakySink()
    worker = BriefWorker(
        settings,
        store,
        registry=default_registry(settings.xai, transport=_mock_xai_transport(), retry_delay=0.0),
        llm=LLMClient(settings.llm, transport=_mock_gauge_llm_transport()),
        mail_sink=sink,
    )

    due_time = datetime(2026, 11, 27, 19, 0, tzinfo=timezone.utc)
    ran = await worker.tick_scheduled(due_time)
    assert ran == 1
    # Re-ticking the same slot must be a no-op (persistent slot claim).
    assert await worker.tick_scheduled(due_time) == 0

    # Alice got mail; Bob suppressed; Carol remains possibly_sent (never replayed).
    assert [m["to"] for m in sink.sent] == ["alice@example.com"]
    alice_d = store.recent_deliveries_for_person("sub-alice")[0]
    bob_d = store.recent_deliveries_for_person("sub-bob")[0]
    carol_d = store.recent_deliveries_for_person("sub-carol")[0]
    assert alice_d["state"] == "sent"
    assert bob_d["state"] == "suppressed"
    assert carol_d["state"] == "possibly_sent"

    # Attempting to re-record delivery intent for Carol's run returns False.
    assert (
        store.record_delivery_intent(
            run_id=carol_d["run_id"],
            person_sub="sub-carol",
            recipient_email="carol@example.com",
            delivery_key="retry-key",
        )
        is False
    )

    # Archive file was written with gauge_state frontmatter.
    archives = list((tmp_path / "archive" / "x-compute-briefs").glob("*.md"))
    assert len(archives) == 1
    assert "gauge_state: tight" in archives[0].read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_preview_does_not_mutate_seen_items_or_send_mail(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = Store(settings.db_path)
    store.upsert_person("sub-alice", email="alice@example.com")
    curated = store.sync_curated_briefs(
        [
            BriefDefinition(
                slug="compute-preview",
                title="Compute Preview",
                visibility=Visibility.CURATED,
                archetype=Archetype.GAUGE,
                sources=SourceSpec(
                    kind="x_topics",
                    queries=[TopicQuerySpec(key="prices", query="GPU prices")],
                ),
            )
        ]
    )[0]
    run_id = store.enqueue_preview_run(curated.id, "sub-alice")

    sink = NoopSink()
    worker = BriefWorker(
        settings,
        store,
        registry=default_registry(settings.xai, transport=_mock_xai_transport(), retry_delay=0.0),
        llm=LLMClient(settings.llm, transport=_mock_gauge_llm_transport()),
        mail_sink=sink,
    )
    assert await worker.process_one_preview() is True
    assert sink.sent == []
    assert store.load_seen_keys(curated.id, lookback_days=2) == set()
    run = store.get_run(run_id, viewer_sub="sub-alice")
    assert run is not None
    assert run["state"] == "completed"
    assert "Compute Preview" in run["rendered_html"]


@pytest.mark.asyncio
async def test_preview_falls_back_to_recent_seen_items_instead_of_quiet_window(
    tmp_path: Path,
) -> None:
    """Live preview on a recently-run brief should synthesize recent items, not return a quiet stub."""
    settings = _make_settings(tmp_path)
    store = Store(settings.db_path)
    store.upsert_person("sub-alice", email="alice@example.com")
    curated = store.sync_curated_briefs(
        [
            BriefDefinition(
                slug="compute-preview-seen",
                title="Compute Preview Seen",
                visibility=Visibility.CURATED,
                archetype=Archetype.GAUGE,
                sources=SourceSpec(
                    kind="x_topics",
                    queries=[TopicQuerySpec(key="prices", query="GPU prices")],
                ),
                schedule=ScheduleConfig(
                    timezone="UTC",
                    slots=[ScheduleSlot(key="slot_b", hour=19, minute=0, label="PM")],
                    day_pattern=DayPattern.DAILY,
                ),
            )
        ]
    )[0]
    store.upsert_subscription(curated.id, "sub-alice", enabled=True, slot_mode=SlotMode.ALL)

    sink = NoopSink()
    worker = BriefWorker(
        settings,
        store,
        registry=default_registry(settings.xai, transport=_mock_xai_transport(), retry_delay=0.0),
        llm=LLMClient(settings.llm, transport=_mock_gauge_llm_transport()),
        mail_sink=sink,
    )

    # 1. Scheduled run processes the item and records it as seen.
    due_time = datetime(2026, 11, 27, 19, 0, tzinfo=timezone.utc)
    assert await worker.tick_scheduled(due_time) == 1
    assert len(sink.sent) == 1
    seen_before = store.load_seen_keys(curated.id, lookback_days=2)
    assert len(seen_before) == 1

    # 2. A subsequent non-preview run with the same item respects dedup and stays quiet.
    quiet_run_id = store.claim_scheduled_run(curated.id, "2026-11-28:slot_b")
    assert quiet_run_id is not None
    quiet_res = await worker.execute_brief_run(
        curated,
        run_id=quiet_run_id,
        label="PM",
        now_utc=datetime(2026, 11, 28, 19, 0, tzinfo=timezone.utc),
        preview=False,
    )
    assert quiet_res["state"] == "quiet"

    # 3. Live preview falls back to the recent window's items instead of a useless quiet stub.
    preview_run_id = store.enqueue_preview_run(curated.id, "sub-alice")
    assert await worker.process_one_preview() is True
    preview_run = store.get_run(preview_run_id, viewer_sub="sub-alice")
    assert preview_run is not None
    assert preview_run["state"] == "completed"
    assert preview_run["n_new"] == 1
    assert preview_run["synth_provider"] != "quiet-short-circuit"
    assert "B200 $5.50/hr" in preview_run["rendered_html"]
    # Preview still does not send mail or mutate seen_keys.
    assert len(sink.sent) == 1
    assert store.load_seen_keys(curated.id, lookback_days=2) == seen_before


@pytest.mark.asyncio
async def test_builder_job_produces_validated_draft(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = Store(settings.db_path)
    store.upsert_person("sub-alice", email="alice@example.com")
    job_id = store.enqueue_builder_job(
        "sub-alice", "Track datacenter GPU rental pricing and easing"
    )

    def builder_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "output_text": json.dumps(
                    {
                        "title": "GPU Pricing Tracker",
                        "description": "Tracks GPU pricing and easing counter-signals.",
                        "archetype": "gauge",
                        "sources": {
                            "kind": "x_topics",
                            "queries": [
                                {
                                    "key": "prices",
                                    "query": "GPU $/hr prints",
                                    "is_counter_evidence": False,
                                },
                                {
                                    "key": "easing",
                                    "query": "GPU idle capacity",
                                    "is_counter_evidence": True,
                                },
                            ],
                            "excluded_handles": ["grok"],
                        },
                        "editorial": {"focus": "Track GPU rental supply and prices."},
                        "suggested_day_pattern": "daily",
                    }
                )
            },
        )

    worker = BriefWorker(
        settings,
        store,
        llm=LLMClient(settings.llm, transport=httpx.MockTransport(builder_handler)),
    )
    assert await worker.process_one_builder_job() is True
    job = store.get_builder_job(job_id, viewer_sub="sub-alice")
    assert job is not None
    assert job["state"] == "completed"
    draft = json.loads(job["draft_json"])
    assert draft["archetype"] == "gauge"
    assert isinstance(draft["sources"], list) and len(draft["sources"]) == 1
    assert any(q["is_counter_evidence"] for q in draft["sources"][0]["queries"])


@pytest.mark.asyncio
async def test_builder_job_supports_multi_source_and_preferred_sources(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = Store(settings.db_path)
    store.upsert_person("sub-alice", email="alice@example.com")
    job_id = store.enqueue_builder_job(
        "sub-alice",
        "Track semiconductor export controls and TSMC capex",
        preferred_sources=["newsclip", "xai_web"],
    )
    captured_prompts: list[dict[str, object]] = []

    def builder_handler(req: httpx.Request) -> httpx.Response:
        captured_prompts.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "output_text": json.dumps(
                    {
                        "title": "Semis & Export Controls",
                        "description": "Financial press and open web synthesis on chip capex.",
                        "archetype": "topic",
                        "sources": [
                            {
                                "kind": "newsclip",
                                "providers": ["ft", "wsj", "reuters"],
                                "queries": [
                                    {"key": "tsmc", "query": "TSMC Arizona capex"},
                                    {"key": "exports", "query": "semiconductor export controls"},
                                ],
                            },
                            {
                                "kind": "xai_web",
                                "queries": [
                                    {
                                        "key": "cowos",
                                        "query": "Primary-source updates on CoWoS packaging capacity",
                                    }
                                ],
                            },
                        ],
                        "editorial": {"focus": "Concrete capex figures and export rules."},
                        "suggested_day_pattern": "weekdays",
                        "suggested_lookback_days": 3,
                    }
                )
            },
        )

    worker = BriefWorker(
        settings,
        store,
        llm=LLMClient(settings.llm, transport=httpx.MockTransport(builder_handler)),
    )
    assert await worker.process_one_builder_job() is True
    job = store.get_builder_job(job_id, viewer_sub="sub-alice")
    assert job is not None and job["state"] == "completed"
    draft = json.loads(job["draft_json"])
    assert [s["kind"] for s in draft["sources"]] == ["newsclip", "xai_web"]
    assert draft["suggested_lookback_days"] == 3
    assert captured_prompts
    raw_req = json.dumps(captured_prompts[0])
    assert "newsclip" in raw_req and "xai_web" in raw_req
    assert "preferred_sources" in raw_req


@pytest.mark.asyncio
async def test_mcp_mail_sink_rejects_rpc_errors_and_marks_504_unknown() -> None:
    def err_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": "1", "error": {"code": -32000}})

    sink_err = MCPMailSink(
        MailSettings(sink="mcp_mail", mcp_url="http://mail.local/mcp"),
        transport=httpx.MockTransport(err_handler),
    )
    with pytest.raises(RuntimeError, match="JSON-RPC error"):
        await sink_err.send(
            to="a@example.com", subject="hi", html_body="<p>hi</p>", delivery_key="k1"
        )

    def tool_err_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": "1", "result": {"isError": True, "content": "denied"}},
        )

    sink_tool_err = MCPMailSink(
        MailSettings(sink="mcp_mail", mcp_url="http://mail.local/mcp"),
        transport=httpx.MockTransport(tool_err_handler),
    )
    with pytest.raises(RuntimeError, match="tool error"):
        await sink_tool_err.send(
            to="a@example.com", subject="hi", html_body="<p>hi</p>", delivery_key="k2"
        )

    def gw_timeout_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(504, text="gateway timeout")

    sink_504 = MCPMailSink(
        MailSettings(sink="mcp_mail", mcp_url="http://mail.local/mcp"),
        transport=httpx.MockTransport(gw_timeout_handler),
    )
    with pytest.raises(SendOutcomeUnknown):
        await sink_504.send(
            to="a@example.com", subject="hi", html_body="<p>hi</p>", delivery_key="k3"
        )


def test_preview_respects_daily_source_call_budget(tmp_path: Path) -> None:
    store = Store(tmp_path / "budget.db")
    store.upsert_person("sub-a", email="a@example.com")
    defn = BriefDefinition(
        slug="heavy",
        title="Heavy Brief",
        archetype=Archetype.PEOPLE_THEMES,
        sources=SourceSpec(kind="x_handles", handles=["h1", "h2", "h3", "h4", "h5"]),
    )
    created = store.create_personal_brief("sub-a", defn)
    with pytest.raises(QuotaExceededError, match="daily source call budget"):
        store.enqueue_preview_run(created.id, "sub-a", daily_source_call_budget=3)


@pytest.mark.asyncio
async def test_mcp_mail_sink_wire_contract_accept_and_html_body() -> None:
    captured: list[tuple[dict[str, str], dict]] = []

    def ben365_handler(req: httpx.Request) -> httpx.Response:
        if "application/json" not in req.headers.get("accept", ""):
            return httpx.Response(406, json={"error": "Not Acceptable"})
        body = json.loads(req.content)
        captured.append((dict(req.headers), body))
        args = body["params"]["arguments"]
        assert "body_html" not in args
        assert args["content_type"] == "HTML"
        assert args["body"] == "<p>hello</p>"
        import re

        assert re.fullmatch(r"[A-Za-z0-9_-]{1,128}", args["delivery_key"]), (
            f"invalid wire delivery_key: {args['delivery_key']!r}"
        )
        if args["delivery_key"] == "unknown-k":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": args["delivery_key"],
                    "result": {"structuredContent": {"ok": False, "outcome": "unknown"}},
                },
            )
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": args["delivery_key"],
                "result": {
                    "structuredContent": {"ok": True, "internet_message_id": "<msg-42@ben365>"}
                },
            },
        )

    sink = MCPMailSink(
        MailSettings(sink="mcp_mail", mcp_url="http://ben365-mcp:8000/mcp", mcp_bearer_token="tok"),
        transport=httpx.MockTransport(ben365_handler),
    )
    msg_id = await sink.send(
        to="a@example.com", subject="Test", html_body="<p>hello</p>", delivery_key="ok-k"
    )
    assert msg_id == "<msg-42@ben365>"
    assert "text/event-stream" in captured[0][0]["accept"]

    # Colon-delimited run:sub keys and >128-char keys are normalized deterministically.
    colon_key = "18a3a14a4b4a:5d9c7bfc-5323-5cf5-8f0f-de2e0d54cedc"
    assert (
        await sink.send(
            to="a@example.com", subject="Test", html_body="<p>hello</p>", delivery_key=colon_key
        )
        == "<msg-42@ben365>"
    )
    assert (
        await sink.send(
            to="a@example.com", subject="Test", html_body="<p>hello</p>", delivery_key=colon_key
        )
        == "<msg-42@ben365>"
    )
    assert (
        captured[1][1]["params"]["arguments"]["delivery_key"]
        == captured[2][1]["params"]["arguments"]["delivery_key"]
    )
    assert ":" not in captured[1][1]["params"]["arguments"]["delivery_key"]

    long_key = "run:" + ("x" * 200)
    assert (
        await sink.send(
            to="a@example.com", subject="Test", html_body="<p>hello</p>", delivery_key=long_key
        )
        == "<msg-42@ben365>"
    )
    assert len(captured[3][1]["params"]["arguments"]["delivery_key"]) <= 128

    with pytest.raises(SendOutcomeUnknown):
        await sink.send(
            to="a@example.com", subject="Test", html_body="<p>hello</p>", delivery_key="unknown-k"
        )


@pytest.mark.asyncio
async def test_reap_stale_running_catchup_schedule_and_quiet_short_circuit(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = Store(settings.db_path)
    store.upsert_person("sub-a", email="a@example.com")
    brief = store.sync_curated_briefs(
        [
            BriefDefinition(
                slug="catchup-brief",
                title="Catchup Brief",
                visibility=Visibility.CURATED,
                archetype=Archetype.TOPIC,
                sources=SourceSpec(
                    kind="x_topics",
                    queries=[TopicQuerySpec(key="q1", query="AI infrastructure")],
                ),
                schedule=ScheduleConfig(
                    timezone="UTC",
                    slots=[ScheduleSlot(key="slot_b", hour=19, minute=0, label="PM")],
                    day_pattern=DayPattern.DAILY,
                ),
            )
        ]
    )[0]

    # Orphaned running run & builder job are reaped cleanly on startup.
    orphaned_run = store.claim_scheduled_run(brief.id, "2026-11-26:slot_b")
    assert orphaned_run is not None
    job_id = store.enqueue_builder_job("sub-a", "Track memory prices")
    assert store.claim_next_builder_job() is not None
    r_cnt, j_cnt = store.reap_stale_running(max_age_minutes=0)
    assert (r_cnt, j_cnt) == (1, 1)
    assert store.get_run(orphaned_run)["state"] == "failed"  # type: ignore[index]
    assert store.get_builder_job(job_id, viewer_sub="sub-a")["state"] == "failed"  # type: ignore[index]

    # Catch-up window: missed 19:00 fires at 19:14 once, not again at 19:20, and LLM is skipped on quiet window.
    llm_calls = 0

    def counting_llm(_req: httpx.Request) -> httpx.Response:
        nonlocal llm_calls
        llm_calls += 1
        return httpx.Response(500, text="should not be called on quiet window")

    def quiet_xai(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {"type": "output_text", "text": "No posts found.", "annotations": []}
                        ],
                    }
                ]
            },
        )

    worker = BriefWorker(
        settings,
        store,
        registry=default_registry(
            settings.xai, transport=httpx.MockTransport(quiet_xai), retry_delay=0.0
        ),
        llm=LLMClient(settings.llm, transport=httpx.MockTransport(counting_llm)),
        mail_sink=NoopSink(),
    )
    assert await worker.tick_scheduled(datetime(2026, 11, 27, 19, 14, tzinfo=timezone.utc)) == 1
    assert await worker.tick_scheduled(datetime(2026, 11, 27, 19, 20, tzinfo=timezone.utc)) == 0
    assert llm_calls == 0
    latest = store.latest_run_for_brief(brief.id)
    assert latest is not None and latest["state"] == "quiet"
    assert latest["synth_provider"] == "quiet-short-circuit"


@pytest.mark.asyncio
async def test_resend_failed_deliveries_never_replays_possibly_sent(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = Store(settings.db_path)
    store.upsert_person("u1", email="u1@example.com")
    store.upsert_person("u2", email="u2@example.com")
    store.upsert_person("u3", email="u3@example.com")
    brief = store.sync_curated_briefs(
        [
            BriefDefinition(
                slug="resend-brief",
                title="Resend Brief",
                visibility=Visibility.CURATED,
                archetype=Archetype.TOPIC,
                sources=SourceSpec(kind="podcast"),
            )
        ]
    )[0]
    run_id = store.claim_scheduled_run(brief.id, "2026-11-27:slot_a")
    assert run_id is not None
    store.finish_run(run_id, state="completed", subject="Hello", rendered_html="<p>Hi</p>")
    assert store.record_delivery_intent(
        run_id=run_id,
        person_sub="u1",
        recipient_email="u1@example.com",
        delivery_key=f"{run_id}:u1",
    )
    store.finalize_delivery(delivery_key=f"{run_id}:u1", state="sent", mail_id="m1")
    assert store.record_delivery_intent(
        run_id=run_id,
        person_sub="u2",
        recipient_email="u2@example.com",
        delivery_key=f"{run_id}:u2",
    )  # stays possibly_sent
    assert store.record_delivery_intent(
        run_id=run_id,
        person_sub="u3",
        recipient_email="u3@example.com",
        delivery_key=f"{run_id}:u3",
    )
    store.finalize_delivery(delivery_key=f"{run_id}:u3", state="failed", error="406")

    sink = NoopSink()
    worker = BriefWorker(settings, store, mail_sink=sink)
    res = await worker.resend_failed_deliveries(run_id)
    assert res == {"attempted": 1, "sent": 1, "unknown": 0, "failed": 0}
    assert [m["to"] for m in sink.sent] == ["u3@example.com"]
    assert store.recent_deliveries_for_person("u2")[0]["state"] == "possibly_sent"
    assert store.recent_deliveries_for_person("u3")[0]["state"] == "sent"


@pytest.mark.asyncio
async def test_multisource_brief_fetches_both_and_blocks_curated_newsclip(tmp_path: Path) -> None:
    # Curated multi-source brief containing newsclip must be rejected.
    with pytest.raises(ValueError, match="newsclip briefs must be personal"):
        BriefDefinition(
            slug="bad-curated-multi",
            title="Bad Curated Multi",
            visibility=Visibility.CURATED,
            archetype=Archetype.TOPIC,
            sources=[
                SourceSpec(kind="podcast"),
                SourceSpec(kind="newsclip", queries=[TopicQuerySpec(key="q1", query="AI chips")]),
            ],
        )

    settings = _make_settings(tmp_path)
    store = Store(settings.db_path)
    store.upsert_person("alice", email="alice@example.com")
    brief = store.create_personal_brief(
        "alice",
        BriefDefinition(
            slug="alice-multi",
            title="Alice Multi",
            archetype=Archetype.TOPIC,
            lookback_days=7,
            sources=[
                SourceSpec(kind="x_handles", handles=["operator"]),
                SourceSpec(kind="podcast", shows=["Acquired"]),
            ],
        ),
    )

    pod_payloads: list[dict] = []

    def pod_handler(req: httpx.Request) -> httpx.Response:
        pod_payloads.append(json.loads(req.content))
        return httpx.Response(
            200,
            json={
                "ok": True,
                "episodes": [
                    {
                        "guid": "ep-1",
                        "show": "Acquired",
                        "title": "NVIDIA Deep Dive",
                        "url": "https://acquired.fm/episodes/nvidia",
                        "summary": "Deep dive on CUDA moat.",
                    }
                ],
            },
        )

    def topic_llm(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "output_text": json.dumps(
                    {
                        "top_signal": [
                            {
                                "headline": "CUDA + B200",
                                "rationale": "Cross-source signal",
                                "citation": {
                                    "author": "Acquired",
                                    "url": "https://acquired.fm/episodes/nvidia",
                                    "tone": "bullish",
                                },
                            }
                        ],
                        "developments": [],
                        "notable_takes": [],
                        "jargon": [],
                        "tickers": ["$NVDA"],
                        "subject_themes": ["CUDA"],
                        "failed_sources": [],
                        "n_new": 2,
                    }
                )
            },
        )

    worker = BriefWorker(
        settings,
        store,
        registry=default_registry(
            settings.xai,
            podcast_settings=PodcastSettings(url="http://podcast.local"),
            transport=_mock_xai_transport(),
            podcast_transport=httpx.MockTransport(pod_handler),
            retry_delay=0.0,
        ),
        llm=LLMClient(settings.llm, transport=httpx.MockTransport(topic_llm)),
        mail_sink=NoopSink(),
    )
    run_id = store.enqueue_preview_run(brief.id, "alice")
    assert await worker.process_one_preview() is True
    # Podcast adapter received 7-day lookback window (2026-11-20..2026-11-27 style).
    assert len(pod_payloads) == 1
    assert pod_payloads[0]["shows"] == ["Acquired"]
    run = store.get_run(run_id, viewer_sub="alice")
    assert run is not None and run["state"] == "completed"
    assert run["n_new"] == 2
    assert "@Acquired" not in run["rendered_html"]
    assert "Acquired</a>" in run["rendered_html"]
