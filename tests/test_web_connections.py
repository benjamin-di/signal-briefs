"""HTTP & security boundary tests for the Signal Briefs Connections UI."""

from __future__ import annotations

from pathlib import Path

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
        return {
            "sub": sub,
            "email": f"{sub}@example.com",
            "label": sub.title(),
        }

    app = create_app(settings, store, identity_override=fake_identity)
    return TestClient(app), store, curated


def test_unauthenticated_and_cross_origin_refused(tmp_path: Path) -> None:
    client, _store, curated = _make_client(tmp_path)
    assert client.get("/connections/").status_code == 401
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
    home = client.get("/connections/", headers={"X-Test-Sub": "alice"})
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
        client.get(
            f"/connections/?view=edit&id={brief_id}", headers={"X-Test-Sub": "bob"}
        ).status_code
        == 403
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

    # 6. Settings save increments revision; stale revision is rejected.
    s1 = client.post(
        "/connections/settings",
        headers=alice_headers,
        data={"timezone": "Asia/Hong_Kong", "global_pause_until": "", "revision": "1"},
    )
    assert s1.status_code == 200
    assert s1.json()["revision"] == 2
    s_stale = client.post(
        "/connections/settings",
        headers=alice_headers,
        data={"timezone": "UTC", "global_pause_until": "", "revision": "1"},
    )
    assert s_stale.status_code == 400

    # 7. Assets serve cleanly.
    assert client.get("/connections/assets/app.css").status_code == 200
    assert client.get("/connections/assets/app.js").status_code == 200
    assert store.get_person("alice")["timezone"] == "Asia/Hong_Kong"
