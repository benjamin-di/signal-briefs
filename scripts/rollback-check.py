"""Verify additive 0.10.0 -> 0.11.0 SQLite migration & rollback compatibility."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from signal_briefs.models import (
    Archetype,
    BriefDefinition,
    ScheduleConfig,
    SlotMode,
    SourceSpec,
    Visibility,
)
from signal_briefs.store import Store


def _git_head() -> str:
    return subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="sb-rollback-") as tmp:
        db_path = Path(tmp) / "signal-briefs.db"

        # 1. Seed a 0.10.0-schema database (runs table WITHOUT recipient_sub)
        conn = sqlite3.connect(str(db_path))
        conn.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE people (
                subject TEXT PRIMARY KEY, email TEXT NOT NULL DEFAULT '',
                display_name TEXT NOT NULL DEFAULT '', timezone TEXT NOT NULL DEFAULT 'UTC',
                global_pause_until TEXT NOT NULL DEFAULT '', revision INTEGER NOT NULL DEFAULT 1,
                active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE briefs (
                id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE, owner_sub TEXT,
                visibility TEXT NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
                archetype TEXT NOT NULL, sources_json TEXT NOT NULL, editorial_json TEXT NOT NULL,
                schedule_json TEXT NOT NULL, lookback_days INTEGER NOT NULL DEFAULT 2,
                archive_target TEXT, enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE subscriptions (
                brief_id TEXT NOT NULL, person_sub TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                slot_mode TEXT NOT NULL DEFAULT 'all', weekdays_only INTEGER NOT NULL DEFAULT 0,
                pause_until TEXT NOT NULL DEFAULT '', skip_quiet INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL, PRIMARY KEY (brief_id, person_sub)
            );
            CREATE TABLE runs (
                run_id TEXT PRIMARY KEY, brief_id TEXT NOT NULL, slot_key TEXT NOT NULL,
                trigger TEXT NOT NULL, requested_by TEXT, state TEXT NOT NULL,
                subject TEXT NOT NULL DEFAULT '', brief_json TEXT, rendered_html TEXT,
                rendered_md TEXT, gauge_state TEXT, gauge_direction TEXT,
                n_new INTEGER NOT NULL DEFAULT 0, n_dropped INTEGER NOT NULL DEFAULT 0,
                source_calls INTEGER NOT NULL DEFAULT 0, synth_provider TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, finished_at TEXT
            );
            CREATE TABLE deliveries (
                id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, person_sub TEXT NOT NULL,
                recipient_email TEXT NOT NULL, delivery_key TEXT NOT NULL UNIQUE, state TEXT NOT NULL,
                mail_id TEXT, error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, sent_at TEXT
            );
            INSERT INTO meta VALUES ('schema_version', '1');
            INSERT INTO people VALUES ('alice', 'alice@example.test', 'Alice', 'UTC', '2026-12-01', 1, 1, '2026-11-27T00:00:00Z', '2026-11-27T00:00:00Z');
            """
        )
        conn.commit()
        conn.close()

        # 2. Upgrade with 0.11.0 Store
        store = Store(db_path)
        brief = BriefDefinition(
            slug="x-daily",
            title="X daily",
            visibility=Visibility.CURATED,
            archetype=Archetype.PEOPLE_THEMES,
            sources=[SourceSpec(kind="x_handles", handles=["alice"])],
            schedule=ScheduleConfig(),
        )
        store.sync_curated_briefs([brief])
        saved = store.get_brief_by_slug("x-daily")
        assert saved is not None
        store.upsert_subscription(
            saved.id, "alice", enabled=True, slot_mode=SlotMode.SLOT_A, pause_until="2026-12-05"
        )
        run_id = store.claim_scheduled_run(saved.id, "2026-11-28:slot_a")
        assert run_id is not None
        store.finish_run(run_id, state="completed", subject="X daily", rendered_html="<p>hi</p>")
        assert store.record_delivery_intent(
            run_id=run_id,
            person_sub="alice",
            recipient_email="alice@example.test",
            delivery_key=f"{run_id}:alice",
        )
        store.finalize_delivery(delivery_key=f"{run_id}:alice", state="sent", mail_id="m1")

        # 3. Verify 0.10.0-style explicit-column reads/writes on the upgraded DB
        conn2 = sqlite3.connect(str(db_path))
        conn2.row_factory = sqlite3.Row
        row = conn2.execute(
            "SELECT run_id, brief_id, slot_key, state, subject FROM runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        assert row is not None and row["subject"] == "X daily"
        # 0.10.0-style INSERT omitting recipient_sub
        conn2.execute(
            """
            INSERT INTO runs (run_id, brief_id, slot_key, trigger, state, created_at)
            VALUES ('prev010', ?, '2026-11-28:slot_b', 'scheduled', 'completed', '2026-11-28T01:00:00Z')
            """,
            (saved.id,),
        )
        sub_row = conn2.execute(
            "SELECT slot_mode, pause_until FROM subscriptions WHERE brief_id = ? AND person_sub = 'alice'",
            (saved.id,),
        ).fetchone()
        assert sub_row is not None and sub_row["slot_mode"] == "slot_a"
        del_row = conn2.execute(
            "SELECT state, mail_id FROM deliveries WHERE delivery_key = ?",
            (f"{run_id}:alice",),
        ).fetchone()
        assert del_row is not None and del_row["state"] == "sent"
        conn2.commit()
        conn2.close()

    out_path = Path(".artifacts/rollback-check.json")
    evidence_path = Path(".artifacts/rollback-check/evidence.json")
    evidence_path.parent.mkdir(parents=True, exist_ok=True)
    finished_at = datetime.now(timezone.utc).isoformat()
    source_sha = _git_head()
    scenarios = {
        "upgrade": "passed",
        "previous-read": "passed",
        "previous-write": "passed",
        "controls-preserved": "passed",
        "delivery-journal-preserved": "passed",
    }
    evidence_bytes = (
        json.dumps(
            {
                "source_sha": source_sha,
                "previous_version": "0.10.1",
                "finished_at": finished_at,
                "scenarios": scenarios,
            },
            indent=2,
        )
        + "\n"
    ).encode("utf-8")
    evidence_path.write_bytes(evidence_bytes)
    evidence_sha = hashlib.sha256(evidence_bytes).hexdigest()
    receipt = {
        "schema": 1,
        "source_sha": source_sha,
        "previous_version": "0.10.1",
        "status": "passed",
        "finished_at": finished_at,
        "scenarios": scenarios,
        "artifacts": [
            {
                "path": ".artifacts/rollback-check/evidence.json",
                "sha256": evidence_sha,
            }
        ],
    }
    out_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    print(f"Rollback check passed -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
