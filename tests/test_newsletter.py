"""Deterministic synthetic tests for shared newsletter ingestion, scrubbing, FTS5, adapter, and MCP."""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path

import httpx
import pytest
from hypothesis import given, settings as hyp_settings, strategies as st

from signal_briefs.config import NewsletterSettings, Settings
from signal_briefs.engine.verify import verify_citations
from signal_briefs.mcp_server import create_mcp, groups_context, person_context
from signal_briefs.models import (
    BriefCitation,
    DateWindow,
    SourceSpec,
    TopicBrief,
    TopicQuerySpec,
    TopSignal,
)
from signal_briefs.sources.base import filter_sources
from signal_briefs.sources.newsletter import NewsletterAdapter
from signal_briefs.sources.newsletter_clean import clean_newsletter_html, scrub_sensitive_tokens
from signal_briefs.sources.newsletter_ingest import GraphNewsletterIngestor, _is_valid_graph_url
from signal_briefs.store import Store


def _b64_substack_redirect(target_url: str) -> str:
    raw = json.dumps({"e": target_url}).encode("utf-8")
    enc = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return f"https://substack.com/redirect/2/{enc}"


def test_substack_cleaner_decodes_p_link_and_scrubs_jwt() -> None:
    redir_sub = _b64_substack_redirect("https://examplepub.substack.com/subscribe?utm_source=email")
    redir_post = _b64_substack_redirect(
        "https://www.examplepub.com/p/quarterly-semi-wrap?utm_campaign=email-post"
    )
    jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJ1c2VyX2lkIjoxMjM0NX0.abc123def456"
    raw_html = f"""
    <html><head><style>.x{{color:red}}</style></head><body>
      <p>Good morning.\u034f\xa0\u2007\u00ad</p>
      <a href="{redir_sub}">Subscribe</a>
      <a href="{redir_post}">Read post</a>
      <a href="https://substack.com/app-link/post?publication_id=10001&post_id=20002&token={jwt}">App</a>
      <p>Direct link: https://substack.com/app-link/post?publication_id=10001&post_id=20002&token={jwt}</p>
      <img src="https://substackcdn.com/image/fetch/w_36,c_fill/https%3A%2F%2Fsubstack-post-media.s3.amazonaws.com%2Favatar.png" alt="avatar">
      <img src="https://substackcdn.com/image/fetch/w_1100,c_limit/https%3A%2F%2Fsubstack-post-media.s3.amazonaws.com%2Fchart1.png" alt="Wafer Share">
      <img src="https://tracker.evil.example/pixel?ref=substack-post-media" alt="tracker">
      <h2>Key Numbers</h2>
      <p>Wafer capacity rose 42% YoY.</p>
    </body></html>
    """
    cleaned = clean_newsletter_html(raw_html, from_email="writer@substack.com")
    assert cleaned.canonical_url == "https://www.examplepub.com/p/quarterly-semi-wrap"
    assert cleaned.image_count == 1
    assert "![Wafer Share](https://substackcdn.com/image/fetch/w_1100" in cleaned.body_md
    assert "avatar.png" not in cleaned.body_md
    assert "tracker.evil.example" not in cleaned.body_md
    assert "Wafer capacity rose 42% YoY." in cleaned.body_md
    assert "eyJ" not in cleaned.body_md
    assert "token=" not in cleaned.body_md


def test_substack_applink_fallback_strips_subscriber_token() -> None:
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiI5OTkifQ.sig999"
    raw_html = (
        f'<a href="https://substack.com/app-link/post?publication_id=10001&post_id=20002'
        f'&utm_source=post-email-title&token={jwt}">Read</a>'
        "<p>Lattice proof analysis for post-quantum systems.</p>"
    )
    cleaned = clean_newsletter_html(raw_html, from_email="frontier@substack.com")
    assert (
        cleaned.canonical_url
        == "https://substack.com/app-link/post?publication_id=10001&post_id=20002"
    )
    assert "token=" not in (cleaned.canonical_url or "")
    assert "eyJ" not in cleaned.body_md


def test_sellside_matrix_url_strips_recipient_query_token_and_rejects_lookalike_host() -> None:
    raw_html = """
    <html><body>
      <h1>2027 Sector Outlook</h1>
      <a href="https://ny.matrix.ms.com/eqr/article/webapp/00000000-0000-4000-8000-000000000001?t=1700000000:1001:2002:deadbeef0000&m=1&ch=CDF">
        Read Full Report
      </a>
      <p>Top picks grew NII +8% YoY.</p>
    </body></html>
    """
    cleaned = clean_newsletter_html(raw_html, from_email="research@morganstanley.com")
    assert (
        cleaned.canonical_url
        == "https://ny.matrix.ms.com/eqr/article/webapp/00000000-0000-4000-8000-000000000001"
    )
    assert "?t=" not in (cleaned.canonical_url or "")

    # Lookalike host must be rejected.
    spoof = clean_newsletter_html(
        '<a href="https://evilmatrix.ms.com/eqr/article/webapp/123">Click</a><p>Body</p>',
        from_email="research@morganstanley.com",
    )
    assert spoof.canonical_url is None


def test_scrubber_handles_safelinks_fragments_jwe_unclosed_head_and_linear_perf() -> None:
    # 1. M365 Safe Links percent-encoded token
    safelink = (
        "See https://eur01.safelinks.protection.outlook.com/"
        "?url=https%3A%2F%2Fny.matrix.ms.com%2Feqr%2Farticle%2Fwebapp%2F0001"
        "%3Ft%3D1700000000%3A1001%3A2002%3Adeadbeef0000"
    )
    assert "deadbeef0000" not in scrub_sensitive_tokens(safelink)

    # 2. Fragment token
    frag = (
        "See https://ny.matrix.ms.com/eqr/article/webapp/0001#t=1700000000:1001:2002:deadbeef0000"
    )
    assert "deadbeef0000" not in scrub_sensitive_tokens(frag)

    # 3. 5-part JWE and short-signature JWS
    jwe = "eyJhbGciOiJSU0EtT0FFUCJ9.eyJlbmMiOiJBMjU2R0NNIn0.ivpart123.cipherpart456.tagpart789"
    assert scrub_sensitive_tokens(jwe) == "[redacted-token]"
    short_sig = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.abcd"
    assert scrub_sensitive_tokens(short_sig) == "[redacted-token]"

    # 4. Unclosed <head> recovers on <body>
    malformed = "<html><head><title>Hi</title><body><p>Important newsletter body</p></body></html>"
    assert "Important newsletter body" in clean_newsletter_html(malformed).body_md

    # 5. Linear-time performance on repeated https:// prefixes (no quadratic ReDoS)
    t0 = time.monotonic()
    scrub_sensitive_tokens("https://" * 6000)
    assert (time.monotonic() - t0) < 0.2


def test_graph_url_validator_rejects_arbitrary_endpoints_and_malformed_urls() -> None:
    assert _is_valid_graph_url(
        "https://graph.microsoft.com/v1.0/users/newsletters@example.com/mailFolders/Inbox/messages/delta?$skiptoken=abc"
    )
    assert _is_valid_graph_url(
        "https://graph.microsoft.com/v1.0/users('user-guid')/mailFolders('folder-guid')/messages/delta?$deltatoken=xyz"
    )
    assert not _is_valid_graph_url("https://graph.microsoft.com/v1.0/organization")
    assert not _is_valid_graph_url(
        "https://graph.microsoft.com/v1.0/users/other@example.com/messages"
    )
    assert not _is_valid_graph_url(
        "https://evil.example/v1.0/users/a/mailFolders/Inbox/messages/delta"
    )
    assert not _is_valid_graph_url(
        "https://graph.microsoft.com/v1.0/users/a/mailFolders/../messages/delta"
    )
    assert not _is_valid_graph_url(
        "https://evil.example@graph.microsoft.com/v1.0/users/a/mailFolders/Inbox/messages/delta"
    )
    assert not _is_valid_graph_url(
        "https://graph.microsoft.com/v1.0/users/a/mailFolders/Inbox/messages/delta\t"
    )
    assert not _is_valid_graph_url("https://[::1")


@hyp_settings(max_examples=40, deadline=None)
@given(
    payload=st.text(
        alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-",
        min_size=12,
        max_size=40,
    ),
    ts=st.integers(min_value=1000000000, max_value=1999999999),
)
def test_property_no_auth_tokens_survive_cleaning(payload: str, ts: int) -> None:
    jwt = f"eyJ{payload}.eyJ{payload}.sig"
    raw_html = (
        f'<a href="https://substack.com/app-link/post?publication_id=1&post_id=2&token={jwt}">x</a>'
        f'<a href="https://ny.matrix.ms.com/eqr/article/webapp/00000000-0000-4000-8000-000000000002?t={ts}:11:22:abcd">y</a>'
        f"<p>See https://example.com/view?token={jwt} and https://example.com/r?t={ts}:99:88:beef</p>"
    )
    cleaned = clean_newsletter_html(raw_html, from_email="writer@substack.com")
    assert "eyJ" not in cleaned.body_md
    assert "token=" not in cleaned.body_md
    assert f"?t={ts}:" not in cleaned.body_md
    if cleaned.canonical_url:
        assert "eyJ" not in cleaned.canonical_url
        assert "token=" not in cleaned.canonical_url
        assert f"?t={ts}:" not in cleaned.canonical_url


@pytest.mark.asyncio
async def test_graph_delta_ingestor_resumes_past_20_pages_and_recovers_from_410(
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / "briefs.db")
    cfg = NewsletterSettings(
        graph_tenant_id="tenant-1",
        graph_client_id="client-1",
        graph_client_secret="secret-1",
        mailbox="newsletters@example.com",
    )
    pages_requested: list[int] = []
    mode = {"phase": "multi"}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "login.microsoftonline.com" in url:
            return httpx.Response(200, json={"access_token": "tok-123", "expires_in": 3600})
        if mode["phase"] == "410":
            if "$deltatoken=final" in url:
                return httpx.Response(410, json={"error": {"code": "SyncStateNotFound"}})
            return httpx.Response(
                200,
                json={
                    "value": [],
                    "@odata.deltaLink": "https://graph.microsoft.com/v1.0/users/newsletters@example.com/mailFolders/Inbox/messages/delta?$deltatoken=recovered",
                },
            )
        page = 1
        if "$skiptoken=p" in url:
            page = int(url.split("$skiptoken=p")[1])
        pages_requested.append(page)
        body: dict[str, object] = {
            "value": [
                {
                    "id": f"msg-{page}",
                    "subject": f"Issue {page}",
                    "from": {
                        "emailAddress": {"name": "Example Pub", "address": "pub@substack.com"}
                    },
                    "receivedDateTime": "2026-12-01T08:00:00Z",
                    "body": {
                        "contentType": "html",
                        "content": f'<a href="{_b64_substack_redirect(f"https://pub.example.com/p/issue-{page}")}">Read</a><p>Item {page}</p>',
                    },
                }
            ]
        }
        if page < 22:
            body["@odata.nextLink"] = (
                f"https://graph.microsoft.com/v1.0/users/newsletters@example.com/mailFolders/Inbox/messages/delta?$skiptoken=p{page + 1}"
            )
        else:
            body["@odata.deltaLink"] = (
                "https://graph.microsoft.com/v1.0/users/newsletters@example.com/mailFolders/Inbox/messages/delta?$deltatoken=final"
            )
        return httpx.Response(200, json=body)

    ingestor = GraphNewsletterIngestor(cfg, store, transport=httpx.MockTransport(handler))
    r1 = await ingestor.sync_once()
    assert r1 == {"enabled": True, "ingested": 20, "seen": 20}
    r2 = await ingestor.sync_once()
    assert r2 == {"enabled": True, "ingested": 2, "seen": 2}
    assert pages_requested == list(range(1, 23))

    state = store.get_newsletter_sync_state("newsletters@example.com")
    assert state is not None and "$deltatoken=final" in state["delta_link"]

    mode["phase"] = "410"
    r3 = await ingestor.sync_once()
    assert r3 == {"enabled": True, "ingested": 0, "seen": 0}
    state2 = store.get_newsletter_sync_state("newsletters@example.com")
    assert state2 is not None and "$deltatoken=recovered" in state2["delta_link"]

    # Unconfigured ingestor makes zero network calls.
    idle = GraphNewsletterIngestor(NewsletterSettings(), store)
    assert await idle.sync_once() == {"enabled": False, "ingested": 0, "seen": 0}


@pytest.mark.asyncio
async def test_newsletter_adapter_fts_passages_nul_safety_and_verify_citations(
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / "briefs.db")
    long_body = (
        ("Intro paragraph about tech markets. " * 80)
        + "\n\nCloudCore ARR jumped 28% YoY in Q3.\n\n"
        + ("Trailing commentary. " * 350)
    )
    store.upsert_newsletter_issue(
        message_id="m-long",
        publication="Example Tech Pub",
        from_email="tech@substack.com",
        subject="Morning Note",
        published_at="2026-12-01T08:00:00Z",
        received_at="2026-12-01T08:00:00Z",
        canonical_url="https://tech.example.com/p/morning-note",
        body_md=long_body,
    )
    store.upsert_newsletter_issue(
        message_id="m-short",
        publication="Example Research",
        from_email="research@morganstanley.com",
        subject="AlphaBank First Take",
        published_at="2026-12-01T09:00:00Z",
        received_at="2026-12-01T09:00:00Z",
        canonical_url="https://ny.matrix.ms.com/eqr/article/webapp/00000000-0000-4000-8000-000000000099",
        body_md="AlphaBank beat consensus by 3.1% on NII.",
    )
    store.upsert_newsletter_issue(
        message_id="m-nourl",
        publication="Private Digest",
        from_email="digest@example.com",
        subject="Email-only digest",
        published_at="2026-12-01T09:30:00Z",
        received_at="2026-12-01T09:30:00Z",
        canonical_url=None,
        body_md="AlphaBank also mentioned here without a canonical URL.",
    )

    # NUL byte in query must not raise sqlite3.OperationalError.
    assert store.search_newsletter_issues("CloudCore\x00test") == []

    adapter = NewsletterAdapter(store)
    spec = SourceSpec(
        kind="newsletter",
        queries=[TopicQuerySpec(key="cloud", query="CloudCore")],
    )
    results = await adapter.fetch(spec, DateWindow(from_date="2026-11-28", to_date="2026-12-01"))
    assert len(results) == 1
    assert len(results[0].items) == 1
    assert "[Matched excerpts]" in results[0].items[0].content
    assert "CloudCore" in results[0].items[0].content

    # Without query, both URL-bearing issues are returned; email-only issue is skipped for citations.
    all_res = await adapter.fetch(
        SourceSpec(kind="newsletter"),
        DateWindow(from_date="2026-11-28", to_date="2026-12-01"),
    )
    filtered = filter_sources(all_res, seen_keys=set())
    assert filtered.n_new == 2
    assert (
        "https://ny.matrix.ms.com/eqr/article/webapp/00000000-0000-4000-8000-000000000099"
        in filtered.allowed_urls
    )

    brief = TopicBrief(
        executive_summary="AlphaBank beat consensus.",
        top_signal=[
            TopSignal(
                headline="AlphaBank beat consensus by 3.1%",
                rationale="NII and fees drove the beat.",
                citation=BriefCitation(
                    author="Example Research",
                    url="https://ny.matrix.ms.com/eqr/article/webapp/00000000-0000-4000-8000-000000000099",
                    item_key=filtered.results[0].items[0].item_key,
                    tone="bullish",
                ),
            )
        ],
        n_new=2,
    )
    verified = verify_citations(brief, filtered.allowed_urls)
    assert len(verified.top_signal) == 1


@pytest.mark.asyncio
async def test_mcp_unified_briefs_search_read_and_create_newsletter_brief(tmp_path: Path) -> None:
    store = Store(tmp_path / "briefs.db")
    store.upsert_person(
        subject="sub-alice",
        email="alice@example.com",
        display_name="Alice",
        person_id="alice",
    )
    issue_id, _ = store.upsert_newsletter_issue(
        message_id="m-mcp-1",
        publication="Example Tech Pub",
        from_email="tech@substack.com",
        subject="CloudCore AI Test",
        published_at="2026-12-01T08:00:00Z",
        received_at="2026-12-01T08:00:00Z",
        canonical_url="https://tech.example.com/p/cloudcore-ai",
        body_md=("CloudCore CEO discussed AI headcount test. " * 60),
    )

    mcp = create_mcp(Settings(data_dir=tmp_path), store)
    tok_sub = person_context.set("sub-alice")
    tok_grp = groups_context.set(frozenset())
    try:
        tools = {t.name: t for t in await mcp.list_tools()}
        assert "briefs_search" in tools
        assert "briefs_search_reports" in tools
        assert "briefs_read_newsletter" in tools

        # Create personal newsletter brief via flat source_kind + publications params.
        create_res = await mcp.call_tool(
            "briefs_create",
            {
                "title": "My Newsletters",
                "archetype": "topic",
                "source_kind": "newsletter",
                "publications": ["Example Tech Pub"],
                "run_preview": False,
            },
        )
        created = json.loads(create_res.content[0].text)
        assert created["ok"] is True
        assert created["brief"]["sources"][0]["kind"] == "newsletter"
        assert created["brief"]["sources"][0]["publications"] == ["Example Tech Pub"]

        search_res = await mcp.call_tool("briefs_search", {"query": "CloudCore"})
        search_data = json.loads(search_res.content[0].text)
        assert search_data["count"] == 1
        assert search_data["hits"][0]["kind"] == "newsletter"
        assert search_data["hits"][0]["id"] == issue_id

        page1_res = await mcp.call_tool(
            "briefs_read_newsletter", {"issue_id": issue_id, "offset": 0, "max_chars": 600}
        )
        page1 = json.loads(page1_res.content[0].text)
        assert page1["truncated"] is True
        assert page1["next_offset"] == 600
        assert len(page1["content"]) == 600

        page2_res = await mcp.call_tool(
            "briefs_read_newsletter",
            {"issue_id": issue_id, "offset": page1["next_offset"], "max_chars": 3000},
        )
        page2 = json.loads(page2_res.content[0].text)
        assert page2["truncated"] is False
        assert page2["next_offset"] is None
    finally:
        person_context.reset(tok_sub)
        groups_context.reset(tok_grp)
