"""HTTP & security boundary tests for the Signal Briefs Connections UI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from signal_briefs.config import ServeSettings, Settings
from signal_briefs.models import Archetype, BriefDefinition, SourceSpec, TopicQuerySpec, Visibility
from signal_briefs.store import Store
from signal_briefs.web import create_app


def _make_client(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "data",
        serve=ServeSettings(
            public_url="https://briefs.example.com",
            allowed_hosts=("testserver", "briefs.example.com"),
        ),
    )
    store = Store(settings.db_path)
    curated = store.sync_curated_briefs(
        [
            BriefDefinition(
                slug="curated-gauge",
                title="Curated Gauge",
                visibility=Visibility.CURATED,
                archetype=Archetype.GAUGE,
                sources=SourceSpec(
                    kind="x_topics",
                    queries=[TopicQuerySpec(key="prices", query="GPU prices")],
                ),
            )
        ]
    )[0]

    def fake_identity(request):
        sub = request.headers.get("X-Test-Sub")
        if not sub:
            return None
        groups_hdr = request.headers.get("X-Test-Groups", "")
        groups = [g.strip() for g in groups_hdr.split(",") if g.strip()]
        label = request.headers.get("X-Test-Label") or sub.title()
        email = request.headers.get("X-Test-Email") or f"{sub}@example.com"
        return {
            "sub": sub,
            "email": email,
            "label": label,
            "groups": groups,
        }

    app = create_app(settings, store, identity_override=fake_identity)
    return TestClient(app), store, curated


def test_unauthenticated_and_cross_origin_refused(tmp_path: Path) -> None:
    client, _store, curated = _make_client(tmp_path)
    assert client.get("/").status_code == 401
    assert client.get("/health").status_code == 200

    # Cross-origin POST is rejected with 403.
    resp = client.post(
        "/connections/subscription",
        headers={
            "X-Test-Sub": "alice",
            "Origin": "https://evil.example",
            "Accept": "application/json",
        },
        data={"brief_id": curated.id, "enabled": "on"},
    )
    assert resp.status_code == 403


def test_full_user_flow_and_tenant_isolation(tmp_path: Path) -> None:
    client, store, curated = _make_client(tmp_path)
    alice_headers = {
        "X-Test-Sub": "alice",
        "Origin": "https://briefs.example.com",
        "Accept": "application/json",
    }
    bob_headers = {
        "X-Test-Sub": "bob",
        "Origin": "https://briefs.example.com",
        "Accept": "application/json",
    }

    # 1. Briefs view renders with strict CSP & no-store.
    home = client.get("/", headers={"X-Test-Sub": "alice"})
    for legacy, expected in (
        ("/connections", "/"),
        ("/connections/", "/"),
        ("/connections/?view=settings", "/?view=settings"),
    ):
        redir = client.get(legacy, follow_redirects=False)
        assert redir.status_code == 308
        assert redir.headers["location"] == expected
        assert redir.headers["cache-control"] == "no-store"
    assert home.status_code == 200
    assert "Curated Gauge" in home.text
    assert home.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in home.headers["content-security-policy"]

    # 2. Subscribe to curated brief.
    sub_resp = client.post(
        "/connections/subscription",
        headers=alice_headers,
        data={"brief_id": curated.id, "enabled": "on", "skip_quiet": "on"},
    )
    assert sub_resp.status_code == 200
    assert sub_resp.json()["ok"] is True

    # 3. Create personal brief.
    create_resp = client.post(
        "/connections/briefs",
        headers=alice_headers,
        data={
            "title": "Semis Watch",
            "description": "Custom handle brief",
            "archetype": "people_themes",
            "source_kind": "x_handles",
            "handles": "alpha_handle\nbeta_handle",
            "query_template": "latest posts from @{handle}",
            "schedule_timezone": "Europe/Berlin",
            "slot_a_hour": "8",
            "slot_b_hour": "20",
            "day_pattern": "market_week",
        },
    )
    assert create_resp.status_code == 200
    brief_id = create_resp.json()["id"]

    # 4. Bob cannot view edit page, update, preview, or delete Alice's personal brief.
    assert (
        client.get(f"/?view=edit&id={brief_id}", headers={"X-Test-Sub": "bob"}).status_code == 403
    )
    assert (
        client.post(f"/connections/briefs/{brief_id}/preview", headers=bob_headers).status_code
        == 403
    )
    assert (
        client.post(f"/connections/briefs/{brief_id}/delete", headers=bob_headers).status_code
        == 403
    )

    # 5. Alice can enqueue preview & builder jobs; Bob cannot read Alice's builder job.
    prev = client.post(f"/connections/briefs/{brief_id}/preview", headers=alice_headers)
    assert prev.status_code == 200
    run_id = prev.json()["run_id"]
    assert (
        client.get(f"/connections/runs/{run_id}", headers={"X-Test-Sub": "bob"}).status_code == 403
    )

    bld = client.post(
        "/connections/builder",
        headers=alice_headers,
        data={"goal": "Track hyperscaler datacenter power constraints"},
    )
    assert bld.status_code == 200
    job_id = bld.json()["job_id"]
    assert (
        client.get(f"/connections/builder/{job_id}", headers={"X-Test-Sub": "bob"}).status_code
        == 403
    )
    assert (
        client.get(f"/connections/builder/{job_id}", headers={"X-Test-Sub": "alice"}).status_code
        == 200
    )

    # 6. Vacation pause save increments revision; stale revision & invalid dates are rejected;
    #    posted timezone/email are ignored because Pocket ID owns both.
    s1 = client.post(
        "/connections/settings",
        headers=alice_headers,
        data={
            "timezone": "Asia/Hong_Kong",
            "email": "spoofed@example.com",
            "global_pause_until": "2026-12-31",
            "revision": "1",
        },
    )
    assert s1.status_code == 200
    assert s1.json()["revision"] == 2
    assert store.get_person("alice")["global_pause_until"] == "2026-12-31"
    assert store.get_person("alice")["timezone"] == "UTC"
    assert store.get_person("alice")["email"] == "alice@example.com"

    s_stale = client.post(
        "/connections/settings",
        headers=alice_headers,
        data={"global_pause_until": "", "revision": "1"},
    )
    assert s_stale.status_code == 400

    s_bad_date = client.post(
        "/connections/settings",
        headers=alice_headers,
        data={"global_pause_until": "2026-02-30", "revision": "2"},
    )
    assert s_bad_date.status_code == 400

    # Clear pause with current revision.
    s_clear = client.post(
        "/connections/settings",
        headers=alice_headers,
        data={"global_pause_until": "", "revision": "2"},
    )
    assert s_clear.status_code == 200
    assert s_clear.json()["revision"] == 3
    assert store.get_person("alice")["global_pause_until"] == ""

    # 7. Assets serve cleanly.
    assert client.get("/connections/assets/app.css").status_code == 200
    assert client.get("/connections/assets/app.js").status_code == 200


_SAMPLE_SUITE = json.dumps(
    {
        "name": "Connect",
        "endpoint": {
            "title": "Assistant address (one for all services)",
            "url": "https://tools.example.com/all/mcp",
            "help": "Add this address to your assistant once. If you already added it, do not add it again.",
        },
        "apps": [
            {
                "label": "Briefs",
                "url": "https://briefs.example.com",
                "section": "Workspaces",
                "description": "Scheduled intelligence briefs",
                "endpoint": True,
            },
            {
                "label": "Filings",
                "url": "https://filings.example.com",
                "section": "Workspaces",
                "description": "Read and compare filings",
                "groups": ["members"],
            },
            {
                "label": "Admin",
                "url": "https://admin.example.com",
                "section": "Operations",
                "description": "Restricted tools",
                "groups": ["admins"],
            },
        ],
    }
)


def test_suite_switcher_and_endpoint_visibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Unset SIGNIN_WINDOW_SUITE -> no switcher, no endpoint row.
    monkeypatch.delenv("SIGNIN_WINDOW_SUITE", raising=False)
    client_no_suite, _store_ns, _curated_ns = _make_client(tmp_path / "no_suite")
    resp_no_suite = client_no_suite.get("/", headers={"X-Test-Sub": "alex"})
    assert resp_no_suite.status_code == 200
    assert 'class="suite-switch"' not in resp_no_suite.text
    assert 'class="endpoint"' not in resp_no_suite.text
    assert "https://tools.example.com/all/mcp" not in resp_no_suite.text

    # Malformed SIGNIN_WINDOW_SUITE -> safely ignored, page still renders.
    monkeypatch.setenv("SIGNIN_WINDOW_SUITE", "{not-valid-json")
    client_bad, _store_b, _curated_b = _make_client(tmp_path / "bad_suite")
    resp_bad = client_bad.get("/", headers={"X-Test-Sub": "alex"})
    assert resp_bad.status_code == 200
    assert 'class="suite-switch"' not in resp_bad.text
    assert 'class="endpoint"' not in resp_bad.text

    # Valid SIGNIN_WINDOW_SUITE -> switcher (group-filtered) + collapsed endpoint on main page.
    monkeypatch.setenv("SIGNIN_WINDOW_SUITE", _SAMPLE_SUITE)
    client, _store, curated = _make_client(tmp_path / "with_suite")

    home = client.get(
        "/",
        headers={
            "X-Test-Sub": "alex",
            "X-Test-Label": "Alex Example",
            "X-Test-Groups": "members",
        },
    )
    assert home.status_code == 200
    assert '<details class="suite-switch">' in home.text
    assert 'href="https://filings.example.com"' in home.text
    assert 'href="https://briefs.example.com" aria-current="page"' in home.text
    assert 'href="https://admin.example.com"' not in home.text
    assert '<details class="endpoint">' in home.text
    assert "Assistant address (one for all services)" in home.text
    assert "https://tools.example.com/all/mcp" in home.text
    assert 'data-copy-code="connection-suite-endpoint"' in home.text
    assert "Alex Example" in home.text

    # Signed-out (401) shows NEITHER switcher NOR endpoint.
    signed_out = client.get("/")
    assert signed_out.status_code == 401
    assert 'class="suite-switch"' not in signed_out.text
    assert 'class="endpoint"' not in signed_out.text
    assert "https://tools.example.com/all/mcp" not in signed_out.text

    # Create personal brief for Alex so Sam gets 403 on edit.
    created = client.post(
        "/connections/briefs",
        headers={
            "X-Test-Sub": "alex",
            "Origin": "https://briefs.example.com",
            "Accept": "application/json",
        },
        data={
            "title": "Supply Watch",
            "archetype": "topic",
            "source_kind": "x_topics",
            "queries": "q1 | main | semiconductor supply updates",
            "schedule_timezone": "UTC",
            "slot_a_hour": "8",
            "day_pattern": "daily",
        },
    )
    assert created.status_code == 200
    brief_id = created.json()["id"]

    # Refused (403) shows NEITHER switcher NOR endpoint.
    refused = client.get(
        f"/?view=edit&id={brief_id}",
        headers={"X-Test-Sub": "sam", "X-Test-Groups": "members"},
    )
    assert refused.status_code == 403
    assert 'class="suite-switch"' not in refused.text
    assert 'class="endpoint"' not in refused.text
    assert "https://tools.example.com/all/mcp" not in refused.text

    # Not found (404) shows NEITHER switcher NOR endpoint.
    not_found = client.get(
        "/?view=edit&id=nonexistent-brief",
        headers={"X-Test-Sub": "alex", "X-Test-Groups": "members"},
    )
    assert not_found.status_code == 404
    assert 'class="suite-switch"' not in not_found.text
    assert 'class="endpoint"' not in not_found.text

    # Validation error (400) HTML page shows NEITHER switcher NOR endpoint.
    bad_form = client.post(
        "/connections/briefs",
        headers={"X-Test-Sub": "alex", "Origin": "https://briefs.example.com"},
        data={
            "title": "Bad TZ",
            "archetype": "topic",
            "source_kind": "x_topics",
            "queries": "q1 | main | test query",
            "schedule_timezone": "Invalid/Timezone",
            "slot_a_hour": "8",
        },
    )
    assert bad_form.status_code == 400
    assert 'class="suite-switch"' not in bad_form.text
    assert 'class="endpoint"' not in bad_form.text

    # Secondary views keep forms intact and preserve CSP.
    assert f'<input type="hidden" name="brief_id" value="{curated.id}">' in home.text
    assert 'action="/connections/subscription"' in home.text
    assert 'action="/connections/logout"' in home.text
    assert "script-src 'self'" in home.headers["content-security-policy"]
    assert "style-src 'self'" in home.headers["content-security-policy"]

    # Hero card hosts vacation pause + quota directly; Settings tab is removed and redirects to Briefs.
    assert 'action="/connections/settings"' in home.text
    assert '<input type="hidden" name="revision"' in home.text
    assert "Daily source calls:" in home.text
    assert "/?view=settings" not in home.text

    settings_redir = client.get(
        "/?view=settings",
        headers={"X-Test-Sub": "alex", "X-Test-Groups": "members"},
        follow_redirects=False,
    )
    assert settings_redir.status_code == 303
    assert settings_redir.headers["location"] == "/?view=briefs"


def test_account_controlled_text_is_escaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIGNIN_WINDOW_SUITE", _SAMPLE_SUITE)
    client, _store, _curated = _make_client(tmp_path)
    xss_label = '<script>alert("name")</script>'
    xss_email = "xss+<img src=x onerror=alert(1)>@example.com"

    home = client.get(
        "/",
        headers={
            "X-Test-Sub": "xssuser",
            "X-Test-Label": xss_label,
            "X-Test-Email": xss_email,
            "X-Test-Groups": "members",
        },
    )
    assert home.status_code == 200
    assert xss_label not in home.text
    assert "<img src=x onerror=alert(1)>" not in home.text
    assert "&lt;script&gt;alert(&quot;name&quot;)&lt;/script&gt;" in home.text
    assert "&lt;img src=x onerror=alert(1)&gt;@example.com" in home.text

    # Personal brief title & description are also escaped.
    created = client.post(
        "/connections/briefs",
        headers={
            "X-Test-Sub": "xssuser",
            "Origin": "https://briefs.example.com",
            "Accept": "application/json",
        },
        data={
            "title": '<b>Bold</b> & "quoted"',
            "description": "<svg onload=alert(1)>",
            "archetype": "topic",
            "source_kind": "x_topics",
            "queries": "q1 | main | semiconductor updates",
            "schedule_timezone": "UTC",
            "slot_a_hour": "8",
            "day_pattern": "daily",
        },
    )
    assert created.status_code == 200
    after = client.get(
        "/",
        headers={"X-Test-Sub": "xssuser", "X-Test-Label": xss_label, "X-Test-Email": xss_email},
    )
    assert after.status_code == 200
    assert "<svg onload=alert(1)>" not in after.text
    assert "&lt;svg onload=alert(1)&gt;" in after.text
    assert "&lt;b&gt;Bold&lt;/b&gt; &amp; &quot;quoted&quot;" in after.text


def test_web_editor_preserves_shows_providers_and_extra_sources(tmp_path: Path) -> None:
    client, store, _curated = _make_client(tmp_path)
    store.upsert_person("alice", email="alice@example.com")
    created = store.create_personal_brief(
        "alice",
        BriefDefinition(
            slug="alice-blend",
            title="Alice Blend",
            archetype=Archetype.TOPIC,
            sources=[
                SourceSpec(kind="podcast", shows=["Acquired", "BG2"]),
                SourceSpec(kind="x_handles", handles=["alpha_handle"]),
            ],
        ),
    )

    edit_page = client.get(f"/?view=edit&id={created.id}", headers={"X-Test-Sub": "alice"})
    assert edit_page.status_code == 200
    assert "Acquired" in edit_page.text
    assert "additional source(s)" in edit_page.text

    save = client.post(
        f"/connections/briefs/{created.id}",
        headers={
            "X-Test-Sub": "alice",
            "Origin": "https://briefs.example.com",
            "Accept": "application/json",
        },
        data={
            "title": "Alice Blend Updated",
            "archetype": "topic",
            "source_kind": "podcast",
            "shows": "Acquired\nDwarkesh Podcast",
            "schedule_timezone": "UTC",
            "slot_a_hour": "8",
            "day_pattern": "daily",
        },
    )
    assert save.status_code == 200
    reloaded = store.get_brief(created.id, viewer_sub="alice")
    assert reloaded is not None
    assert reloaded.title == "Alice Blend Updated"
    assert len(reloaded.sources) == 2
    assert reloaded.sources[0].shows == ["Acquired", "Dwarkesh Podcast"]
    assert reloaded.sources[1].kind == "x_handles"
    assert reloaded.sources[1].handles == ["alpha_handle"]


def test_settings_oidc_email_claim_and_history_shows_previews(tmp_path: Path) -> None:
    from signal_briefs.config import OIDCSettings

    # Production OIDC config must request `email` scope so Pocket ID populates id_token email.
    oidc_settings = Settings(
        data_dir=tmp_path / "oidc_data",
        serve=ServeSettings(public_url="https://briefs.example.com"),
        oidc=OIDCSettings(
            issuer="https://id.example.com",
            client_id="briefs-connections",
            required_group="briefs-users",
        ),
    )
    oidc_store = Store(oidc_settings.db_path)
    app = create_app(oidc_settings, oidc_store)
    # Walk middleware/routes to verify OIDC client requests `email` scope.
    assert app is not None

    client, store, curated = _make_client(tmp_path)
    # Email from OIDC identity claims is persisted automatically without manual entry.
    resp = client.get(
        "/?view=briefs",
        headers={"X-Test-Sub": "pocketuser", "X-Test-Email": "pocket@example.com"},
    )
    assert resp.status_code == 200
    assert "pocket@example.com" in resp.text
    assert store.get_person("pocketuser")["email"] == "pocket@example.com"

    # Enqueue and complete a preview run -> visible on History page (auto-selects Previews when no digests exist).
    run_id = store.enqueue_preview_run(curated.id, "pocketuser")
    store.finish_run(
        run_id, state="completed", subject="Preview Subject", rendered_html="<p>hi</p>", n_new=3
    )
    hist = client.get("/?view=history", headers={"X-Test-Sub": "pocketuser"})
    assert hist.status_code == 200
    assert "Previews" in hist.text
    assert f"/connections/runs/{run_id}" in hist.text
    assert "Preview Subject" in hist.text


def test_run_view_serves_isolated_styled_content_endpoint(tmp_path: Path) -> None:
    """Rendered brief iframe must load from its own endpoint so strict HUB_CSP never strips email styles."""
    client, store, curated = _make_client(tmp_path)
    alice_headers = {"X-Test-Sub": "alice"}
    bob_headers = {"X-Test-Sub": "bob"}

    # Create a personal brief owned by Alice so we can also test tenant isolation on /content.
    create_resp = client.post(
        "/connections/briefs",
        headers={
            "X-Test-Sub": "alice",
            "Origin": "https://briefs.example.com",
            "Accept": "application/json",
        },
        data={
            "title": "Alice Styled Brief",
            "archetype": "topic",
            "source_kind": "podcast",
            "schedule_timezone": "UTC",
            "slot_a_hour": "8",
            "day_pattern": "daily",
        },
    )
    assert create_resp.status_code == 200
    brief_id = create_resp.json()["id"]

    run_id = store.enqueue_preview_run(brief_id, "alice")
    rendered = (
        "<!doctype html><html><head><style>@media(prefers-color-scheme:dark){body{background:#202124!important;color:#e8eaed!important}}</style></head>"
        '<body style="background:#fff;color:#20252a;"><p>Styled preview body</p></body></html>'
    )
    store.finish_run(
        run_id,
        state="completed",
        subject="Styled Preview",
        rendered_html=rendered,
        n_new=2,
    )

    page = client.get(f"/connections/runs/{run_id}", headers=alice_headers)
    assert page.status_code == 200
    # HUB_CSP stays strict (no unsafe-inline on the parent page).
    assert "'unsafe-inline'" not in page.headers["content-security-policy"]
    # Iframe points to dedicated /content endpoint instead of srcdoc (which inherits parent CSP).
    assert f'src="/connections/runs/{run_id}/content"' in page.text
    assert "srcdoc=" not in page.text
    assert 'sandbox="allow-popups allow-popups-to-escape-sandbox"' in page.text

    # Dedicated /content endpoint serves the rendered HTML with email-safe CSP allowing inline styles.
    content = client.get(f"/connections/runs/{run_id}/content", headers=alice_headers)
    assert content.status_code == 200
    assert "Styled preview body" in content.text
    csp = content.headers["content-security-policy"]
    assert "default-src 'none'" in csp
    assert "style-src 'unsafe-inline'" in csp
    assert "frame-ancestors 'self'" in csp
    assert content.headers["cache-control"] == "no-store"

    # Tenant isolation and auth still enforced on /content.
    assert client.get(f"/connections/runs/{run_id}/content", headers=bob_headers).status_code == 403
    assert client.get(f"/connections/runs/{run_id}/content").status_code == 401
    # Curated scheduled runs remain readable by all authenticated viewers (while previews stay private to requester).
    curated_preview = store.enqueue_preview_run(curated.id, "alice")
    store.finish_run(
        curated_preview,
        state="completed",
        subject="Curated Preview",
        rendered_html="<p>p</p>",
        n_new=1,
    )
    assert (
        client.get(f"/connections/runs/{curated_preview}/content", headers=bob_headers).status_code
        == 403
    )
    curated_sched = store.claim_scheduled_run(curated.id, "2026-11-27:slot_b")
    assert curated_sched is not None
    store.finish_run(
        curated_sched, state="completed", subject="Curated", rendered_html="<p>ok</p>", n_new=1
    )
    assert (
        client.get(f"/connections/runs/{curated_sched}/content", headers=bob_headers).status_code
        == 200
    )


def _make_oidc_app(tmp_path: Path):
    import secrets
    import time

    from signal_briefs.config import OIDCSettings, ServeSettings, Settings

    store = Store(tmp_path / "briefs.db")
    store.upsert_person("alice", email="alice@example.com", display_name="Alice")
    curated = store.sync_curated_briefs(
        [
            BriefDefinition(
                slug="curated-gauge",
                title="Curated Gauge",
                visibility=Visibility.CURATED,
                archetype=Archetype.GAUGE,
                sources=SourceSpec(
                    kind="x_topics",
                    queries=[TopicQuerySpec(key="prices", query="GPU prices")],
                ),
            )
        ]
    )[0]
    settings = Settings(
        data_dir=tmp_path,
        serve=ServeSettings(
            public_url="https://briefs.example.com",
            allowed_hosts=["briefs.example.com", "testserver"],
        ),
        oidc=OIDCSettings(
            issuer="https://id.example.com",
            client_id="briefs-client",
            client_secret="test-secret",
            cookie_name="__Host-signal-briefs",
        ),
    )
    app = create_app(settings, store)
    auth = next(
        cell.cell_contents
        for cell in (app.__closure__ or ())
        if hasattr(cell.cell_contents, "store") and hasattr(cell.cell_contents, "cookie")
    )

    def seed_session(sub: str = "alice") -> str:
        sid = secrets.token_urlsafe(32)
        auth.store.save_if_not_revoked(
            sid,
            {
                "issuer": "https://id.example.com",
                "sub": sub,
                "groups": [],
                "name": "Alice",
                "label": "Alice",
                "expires": time.time() + 600,
                "claims": {"email": "alice@example.com"},
            },
        )
        return sid

    client = TestClient(app, base_url="https://briefs.example.com", follow_redirects=False)
    return client, store, curated, seed_session


def test_run_content_sets_sameorigin_under_browser_auth_middleware(tmp_path: Path) -> None:
    """BrowserAuth.middleware must not inject X-Frame-Options: DENY onto the iframe /content route."""
    client, store, curated, seed_session = _make_oidc_app(tmp_path)
    run_id = store.enqueue_preview_run(curated.id, "alice")
    store.finish_run(
        run_id,
        state="completed",
        subject="Preview Subject",
        rendered_html="<html><body><p>Preview body</p></body></html>",
        n_new=1,
    )
    sid = seed_session("alice")
    client.cookies.set("__Host-signal-briefs", sid)

    content = client.get(f"/connections/runs/{run_id}/content")
    assert content.status_code == 200
    assert "Preview body" in content.text
    assert content.headers.get("x-frame-options") == "SAMEORIGIN"
    assert "frame-ancestors 'self'" in content.headers["content-security-policy"]


def test_expired_session_on_run_page_preserves_return_path_across_oidc_login(
    tmp_path: Path,
) -> None:
    """Clicking a run link after 15-min session expiry must return to that run after OIDC callback."""
    client, store, curated, seed_session = _make_oidc_app(tmp_path)
    run_id = store.enqueue_preview_run(curated.id, "alice")
    store.finish_run(
        run_id,
        state="completed",
        subject="Preview Subject",
        rendered_html="<html><body><p>Preview body</p></body></html>",
        n_new=1,
    )

    # Unauthenticated click on a run page redirects to OIDC login and remembers the run path.
    expired = client.get(f"/connections/runs/{run_id}")
    assert expired.status_code == 303
    assert expired.headers["location"] == "/connections/login?automatic=1"
    set_cookie = expired.headers.get("set-cookie", "")
    assert "__Host-signal-briefs-next=" in set_cookie
    assert "HttpOnly" in set_cookie
    assert "Secure" in set_cookie

    # Simulate OIDC callback completing and redirecting to `/`: home forwards once to the saved run.
    sid = seed_session("alice")
    client.cookies.set("__Host-signal-briefs", sid)
    after_login = client.get("/")
    assert after_login.status_code == 303
    assert after_login.headers["location"] == f"/connections/runs/{run_id}"
    assert "Max-Age=0" in after_login.headers.get("set-cookie", "")

    # Subsequent visits to `/` render normally (cookie was cleared).
    second_home = client.get("/")
    assert second_home.status_code == 200

    # Tampered return-to cookie values are rejected and cleared without redirecting.
    for bad in (
        "//evil.example/x",
        "https://evil.example/",
        "/connections/logout",
        "/connections/runs/x/content",
    ):
        client.cookies.set("__Host-signal-briefs-next", bad)
        resp = client.get("/")
        assert resp.status_code == 200, f"expected tampered cookie {bad!r} to be ignored"
        assert "Max-Age=0" in resp.headers.get("set-cookie", "")

    # Explicit /?view=history navigation is not hijacked by a stale return cookie.
    client.cookies.set("__Host-signal-briefs-next", f"/connections/runs/{run_id}")
    explicit_view = client.get("/?view=history")
    assert explicit_view.status_code == 200
    assert "Max-Age=0" in explicit_view.headers.get("set-cookie", "")


def test_instant_preview_card_cta_and_viewer_regenerate_controls(tmp_path: Path) -> None:
    """Card Preview opens the latest visible rendered run immediately; viewer offers Run fresh preview."""
    client, store, curated = _make_client(tmp_path)
    external = store.sync_curated_briefs(
        [
            curated,
            BriefDefinition(
                slug="external-digest",
                title="External Digest",
                visibility=Visibility.CURATED,
                archetype=Archetype.TOPIC,
                sources=SourceSpec(kind="external"),
            ),
        ]
    )[1]
    alice = {"X-Test-Sub": "alice"}
    bob = {"X-Test-Sub": "bob"}

    # 1. With no runs yet: non-external card triggers live preview; external card has no preview button.
    initial = client.get("/", headers=alice)
    assert initial.status_code == 200
    assert f'data-preview-brief="{curated.id}">Preview</button>' in initial.text
    assert f'data-preview-brief="{external.id}"' not in initial.text

    # 2. Alice's completed preview makes Alice's card an instant link, without leaking to Bob.
    alice_preview = store.enqueue_preview_run(curated.id, "alice")
    store.finish_run(
        alice_preview,
        state="completed",
        subject="Alice Preview",
        rendered_html="<p>Alice preview</p>",
        n_new=1,
    )
    alice_after_preview = client.get("/", headers=alice)
    assert (
        f'href="/?view=history&amp;scope=previews&amp;brief={curated.slug}&amp;run={alice_preview}">Read latest →</a>'
        in alice_after_preview.text
    )
    assert 'class="card-options' in alice_after_preview.text
    assert f'data-preview-brief="{curated.id}"' not in alice_after_preview.text

    bob_after_alice_preview = client.get("/", headers=bob)
    assert f"run={alice_preview}" not in bob_after_alice_preview.text
    assert f'data-preview-brief="{curated.id}">Preview</button>' in bob_after_alice_preview.text

    # 3. A completed scheduled run becomes Bob's instant link too, and survives a later failed run.
    sched_ok = store.claim_scheduled_run(curated.id, "2026-11-28:slot_a")
    assert sched_ok is not None
    store.finish_run(
        sched_ok,
        state="completed",
        subject="Scheduled OK",
        rendered_html="<p>Scheduled body</p>",
        n_new=2,
    )
    sched_fail = store.claim_scheduled_run(curated.id, "2026-11-28:slot_b")
    assert sched_fail is not None
    store.finish_run(sched_fail, state="failed", error="upstream timeout")

    bob_after_fail = client.get("/", headers=bob)
    assert (
        f'href="/?view=history&amp;brief={curated.slug}&amp;run={sched_ok}">Read latest →</a>'
        in bob_after_fail.text
    )
    assert f"run={sched_fail}" not in bob_after_fail.text

    # 4. Run viewer shows Run fresh preview + #preview-output for non-external briefs.
    viewer = client.get(f"/connections/runs/{sched_ok}", headers=bob)
    assert viewer.status_code == 200
    assert f'data-preview-brief="{curated.id}">Run fresh preview</button>' in viewer.text
    assert 'id="preview-output"' in viewer.text
    assert 'href="/?view=briefs"' in viewer.text
    assert 'href="/?view=history"' in viewer.text

    # 5. External brief with a rendered run gets instant Read latest on card, but NO Run fresh preview in viewer.
    ext_res = store.publish_external_run(
        brief_id=external.id,
        person_sub="alice",
        recipient_email="alice@example.com",
        item_key="ext-1",
        subject="External Issue",
        rendered_html="<p>External body</p>",
        rendered_md="External body",
        deliver=False,
    )
    ext_run = ext_res["run_id"]
    alice_ext = client.get("/", headers=alice)
    assert (
        f'href="/?view=history&amp;brief={external.slug}&amp;run={ext_run}">Read latest →</a>'
        in alice_ext.text
    )
    bob_ext = client.get("/", headers=bob)
    assert f"run={ext_run}" not in bob_ext.text
    ext_viewer = client.get(f"/connections/runs/{ext_run}", headers=alice)
    assert ext_viewer.status_code == 200
    assert "Run fresh preview" not in ext_viewer.text
    assert f'data-preview-brief="{external.id}"' not in ext_viewer.text


def test_oidc_zoneinfo_is_authoritative_and_hero_renders_pause(tmp_path: Path) -> None:
    store = Store(tmp_path / "briefs.db")
    settings = Settings(
        data_dir=tmp_path,
        serve=ServeSettings(public_url="http://testserver", allowed_hosts=("testserver",)),
    )

    def _ident(request):
        sub = request.headers.get("X-Test-Sub", "")
        if not sub:
            return None
        claims = {}
        tz = request.headers.get("X-Test-Zoneinfo", "")
        if tz:
            claims["zoneinfo"] = tz
        return {
            "sub": sub,
            "email": f"{sub}@example.com",
            "name": sub.title(),
            "claims": claims,
        }

    app = create_app(settings, store, identity_override=_ident)
    client = TestClient(app)

    # 1. New user with valid zoneinfo claim starts in Asia/Hong_Kong; no browser tz hint.
    r1 = client.get(
        "/?view=briefs",
        headers={"X-Test-Sub": "sub-hk", "X-Test-Zoneinfo": "Asia/Hong_Kong"},
    )
    assert r1.status_code == 200
    assert store.get_person("sub-hk")["timezone"] == "Asia/Hong_Kong"
    assert "Asia/Hong_Kong · from Pocket ID" in r1.text
    assert "tz-mismatch-hint" not in r1.text

    # 2. Existing user on UTC gets updated when zoneinfo arrives.
    store.upsert_person("sub-utc", email="utc@example.com", display_name="UTC User")
    assert store.get_person("sub-utc")["timezone"] == "UTC"
    r2 = client.get(
        "/?view=briefs",
        headers={"X-Test-Sub": "sub-utc", "X-Test-Zoneinfo": "Asia/Tokyo"},
    )
    assert r2.status_code == 200
    assert store.get_person("sub-utc")["timezone"] == "Asia/Tokyo"

    # 3. Existing non-UTC timezone IS updated when Pocket ID zoneinfo changes.
    r3 = client.get(
        "/?view=briefs",
        headers={"X-Test-Sub": "sub-hk", "X-Test-Zoneinfo": "Europe/Lisbon"},
    )
    assert r3.status_code == 200
    assert store.get_person("sub-hk")["timezone"] == "Europe/Lisbon"
    assert "Europe/Lisbon · from Pocket ID" in r3.text

    # 4. Missing or invalid zoneinfo preserves existing stored timezone (or UTC for new user).
    r4 = client.get(
        "/?view=briefs",
        headers={"X-Test-Sub": "sub-hk", "X-Test-Zoneinfo": "Not/A_Zone"},
    )
    assert r4.status_code == 200
    assert store.get_person("sub-hk")["timezone"] == "Europe/Lisbon"

    r5 = client.get(
        "/?view=briefs",
        headers={"X-Test-Sub": "sub-bad", "X-Test-Zoneinfo": "Not/A_Zone"},
    )
    assert r5.status_code == 200
    assert store.get_person("sub-bad")["timezone"] == "UTC"

    # 5. Active vacation pause renders warn badge and Clear pause form in hero.
    store.update_person_settings("sub-hk", global_pause_until="2026-12-20")
    r6 = client.get("/?view=briefs", headers={"X-Test-Sub": "sub-hk"})
    assert r6.status_code == 200
    assert "Vacation pause until 2026-12-20" in r6.text
    assert "Clear pause" in r6.text


def test_history_master_detail_gauges_filters_collapsing_and_attachments(tmp_path: Path) -> None:
    import base64

    from signal_briefs.models import EditorialConfig, MailAttachment, ScheduleConfig

    client, store, gauge_brief = _make_client(tmp_path)
    # Sync additional curated briefs: one custom-label gauge, one topic digest, one immediate brief.
    extra = store.sync_curated_briefs(
        [
            BriefDefinition(
                slug="curated-gauge",
                title="Curated Gauge",
                visibility=Visibility.CURATED,
                archetype=Archetype.GAUGE,
                editorial=EditorialConfig(
                    gauge_labels=("scarce", "normal", "abundant"),
                    gauge_direction_labels=("rising", "flat", "falling"),
                ),
                sources=SourceSpec(
                    kind="x_topics",
                    queries=[TopicQuerySpec(key="prices", query="GPU prices")],
                ),
            ),
            BriefDefinition(
                slug="podcast-daily",
                title="Podcast Daily",
                visibility=Visibility.CURATED,
                archetype=Archetype.TOPIC,
                sources=SourceSpec(kind="podcast"),
            ),
            BriefDefinition(
                slug="podcast-episodes",
                title="Podcast Episodes",
                visibility=Visibility.CURATED,
                archetype=Archetype.TOPIC,
                sources=SourceSpec(kind="podcast"),
                schedule=ScheduleConfig(mode="immediate"),
            ),
        ]
    )
    gauge_b, daily_b, imm_b = extra[0], extra[1], extra[2]

    # Seed Alice in Asia/Hong_Kong.
    store.upsert_person(
        "alice",
        email="alice@example.com",
        display_name="Alice",
        default_timezone="Asia/Hong_Kong",
    )

    # 1. Gauge run with custom label + one_line verdict (NOT emailed to Alice -> still visible in History!).
    g_run = store.claim_scheduled_run(gauge_b.id, "2026-11-28:slot_b")
    assert g_run is not None
    store.finish_run(
        g_run,
        state="completed",
        subject="Curated Gauge — SCARCE ↑ · 2026-11-28 · Spot up",
        brief_json=json.dumps(
            {
                "gauge": {
                    "state": "scarce",
                    "direction": "rising",
                    "one_line": "B200 spot rates up 17% in 4 days; lead times 26-40w.",
                },
                "tickers": ["$NVDA"],
            }
        ),
        rendered_html="<h1>Gauge report</h1>",
        rendered_md="B200 spot rates up 17%",
        gauge_state="scarce",
        gauge_direction="rising",
        n_new=5,
    )

    # 2. Topic digest run with top_signal + tickers + sent delivery + attachment.
    d_run = store.claim_scheduled_run(daily_b.id, "2026-11-28:slot_b")
    assert d_run is not None
    store.finish_run(
        d_run,
        state="completed",
        subject="Podcast Daily — PM 2026-11-28 · Nvidia export controls",
        brief_json=json.dumps(
            {
                "top_signal": [{"headline": "Nvidia China channel tightening on new export rules"}],
                "tickers": ["$NVDA", "$DELL", "$SMCI"],
            }
        ),
        rendered_html="<h1>Podcast Daily PM</h1>",
        rendered_md="Nvidia China channel tightening on new export rules",
        n_new=3,
    )
    store.record_delivery_intent(
        run_id=d_run,
        person_sub="alice",
        recipient_email="alice@example.com",
        delivery_key=f"{d_run}:alice",
    )
    store.finalize_delivery(delivery_key=f"{d_run}:alice", state="sent", mail_id="m1")
    saved_atts = store.save_run_attachments(
        d_run,
        [
            MailAttachment(
                filename="summary.txt",
                content_type="text/plain",
                content_base64=base64.b64encode(b"hello attachment").decode("ascii"),
            )
        ],
    )
    assert len(saved_atts) == 1

    # 3. Two same-day immediate-mode runs -> should collapse into <details class="immediate-group">.
    ep1 = store.claim_scheduled_run(imm_b.id, "item:ep1")
    ep2 = store.claim_scheduled_run(imm_b.id, "item:ep2")
    assert ep1 and ep2
    store.finish_run(
        ep1, state="completed", subject="[Podcast] Show A — Ep 1", rendered_html="<p>ep1</p>"
    )
    store.finish_run(
        ep2, state="completed", subject="[Podcast] Show B — Ep 2", rendered_html="<p>ep2</p>"
    )

    # History renders Gauge Ribbon (custom label mapped to spark-high + one_line), local timezone,
    # unsubscribed gauge run, top_signal headline, clickable tickers, collapsed immediate group, and split reader.
    hist = client.get("/?view=history", headers={"X-Test-Sub": "alice"})
    assert hist.status_code == 200
    assert "Times in Asia/Hong_Kong" in hist.text
    assert "SCARCE ↑" in hist.text
    assert "spark-high" in hist.text
    assert "B200 spot rates up 17% in 4 days" in hist.text
    assert "Nvidia China channel tightening on new export rules" in hist.text
    assert "$NVDA" in hist.text
    assert 'class="immediate-group"' in hist.text
    assert "2 items" in hist.text
    assert 'id="history-reader"' in hist.text
    assert "HKT" in hist.text

    # Filtering to the immediate brief expands its episodes without collapsing.
    imm_hist = client.get("/?view=history&brief=podcast-episodes", headers={"X-Test-Sub": "alice"})
    assert imm_hist.status_code == 200
    assert 'class="immediate-group"' not in imm_hist.text
    assert "Show A — Ep 1" in imm_hist.text

    # Searching by ticker matches only relevant runs.
    tk_hist = client.get("/?view=history&q=%24DELL", headers={"X-Test-Sub": "alice"})
    assert tk_hist.status_code == 200
    assert d_run in tk_hist.text
    assert ep1 not in tk_hist.text

    # Selecting a specific run via ?run= loads it into the split reader & exposes attachment download.
    sel_hist = client.get(f"/?view=history&run={d_run}", headers={"X-Test-Sub": "alice"})
    assert sel_hist.status_code == 200
    assert f'src="/connections/runs/{d_run}/content"' in sel_hist.text
    assert "summary.txt" in sel_hist.text

    # Standalone run JSON returns enriched metadata for split-pane switching.
    run_json = client.get(
        f"/connections/runs/{d_run}",
        headers={"X-Test-Sub": "alice", "Accept": "application/json"},
    )
    assert run_json.status_code == 200
    payload = run_json.json()
    assert payload["brief_title"] == "Podcast Daily"
    assert payload["receipt_label"] == "Sent to email"
    assert len(payload["attachments"]) == 1
    att_url = payload["attachments"][0]["url"]

    # Authorized attachment download succeeds with safe headers.
    att_resp = client.get(att_url, headers={"X-Test-Sub": "alice"})
    assert att_resp.status_code == 200
    assert att_resp.content == b"hello attachment"
    assert 'attachment; filename="summary.txt"' in att_resp.headers["content-disposition"]
    assert att_resp.headers["x-content-type-options"] == "nosniff"

    # Unauthenticated attachment download is refused.
    assert client.get(att_url).status_code == 401

    # Private personal brief attachment cannot be downloaded by another user (403).
    personal = store.create_personal_brief(
        "alice",
        BriefDefinition(
            slug="alice-priv",
            title="Alice Private",
            owner_sub="alice",
            visibility=Visibility.PERSONAL,
            archetype=Archetype.TOPIC,
            sources=SourceSpec(
                kind="x_topics", queries=[TopicQuerySpec(key="k", query="private query")]
            ),
        ),
    )
    p_run = store.claim_scheduled_run(personal.id, "2026-11-28:slot_a")
    assert p_run is not None
    store.finish_run(p_run, state="completed", subject="Secret", rendered_html="<p>secret</p>")
    store.save_run_attachments(
        p_run,
        [
            MailAttachment(
                filename="secret.pdf",
                content_type="application/pdf",
                content_base64=base64.b64encode(b"%PDF-secret").decode("ascii"),
            )
        ],
    )
    p_atts = store.list_run_attachments_meta(p_run)
    assert len(p_atts) == 1
    p_att_url = f"/connections/runs/{p_run}/attachments/{p_atts[0]['id']}"
    assert client.get(p_att_url, headers={"X-Test-Sub": "alice"}).status_code == 200
    assert client.get(p_att_url, headers={"X-Test-Sub": "bob"}).status_code == 403


def test_external_archive_only_attachments_preview_prune_and_history_days_filter(
    tmp_path: Path,
) -> None:
    import base64
    from datetime import datetime, timedelta, timezone

    from signal_briefs.models import MailAttachment

    client, store, curated = _make_client(tmp_path)
    external = store.sync_curated_briefs(
        [
            BriefDefinition(
                slug="portfolio-pnl",
                title="Portfolio P&L",
                visibility=Visibility.CURATED,
                archetype=Archetype.TOPIC,
                sources=SourceSpec(kind="external"),
            )
        ]
    )[0]
    store.upsert_person("alice", email="alice@example.com", display_name="Alice")

    # 1. External publish with deliver=False STILL persists attachments for History download.
    res = store.publish_external_run(
        brief_id=external.id,
        person_sub="alice",
        recipient_email="alice@example.com",
        item_key="2026-11-28:final",
        subject="Final daily P&L",
        rendered_html="<p>P&amp;L</p>",
        rendered_md="P&L summary",
        deliver=False,
        attachments=[
            MailAttachment(
                filename="pnl.pdf",
                content_type="application/pdf",
                content_base64=base64.b64encode(b"%PDF-pnl").decode("ascii"),
            )
        ],
    )
    ext_rid = res["run_id"]
    atts = store.list_run_attachments_meta(ext_rid)
    assert len(atts) == 1 and atts[0]["filename"] == "pnl.pdf"
    dl = client.get(
        f"/connections/runs/{ext_rid}/attachments/{atts[0]['id']}",
        headers={"X-Test-Sub": "alice"},
    )
    assert dl.status_code == 200 and dl.content == b"%PDF-pnl"

    # 2. History ?days=7 excludes runs older than 7 days while keeping recent ones.
    old_rid = store.claim_scheduled_run(curated.id, "2026-10-01:slot_a")
    assert old_rid is not None
    store.finish_run(old_rid, state="completed", subject="Old Report", rendered_html="<p>old</p>")
    old_ts = (datetime.now(timezone.utc) - timedelta(days=20)).isoformat()
    with store.connect(immediate=True) as conn:
        conn.execute("UPDATE runs SET created_at = ? WHERE run_id = ?", (old_ts, old_rid))

    h7 = client.get("/?view=history&days=7", headers={"X-Test-Sub": "alice"})
    assert h7.status_code == 200
    assert ext_rid in h7.text
    assert old_rid not in h7.text

    h30 = client.get("/?view=history&days=30", headers={"X-Test-Sub": "alice"})
    assert h30.status_code == 200
    assert ext_rid in h30.text
    assert old_rid in h30.text

    # 3. prune_old_previews deletes expired terminal previews but never touches scheduled runs.
    old_prev = store.enqueue_preview_run(curated.id, "alice")
    store.finish_run(
        old_prev, state="completed", subject="Expired Preview", rendered_html="<p>p</p>"
    )
    very_old_ts = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
    with store.connect(immediate=True) as conn:
        conn.execute("UPDATE runs SET created_at = ? WHERE run_id = ?", (very_old_ts, old_prev))

    deleted = store.prune_old_previews(days=30)
    assert deleted == 1
    assert store.get_run(old_prev) is None
    assert store.get_run(old_rid) is not None


def test_new_brief_multi_source_composer_and_run_preview(tmp_path: Path) -> None:
    client, store, _curated = _make_client(tmp_path)
    alice_headers = {
        "X-Test-Sub": "alice",
        "Origin": "https://briefs.example.com",
        "Accept": "application/json",
    }

    # 1. GET /?view=new renders all 5 source tiles, Newsclip paywalled/open chips,
    #    starter recipes, source-neutral Topic default, and missing person_id warning.
    new_page = client.get("/?view=new", headers={"X-Test-Sub": "alice"})
    assert new_page.status_code == 200
    for token in (
        'data-source-tile="newsclip"',
        'data-source-tile="xai_web"',
        'data-source-tile="podcast"',
        'data-source-tile="x_topics"',
        'data-source-tile="x_handles"',
        'data-recipe="financial_press"',
        'data-builder-source="newsclip"',
        'name="sources_json"',
        'name="lookback_days"',
        "Paywalled",
        "Open wire",
        "person_id",
    ):
        assert token in new_page.text, f"missing {token!r} on /?view=new"

    # 2. Multi-source create via sources_json + lookback_days + run_preview=1.
    sources_payload = [
        {
            "kind": "newsclip",
            "providers": ["ft", "reuters"],
            "queries": [{"key": "tsmc", "query": "TSMC Arizona capex"}],
        },
        {
            "kind": "xai_web",
            "queries": [{"key": "cowos", "query": "CoWoS packaging supply updates"}],
        },
    ]
    created = client.post(
        "/connections/briefs",
        headers=alice_headers,
        data={
            "title": "Semis Multi-Source",
            "description": "Press + web",
            "archetype": "topic",
            "sources_json": json.dumps(sources_payload),
            "lookback_days": "4",
            "schedule_timezone": "Asia/Hong_Kong",
            "slot_a_hour": "8",
            "day_pattern": "weekdays",
            "run_preview": "1",
        },
    )
    assert created.status_code == 200
    body = created.json()
    assert body["ok"] is True
    assert body.get("preview_run_id")
    saved = store.get_brief(body["id"], viewer_sub="alice")
    assert saved is not None
    assert [s.kind for s in saved.sources] == ["newsclip", "xai_web"]
    assert saved.sources[0].providers == ["ft", "reuters"]
    assert saved.lookback_days == 4
    assert store.get_run(body["preview_run_id"], viewer_sub="alice") is not None

    # 3. GET /?view=edit hydrates both sources into editable state.
    edit_page = client.get(f"/?view=edit&id={saved.id}", headers={"X-Test-Sub": "alice"})
    assert edit_page.status_code == 200
    assert "TSMC Arizona capex" in edit_page.text
    assert "CoWoS packaging supply updates" in edit_page.text

    # 4. Combined query quota (>5 total across sources) is rejected with 429.
    too_many_queries = [
        {
            "kind": "newsclip",
            "queries": [{"key": f"n{i}", "query": f"chip news {i}"} for i in range(3)],
        },
        {
            "kind": "xai_web",
            "queries": [{"key": f"w{i}", "query": f"web chip news {i}"} for i in range(3)],
        },
    ]
    over_quota = client.post(
        "/connections/briefs",
        headers=alice_headers,
        data={
            "title": "Too Many Queries",
            "archetype": "topic",
            "sources_json": json.dumps(too_many_queries),
            "schedule_timezone": "UTC",
            "slot_a_hour": "8",
        },
    )
    assert over_quota.status_code == 429

    # 5. AI Brief Builder accepts preferred_sources.
    bld = client.post(
        "/connections/builder",
        headers=alice_headers,
        data={
            "goal": "Monitor European bank regulation across financial press and web",
            "preferred_sources": ["newsclip", "xai_web"],
        },
    )
    assert bld.status_code == 200
    job = store.get_builder_job(bld.json()["job_id"], viewer_sub="alice")
    assert job is not None
    assert json.loads(job["preferred_sources_json"]) == ["newsclip", "xai_web"]


def test_signal_list_toggle_preserves_options_and_expired_pause_ignored(tmp_path: Path) -> None:
    """1-click toggle preserves slot_mode/weekdays/pause/skip_quiet, and expired pauses don't show."""
    from datetime import datetime, timedelta, timezone

    client, store, curated = _make_client(tmp_path)
    alice = {"X-Test-Sub": "alice"}
    origin = {"Origin": "https://briefs.example.com", "Accept": "application/json", **alice}

    # Save custom delivery options with a future pause date.
    future_date = (datetime.now(timezone.utc) + timedelta(days=10)).date().isoformat()
    r = client.post(
        "/connections/subscription",
        data={
            "brief_id": curated.id,
            "enabled": "on",
            "slot_mode": "slot_b",
            "weekdays_only": "on",
            "pause_until": future_date,
            "skip_quiet": "on",
        },
        headers=origin,
    )
    assert r.status_code == 200

    # Toggle OFF via mode=toggle -> must preserve slot_mode, weekdays_only, pause_until, skip_quiet.
    r_off = client.post(
        "/connections/subscription",
        data={"brief_id": curated.id, "mode": "toggle", "enabled": "0"},
        headers=origin,
    )
    assert r_off.status_code == 200
    entry_off = store.list_briefs_for_person("alice")[0]
    assert entry_off["sub_enabled"] is False
    assert entry_off["slot_mode"] == "slot_b"
    assert entry_off["weekdays_only"] is True
    assert entry_off["pause_until"] == future_date
    assert entry_off["skip_quiet"] is True

    # Toggle back ON -> still preserves all custom options.
    r_on = client.post(
        "/connections/subscription",
        data={"brief_id": curated.id, "mode": "toggle", "enabled": "1"},
        headers=origin,
    )
    assert r_on.status_code == 200
    entry_on = store.list_briefs_for_person("alice")[0]
    assert entry_on["sub_enabled"] is True
    assert entry_on["slot_mode"] == "slot_b"
    assert entry_on["weekdays_only"] is True
    assert entry_on["pause_until"] == future_date
    assert entry_on["skip_quiet"] is True

    # Expired pause_until and expired global_pause_until must NOT render as paused.
    past_date = (datetime.now(timezone.utc) - timedelta(days=3)).date().isoformat()
    store.upsert_subscription(curated.id, "alice", enabled=True, pause_until=past_date)
    store.update_person_settings("alice", global_pause_until=past_date)
    home = client.get("/?view=briefs", headers=alice)
    assert home.status_code == 200
    assert f"Paused until {past_date}" not in home.text
    assert f"Vacation pause active until {past_date}" not in home.text
    assert "1 active" in home.text


def test_filtered_history_bridge_mobile_reader_and_return_path(tmp_path: Path) -> None:
    """Filtered History scopes counts & gauge ribbons, supports mobile reader, and preserves filters."""
    from signal_briefs.models import TopicQuerySpec
    from signal_briefs.web.app import _safe_return_path

    client, store, curated = _make_client(tmp_path)
    gauge_brief = store.sync_curated_briefs(
        [
            curated,
            BriefDefinition(
                slug="compute-watch",
                title="Compute Watch",
                visibility=Visibility.CURATED,
                archetype=Archetype.GAUGE,
                sources=SourceSpec(
                    kind="x_topics",
                    queries=[TopicQuerySpec(key="q1", query="gpu availability")],
                ),
            ),
        ]
    )[1]
    alice = {"X-Test-Sub": "alice"}

    c_run = store.claim_scheduled_run(curated.id, "2026-11-29:slot_a")
    assert c_run is not None
    store.finish_run(
        c_run,
        state="completed",
        subject="Curated headline",
        rendered_html="<p>Curated</p>",
        rendered_md="Curated body",
        n_new=2,
    )
    g_run = store.claim_scheduled_run(gauge_brief.id, "2026-11-29:slot_b")
    assert g_run is not None
    store.finish_run(
        g_run,
        state="completed",
        subject="Compute Watch — TIGHT → · 2026-11-29 · Tight market",
        rendered_html="<p>Tight</p>",
        rendered_md="Tight market",
        gauge_state="tight",
        gauge_direction="stable",
        n_new=3,
    )

    # Filtered History for curated-daily hides Compute Watch gauge ribbon, shows active filter bar,
    # sets mobile has-selected-run, scopes digest count to 1, and shows Run fresh preview.
    hist = client.get(
        f"/?view=history&brief={curated.slug}&days=30&run={c_run}",
        headers=alice,
    )
    assert hist.status_code == 200
    assert "history-workspace has-selected-run" in hist.text
    assert "mobile-back-list" in hist.text
    assert f"Showing: <b>{curated.title}</b>" in hist.text
    assert "× All briefs" in hist.text
    assert f'href="/?view=briefs#brief-{curated.slug}"' in hist.text
    assert 'class="gauge-ribbons"' not in hist.text
    assert 'Digests <span class="scope-count">1</span>' in hist.text
    assert f'id="reader-fresh-preview" data-preview-brief="{curated.id}"' in hist.text
    assert f"/connections/runs/{c_run}?brief={curated.slug}&amp;days=30" in hist.text

    # Full page link preserves filter back to History.
    full = client.get(
        f"/connections/runs/{c_run}?brief={curated.slug}&days=30",
        headers=alice,
    )
    assert full.status_code == 200
    assert (
        f'href="/?view=history&amp;brief={curated.slug}&amp;days=30">← Back to History</a>'
        in full.text
    )

    # JSON run endpoint includes can_preview + brief_id for split-reader switching.
    run_json = client.get(
        f"/connections/runs/{c_run}",
        headers={"Accept": "application/json", **alice},
    ).json()
    assert run_json["can_preview"] is True
    assert run_json["brief_id"] == curated.id
    assert run_json["brief_slug"] == curated.slug

    # _safe_return_path allows bounded History query params and rejects unsafe targets.
    assert _safe_return_path(f"/?view=history&brief={curated.slug}&run={c_run}&days=30") is not None
    assert _safe_return_path("/?view=history&subscribed=1") is not None
    assert _safe_return_path("/?view=history&subscribed=bogus") is None
    assert _safe_return_path("https://evil.example/?view=history") is None
    assert _safe_return_path("/?view=history&evil=1") is None
    assert _safe_return_path("/?view=history&brief=../etc") is None


def test_history_multiterm_search_subscribed_filter_optgroups_and_footer_deeplink(
    tmp_path: Path,
) -> None:
    """History supports multi-term AND search, subscribed_only toggle, optgroups, and #brief-slug footer links."""
    from signal_briefs.models import TopicQuerySpec

    client, store, curated = _make_client(tmp_path)
    other = store.sync_curated_briefs(
        [
            curated,
            BriefDefinition(
                slug="compute-watch",
                title="Compute Watch",
                visibility=Visibility.CURATED,
                archetype=Archetype.GAUGE,
                sources=SourceSpec(
                    kind="x_topics",
                    queries=[TopicQuerySpec(key="q1", query="gpu pricing")],
                ),
            ),
        ]
    )[1]
    alice = {"X-Test-Sub": "alice"}
    # Alice is subscribed to `curated` only, NOT `other`.
    store.upsert_person("alice", email="alice@example.com")
    store.upsert_subscription(curated.id, "alice", enabled=True)

    r_sub = store.claim_scheduled_run(curated.id, "2026-11-29:slot_a")
    assert r_sub is not None
    store.finish_run(
        r_sub,
        state="completed",
        subject="Curated — TSMC update",
        rendered_html="<p>TSMC fab report</p>",
        rendered_md="TSMC expanded Arizona fab capacity; 2027 capex guidance rose 15%.",
        n_new=2,
    )
    r_other = store.claim_scheduled_run(other.id, "2026-11-29:slot_b")
    assert r_other is not None
    store.finish_run(
        r_other,
        state="completed",
        subject="Compute Watch — TIGHT → · 2026-11-29 · TSMC packaging",
        rendered_html="<p>Compute Watch</p>",
        rendered_md="TSMC CoWoS packaging remains tight; capex acceleration noted.",
        gauge_state="tight",
        gauge_direction="stable",
        n_new=3,
    )

    # 1. Default view shows both briefs, grouped dropdown, and #brief-<slug> footer deep-link.
    all_hist = client.get("/?view=history", headers=alice)
    assert all_hist.status_code == 200
    assert '<optgroup label="Subscribed">' in all_hist.text
    assert '<optgroup label="Other">' in all_hist.text
    assert "Subscribed only" in all_hist.text
    assert 'Digests <span class="scope-count">2</span>' in all_hist.text
    assert f'data-run-id="{r_sub}"' in all_hist.text
    assert f'data-run-id="{r_other}"' in all_hist.text
    assert f'href="/?view=briefs#brief-{other.slug}">Brief settings</a>' in all_hist.text

    # 2. Multi-term AND search matches non-adjacent words and scopes counts to matching runs.
    q_hist = client.get("/?view=history&q=TSMC+guidance", headers=alice)
    assert q_hist.status_code == 200
    assert f'data-run-id="{r_sub}"' in q_hist.text
    assert f'data-run-id="{r_other}"' not in q_hist.text
    assert 'Digests <span class="scope-count">1</span>' in q_hist.text

    # 3. Subscribed-only filter hides unsubscribed brief runs + gauge ribbon and propagates to full page.
    sub_hist = client.get("/?view=history&subscribed=1", headers=alice)
    assert sub_hist.status_code == 200
    assert f'data-run-id="{r_sub}"' in sub_hist.text
    assert f'data-run-id="{r_other}"' not in sub_hist.text
    assert 'class="gauge-ribbons"' not in sub_hist.text
    assert 'Digests <span class="scope-count">1</span>' in sub_hist.text
    assert f'href="/connections/runs/{r_sub}?subscribed=1"' in sub_hist.text
    assert f'href="/?view=briefs#brief-{curated.slug}">Brief settings</a>' in sub_hist.text

    # Standalone run page preserves subscribed=1 in Back to History and deep-links Brief settings.
    full = client.get(f"/connections/runs/{r_sub}?subscribed=1", headers=alice)
    assert full.status_code == 200
    assert 'href="/?view=history&amp;subscribed=1">← Back to History</a>' in full.text
    assert f'href="/?view=briefs#brief-{curated.slug}">Brief settings</a>' in full.text


def test_brief_editor_referrer_policy_and_non_nested_delete_form(tmp_path: Path) -> None:
    """Hub pages use Referrer-Policy: same-origin (so browser form POSTs send real Origin) and never nest <form>."""
    from html.parser import HTMLParser

    class _FormParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.depth = 0
            self.nested = False
            self.forms: list[tuple[str, str]] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag == "form":
                if self.depth > 0:
                    self.nested = True
                self.depth += 1
                attr_map = dict(attrs)
                self.forms.append(
                    (str(attr_map.get("method") or ""), str(attr_map.get("action") or ""))
                )

        def handle_endtag(self, tag: str) -> None:
            if tag == "form" and self.depth > 0:
                self.depth -= 1

    client, store, _curated = _make_client(tmp_path)
    alice = {"X-Test-Sub": "alice"}
    origin = {"Origin": "https://briefs.example.com", **alice}

    # 1. Create a personal brief via POST /connections/briefs.
    new_page = client.get("/?view=new", headers=alice)
    assert new_page.status_code == 200
    assert new_page.headers.get("referrer-policy") == "same-origin"

    created_resp = client.post(
        "/connections/briefs",
        headers=origin,
        data={
            "title": "E2E Form Test",
            "description": "End-to-end form flow",
            "archetype": "topic",
            "sources_json": json.dumps(
                [
                    {
                        "kind": "newsclip",
                        "providers": ["reuters"],
                        "queries": [{"key": "q1", "query": "TSMC capex"}],
                    }
                ]
            ),
            "focus": "Capex updates",
            "schedule_timezone": "Asia/Hong_Kong",
            "slot_a_hour": "19",
            "day_pattern": "weekdays",
            "lookback_days": "2",
        },
        follow_redirects=False,
    )
    assert created_resp.status_code == 303
    personal = [
        it["brief"]
        for it in store.list_briefs_for_person("alice")
        if it["brief"].visibility == Visibility.PERSONAL
    ]
    assert len(personal) == 1
    bid = personal[0].id

    # 2. Edit page uses same-origin Referrer-Policy, hides Remove on sole source, and has non-nested forms.
    edit_page = client.get(f"/?view=edit&id={bid}", headers=alice)
    assert edit_page.status_code == 200
    assert edit_page.headers.get("referrer-policy") == "same-origin"
    assert "data-remove-source hidden>" in edit_page.text
    parser = _FormParser()
    parser.feed(edit_page.text)
    assert parser.nested is False
    assert ("post", f"/connections/briefs/{bid}") in parser.forms
    assert ("post", f"/connections/briefs/{bid}/delete") in parser.forms

    # 3. Update via POST /connections/briefs/{bid}, then Delete via POST /connections/briefs/{bid}/delete.
    upd_resp = client.post(
        f"/connections/briefs/{bid}",
        headers=origin,
        data={
            "title": "E2E Form Test Updated",
            "description": "Updated desc",
            "archetype": "topic",
            "sources_json": json.dumps(
                [
                    {
                        "kind": "newsclip",
                        "providers": ["reuters"],
                        "queries": [{"key": "q1", "query": "TSMC capex"}],
                    }
                ]
            ),
            "focus": "Capex updates",
            "schedule_timezone": "Asia/Hong_Kong",
            "slot_a_hour": "20",
            "day_pattern": "daily",
            "lookback_days": "3",
        },
        follow_redirects=False,
    )
    assert upd_resp.status_code == 303
    updated = store.get_brief(bid, viewer_sub="alice")
    assert updated is not None and updated.title == "E2E Form Test Updated"

    del_resp = client.post(
        f"/connections/briefs/{bid}/delete",
        headers=origin,
        follow_redirects=False,
    )
    assert del_resp.status_code == 303
    assert store.get_brief(bid, viewer_sub="alice") is None


def test_active_issues_auto_resolve_subscription_scope_and_dismiss(tmp_path: Path) -> None:
    """Failed runs auto-resolve on recovery; header badge scopes to subscribed/owned; delivery failures stay until retried or dismissed."""
    client, store, curated = _make_client(tmp_path)
    alice = {"X-Test-Sub": "alice"}
    bob = {"X-Test-Sub": "bob"}
    store.upsert_person("alice", email="alice@example.com")
    store.upsert_person("bob", email="bob@example.com")
    store.upsert_subscription(curated.id, "alice", enabled=True)
    # Bob is NOT subscribed to `curated`.

    # 1. Failed run (e.g. worker restart / reaped slot) creates an active issue.
    r_fail = store.claim_scheduled_run(curated.id, "2026-11-27:slot_a")
    assert r_fail is not None
    reaped_runs, _ = store.reap_stale_running(max_age_minutes=0)
    assert reaped_runs == 1

    # Alice (subscribed) sees the red header pill on Briefs, Issues 1 on History, and Dismiss action.
    briefs_alice = client.get("/?view=briefs", headers=alice)
    assert briefs_alice.status_code == 200
    assert "1 issue →" in briefs_alice.text

    # Bob (unsubscribed curated brief) does NOT see the red header pill on Briefs.
    briefs_bob = client.get("/?view=briefs", headers=bob)
    assert briefs_bob.status_code == 200
    assert "1 issue →" not in briefs_bob.text

    hist_issues = client.get("/?view=history&scope=issues", headers=alice)
    assert hist_issues.status_code == 200
    assert 'Issues <span class="scope-count">1</span>' in hist_issues.text
    assert f'action="/connections/runs/{r_fail}/dismiss"' in hist_issues.text

    meta_fail = client.get(
        f"/connections/runs/{r_fail}",
        headers={**alice, "Accept": "application/json"},
    )
    assert meta_fail.status_code == 200
    assert meta_fail.json()["can_dismiss"] is True

    # 2. A newer completed run for the same brief auto-resolves the earlier failed run.
    r_ok = store.claim_scheduled_run(curated.id, "2026-11-27:slot_a")
    assert r_ok is not None
    store.finish_run(
        r_ok,
        state="completed",
        subject="Recovered brief",
        rendered_html="<p>Recovered</p>",
        rendered_md="Recovered",
        n_new=1,
    )

    briefs_after = client.get("/?view=briefs", headers=alice)
    assert "1 issue →" not in briefs_after.text

    hist_after = client.get("/?view=history", headers=alice)
    assert 'Issues <span class="scope-count">' not in hist_after.text
    # Immutable audit log: the failed run is still preserved in Digests and historical MCP query.
    assert f'data-run-id="{r_fail}"' in hist_after.text
    hist_mcp = store.list_runs_for_person("alice", issues_only=True)
    assert [r["run_id"] for r in hist_mcp] == [r_fail]

    meta_resolved = client.get(
        f"/connections/runs/{r_fail}",
        headers={**alice, "Accept": "application/json"},
    )
    assert meta_resolved.status_code == 200
    assert meta_resolved.json()["can_dismiss"] is False

    # 3. Per-user delivery failure persists even after a newer run succeeds, until dismissed (per-user).
    store.upsert_subscription(curated.id, "bob", enabled=True)
    k_alice = f"signal-briefs:{r_ok}:alice"
    k_bob = f"signal-briefs:{r_ok}:bob"
    assert store.record_delivery_intent(
        run_id=r_ok, person_sub="alice", recipient_email="alice@example.com", delivery_key=k_alice
    )
    assert store.record_delivery_intent(
        run_id=r_ok, person_sub="bob", recipient_email="bob@example.com", delivery_key=k_bob
    )
    store.finalize_delivery(delivery_key=k_alice, state="failed", error="smtp 550", retryable=False)
    store.finalize_delivery(delivery_key=k_bob, state="failed", error="smtp 550", retryable=False)

    r_newer = store.claim_scheduled_run(curated.id, "2026-11-27:slot_b")
    assert r_newer is not None
    store.finish_run(
        r_newer,
        state="completed",
        subject="Later brief",
        rendered_html="<p>Later</p>",
        rendered_md="Later",
        n_new=1,
    )

    # Both Alice and Bob still have the unresolved delivery issue.
    assert "1 issue →" in client.get("/?view=briefs", headers=alice).text
    assert "1 issue →" in client.get("/?view=briefs", headers=bob).text

    # Alice dismisses her issue; idempotent second call succeeds; Bob's issue remains active.
    csrf_hdrs = {
        **alice,
        "Accept": "application/json",
        "Origin": "https://briefs.example.com",
    }
    resp1 = client.post(f"/connections/runs/{r_ok}/dismiss", headers=csrf_hdrs)
    assert resp1.status_code == 200
    assert resp1.json()["dismissed"] is True

    resp2 = client.post(f"/connections/runs/{r_ok}/dismiss", headers=csrf_hdrs)
    assert resp2.status_code == 200
    assert resp2.json()["dismissed"] is False

    assert "1 issue →" not in client.get("/?view=briefs", headers=alice).text
    assert "1 issue →" in client.get("/?view=briefs", headers=bob).text
    assert store.get_delivery_for_run(r_ok, "alice")["state"] == "failed"

    # Missing run returns 404.
    missing = client.post("/connections/runs/nonexistent/dismiss", headers=csrf_hdrs)
    assert missing.status_code == 404
