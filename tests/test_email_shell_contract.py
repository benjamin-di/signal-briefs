"""Contract tests for the canonical email shell, dark-safe footer CSS, and Fragment-in-Shell API."""

from __future__ import annotations

from pathlib import Path

import pytest
from starlette.testclient import TestClient

from signal_briefs.config import MailSettings, PublisherSettings, ServeSettings, Settings
from signal_briefs.delivery import NoopSink
from signal_briefs.engine import render_email_html, render_external_shell
from signal_briefs.engine.footer import FOOTER_SLOT, compose_email_html, prepare_iframe_html
from signal_briefs.engine.lint import lint_email_html
from signal_briefs.models import (
    Archetype,
    AuthorEntry,
    BriefCitation,
    BriefDefinition,
    EvidenceBullet,
    GaugeBrief,
    GaugeReading,
    PeopleBrief,
    ProducerIdentity,
    RunFooter,
    ScheduleConfig,
    SlotMode,
    SourceSpec,
    Theme,
    Tone,
    TopSignal,
    TopicBrief,
    TopicQuerySpec,
    Visibility,
)
from signal_briefs.store import Store
from signal_briefs.web.app import create_app
from signal_briefs.worker.runner import BriefWorker, _render_podcast_episode_html


def _native_fixtures() -> list[tuple[BriefDefinition, PeopleBrief | GaugeBrief | TopicBrief]]:
    cite = BriefCitation(author="analyst", url="https://x.com/analyst/status/123", tone=Tone.BULL)
    people_def = BriefDefinition(
        slug="people-test",
        title="People Brief",
        archetype=Archetype.PEOPLE_THEMES,
        sources=SourceSpec(kind="x_handles", handles=["analyst"]),
    )
    people_brief = PeopleBrief(
        tickers=["NVDA", "TSM"],
        top_signal=[
            TopSignal(
                headline="CoWoS capacity doubles", rationale="Verified supply check", citation=cite
            )
        ],
        themes=[Theme(label="Packaging", summary="Lead times tightening", contributors=[cite])],
        per_author=[
            AuthorEntry(
                author="analyst",
                status="new_posts",
                posts=[EvidenceBullet(bullet="Wafer starts up 20%", citation=cite)],
            )
        ],
        n_new=2,
    )
    gauge_def = BriefDefinition(
        slug="gauge-test",
        title="Compute Gauge",
        archetype=Archetype.GAUGE,
        sources=SourceSpec(
            kind="x_topics",
            queries=[TopicQuerySpec(key="supply", query="gpu supply", is_counter_evidence=True)],
        ),
    )
    gauge_brief = GaugeBrief(
        tickers=["NVDA"],
        gauge=GaugeReading(
            state="tight", direction="tightening", one_line="Zero B200 spot capacity"
        ),
        top_signal=[
            TopSignal(headline="B200 sold out", rationale="12-month commit required", citation=cite)
        ],
        evidence_for=[EvidenceBullet(bullet="Spot $4.20/hr", citation=cite)],
        evidence_against=[],
        n_new=1,
    )
    topic_def = BriefDefinition(
        slug="topic-test",
        title="Topic Brief",
        archetype=Archetype.TOPIC,
        sources=SourceSpec(kind="podcast"),
    )
    topic_brief = TopicBrief(
        tickers=["AMD"],
        executive_summary="Inference demand is driving memory bandwidth bottlenecks across hyperscalers.",
        top_signal=[
            TopSignal(
                headline="HBM4 tape-out on track", rationale="Primary foundry note", citation=cite
            )
        ],
        developments=[
            Theme(
                label="HBM4",
                summary="Yields improving",
                bull_case="Faster ramp",
                bear_case="Power cost",
                contributors=[cite],
            )
        ],
        n_new=1,
    )
    return [(people_def, people_brief), (gauge_def, gauge_brief), (topic_def, topic_brief)]


def test_all_native_archetypes_share_canonical_v2_shell() -> None:
    prod = ProducerIdentity(service="signal-briefs", version="0.23.0", source_revision="a" * 40)
    footer = RunFooter(
        scope_summary="2 new · 1 source", coverage_note="Quiet: @silent", model="test"
    )
    for defn, brief in _native_fixtures():
        raw = render_email_html(
            defn,
            brief,
            label="AM",
            today="2026-11-29",
            n_new=2,
            n_seen=5,
            n_sources=1,
            model="test",
            run_id="run123",
        )
        assert "max-width:680px" in raw
        assert "<!--[if mso]>" in raw
        assert "#181a1d" in raw
        assert ".badge-info{" in raw
        assert ".badge-danger{" in raw
        assert "mso-hide:all" in raw
        assert FOOTER_SLOT in raw

        composed = compose_email_html(
            raw,
            run_id="run123",
            public_url="https://briefs.example.test",
            producer=prod,
            footer=footer,
        )
        assert FOOTER_SLOT not in composed
        assert 'class="briefs-caveat"' in composed
        # Native shell already has .briefs-caveat dark CSS; should not duplicate a second <style> tag.
        assert composed.count("<style>") == 1
        assert lint_email_html(raw) == []
        assert lint_email_html(composed) == []

        iframe = prepare_iframe_html(raw)
        assert FOOTER_SLOT not in iframe
        assert '<base target="_blank">' in iframe


def test_lint_email_html_catches_dark_mode_contrast_and_structural_defects() -> None:
    # 1. Valid external shell with .btn-primary passes both light and dark WCAG checks.
    good = render_external_shell(
        title="Weekly",
        body_html=(
            '<div class="card" style="background:#f8f9fb;padding:12px;">'
            '<p class="muted" style="color:#62676f;">Summary</p>'
            '<a class="btn-primary" href="https://example.test" '
            'style="background:#1a73e8;color:#ffffff;">Review now</a></div>'
        ),
        header={"kicker": "Weekly", "summary_line": "1 item"},
    )
    assert lint_email_html(good) == []

    # 2. Solid blue CTA without .btn-primary gets clobbered by dark a{color:#7ab4ff!important}.
    bad_cta = render_external_shell(
        title="Weekly",
        body_html=(
            '<a href="https://example.test" style="background:#1a73e8;color:#ffffff;">'
            "Review &amp; answer</a>"
        ),
    )
    cta_issues = lint_email_html(bad_cta)
    assert any("dark_low_contrast:a" in i for i in cta_issues), cta_issues

    # 3. Unthemed light background box in dark mode is flagged.
    bad_box = render_external_shell(
        title="Box",
        body_html='<div style="background:#f8fafc;padding:10px;"><p>Key developments</p></div>',
    )
    box_issues = lint_email_html(bad_box)
    assert any("dark_unthemed_light_bg:div" in i for i in box_issues), box_issues

    # 4. Unclosed HTML comment + missing MSO/dark/footer are flagged.
    broken = "<html><body><p>Hi</p><!-- unclosed"
    broken_issues = lint_email_html(broken)
    assert "unclosed_html_comment" in broken_issues
    assert "missing_dark_mode_css" in broken_issues
    assert "missing_mso_wrapper" in broken_issues
    assert "missing_footer_or_slot" in broken_issues


def test_compose_email_html_injects_dark_caveat_css_for_external_html() -> None:
    prod = ProducerIdentity(service="portfolio-news", version="1.0.0", source_revision="b" * 40)
    footer = RunFooter(scope_summary="3 stories", coverage_note="FT session unavailable")

    with_head = f"<!doctype html><html><head><title>Ext</title></head><body><p>Body</p>{FOOTER_SLOT}</body></html>"
    out_head = compose_email_html(with_head, run_id="r1", producer=prod, footer=footer)
    assert ".briefs-caveat{background:#302612!important" in out_head
    assert out_head.index(".briefs-caveat{") < out_head.index("</head>")

    headless = f"<!doctype html><html><body><p>Split</p>{FOOTER_SLOT}</body></html>"
    out_headless = compose_email_html(headless, run_id="r2", producer=prod, footer=footer)
    assert out_headless.startswith("<style>@media(prefers-color-scheme:dark){.briefs-caveat")
    assert FOOTER_SLOT not in out_headless


def test_render_external_shell_rejects_full_doc_and_script_tags() -> None:
    for bad in [
        "",
        "   ",
        "<!doctype html><p>hi</p>",
        "<html><body><p>hi</p></body></html>",
        "<p>ok</p><script>alert(1)</script>",
        "<iframe src='https://evil.test'></iframe>",
        "<p>ok</p></td></tr></table><!--[if mso]>",
        "<p>ok</p><!-- unclosed comment",
    ]:
        with pytest.raises(ValueError):
            render_external_shell(title="Test", body_html=bad)


def test_podcast_episode_html_wraps_summary_html_and_falls_back_to_body_html() -> None:
    wrapped = _render_podcast_episode_html(
        {
            "show": "Acquired",
            "title": "TSMC Deep Dive",
            "published_at": "2026-11-28T10:00:00Z",
            "duration_seconds": 5400,
            "subject": "[Podcast] Acquired — TSMC Deep Dive",
            "summary_html": "<h2>Key Takeaway</h2><p>Scale wins.</p>",
            "summary_text": "Key Takeaway: Scale wins.",
            "body_html": "<html><body>legacy</body></html>",
            "url": "https://example.test/ep/1",
        }
    )
    assert "max-width:680px" in wrapped
    assert "<!--[if mso]>" in wrapped
    assert "Podcast · Acquired" in wrapped
    assert "Released 2026-11-28 · 1h 30m" in wrapped
    assert "Listen to the episode ↗" in wrapped
    assert FOOTER_SLOT in wrapped

    fallback = _render_podcast_episode_html(
        {
            "show": "Acquired",
            "title": "Legacy",
            "body_html": "<html><body>legacy</body></html>",
        }
    )
    assert fallback == "<html><body>legacy</body></html>"


async def test_external_publish_and_sample_accept_body_html_fragment(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        serve=ServeSettings(
            public_url="https://briefs.example.test",
            allowed_hosts=("testserver", "briefs.example.test"),
        ),
        mail=MailSettings(sink="noop"),
        publishers=(
            PublisherSettings(
                name="split-updates",
                bearer_token="s" * 40,
                allowed_slugs=("split-updates",),
            ),
        ),
    )
    store = Store(settings.db_path)
    store.init_schema()
    defn = BriefDefinition(
        slug="split-updates",
        visibility=Visibility.CURATED,
        title="Split Updates",
        archetype=Archetype.TOPIC,
        sources=[SourceSpec(kind="external", per_person=True)],
        schedule=ScheduleConfig(mode="immediate"),
    )
    store.sync_curated_briefs([defn])
    saved = store.get_brief_by_slug("split-updates")
    assert saved is not None
    store.upsert_person(
        subject="user-1",
        email="user1@example.test",
        display_name="User One",
        person_id="user1",
    )
    store.upsert_subscription(
        brief_id=saved.id,
        person_sub="user-1",
        enabled=True,
        slot_mode=SlotMode.ALL,
        weekdays_only=False,
        pause_until="",
        skip_quiet=False,
    )

    app = create_app(
        settings,
        store=store,
        identity_override=lambda _req: {
            "sub": "user-1",
            "email": "user1@example.test",
            "name": "User One",
            "claims": {"groups": []},
        },
    )
    client = TestClient(app, base_url="https://briefs.example.test")
    headers = {"Authorization": f"Bearer {'s' * 40}"}

    # Reject missing both rendered_html and body_html.
    r_missing = client.post(
        "/internal/external/split-updates/publish",
        headers=headers,
        json={"person_sub": "user-1", "item_key": "k0", "subject": "Subj"},
    )
    assert r_missing.status_code == 400

    # Reject script tag inside body_html.
    r_xss = client.post(
        "/internal/external/split-updates/publish",
        headers=headers,
        json={
            "person_sub": "user-1",
            "item_key": "k1",
            "subject": "Subj",
            "body_html": "<p>Hi</p><script>alert(1)</script>",
        },
    )
    assert r_xss.status_code == 400

    # Sample endpoint accepts body_html + header.
    r_sample = client.put(
        "/internal/external/split-updates/sample",
        headers=headers,
        json={
            "subject": "Split — Weekend Trip",
            "body_html": "<p>You are owed €42.00.</p>",
            "header": {
                "kicker": "Split · Weekend Trip",
                "summary_line": "1 new entry",
                "preheader": "Net balance: +€42.00",
                "pills": ["EUR"],
            },
        },
    )
    assert r_sample.status_code == 200

    # Publish endpoint wraps body_html in canonical shell and delivers with 3-band footer.
    r_pub = client.post(
        "/internal/external/split-updates/publish",
        headers=headers,
        json={
            "person_sub": "user-1",
            "item_key": "2026-11-29:1",
            "subject": "Split — Weekend Trip",
            "body_html": "<p>Dinner added: €84.00</p>",
            "header": {
                "kicker": "Split · Weekend Trip",
                "summary_line": "1 new entry",
                "preheader": "Net balance: +€42.00",
                "pills": ["EUR"],
            },
            "producer": {"service": "iou-ledger", "version": "0.9.0", "source_revision": "c" * 40},
            "footer": {"scope_summary": "Weekend Trip · 1 entry"},
        },
    )
    assert r_pub.status_code == 200

    sink = NoopSink()
    worker = BriefWorker(settings, store, mail_sink=sink)
    assert await worker.drain_one_pending_external_delivery() is True
    assert len(sink.sent) == 1
    sent_html = sink.sent[0]["html_body"]
    assert "max-width:680px" in sent_html
    assert "<!--[if mso]>" in sent_html
    assert "Split · Weekend Trip" in sent_html
    assert "Net balance: +€42.00" in sent_html
    assert "Dinner added: €84.00" in sent_html
    assert "iou-ledger 0.9.0 (cccccccc)" in sent_html
    assert FOOTER_SLOT not in sent_html
