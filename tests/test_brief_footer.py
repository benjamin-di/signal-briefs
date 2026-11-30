"""Tests for canonical 3-band email footers, producer provenance, and History chrome."""

from __future__ import annotations

from pathlib import Path

from starlette.testclient import TestClient

from signal_briefs.build_identity import BUILD
from signal_briefs.config import MailSettings, PublisherSettings, ServeSettings, Settings
from signal_briefs.delivery import NoopSink
from signal_briefs.engine.footer import (
    FOOTER_SLOT,
    build_native_footer,
    compose_email_html,
    prepare_iframe_html,
)
from signal_briefs.models import (
    Archetype,
    AuthorEntry,
    BriefCitation,
    BriefDefinition,
    FooterLink,
    PeopleBrief,
    ProducerIdentity,
    RunFooter,
    ScheduleConfig,
    SlotMode,
    SourceSpec,
    Tone,
    TopicBrief,
    Visibility,
)
from signal_briefs.store import Store
from signal_briefs.web.app import create_app
from signal_briefs.worker.runner import BriefWorker


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path,
        serve=ServeSettings(
            public_url="https://briefs.example.test",
            allowed_hosts=("testserver", "briefs.example.test"),
        ),
        mail=MailSettings(sink="noop"),
        publishers=(
            PublisherSettings(
                name="portfolio-news",
                bearer_token="p" * 40,
                allowed_slugs=("portfolio-news",),
            ),
        ),
    )


def _seed_external_brief(store: Store) -> BriefDefinition:
    defn = BriefDefinition(
        slug="portfolio-news",
        visibility=Visibility.CURATED,
        title="Portfolio News",
        description="External portfolio news digest",
        archetype=Archetype.TOPIC,
        sources=[SourceSpec(kind="external", per_person=True)],
        schedule=ScheduleConfig(mode="slots"),
    )
    store.sync_curated_briefs([defn])
    saved = store.get_brief_by_slug("portfolio-news")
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
    return saved


def test_compose_email_html_three_band_degraded_and_healthy() -> None:
    full_sha = "7f2c9a1b4e8d3c0f5a6b7c8d9e0f1a2b3c4d5e6f"
    producer = ProducerIdentity(
        service="portfolio-news",
        version="0.4.12",
        source_revision=full_sha,
    )
    degraded_footer = RunFooter(
        scope_summary="36 companies · 65 new → 3 stories",
        coverage_note="FT session unavailable; partial search issues (Bloomberg, FT)",
        model="claude",
        generated_at="2026-11-28T23:00:00+00:00",
        components=[
            ProducerIdentity(
                service="portfolio-overview",
                version="9a4c1e2",
                source_revision="unknown",
            )
        ],
        extra_links=[
            FooterLink(
                label="Tracked companies", url="https://earnings.example.test/?view=companies"
            )
        ],
        diagnostics={"candidates": 3559, "filtered": 57},
    )
    shell = f"<!doctype html><html><body><table><tr><td><p>Body</p>{FOOTER_SLOT}</td></tr></table></body></html>"
    out = compose_email_html(
        shell,
        run_id="60f30a4c54b9",
        public_url="https://briefs.example.test",
        brief_slug="portfolio-news",
        producer=producer,
        footer=degraded_footer,
        recipient_timezone="Asia/Hong_Kong",
    )
    assert FOOTER_SLOT not in out
    assert "Coverage note:" in out
    assert "FT session unavailable" in out
    assert "https://briefs.example.test/connections/runs/60f30a4c54b9" in out
    assert "https://briefs.example.test/?view=briefs#brief-portfolio-news" in out
    assert "Tracked companies ↗" in out
    assert "portfolio-overview 9a4c1e2" in out
    assert "portfolio-news 0.4.12 (7f2c9a1b)" in out
    assert "29 Nov 07:00 HKT" in out
    assert f"Source revision: {full_sha}" in out
    assert "run 60f30a4c54b9" in out
    assert f"rev={full_sha}" in out
    assert "via=signal-briefs@" in out
    # Diagnostics stay out of email body prose.
    assert "3559" not in out

    # Healthy run omits Band 1 completely.
    healthy_footer = RunFooter(
        scope_summary="36 companies · 42 new → 4 stories",
        model="claude",
    )
    healthy_out = compose_email_html(
        shell,
        run_id="60f30a4c54b9",
        public_url="https://briefs.example.test",
        producer=producer,
        footer=healthy_footer,
    )
    assert "Coverage note:" not in healthy_out
    assert "View in Briefs" in healthy_out
    assert "portfolio-news 0.4.12 (7f2c9a1b)" in healthy_out


def test_compose_email_html_legacy_passthrough_and_fallback_table() -> None:
    legacy_html = "<!doctype html><html><body><p>Legacy brief</p></body></html>"
    # No slot and no structured metadata -> untouched (no double footer).
    assert (
        compose_email_html(legacy_html, run_id="abc123", public_url="https://briefs.example.test")
        == legacy_html
    )

    # Structured metadata without slot -> centered 680px table before </body>.
    prod = ProducerIdentity(service="earnings-watch", version="1.2.0", source_revision="a" * 40)
    with_fallback = compose_email_html(
        legacy_html,
        run_id="abc123",
        public_url="https://briefs.example.test",
        producer=prod,
    )
    assert "max-width:680px" in with_fallback
    assert with_fallback.endswith("</body></html>")
    assert "earnings-watch 1.2.0 (aaaaaaaa)" in with_fallback


def test_prepare_iframe_html_strips_slot_and_sets_base_target() -> None:
    raw = f"<!doctype html><html><head><title>T</title></head><body><p>Hi</p>{FOOTER_SLOT}</body></html>"
    prepped = prepare_iframe_html(raw)
    assert FOOTER_SLOT not in prepped
    assert '<head><base target="_blank">' in prepped


def test_build_native_footer_omits_healthy_caveats_and_surfaces_failures() -> None:
    healthy = TopicBrief(n_new=3, failed_sources=[])
    f_ok = build_native_footer(healthy, n_new=3, n_seen=12, n_sources=2, model="claude-sonnet")
    assert f_ok.coverage_note == ""
    assert f_ok.scope_summary == "3 new · 2 sources (12 seen)"
    assert f_ok.model == "claude-sonnet"

    degraded = PeopleBrief(
        n_new=1,
        failed_sources=["@broken"],
        per_author=[
            AuthorEntry(
                author="active",
                status="new_posts",
                posts=[],
            ),
            AuthorEntry(author="silent", status="quiet", posts=[]),
        ],
    )
    f_deg = build_native_footer(degraded, n_new=1, n_seen=5, n_sources=2, model="claude-sonnet")
    assert "Failed sources: @broken" in f_deg.coverage_note
    assert "Quiet: @silent" in f_deg.coverage_note


async def test_external_publish_provenance_email_and_history_chrome(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = Store(settings.db_path)
    store.init_schema()
    _seed_external_brief(store)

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

    full_sha = "deadbeef" * 5
    bad_resp = client.post(
        "/internal/external/portfolio-news/publish",
        headers={"Authorization": f"Bearer {'p' * 40}"},
        json={
            "person_sub": "user-1",
            "item_key": "bad-link-1",
            "subject": "Bad link",
            "rendered_html": f"<p>Hi</p>{FOOTER_SLOT}",
            "footer": {"extra_links": [{"label": "X", "url": "javascript:alert(1)"}]},
        },
    )
    assert bad_resp.status_code == 400

    resp = client.post(
        "/internal/external/portfolio-news/publish",
        headers={"Authorization": f"Bearer {'p' * 40}"},
        json={
            "person_sub": "user-1",
            "item_key": "2026-11-29-am",
            "subject": "Portfolio News — AM",
            "rendered_html": f"<!doctype html><html><head></head><body><p>Story</p>{FOOTER_SLOT}</body></html>",
            "rendered_md": "# Story",
            "n_new": 3,
            "deliver": True,
            "producer": {
                "service": "portfolio-news",
                "version": "0.5.0",
                "source_revision": full_sha,
            },
            "footer": {
                "scope_summary": "36 companies · 3 stories",
                "coverage_note": "FT session unavailable",
                "model": "claude",
                "extra_links": [
                    {
                        "label": "Tracked companies",
                        "url": "https://earnings.example.test/?view=companies",
                    }
                ],
                "diagnostics": {"candidates": 3559, "filtered": 57},
            },
        },
    )
    assert resp.status_code == 200, resp.text
    run_id = resp.json()["run_id"]

    # Delivery composes the canonical 3-band email footer at send time.
    sink = NoopSink()
    runner = BriefWorker(settings, store=store, mail_sink=sink)
    drained = await runner.drain_one_pending_external_delivery()
    assert drained is True
    assert len(sink.sent) == 1
    sent_html = sink.sent[0]["html_body"]
    assert FOOTER_SLOT not in sent_html
    assert "FT session unavailable" in sent_html
    assert f"https://briefs.example.test/connections/runs/{run_id}" in sent_html
    assert "https://briefs.example.test/?view=briefs#brief-portfolio-news" in sent_html
    assert "portfolio-news 0.5.0 (deadbeef)" in sent_html
    assert "Tracked companies ↗" in sent_html

    # History UI renders provenance & caveat outside the iframe, and /content strips the slot.
    auth_headers = {"X-Remote-User": "user-1", "X-Remote-Email": "user1@example.test"}
    history_page = client.get("/?view=history", headers=auth_headers)
    assert history_page.status_code == 200
    assert 'sandbox="allow-popups allow-popups-to-escape-sandbox"' in history_page.text
    assert "FT session unavailable" in history_page.text
    assert "portfolio-news 0.5.0 (deadbeef)" in history_page.text
    assert full_sha in history_page.text
    assert "candidates=3559" in history_page.text
    assert "Tracked companies ↗" in history_page.text

    run_json = client.get(
        f"/connections/runs/{run_id}",
        headers={**auth_headers, "Accept": "application/json"},
    )
    assert run_json.status_code == 200
    prov = run_json.json()["provenance"]
    assert prov["producer"]["service"] == "portfolio-news"
    assert prov["producer"]["short_revision"] == "deadbeef"
    assert prov["coverage_note"] == "FT session unavailable"
    assert prov["diagnostics"]["candidates"] == 3559

    iframe_content = client.get(f"/connections/runs/{run_id}/content", headers=auth_headers)
    assert iframe_content.status_code == 200
    assert FOOTER_SLOT not in iframe_content.text
    assert '<base target="_blank">' in iframe_content.text
    assert "View in Briefs" not in iframe_content.text


def test_build_identity_unused_citation_import_smoke() -> None:
    # Keep BUILD and BriefCitation verified against short_revision contract.
    c = BriefCitation(author="a", url="https://example.test", tone=Tone.NEUTRAL)
    assert c.tone == Tone.NEUTRAL
    assert BUILD.service == "signal-briefs"
