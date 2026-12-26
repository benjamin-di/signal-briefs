"""SQLite WAL store owning people, briefs, subscriptions, runs, deliveries, dedup, health, and jobs."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import shutil
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..models import (
    Archetype,
    BriefDefinition,
    EditorialConfig,
    MailAttachment,
    ScheduleConfig,
    SlotMode,
    SourceSpec,
    Visibility,
    subscriber_should_receive,
)

MAX_RUN_ATTACHMENTS_BYTES = 2_500_000
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")

SCHEMA_VERSION = 1

_DDL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS people (
    subject TEXT PRIMARY KEY,
    email TEXT NOT NULL DEFAULT '',
    display_name TEXT NOT NULL DEFAULT '',
    person_id TEXT NOT NULL DEFAULT '',
    timezone TEXT NOT NULL DEFAULT 'UTC',
    global_pause_until TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL DEFAULT 1,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS briefs (
    id TEXT PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    owner_sub TEXT,
    visibility TEXT NOT NULL CHECK (visibility IN ('curated', 'personal')),
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    archetype TEXT NOT NULL CHECK (archetype IN ('people_themes', 'gauge', 'topic')),
    sources_json TEXT NOT NULL,
    editorial_json TEXT NOT NULL,
    schedule_json TEXT NOT NULL,
    lookback_days INTEGER NOT NULL DEFAULT 2,
    archive_target TEXT,
    required_group TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (owner_sub) REFERENCES people(subject) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS subscriptions (
    brief_id TEXT NOT NULL,
    person_sub TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    slot_mode TEXT NOT NULL DEFAULT 'all' CHECK (slot_mode IN ('all', 'slot_a', 'slot_b')),
    weekdays_only INTEGER NOT NULL DEFAULT 0,
    pause_until TEXT NOT NULL DEFAULT '',
    skip_quiet INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (brief_id, person_sub),
    FOREIGN KEY (brief_id) REFERENCES briefs(id) ON DELETE CASCADE,
    FOREIGN KEY (person_sub) REFERENCES people(subject) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    brief_id TEXT NOT NULL,
    slot_key TEXT NOT NULL,
    trigger TEXT NOT NULL CHECK (trigger IN ('scheduled', 'manual', 'preview')),
    requested_by TEXT,
    recipient_sub TEXT,
    state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'completed', 'quiet', 'failed')),
    subject TEXT NOT NULL DEFAULT '',
    brief_json TEXT,
    rendered_html TEXT,
    rendered_md TEXT,
    gauge_state TEXT,
    gauge_direction TEXT,
    n_new INTEGER NOT NULL DEFAULT 0,
    n_dropped INTEGER NOT NULL DEFAULT 0,
    source_calls INTEGER NOT NULL DEFAULT 0,
    synth_provider TEXT NOT NULL DEFAULT '',
    producer_json TEXT,
    footer_json TEXT,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    finished_at TEXT,
    FOREIGN KEY (brief_id) REFERENCES briefs(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_runs_brief_created
    ON runs (brief_id, created_at DESC);

CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    person_sub TEXT NOT NULL,
    recipient_email TEXT NOT NULL,
    delivery_key TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL CHECK (state IN ('pending', 'sent', 'possibly_sent', 'suppressed', 'failed')),
    mail_id TEXT,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    sent_at TEXT,
    UNIQUE (run_id, person_sub),
    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE,
    FOREIGN KEY (person_sub) REFERENCES people(subject) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_deliveries_person_created
    ON deliveries (person_sub, created_at DESC);

CREATE TABLE IF NOT EXISTS seen_items (
    brief_id TEXT NOT NULL,
    item_key TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    PRIMARY KEY (brief_id, item_key),
    FOREIGN KEY (brief_id) REFERENCES briefs(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_seen_items_brief_ts
    ON seen_items (brief_id, first_seen_at);

CREATE TABLE IF NOT EXISTS source_health (
    brief_id TEXT NOT NULL,
    source_key TEXT NOT NULL,
    last_ok_at TEXT,
    last_post_at TEXT,
    consecutive_quiet INTEGER NOT NULL DEFAULT 0,
    consecutive_errors INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (brief_id, source_key),
    FOREIGN KEY (brief_id) REFERENCES briefs(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS builder_jobs (
    job_id TEXT PRIMARY KEY,
    person_sub TEXT NOT NULL,
    prompt TEXT NOT NULL,
    seed_handles_json TEXT NOT NULL DEFAULT '[]',
    preferred_sources_json TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'completed', 'failed')),
    draft_json TEXT,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    finished_at TEXT,
    FOREIGN KEY (person_sub) REFERENCES people(subject) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_builder_jobs_person_created
    ON builder_jobs (person_sub, created_at DESC);

CREATE TABLE IF NOT EXISTS brief_samples (
    brief_id TEXT PRIMARY KEY,
    subject TEXT NOT NULL DEFAULT '',
    rendered_html TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (brief_id) REFERENCES briefs(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS run_attachments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    filename TEXT NOT NULL,
    content_type TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_run_attachments_run
    ON run_attachments (run_id);

CREATE TABLE IF NOT EXISTS dismissed_issues (
    person_sub TEXT NOT NULL,
    run_id TEXT NOT NULL,
    dismissed_at TEXT NOT NULL,
    PRIMARY KEY (person_sub, run_id),
    FOREIGN KEY (person_sub) REFERENCES people(subject) ON DELETE CASCADE,
    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS newsletter_issues (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL UNIQUE,
    internet_message_id TEXT NOT NULL DEFAULT '',
    publication TEXT NOT NULL,
    from_email TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL,
    published_at TEXT NOT NULL DEFAULT '',
    received_at TEXT NOT NULL DEFAULT '',
    canonical_url TEXT,
    body_md TEXT NOT NULL,
    char_count INTEGER NOT NULL DEFAULT 0,
    image_count INTEGER NOT NULL DEFAULT 0,
    ingested_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_newsletter_issues_pub_date
    ON newsletter_issues (published_at DESC, received_at DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS newsletter_issues_fts USING fts5(
    publication,
    subject,
    body_md,
    content='newsletter_issues',
    content_rowid='id',
    tokenize='porter unicode61'
);

CREATE TABLE IF NOT EXISTS newsletter_sync_state (
    mailbox TEXT PRIMARY KEY,
    delta_link TEXT NOT NULL DEFAULT '',
    last_sync_at TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT ''
);
"""

_ACTIVE_ISSUE_SQL = (
    "(r.trigger != 'preview' AND di.run_id IS NULL AND ("
    "d.state IN ('failed', 'possibly_sent') OR ("
    "r.state = 'failed' AND b.enabled = 1 AND NOT EXISTS ("
    "SELECT 1 FROM runs r2 "
    "WHERE r2.brief_id = r.brief_id "
    "AND r2.trigger != 'preview' "
    "AND r2.state IN ('completed', 'quiet') "
    "AND COALESCE(r2.recipient_sub, '') = COALESCE(r.recipient_sub, '') "
    "AND (r2.created_at > r.created_at OR (r2.created_at = r.created_at AND r2.rowid > r.rowid))"
    "))))"
)


class StoreError(RuntimeError):
    """Base store error."""


class PermissionDeniedError(StoreError):
    """Actor is not permitted to access or mutate this resource."""


class QuotaExceededError(StoreError):
    """Actor exceeded a configured usage or rate quota."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _group_allowed(required_group: str | None, viewer_groups: frozenset[str] | None) -> bool:
    req = (required_group or "").strip()
    if not req:
        return True
    return req in (viewer_groups or frozenset())


def _group_sql_clause(
    viewer_groups: frozenset[str] | None, *, alias: str = "b"
) -> tuple[str, list[Any]]:
    groups = sorted(g for g in (viewer_groups or frozenset()) if g)
    if not groups:
        return f"{alias}.required_group = ''", []
    placeholders = ", ".join("?" for _ in groups)
    return f"({alias}.required_group = '' OR {alias}.required_group IN ({placeholders}))", groups


_MAX_SEARCH_TERMS = 6


def _search_terms_sql(query: str | None) -> tuple[list[str], list[Any]]:
    """Split `query` on whitespace into up to 6 AND-ed case-insensitive LIKE clauses."""
    terms = [t.lower() for t in (query or "").split() if t.strip()][:_MAX_SEARCH_TERMS]
    clauses: list[str] = []
    params: list[Any] = []
    for term in terms:
        needle = f"%{term}%"
        clauses.append(
            "(LOWER(r.subject) LIKE ? OR LOWER(COALESCE(r.rendered_md, '')) LIKE ? OR LOWER(COALESCE(r.brief_json, '')) LIKE ?)"
        )
        params.extend([needle, needle, needle])
    return clauses, params


def _date_bounds_sql(
    since: str | None,
    until: str | None,
    *,
    col: str = "r.created_at",
) -> tuple[list[str], list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if since and since.strip():
        raw = since.strip()
        try:
            d = datetime.strptime(raw, "%Y-%m-%d").date()
        except ValueError as exc:
            raise StoreError(f"invalid since date (expected YYYY-MM-DD): {raw!r}") from exc
        clauses.append(f"{col} >= ?")
        params.append(f"{d.isoformat()}T00:00:00")
    if until and until.strip():
        raw = until.strip()
        try:
            d = datetime.strptime(raw, "%Y-%m-%d").date()
        except ValueError as exc:
            raise StoreError(f"invalid until date (expected YYYY-MM-DD): {raw!r}") from exc
        next_day = d + timedelta(days=1)
        clauses.append(f"{col} < ?")
        params.append(f"{next_day.isoformat()}T00:00:00")
    return clauses, params


class Store:
    """Thread-safe / process-safe SQLite store (WAL + explicit transactions)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    @contextmanager
    def connect(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=5.0,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        try:
            conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        try:
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.executescript(_DDL)
            conn.execute("BEGIN IMMEDIATE")
            try:
                cols = {row[1] for row in conn.execute("PRAGMA table_info(runs)").fetchall()}
                for col_name, col_ddl in (
                    ("recipient_sub", "ALTER TABLE runs ADD COLUMN recipient_sub TEXT"),
                    ("producer_json", "ALTER TABLE runs ADD COLUMN producer_json TEXT"),
                    ("footer_json", "ALTER TABLE runs ADD COLUMN footer_json TEXT"),
                ):
                    if col_name not in cols:
                        try:
                            conn.execute(col_ddl)
                        except sqlite3.OperationalError as exc:
                            if "duplicate column name" not in str(exc).lower():
                                raise
                people_cols = {
                    row[1] for row in conn.execute("PRAGMA table_info(people)").fetchall()
                }
                if "person_id" not in people_cols:
                    try:
                        conn.execute(
                            "ALTER TABLE people ADD COLUMN person_id TEXT NOT NULL DEFAULT ''"
                        )
                    except sqlite3.OperationalError as exc:
                        if "duplicate column name" not in str(exc).lower():
                            raise
                brief_cols = {
                    row[1] for row in conn.execute("PRAGMA table_info(briefs)").fetchall()
                }
                if "required_group" not in brief_cols:
                    try:
                        conn.execute(
                            "ALTER TABLE briefs ADD COLUMN required_group TEXT NOT NULL DEFAULT ''"
                        )
                    except sqlite3.OperationalError as exc:
                        if "duplicate column name" not in str(exc).lower():
                            raise
                deliv_cols = {
                    row[1] for row in conn.execute("PRAGMA table_info(deliveries)").fetchall()
                }
                for col_name, col_ddl in (
                    ("retryable", "INTEGER NOT NULL DEFAULT 0"),
                    ("retry_count", "INTEGER NOT NULL DEFAULT 0"),
                    ("next_retry_at", "TEXT NOT NULL DEFAULT ''"),
                ):
                    if col_name not in deliv_cols:
                        try:
                            conn.execute(f"ALTER TABLE deliveries ADD COLUMN {col_name} {col_ddl}")
                        except sqlite3.OperationalError as exc:
                            if "duplicate column name" not in str(exc).lower():
                                raise
                builder_cols = {
                    row[1] for row in conn.execute("PRAGMA table_info(builder_jobs)").fetchall()
                }
                if "preferred_sources_json" not in builder_cols:
                    try:
                        conn.execute(
                            "ALTER TABLE builder_jobs ADD COLUMN preferred_sources_json TEXT NOT NULL DEFAULT '[]'"
                        )
                    except sqlite3.OperationalError as exc:
                        if "duplicate column name" not in str(exc).lower():
                            raise
                idx_row = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_runs_scheduled_slot'"
                ).fetchone()
                if idx_row is not None and "recipient_sub" not in str(idx_row[0] or "").lower():
                    conn.execute("DROP INDEX idx_runs_scheduled_slot")
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_runs_scheduled_slot "
                    "ON runs (brief_id, slot_key, COALESCE(recipient_sub, '')) "
                    "WHERE trigger = 'scheduled'"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_runs_recipient_created "
                    "ON runs (recipient_sub, created_at DESC)"
                )
                # The worker checks these queues every two seconds. Keep historical
                # rows out of the indexes and match the claim order.
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_runs_queued "
                    "ON runs (trigger, created_at) WHERE state = 'queued'"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_builder_jobs_queued "
                    "ON builder_jobs (created_at) WHERE state = 'queued'"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_deliveries_pending "
                    "ON deliveries (created_at) WHERE state = 'pending'"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_deliveries_retryable "
                    "ON deliveries (created_at) WHERE state = 'failed' AND retryable = 1"
                )
                conn.execute(
                    "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    # ---------- People ----------------------------------------------------

    def upsert_person(
        self,
        subject: str,
        *,
        email: str = "",
        display_name: str = "",
        person_id: str = "",
        default_timezone: str = "",
        active: bool = True,
    ) -> dict[str, Any]:
        now = _now_iso()
        clean_pid = person_id.strip()
        clean_tz = default_timezone.strip()
        if clean_tz:
            try:
                ZoneInfo(clean_tz)
            except (ValueError, ZoneInfoNotFoundError):
                clean_tz = ""
        with self.connect(immediate=True) as conn:
            row = conn.execute("SELECT * FROM people WHERE subject = ?", (subject,)).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO people (
                        subject, email, display_name, person_id, timezone, active, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        subject,
                        email,
                        display_name,
                        clean_pid,
                        clean_tz or "UTC",
                        int(active),
                        now,
                        now,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE people
                    SET email = CASE WHEN ? != '' THEN ? ELSE email END,
                        display_name = CASE WHEN ? != '' THEN ? ELSE display_name END,
                        person_id = CASE WHEN ? != '' THEN ? ELSE person_id END,
                        timezone = CASE WHEN ? != '' THEN ? ELSE timezone END,
                        active = ?,
                        updated_at = ?
                    WHERE subject = ?
                    """,
                    (
                        email,
                        email,
                        display_name,
                        display_name,
                        clean_pid,
                        clean_pid,
                        clean_tz,
                        clean_tz,
                        int(active),
                        now,
                        subject,
                    ),
                )
            updated = conn.execute("SELECT * FROM people WHERE subject = ?", (subject,)).fetchone()
            assert updated is not None
            return dict(updated)

    def get_person(self, subject: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM people WHERE subject = ?", (subject,)).fetchone()
            return dict(row) if row else None

    @staticmethod
    def _validate_pause_date(raw: str, field_name: str) -> str:
        from datetime import date as _date

        cleaned = (raw or "").strip()
        if not cleaned:
            return ""
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", cleaned):
            raise StoreError(f"invalid {field_name}: expected YYYY-MM-DD")
        try:
            _date.fromisoformat(cleaned)
        except ValueError as exc:
            raise StoreError(f"invalid {field_name}: {exc}") from exc
        return cleaned

    def update_person_settings(
        self,
        subject: str,
        *,
        timezone_name: str | None = None,
        global_pause_until: str,
        email: str | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        clean_pause = self._validate_pause_date(global_pause_until, "global_pause_until")
        now = _now_iso()
        with self.connect(immediate=True) as conn:
            row = conn.execute("SELECT * FROM people WHERE subject = ?", (subject,)).fetchone()
            if row is None:
                raise PermissionDeniedError("unknown person")
            if expected_revision is not None and int(row["revision"]) != expected_revision:
                raise StoreError("stale revision")
            new_email = row["email"] if email is None else email.strip()
            new_tz = row["timezone"] if timezone_name is None else timezone_name
            conn.execute(
                """
                UPDATE people
                SET email = ?, timezone = ?, global_pause_until = ?, revision = revision + 1, updated_at = ?
                WHERE subject = ?
                """,
                (new_email, new_tz, clean_pause, now, subject),
            )
            out = conn.execute("SELECT * FROM people WHERE subject = ?", (subject,)).fetchone()
            assert out is not None
            return dict(out)

    # ---------- Briefs ----------------------------------------------------

    @staticmethod
    def _dump_sources(sources: list[SourceSpec]) -> str:
        """Persist single-source briefs as a JSON object (0.5.0-compatible) and multi-source as a JSON array."""
        if len(sources) == 1:
            return sources[0].model_dump_json()
        return json.dumps([s.model_dump(mode="json") for s in sources])

    @staticmethod
    def _load_sources(raw_json: str) -> list[SourceSpec]:
        parsed = json.loads(raw_json)
        if isinstance(parsed, list):
            return [SourceSpec.model_validate(item) for item in parsed]
        return [SourceSpec.model_validate(parsed)]

    @classmethod
    def _row_to_brief(cls, row: sqlite3.Row) -> BriefDefinition:
        return BriefDefinition(
            id=row["id"],
            slug=row["slug"],
            owner_sub=row["owner_sub"],
            visibility=Visibility(row["visibility"]),
            title=row["title"],
            description=row["description"],
            archetype=Archetype(row["archetype"]),
            sources=cls._load_sources(row["sources_json"]),
            editorial=EditorialConfig.model_validate_json(row["editorial_json"]),
            schedule=ScheduleConfig.model_validate_json(row["schedule_json"]),
            lookback_days=int(row["lookback_days"]),
            archive_target=row["archive_target"],
            required_group=str(row["required_group"] or ""),
            enabled=bool(row["enabled"]),
        )

    def sync_curated_briefs(self, briefs: list[BriefDefinition]) -> list[BriefDefinition]:
        """Upsert operator-curated briefs from curated.toml without clobbering subscriptions."""
        now = _now_iso()
        out: list[BriefDefinition] = []
        with self.connect(immediate=True) as conn:
            for b in briefs:
                existing = conn.execute(
                    "SELECT id, required_group FROM briefs WHERE slug = ? AND visibility = 'curated'",
                    (b.slug,),
                ).fetchone()
                bid = existing["id"] if existing else f"brief_{uuid.uuid4().hex[:12]}"
                if existing:
                    prev_group = str(existing["required_group"] or "")
                    conn.execute(
                        """
                        UPDATE briefs
                        SET title = ?, description = ?, archetype = ?, sources_json = ?,
                            editorial_json = ?, schedule_json = ?, lookback_days = ?,
                            archive_target = ?, required_group = ?, enabled = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            b.title,
                            b.description,
                            b.archetype.value,
                            self._dump_sources(b.sources),
                            b.editorial.model_dump_json(),
                            b.schedule.model_dump_json(),
                            b.lookback_days,
                            b.archive_target,
                            b.required_group,
                            int(b.enabled),
                            now,
                            bid,
                        ),
                    )
                    if b.required_group and b.required_group != prev_group:
                        conn.execute(
                            """
                            UPDATE subscriptions
                            SET enabled = 0, updated_at = ?
                            WHERE brief_id = ? AND enabled = 1
                            """,
                            (now, bid),
                        )
                else:
                    conn.execute(
                        """
                        INSERT INTO briefs (
                            id, slug, owner_sub, visibility, title, description, archetype,
                            sources_json, editorial_json, schedule_json, lookback_days,
                            archive_target, required_group, enabled, created_at, updated_at
                        ) VALUES (?, ?, NULL, 'curated', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            bid,
                            b.slug,
                            b.title,
                            b.description,
                            b.archetype.value,
                            self._dump_sources(b.sources),
                            b.editorial.model_dump_json(),
                            b.schedule.model_dump_json(),
                            b.lookback_days,
                            b.archive_target,
                            b.required_group,
                            int(b.enabled),
                            now,
                            now,
                        ),
                    )
                row = conn.execute("SELECT * FROM briefs WHERE id = ?", (bid,)).fetchone()
                assert row is not None
                out.append(self._row_to_brief(row))
        return out

    def create_personal_brief(
        self,
        owner_sub: str,
        brief: BriefDefinition,
        *,
        max_personal_briefs: int = 5,
        max_handles: int = 20,
        max_queries: int = 5,
    ) -> BriefDefinition:
        if brief.total_handles() > max_handles:
            raise QuotaExceededError(f"maximum {max_handles} handles per brief")
        if brief.total_queries() > max_queries:
            raise QuotaExceededError(f"maximum {max_queries} queries per brief")

        now = _now_iso()
        bid = f"brief_{uuid.uuid4().hex[:12]}"
        with self.connect(immediate=True) as conn:
            count_row = conn.execute(
                "SELECT COUNT(*) AS n FROM briefs WHERE owner_sub = ? AND visibility = 'personal'",
                (owner_sub,),
            ).fetchone()
            assert count_row is not None
            if int(count_row["n"]) >= max_personal_briefs:
                raise QuotaExceededError(f"maximum {max_personal_briefs} personal briefs reached")

            conn.execute(
                """
                INSERT INTO briefs (
                    id, slug, owner_sub, visibility, title, description, archetype,
                    sources_json, editorial_json, schedule_json, lookback_days,
                    archive_target, required_group, enabled, created_at, updated_at
                ) VALUES (?, ?, ?, 'personal', ?, ?, ?, ?, ?, ?, ?, NULL, '', ?, ?, ?)
                """,
                (
                    bid,
                    brief.slug,
                    owner_sub,
                    brief.title,
                    brief.description,
                    brief.archetype.value,
                    self._dump_sources(brief.sources),
                    brief.editorial.model_dump_json(),
                    brief.schedule.model_dump_json(),
                    brief.lookback_days,
                    int(brief.enabled),
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO subscriptions (
                    brief_id, person_sub, enabled, slot_mode, weekdays_only, pause_until, skip_quiet, updated_at
                ) VALUES (?, ?, 1, 'all', 0, '', 1, ?)
                """,
                (bid, owner_sub, now),
            )
            row = conn.execute("SELECT * FROM briefs WHERE id = ?", (bid,)).fetchone()
            assert row is not None
            return self._row_to_brief(row)

    def update_personal_brief(
        self,
        owner_sub: str,
        brief_id: str,
        brief: BriefDefinition,
        *,
        max_handles: int = 20,
        max_queries: int = 5,
    ) -> BriefDefinition:
        if brief.total_handles() > max_handles:
            raise QuotaExceededError(f"maximum {max_handles} handles per brief")
        if brief.total_queries() > max_queries:
            raise QuotaExceededError(f"maximum {max_queries} queries per brief")

        now = _now_iso()
        with self.connect(immediate=True) as conn:
            row = conn.execute("SELECT * FROM briefs WHERE id = ?", (brief_id,)).fetchone()
            if row is None or row["visibility"] != "personal" or row["owner_sub"] != owner_sub:
                raise PermissionDeniedError("cannot edit brief owned by another user or curated")
            conn.execute(
                """
                UPDATE briefs
                SET title = ?, description = ?, archetype = ?, sources_json = ?,
                    editorial_json = ?, schedule_json = ?, lookback_days = ?,
                    required_group = '', enabled = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    brief.title,
                    brief.description,
                    brief.archetype.value,
                    self._dump_sources(brief.sources),
                    brief.editorial.model_dump_json(),
                    brief.schedule.model_dump_json(),
                    brief.lookback_days,
                    int(brief.enabled),
                    now,
                    brief_id,
                ),
            )
            updated = conn.execute("SELECT * FROM briefs WHERE id = ?", (brief_id,)).fetchone()
            assert updated is not None
            return self._row_to_brief(updated)

    def delete_personal_brief(self, owner_sub: str, brief_id: str) -> None:
        with self.connect(immediate=True) as conn:
            row = conn.execute("SELECT * FROM briefs WHERE id = ?", (brief_id,)).fetchone()
            if row is None or row["visibility"] != "personal" or row["owner_sub"] != owner_sub:
                raise PermissionDeniedError("cannot delete brief")
            conn.execute("DELETE FROM briefs WHERE id = ?", (brief_id,))

    def get_brief(
        self,
        brief_id: str,
        *,
        viewer_sub: str | None = None,
        viewer_groups: frozenset[str] | None = None,
    ) -> BriefDefinition | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM briefs WHERE id = ?", (brief_id,)).fetchone()
            if row is None:
                return None
            if viewer_sub is not None:
                if row["visibility"] == "personal" and row["owner_sub"] != viewer_sub:
                    raise PermissionDeniedError("cannot access another user's personal brief")
                if not _group_allowed(row["required_group"], viewer_groups):
                    return None
            return self._row_to_brief(row)

    def get_brief_by_slug(self, slug: str) -> BriefDefinition | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM briefs WHERE slug = ?", (slug,)).fetchone()
            return self._row_to_brief(row) if row else None

    def list_briefs_for_person(
        self,
        person_sub: str,
        *,
        viewer_groups: frozenset[str] = frozenset(),
    ) -> list[dict[str, Any]]:
        """Return curated briefs and this person's personal briefs with subscription state."""
        grp_clause, grp_params = _group_sql_clause(viewer_groups, alias="b")
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT b.*,
                       s.enabled AS sub_enabled,
                       s.slot_mode AS sub_slot_mode,
                       s.weekdays_only AS sub_weekdays_only,
                       s.pause_until AS sub_pause_until,
                       s.skip_quiet AS sub_skip_quiet
                FROM briefs b
                LEFT JOIN subscriptions s
                  ON s.brief_id = b.id AND s.person_sub = ?
                WHERE (b.visibility = 'curated' OR b.owner_sub = ?)
                  AND {grp_clause}
                ORDER BY b.visibility ASC, b.title ASC
                """,
                [person_sub, person_sub, *grp_params],
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                out.append(
                    {
                        "brief": self._row_to_brief(r),
                        "subscribed": r["sub_enabled"] is not None,
                        "sub_enabled": bool(r["sub_enabled"])
                        if r["sub_enabled"] is not None
                        else False,
                        "slot_mode": r["sub_slot_mode"] or "all",
                        "weekdays_only": bool(r["sub_weekdays_only"])
                        if r["sub_weekdays_only"] is not None
                        else False,
                        "pause_until": r["sub_pause_until"] or "",
                        "skip_quiet": bool(r["sub_skip_quiet"])
                        if r["sub_skip_quiet"] is not None
                        else True,
                    }
                )
            return out

    def list_all_enabled_briefs(self) -> list[BriefDefinition]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM briefs WHERE enabled = 1 ORDER BY visibility ASC, slug ASC"
            ).fetchall()
            return [self._row_to_brief(r) for r in rows]

    # ---------- Subscriptions ---------------------------------------------

    def upsert_subscription(
        self,
        brief_id: str,
        person_sub: str,
        *,
        enabled: bool = True,
        slot_mode: SlotMode = SlotMode.ALL,
        weekdays_only: bool = False,
        pause_until: str = "",
        skip_quiet: bool = True,
        viewer_groups: frozenset[str] | None = None,
    ) -> None:
        clean_pause = self._validate_pause_date(pause_until, "pause_until")
        now = _now_iso()
        with self.connect(immediate=True) as conn:
            row = conn.execute("SELECT * FROM briefs WHERE id = ?", (brief_id,)).fetchone()
            if row is None:
                raise StoreError("brief not found")
            if row["visibility"] == "personal" and row["owner_sub"] != person_sub:
                raise PermissionDeniedError("cannot subscribe to another user's personal brief")
            if not _group_allowed(row["required_group"], viewer_groups):
                raise PermissionDeniedError("missing required group for this brief")
            conn.execute(
                """
                INSERT INTO subscriptions (
                    brief_id, person_sub, enabled, slot_mode, weekdays_only, pause_until, skip_quiet, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(brief_id, person_sub) DO UPDATE SET
                    enabled = excluded.enabled,
                    slot_mode = excluded.slot_mode,
                    weekdays_only = excluded.weekdays_only,
                    pause_until = excluded.pause_until,
                    skip_quiet = excluded.skip_quiet,
                    updated_at = excluded.updated_at
                """,
                (
                    brief_id,
                    person_sub,
                    int(enabled),
                    slot_mode.value,
                    int(weekdays_only),
                    clean_pause,
                    int(skip_quiet),
                    now,
                ),
            )

    def set_subscription_enabled(
        self,
        brief_id: str,
        person_sub: str,
        *,
        enabled: bool,
        viewer_groups: frozenset[str] | None = None,
    ) -> None:
        """Atomically toggle `enabled` without overwriting cadence, pause, or filter options."""
        now = _now_iso()
        with self.connect(immediate=True) as conn:
            row = conn.execute("SELECT * FROM briefs WHERE id = ?", (brief_id,)).fetchone()
            if row is None:
                raise StoreError("brief not found")
            if row["visibility"] == "personal" and row["owner_sub"] != person_sub:
                raise PermissionDeniedError("cannot subscribe to another user's personal brief")
            if not _group_allowed(row["required_group"], viewer_groups):
                raise PermissionDeniedError("missing required group for this brief")
            conn.execute(
                """
                INSERT INTO subscriptions (
                    brief_id, person_sub, enabled, slot_mode, weekdays_only, pause_until, skip_quiet, updated_at
                ) VALUES (?, ?, ?, 'all', 0, '', 1, ?)
                ON CONFLICT(brief_id, person_sub) DO UPDATE SET
                    enabled = excluded.enabled,
                    updated_at = excluded.updated_at
                """,
                (brief_id, person_sub, int(enabled), now),
            )

    def active_subscribers(self, brief_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT s.*, p.email, p.timezone, p.global_pause_until, p.display_name, p.person_id
                FROM subscriptions s
                JOIN people p ON p.subject = s.person_sub
                WHERE s.brief_id = ? AND s.enabled = 1 AND p.active = 1
                """,
                (brief_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------- Dedup (seen_items) & Source Health ------------------------

    def has_any_seen_or_scheduled_runs(self, brief_id: str) -> bool:
        """Return True once a brief has any seen_items watermark or scheduled run."""
        with self.connect() as conn:
            seen = conn.execute(
                "SELECT 1 FROM seen_items WHERE brief_id = ? LIMIT 1",
                (brief_id,),
            ).fetchone()
            if seen is not None:
                return True
            run = conn.execute(
                "SELECT 1 FROM runs WHERE brief_id = ? AND trigger = 'scheduled' LIMIT 1",
                (brief_id,),
            ).fetchone()
            return run is not None

    def load_seen_keys(
        self,
        brief_id: str,
        lookback_days: int,
        *,
        scope_prefix: str = "",
    ) -> set[str]:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).isoformat()
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT item_key FROM seen_items WHERE brief_id = ? AND first_seen_at >= ?",
                (brief_id, cutoff),
            ).fetchall()
            if not scope_prefix:
                return {
                    str(r["item_key"]) for r in rows if not str(r["item_key"]).startswith("sub:")
                }
            plen = len(scope_prefix)
            return {
                str(r["item_key"])[plen:]
                for r in rows
                if str(r["item_key"]).startswith(scope_prefix)
            }

    def record_seen_keys(
        self,
        brief_id: str,
        item_keys: list[str],
        *,
        prune_older_than_days: int = 30,
        scope_prefix: str = "",
    ) -> None:
        now = _now_iso()
        prune_cutoff = (
            datetime.now(timezone.utc) - timedelta(days=prune_older_than_days)
        ).isoformat()
        stored_keys = [f"{scope_prefix}{k}" for k in item_keys] if scope_prefix else list(item_keys)
        with self.connect(immediate=True) as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO seen_items (brief_id, item_key, first_seen_at) VALUES (?, ?, ?)",
                [(brief_id, k, now) for k in stored_keys],
            )
            conn.execute(
                "DELETE FROM seen_items WHERE brief_id = ? AND first_seen_at < ?",
                (brief_id, prune_cutoff),
            )

    def seed_person_seen_from_brief(self, brief_id: str, person_sub: str) -> int:
        """One-time migration copying legacy brief-level seen_items into a subscriber's scope."""
        meta_key = f"seen_seeded:{brief_id}:{person_sub}"
        scope_prefix = f"sub:{person_sub}:"
        with self.connect(immediate=True) as conn:
            already = conn.execute(
                "SELECT 1 FROM meta WHERE key = ?",
                (meta_key,),
            ).fetchone()
            if already is not None:
                return 0
            legacy_rows = conn.execute(
                """
                SELECT item_key, first_seen_at
                FROM seen_items
                WHERE brief_id = ? AND item_key NOT LIKE 'sub:%'
                """,
                (brief_id,),
            ).fetchall()
            copied = 0
            if legacy_rows:
                conn.executemany(
                    "INSERT OR IGNORE INTO seen_items (brief_id, item_key, first_seen_at) VALUES (?, ?, ?)",
                    [
                        (brief_id, f"{scope_prefix}{r['item_key']}", r["first_seen_at"])
                        for r in legacy_rows
                    ],
                )
                copied = len(legacy_rows)
            conn.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
                (meta_key, _now_iso()),
            )
            return copied

    def update_source_health(
        self,
        brief_id: str,
        *,
        active_keys: list[str],
        quiet_keys: list[str],
        failed_keys: dict[str, str],
    ) -> None:
        now = _now_iso()
        with self.connect(immediate=True) as conn:
            for key in active_keys:
                conn.execute(
                    """
                    INSERT INTO source_health (
                        brief_id, source_key, last_ok_at, last_post_at,
                        consecutive_quiet, consecutive_errors, last_error, updated_at
                    ) VALUES (?, ?, ?, ?, 0, 0, '', ?)
                    ON CONFLICT(brief_id, source_key) DO UPDATE SET
                        last_ok_at = excluded.last_ok_at,
                        last_post_at = excluded.last_post_at,
                        consecutive_quiet = 0,
                        consecutive_errors = 0,
                        last_error = '',
                        updated_at = excluded.updated_at
                    """,
                    (brief_id, key, now, now, now),
                )
            for key in quiet_keys:
                conn.execute(
                    """
                    INSERT INTO source_health (
                        brief_id, source_key, last_ok_at, consecutive_quiet,
                        consecutive_errors, last_error, updated_at
                    ) VALUES (?, ?, ?, 1, 0, '', ?)
                    ON CONFLICT(brief_id, source_key) DO UPDATE SET
                        last_ok_at = excluded.last_ok_at,
                        consecutive_quiet = source_health.consecutive_quiet + 1,
                        consecutive_errors = 0,
                        last_error = '',
                        updated_at = excluded.updated_at
                    """,
                    (brief_id, key, now, now),
                )
            for key, err in failed_keys.items():
                conn.execute(
                    """
                    INSERT INTO source_health (
                        brief_id, source_key, consecutive_quiet,
                        consecutive_errors, last_error, updated_at
                    ) VALUES (?, ?, 0, 1, ?, ?)
                    ON CONFLICT(brief_id, source_key) DO UPDATE SET
                        consecutive_errors = source_health.consecutive_errors + 1,
                        last_error = excluded.last_error,
                        updated_at = excluded.updated_at
                    """,
                    (brief_id, key, err[:300], now),
                )

    def get_source_health(self, brief_id: str) -> dict[str, dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM source_health WHERE brief_id = ?", (brief_id,)
            ).fetchall()
            return {r["source_key"]: dict(r) for r in rows}

    # ---------- Runs, Preview Queue, Deliveries & Gauge History -----------

    def claim_scheduled_run(
        self,
        brief_id: str,
        slot_key: str,
        *,
        recipient_sub: str | None = None,
    ) -> str | None:
        """Atomically claim a scheduled slot; returns run_id or None if already claimed."""
        run_id = uuid.uuid4().hex[:12]
        now = _now_iso()
        with self.connect(immediate=True) as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO runs (
                        run_id, brief_id, slot_key, trigger, recipient_sub, state, created_at
                    )
                    VALUES (?, ?, ?, 'scheduled', ?, 'running', ?)
                    """,
                    (run_id, brief_id, slot_key, recipient_sub, now),
                )
            except sqlite3.IntegrityError:
                return None
            return run_id

    def enqueue_preview_run(
        self,
        brief_id: str,
        person_sub: str,
        *,
        previews_per_hour: int = 6,
        daily_source_call_budget: int = 60,
        viewer_groups: frozenset[str] | None = None,
    ) -> str:
        one_hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        one_day_ago = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        run_id = uuid.uuid4().hex[:12]
        now = _now_iso()
        with self.connect(immediate=True) as conn:
            b = conn.execute("SELECT * FROM briefs WHERE id = ?", (brief_id,)).fetchone()
            if b is None:
                raise StoreError("brief not found")
            if b["visibility"] == "personal" and b["owner_sub"] != person_sub:
                raise PermissionDeniedError("cannot preview another user's personal brief")
            if not _group_allowed(b["required_group"], viewer_groups):
                raise PermissionDeniedError("missing required group for this brief")
            if self._row_to_brief(b).is_external():
                raise StoreError(
                    "external briefs are published by their producer; view History instead"
                )
            cnt = conn.execute(
                """
                SELECT COUNT(*) AS n FROM runs
                WHERE requested_by = ? AND trigger = 'preview' AND created_at >= ?
                """,
                (person_sub, one_hour_ago),
            ).fetchone()
            assert cnt is not None
            if int(cnt["n"]) >= previews_per_hour:
                raise QuotaExceededError(f"maximum {previews_per_hour} previews per hour")
            used_row = conn.execute(
                """
                SELECT COALESCE(SUM(r.source_calls), 0) AS total
                FROM runs r
                JOIN briefs br ON br.id = r.brief_id
                WHERE (br.owner_sub = ? OR r.requested_by = ?)
                  AND r.created_at >= ?
                """,
                (person_sub, person_sub, one_day_ago),
            ).fetchone()
            estimated = sum(s.estimated_calls() for s in self._load_sources(b["sources_json"]))
            used = int(used_row["total"]) if used_row else 0
            if used + estimated > daily_source_call_budget:
                raise QuotaExceededError("daily source call budget exceeded")
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, brief_id, slot_key, trigger, requested_by, state, created_at
                ) VALUES (?, ?, ?, 'preview', ?, 'queued', ?)
                """,
                (run_id, brief_id, f"preview:{run_id}", person_sub, now),
            )
            return run_id

    def has_queued_scheduler_work(self) -> bool:
        """Read-only hint for idle polls. Each claim still checks its own queue atomically."""
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT EXISTS (SELECT 1 FROM builder_jobs WHERE state = 'queued')
                    OR EXISTS (
                        SELECT 1 FROM runs
                        WHERE state = 'queued' AND trigger IN ('preview', 'manual')
                    )
                """
            ).fetchone()
            return bool(row[0])

    def claim_next_queued_preview(self) -> dict[str, Any] | None:
        with self.connect(immediate=True) as conn:
            row = conn.execute(
                """
                SELECT * FROM runs
                WHERE trigger = 'preview' AND state = 'queued'
                ORDER BY created_at ASC LIMIT 1
                """
            ).fetchone()
            if row is None:
                return None
            conn.execute("UPDATE runs SET state = 'running' WHERE run_id = ?", (row["run_id"],))
            return dict(row)

    def enqueue_manual_run(
        self,
        brief_id: str,
        person_sub: str,
        *,
        triggers_per_hour: int = 6,
        daily_source_call_budget: int = 60,
        viewer_groups: frozenset[str] | None = None,
    ) -> str:
        """Queue an on-demand manual run for an owned personal brief only."""
        one_hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        one_day_ago = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        run_id = uuid.uuid4().hex[:12]
        now = _now_iso()
        with self.connect(immediate=True) as conn:
            b = conn.execute("SELECT * FROM briefs WHERE id = ?", (brief_id,)).fetchone()
            if b is None:
                raise StoreError("brief not found")
            if b["visibility"] != "personal" or b["owner_sub"] != person_sub:
                raise PermissionDeniedError(
                    "only your own personal briefs can be triggered manually"
                )
            if not _group_allowed(b["required_group"], viewer_groups):
                raise PermissionDeniedError("missing required group for this brief")
            if self._row_to_brief(b).is_external():
                raise StoreError("external briefs are triggered by their producer")
            cnt = conn.execute(
                """
                SELECT COUNT(*) AS n FROM runs
                WHERE requested_by = ? AND trigger = 'manual' AND created_at >= ?
                """,
                (person_sub, one_hour_ago),
            ).fetchone()
            assert cnt is not None
            if int(cnt["n"]) >= triggers_per_hour:
                raise QuotaExceededError(f"maximum {triggers_per_hour} manual triggers per hour")
            used_row = conn.execute(
                """
                SELECT COALESCE(SUM(r.source_calls), 0) AS total
                FROM runs r
                JOIN briefs br ON br.id = r.brief_id
                WHERE (br.owner_sub = ? OR r.requested_by = ?)
                  AND r.created_at >= ?
                """,
                (person_sub, person_sub, one_day_ago),
            ).fetchone()
            estimated = sum(s.estimated_calls() for s in self._load_sources(b["sources_json"]))
            used = int(used_row["total"]) if used_row else 0
            if used + estimated > daily_source_call_budget:
                raise QuotaExceededError("daily source call budget exceeded")
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, brief_id, slot_key, trigger, requested_by, state, created_at
                ) VALUES (?, ?, ?, 'manual', ?, 'queued', ?)
                """,
                (run_id, brief_id, f"manual:{run_id}", person_sub, now),
            )
            return run_id

    def claim_next_queued_manual(self) -> dict[str, Any] | None:
        with self.connect(immediate=True) as conn:
            row = conn.execute(
                """
                SELECT * FROM runs
                WHERE trigger = 'manual' AND state = 'queued'
                ORDER BY created_at ASC LIMIT 1
                """
            ).fetchone()
            if row is None:
                return None
            conn.execute("UPDATE runs SET state = 'running' WHERE run_id = ?", (row["run_id"],))
            return dict(row)

    def finish_run(
        self,
        run_id: str,
        *,
        state: str,
        subject: str = "",
        brief_json: str | None = None,
        rendered_html: str | None = None,
        rendered_md: str | None = None,
        gauge_state: str | None = None,
        gauge_direction: str | None = None,
        n_new: int = 0,
        n_dropped: int = 0,
        source_calls: int = 0,
        synth_provider: str = "",
        producer_json: str | None = None,
        footer_json: str | None = None,
        error: str = "",
    ) -> None:
        now = _now_iso()
        with self.connect(immediate=True) as conn:
            conn.execute(
                """
                UPDATE runs
                SET state = ?, subject = ?, brief_json = ?, rendered_html = ?,
                    rendered_md = ?, gauge_state = ?, gauge_direction = ?,
                    n_new = ?, n_dropped = ?, source_calls = ?, synth_provider = ?,
                    producer_json = ?, footer_json = ?, error = ?, finished_at = ?
                WHERE run_id = ?
                """,
                (
                    state,
                    subject,
                    brief_json,
                    rendered_html,
                    rendered_md,
                    gauge_state,
                    gauge_direction,
                    n_new,
                    n_dropped,
                    source_calls,
                    synth_provider,
                    producer_json,
                    footer_json,
                    error[:500],
                    now,
                    run_id,
                ),
            )

    def get_run(
        self,
        run_id: str,
        *,
        viewer_sub: str | None = None,
        viewer_groups: frozenset[str] | None = None,
    ) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT r.*, b.visibility, b.owner_sub, b.required_group,
                       b.title AS brief_title, b.archetype
                FROM runs r
                JOIN briefs b ON b.id = r.brief_id
                WHERE r.run_id = ?
                """,
                (run_id,),
            ).fetchone()
            if row is None:
                return None
            if viewer_sub is not None:
                if row["visibility"] == "personal" and row["owner_sub"] != viewer_sub:
                    raise PermissionDeniedError("cannot view another user's run")
                if not _group_allowed(row["required_group"], viewer_groups):
                    return None
                if row["recipient_sub"] is not None and row["recipient_sub"] != viewer_sub:
                    raise PermissionDeniedError("cannot view another user's run")
                if row["trigger"] == "preview" and row["requested_by"] not in (None, viewer_sub):
                    raise PermissionDeniedError("cannot view another user's preview")
            return dict(row)

    def latest_run_for_brief(
        self,
        brief_id: str,
        *,
        viewer_sub: str | None = None,
        viewer_groups: frozenset[str] | None = None,
    ) -> dict[str, Any] | None:
        with self.connect() as conn:
            if viewer_sub is not None:
                brief_row = conn.execute(
                    "SELECT visibility, owner_sub, required_group FROM briefs WHERE id = ?",
                    (brief_id,),
                ).fetchone()
                if brief_row is None:
                    return None
                if brief_row["visibility"] == "personal" and brief_row["owner_sub"] != viewer_sub:
                    return None
                if not _group_allowed(brief_row["required_group"], viewer_groups):
                    return None
                row = conn.execute(
                    """
                    SELECT * FROM runs
                    WHERE brief_id = ? AND trigger != 'preview'
                      AND (recipient_sub IS NULL OR recipient_sub = ?)
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (brief_id, viewer_sub),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT * FROM runs
                    WHERE brief_id = ? AND trigger != 'preview'
                      AND recipient_sub IS NULL
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (brief_id,),
                ).fetchone()
            return dict(row) if row else None

    def latest_rendered_run_for_brief(
        self,
        brief_id: str,
        *,
        viewer_sub: str | None = None,
        viewer_groups: frozenset[str] | None = None,
    ) -> dict[str, Any] | None:
        """Return the newest run with rendered HTML visible to viewer_sub (includes own previews)."""
        with self.connect() as conn:
            if viewer_sub is not None:
                brief_row = conn.execute(
                    "SELECT visibility, owner_sub, required_group FROM briefs WHERE id = ?",
                    (brief_id,),
                ).fetchone()
                if brief_row is None:
                    return None
                if brief_row["visibility"] == "personal" and brief_row["owner_sub"] != viewer_sub:
                    return None
                if not _group_allowed(brief_row["required_group"], viewer_groups):
                    return None
                row = conn.execute(
                    """
                    SELECT * FROM runs
                    WHERE brief_id = ?
                      AND rendered_html IS NOT NULL AND rendered_html != ''
                      AND (recipient_sub IS NULL OR recipient_sub = ?)
                      AND (trigger != 'preview' OR requested_by = ?)
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (brief_id, viewer_sub, viewer_sub),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT * FROM runs
                    WHERE brief_id = ?
                      AND rendered_html IS NOT NULL AND rendered_html != ''
                      AND trigger != 'preview'
                      AND recipient_sub IS NULL
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (brief_id,),
                ).fetchone()
            return dict(row) if row else None

    def gauge_history(
        self,
        brief_id: str,
        *,
        viewer_sub: str | None = None,
        viewer_groups: frozenset[str] | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if viewer_sub is not None:
                brief_row = conn.execute(
                    "SELECT visibility, owner_sub, required_group FROM briefs WHERE id = ?",
                    (brief_id,),
                ).fetchone()
                if brief_row is None:
                    return []
                if brief_row["visibility"] == "personal" and brief_row["owner_sub"] != viewer_sub:
                    return []
                if not _group_allowed(brief_row["required_group"], viewer_groups):
                    return []
                rows = conn.execute(
                    """
                    SELECT run_id, created_at, gauge_state, gauge_direction, subject, brief_json
                    FROM runs
                    WHERE brief_id = ? AND trigger != 'preview' AND gauge_state IS NOT NULL
                      AND (recipient_sub IS NULL OR recipient_sub = ?)
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (brief_id, viewer_sub, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT run_id, created_at, gauge_state, gauge_direction, subject, brief_json
                    FROM runs
                    WHERE brief_id = ? AND trigger != 'preview' AND gauge_state IS NOT NULL
                      AND recipient_sub IS NULL
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (brief_id, limit),
                ).fetchall()
            return list(reversed([dict(r) for r in rows]))

    def list_runs_for_person(
        self,
        person_sub: str,
        *,
        brief_slug: str | None = None,
        include_previews: bool = False,
        issues_only: bool = False,
        subscribed_only: bool = False,
        since: str | None = None,
        until: str | None = None,
        limit: int = 20,
        offset: int = 0,
        viewer_groups: frozenset[str] = frozenset(),
    ) -> list[dict[str, Any]]:
        """List recent runs visible to `person_sub` (curated + own personal briefs)."""
        grp_clause, grp_params = _group_sql_clause(viewer_groups, alias="b")
        clauses = [
            "(b.visibility = 'curated' OR b.owner_sub = ?)",
            grp_clause,
            "(r.recipient_sub IS NULL OR r.recipient_sub = ?)",
        ]
        params: list[Any] = [person_sub, person_sub, person_sub, *grp_params, person_sub]
        if not include_previews:
            clauses.append("r.trigger != 'preview'")
        else:
            clauses.append("(r.trigger != 'preview' OR r.requested_by = ?)")
            params.append(person_sub)
        if issues_only:
            clauses.append("(r.state = 'failed' OR d.state IN ('failed', 'possibly_sent'))")
        if subscribed_only:
            clauses.append("COALESCE(s.enabled, 0) = 1")
        if brief_slug:
            clauses.append("b.slug = ?")
            params.append(brief_slug.strip().lower())
        date_clauses, date_params = _date_bounds_sql(since, until)
        clauses.extend(date_clauses)
        params.extend(date_params)
        params.append(max(1, min(limit, 100)))
        params.append(max(0, offset))
        sql = f"""
            SELECT r.run_id, r.brief_id, b.slug AS brief_slug, b.title AS brief_title,
                   b.archetype, r.slot_key, r.trigger, r.state, r.subject,
                   r.brief_json, r.gauge_state, r.gauge_direction, r.n_new,
                   r.created_at, r.finished_at,
                   d.state AS delivery_state,
                   (SELECT COUNT(*) FROM run_attachments ra WHERE ra.run_id = r.run_id) AS attachment_count
            FROM runs r
            JOIN briefs b ON b.id = r.brief_id
            LEFT JOIN deliveries d ON d.run_id = r.run_id AND d.person_sub = ?
            LEFT JOIN subscriptions s ON s.brief_id = b.id AND s.person_sub = ?
            WHERE {" AND ".join(clauses)}
            ORDER BY r.created_at DESC, r.run_id DESC
            LIMIT ? OFFSET ?
        """
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def search_runs_for_person(
        self,
        person_sub: str,
        query: str,
        *,
        brief_slug: str | None = None,
        subscribed_only: bool = False,
        since: str | None = None,
        until: str | None = None,
        limit: int = 15,
        viewer_groups: frozenset[str] = frozenset(),
    ) -> list[dict[str, Any]]:
        """Case-insensitive multi-term AND search across past report subjects, markdown, and JSON."""
        search_clauses, search_params = _search_terms_sql(query)
        if not search_clauses:
            return []
        grp_clause, grp_params = _group_sql_clause(viewer_groups, alias="b")
        clauses = [
            "(b.visibility = 'curated' OR b.owner_sub = ?)",
            grp_clause,
            "(r.recipient_sub IS NULL OR r.recipient_sub = ?)",
            "r.trigger != 'preview'",
            "r.state IN ('completed', 'quiet')",
            *search_clauses,
        ]
        params: list[Any] = [person_sub, person_sub, *grp_params, person_sub, *search_params]
        if subscribed_only:
            clauses.append("COALESCE(s.enabled, 0) = 1")
        if brief_slug:
            clauses.append("b.slug = ?")
            params.append(brief_slug.strip().lower())
        date_clauses, date_params = _date_bounds_sql(since, until)
        clauses.extend(date_clauses)
        params.extend(date_params)
        params.append(max(1, min(limit, 50)))
        sql = f"""
            SELECT r.run_id, r.brief_id, b.slug AS brief_slug, b.title AS brief_title,
                   b.archetype, r.subject, r.gauge_state, r.gauge_direction,
                   r.n_new, r.created_at, r.rendered_md
            FROM runs r
            JOIN briefs b ON b.id = r.brief_id
            LEFT JOIN subscriptions s ON s.brief_id = b.id AND s.person_sub = ?
            WHERE {" AND ".join(clauses)}
            ORDER BY r.created_at DESC
            LIMIT ?
        """
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def record_delivery_intent(
        self,
        *,
        run_id: str,
        person_sub: str,
        recipient_email: str,
        delivery_key: str,
    ) -> bool:
        """Persist `possibly_sent` intent BEFORE calling mail transport.

        Returns False if a delivery row for (run_id, person_sub) already exists,
        preventing blind replays of uncertain or completed sends.
        """
        now = _now_iso()
        with self.connect(immediate=True) as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO deliveries (
                        run_id, person_sub, recipient_email, delivery_key, state, created_at
                    ) VALUES (?, ?, ?, ?, 'possibly_sent', ?)
                    """,
                    (run_id, person_sub, recipient_email, delivery_key, now),
                )
            except sqlite3.IntegrityError:
                return False
            return True

    def finalize_delivery(
        self,
        *,
        delivery_key: str,
        state: str,
        mail_id: str | None = None,
        error: str = "",
        retryable: bool = False,
        next_retry_at: str = "",
    ) -> None:
        now = _now_iso() if state == "sent" else None
        with self.connect(immediate=True) as conn:
            conn.execute(
                """
                UPDATE deliveries
                SET state = ?,
                    mail_id = COALESCE(?, mail_id),
                    error = ?,
                    sent_at = COALESCE(?, sent_at),
                    retryable = ?,
                    next_retry_at = ?
                WHERE delivery_key = ?
                """,
                (
                    state,
                    mail_id,
                    error[:400],
                    now,
                    int(retryable) if state == "failed" else 0,
                    next_retry_at if (state == "failed" and retryable) else "",
                    delivery_key,
                ),
            )

    def _attachments_dir(self) -> Path:
        return self.db_path.parent / "attachments"

    @staticmethod
    def _safe_attachment_name(filename: str, index: int) -> str:
        cleaned = _SAFE_FILENAME_RE.sub("_", Path(filename).name).strip("._")
        return f"{index:02d}_{cleaned or 'attachment.bin'}"[:120]

    @staticmethod
    def _decode_attachments(
        attachments: list[MailAttachment] | None,
        *,
        max_total_bytes: int = MAX_RUN_ATTACHMENTS_BYTES,
    ) -> list[tuple[MailAttachment, bytes, str]]:
        """Validate base64 and total size before any DB or filesystem write."""
        if not attachments:
            return []
        decoded: list[tuple[MailAttachment, bytes, str]] = []
        total = 0
        for att in attachments:
            try:
                raw = base64.b64decode(att.content_base64, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise StoreError(f"invalid base64 attachment {att.filename!r}: {exc}") from exc
            if total + len(raw) > max_total_bytes:
                raise StoreError(
                    f"attachments exceed limit ({total + len(raw)} > {max_total_bytes} bytes)"
                )
            total += len(raw)
            decoded.append((att, raw, hashlib.sha256(raw).hexdigest()))
        return decoded

    def _write_attachments_in_tx(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        decoded: list[tuple[MailAttachment, bytes, str]],
        now: str,
    ) -> list[dict[str, Any]]:
        if not decoded:
            return []
        base_dir = self._attachments_dir().resolve()
        run_dir = (base_dir / run_id).resolve()
        if run_dir == base_dir or not run_dir.is_relative_to(base_dir):
            raise StoreError("invalid attachment directory")
        run_dir.mkdir(parents=True, exist_ok=True)
        saved: list[dict[str, Any]] = []
        try:
            for idx, (att, raw, digest) in enumerate(decoded):
                safe_name = self._safe_attachment_name(att.filename, idx)
                rel_path = f"{run_id}/{safe_name}"
                file_path = (base_dir / rel_path).resolve()
                if not file_path.is_relative_to(run_dir):
                    raise StoreError("invalid attachment path")
                file_path.write_bytes(raw)
                conn.execute(
                    """
                    INSERT INTO run_attachments (
                        run_id, filename, content_type, rel_path, sha256, size_bytes, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (run_id, att.filename, att.content_type, rel_path, digest, len(raw), now),
                )
                saved.append(
                    {
                        "filename": att.filename,
                        "content_type": att.content_type,
                        "sha256": digest,
                        "size_bytes": len(raw),
                    }
                )
        except Exception:
            shutil.rmtree(run_dir, ignore_errors=True)
            raise
        return saved

    def save_run_attachments(
        self,
        run_id: str,
        attachments: list[MailAttachment],
        *,
        max_total_bytes: int = MAX_RUN_ATTACHMENTS_BYTES,
    ) -> list[dict[str, Any]]:
        """Validate and persist run attachments to `/data/attachments/<run_id>/`."""
        decoded = self._decode_attachments(attachments, max_total_bytes=max_total_bytes)
        if not decoded:
            return []
        now = _now_iso()
        with self.connect(immediate=True) as conn:
            return self._write_attachments_in_tx(conn, run_id, decoded, now)

    def load_run_attachments(self, run_id: str) -> list[MailAttachment]:
        """Load persisted attachments for `run_id`, failing closed if missing or corrupted."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT filename, content_type, rel_path, sha256
                FROM run_attachments
                WHERE run_id = ?
                ORDER BY id ASC
                """,
                (run_id,),
            ).fetchall()
        out: list[MailAttachment] = []
        base_dir = self._attachments_dir().resolve()
        for r in rows:
            target = (self._attachments_dir() / str(r["rel_path"])).resolve()
            if not target.is_relative_to(base_dir) or not target.is_file():
                raise StoreError(f"missing persisted attachment {r['filename']!r} for run {run_id}")
            raw = target.read_bytes()
            if hashlib.sha256(raw).hexdigest() != str(r["sha256"]):
                raise StoreError(
                    f"corrupted persisted attachment {r['filename']!r} for run {run_id}"
                )
            out.append(
                MailAttachment(
                    filename=str(r["filename"]),
                    content_type=str(r["content_type"]),
                    content_base64=base64.b64encode(raw).decode("ascii"),
                )
            )
        return out

    def prune_old_attachments(self, *, days: int = 14) -> int:
        """Delete persisted attachment files older than `days` for terminal sent/suppressed runs."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        with self.connect(immediate=True) as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT ra.run_id
                FROM run_attachments ra
                WHERE ra.created_at < ?
                  AND NOT EXISTS (
                      SELECT 1 FROM deliveries d
                      WHERE d.run_id = ra.run_id
                        AND d.state IN ('pending', 'failed', 'possibly_sent')
                  )
                """,
                (cutoff,),
            ).fetchall()
            if not rows:
                return 0
            run_ids = [str(r["run_id"]) for r in rows]
            placeholders = ", ".join("?" for _ in run_ids)
            conn.execute(
                f"DELETE FROM run_attachments WHERE run_id IN ({placeholders})",
                run_ids,
            )
        base_dir = self._attachments_dir().resolve()
        removed = 0
        for rid in run_ids:
            run_dir = (base_dir / rid).resolve()
            if run_dir != base_dir and run_dir.is_relative_to(base_dir) and run_dir.is_dir():
                shutil.rmtree(run_dir, ignore_errors=True)
                removed += 1
        return removed

    def prune_old_previews(self, *, days: int = 30) -> int:
        """Delete terminal dry-run preview runs older than `days` (never touches scheduled/manual runs)."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        with self.connect(immediate=True) as conn:
            rows = conn.execute(
                """
                SELECT run_id FROM runs
                WHERE trigger = 'preview'
                  AND state IN ('completed', 'quiet', 'failed')
                  AND created_at < ?
                """,
                (cutoff,),
            ).fetchall()
            if not rows:
                return 0
            run_ids = [str(r["run_id"]) for r in rows]
            placeholders = ", ".join("?" for _ in run_ids)
            cur = conn.execute(
                f"DELETE FROM runs WHERE run_id IN ({placeholders})",
                run_ids,
            )
            deleted = cur.rowcount
        base_dir = self._attachments_dir().resolve()
        for rid in run_ids:
            run_dir = (base_dir / rid).resolve()
            if run_dir != base_dir and run_dir.is_relative_to(base_dir) and run_dir.is_dir():
                shutil.rmtree(run_dir, ignore_errors=True)
        return deleted

    def list_external_subscribers(
        self,
        slug: str,
        *,
        include_disabled: bool = False,
        slot: str = "all",
        at: datetime | None = None,
        is_quiet: bool = False,
    ) -> list[dict[str, Any]]:
        """Return subscribers for a curated external brief with pre-evaluated eligibility."""
        brief = self.get_brief_by_slug(slug.strip().lower())
        if brief is None or not brief.is_external():
            return []
        now_utc = at or datetime.now(timezone.utc)
        enabled_clause = "" if include_disabled else "AND s.enabled = 1 "
        schedule_hour = brief.schedule.slots[0].hour if brief.schedule.slots else None
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT s.person_sub, p.person_id, p.email, p.timezone, p.global_pause_until,
                       s.enabled, s.slot_mode, s.weekdays_only, s.pause_until, s.skip_quiet
                FROM subscriptions s
                JOIN people p ON p.subject = s.person_sub
                WHERE s.brief_id = ? {enabled_clause}AND p.active = 1
                ORDER BY s.person_sub
                """,
                (brief.id,),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                sub_dict: dict[str, Any] = {
                    "person_sub": str(r["person_sub"]),
                    "person_id": str(r["person_id"] or ""),
                    "email": str(r["email"] or ""),
                    "timezone": str(r["timezone"] or "UTC"),
                    "enabled": bool(r["enabled"]),
                    "slot_mode": str(r["slot_mode"] or "all"),
                    "weekdays_only": bool(r["weekdays_only"]),
                    "pause_until": str(r["pause_until"] or ""),
                    "global_pause_until": str(r["global_pause_until"] or ""),
                    "skip_quiet": bool(r["skip_quiet"]),
                }
                eligible, reason = subscriber_should_receive(
                    sub_dict,
                    slot_key_name=slot,
                    now_utc=now_utc,
                    is_quiet=is_quiet,
                )
                sub_dict["eligible"] = eligible
                sub_dict["reason"] = reason
                if schedule_hour is not None:
                    sub_dict["schedule_hour"] = schedule_hour
                out.append(sub_dict)
            return out

    def publish_external_run(
        self,
        *,
        brief_id: str,
        person_sub: str,
        recipient_email: str,
        item_key: str,
        subject: str,
        rendered_html: str,
        rendered_md: str = "",
        n_new: int = 1,
        deliver: bool = True,
        synth_provider: str = "external",
        slot: str = "all",
        is_quiet: bool = False,
        enforce_gating: bool = True,
        now_utc: datetime | None = None,
        attachments: list[MailAttachment] | None = None,
        producer_json: str | None = None,
        footer_json: str | None = None,
    ) -> dict[str, Any]:
        """Idempotently store a per-person external brief run and gate/enqueue mail."""
        clean_sub = person_sub.strip()
        clean_key = item_key.strip()
        if not clean_sub or not clean_key:
            raise StoreError("person_sub and item_key are required")
        # Validate and decode attachments BEFORE inserting runs/deliveries (never poison slot_key).
        decoded_attachments = self._decode_attachments(attachments)
        sub_hash = hashlib.sha256(clean_sub.encode("utf-8")).hexdigest()[:16]
        slot_key = f"ext:{sub_hash}:{clean_key}"
        now_dt = now_utc or datetime.now(timezone.utc)
        now = now_dt.isoformat()
        with self.connect(immediate=True) as conn:
            person_row = conn.execute(
                "SELECT email, timezone, global_pause_until, active FROM people WHERE subject = ?",
                (clean_sub,),
            ).fetchone()
            if person_row is None:
                raise PermissionDeniedError("unknown person_sub")
            if not int(person_row["active"]):
                raise PermissionDeniedError("person is inactive")
            # Pocket ID email on `people` is authoritative; fall back to payload only when empty.
            stored_email = str(person_row["email"] or "").strip()
            effective_email = stored_email or recipient_email.strip()

            existing = conn.execute(
                """
                SELECT run_id FROM runs
                WHERE brief_id = ? AND slot_key = ? AND recipient_sub = ? AND trigger = 'scheduled'
                """,
                (brief_id, slot_key, clean_sub),
            ).fetchone()
            if existing is not None:
                existing_run_id = str(existing["run_id"])
                drow = conn.execute(
                    "SELECT delivery_key, state, error FROM deliveries WHERE run_id = ? AND person_sub = ?",
                    (existing_run_id, clean_sub),
                ).fetchone()
                return {
                    "run_id": existing_run_id,
                    "created": False,
                    "delivery_queued": False,
                    "delivery_key": str(drow["delivery_key"]) if drow else "",
                    "delivery_state": str(drow["state"]) if drow else "none",
                    "reason": str(drow["error"]) if drow else "",
                }

            sub_row = conn.execute(
                "SELECT * FROM subscriptions WHERE brief_id = ? AND person_sub = ?",
                (brief_id, clean_sub),
            ).fetchone()

            run_id = uuid.uuid4().hex[:12]
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, brief_id, slot_key, trigger, requested_by, recipient_sub,
                    state, subject, rendered_html, rendered_md,
                    n_new, n_dropped, source_calls, synth_provider,
                    producer_json, footer_json, created_at, finished_at
                ) VALUES (?, ?, ?, 'scheduled', NULL, ?, 'completed', ?, ?, ?, ?, 0, 0, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    brief_id,
                    slot_key,
                    clean_sub,
                    subject[:200],
                    rendered_html,
                    rendered_md,
                    max(0, int(n_new)),
                    synth_provider,
                    producer_json,
                    footer_json,
                    now,
                    now,
                ),
            )

            # Persist attachments for the run archive regardless of mail gating (`deliver=False` or suppressed).
            if decoded_attachments:
                self._write_attachments_in_tx(conn, run_id, decoded_attachments, now)

            delivery_queued = False
            delivery_state = "none"
            suppress_reason = ""
            delivery_key = f"{run_id}:{clean_sub}"

            if deliver:
                should_send = True
                if enforce_gating:
                    if sub_row is None or not bool(sub_row["enabled"]):
                        should_send = False
                        suppress_reason = "unsubscribed"
                    else:
                        sub_dict = {
                            "enabled": bool(sub_row["enabled"]),
                            "email": effective_email,
                            "slot_mode": str(sub_row["slot_mode"] or "all"),
                            "weekdays_only": bool(sub_row["weekdays_only"]),
                            "pause_until": str(sub_row["pause_until"] or ""),
                            "skip_quiet": bool(sub_row["skip_quiet"]),
                            "timezone": str(person_row["timezone"] or "UTC"),
                            "global_pause_until": str(person_row["global_pause_until"] or ""),
                        }
                        should_send, suppress_reason = subscriber_should_receive(
                            sub_dict,
                            slot_key_name=slot,
                            now_utc=now_dt,
                            is_quiet=is_quiet,
                        )
                elif not effective_email:
                    should_send = False
                    suppress_reason = "no_email"

                if should_send and effective_email:
                    conn.execute(
                        """
                        INSERT INTO deliveries (
                            run_id, person_sub, recipient_email, delivery_key, state, created_at
                        ) VALUES (?, ?, ?, ?, 'pending', ?)
                        """,
                        (run_id, clean_sub, effective_email, delivery_key, now),
                    )
                    delivery_queued = True
                    delivery_state = "pending"
                else:
                    conn.execute(
                        """
                        INSERT INTO deliveries (
                            run_id, person_sub, recipient_email, delivery_key, state, error, created_at
                        ) VALUES (?, ?, ?, ?, 'suppressed', ?, ?)
                        """,
                        (
                            run_id,
                            clean_sub,
                            effective_email,
                            delivery_key,
                            suppress_reason or "no_email",
                            now,
                        ),
                    )
                    delivery_state = "suppressed"

        return {
            "run_id": run_id,
            "created": True,
            "delivery_queued": delivery_queued,
            "delivery_key": delivery_key if deliver else "",
            "delivery_state": delivery_state,
            "reason": suppress_reason,
        }

    def get_external_delivery_status(
        self, brief_id: str, delivery_key: str
    ) -> dict[str, Any] | None:
        """Return delivery status for one external delivery_key scoped to `brief_id`."""
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT d.delivery_key, d.run_id, d.person_sub, d.state, d.mail_id,
                       d.error, d.retryable, d.retry_count, d.created_at, d.sent_at
                FROM deliveries d
                JOIN runs r ON r.run_id = d.run_id
                WHERE r.brief_id = ? AND d.delivery_key = ?
                """,
                (brief_id, delivery_key),
            ).fetchone()
            if row is None:
                return None
            return {
                "delivery_key": str(row["delivery_key"]),
                "run_id": str(row["run_id"]),
                "person_sub": str(row["person_sub"]),
                "state": str(row["state"]),
                "mail_id": row["mail_id"],
                "error": str(row["error"] or ""),
                "retryable": bool(row["retryable"]),
                "retry_count": int(row["retry_count"] or 0),
                "created_at": str(row["created_at"]),
                "sent_at": row["sent_at"],
            }

    def upsert_brief_sample(
        self,
        brief_id: str,
        *,
        subject: str,
        rendered_html: str,
    ) -> dict[str, Any]:
        """Store or replace the synthetic sample preview for an external curated brief."""
        clean_subject = subject.strip()[:200]
        if not clean_subject or not rendered_html.strip():
            raise StoreError("subject and rendered_html are required")
        now = _now_iso()
        with self.connect(immediate=True) as conn:
            row = conn.execute("SELECT * FROM briefs WHERE id = ?", (brief_id,)).fetchone()
            if row is None or not self._row_to_brief(row).is_external():
                raise StoreError("external brief not found")
            conn.execute(
                """
                INSERT INTO brief_samples (brief_id, subject, rendered_html, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(brief_id) DO UPDATE SET
                    subject = excluded.subject,
                    rendered_html = excluded.rendered_html,
                    updated_at = excluded.updated_at
                """,
                (brief_id, clean_subject, rendered_html, now),
            )
        return {
            "brief_id": brief_id,
            "subject": clean_subject,
            "updated_at": now,
        }

    def get_brief_sample(
        self,
        brief_id: str,
        *,
        viewer_sub: str | None = None,
        viewer_groups: frozenset[str] | None = None,
    ) -> dict[str, Any] | None:
        """Return the stored sample preview for brief_id if visible to viewer_sub."""
        with self.connect() as conn:
            brief_row = conn.execute(
                "SELECT id, slug, title, visibility, owner_sub, required_group FROM briefs WHERE id = ?",
                (brief_id,),
            ).fetchone()
            if brief_row is None or brief_row["visibility"] != "curated":
                return None
            if viewer_sub is not None:
                if not _group_allowed(brief_row["required_group"], viewer_groups):
                    return None
            elif (brief_row["required_group"] or "").strip():
                return None
            sample_row = conn.execute(
                """
                SELECT brief_id, subject, rendered_html, updated_at
                FROM brief_samples
                WHERE brief_id = ?
                """,
                (brief_id,),
            ).fetchone()
            if sample_row is None:
                return None
            return {
                "brief_id": str(sample_row["brief_id"]),
                "brief_slug": str(brief_row["slug"]),
                "brief_title": str(brief_row["title"]),
                "subject": str(sample_row["subject"]),
                "rendered_html": str(sample_row["rendered_html"]),
                "updated_at": str(sample_row["updated_at"]),
            }

    def brief_ids_with_samples(self) -> set[str]:
        """Return brief IDs that currently have a stored sample preview."""
        with self.connect() as conn:
            rows = conn.execute("SELECT brief_id FROM brief_samples").fetchall()
            return {str(r["brief_id"]) for r in rows}

    def claim_next_pending_external_delivery(self) -> dict[str, Any] | None:
        """Atomically transition one pending external delivery to `possibly_sent` before send."""
        with self.connect(immediate=True) as conn:
            row = conn.execute(
                """
                SELECT d.id, d.run_id, d.person_sub, d.recipient_email, d.delivery_key,
                       r.subject, r.rendered_html, r.producer_json, r.footer_json, r.created_at,
                       COALESCE(b.slug, '') AS brief_slug,
                       COALESCE(p.timezone, 'UTC') AS recipient_timezone
                FROM deliveries d
                JOIN runs r ON r.run_id = d.run_id
                LEFT JOIN briefs b ON b.id = r.brief_id
                LEFT JOIN people p ON p.subject = d.person_sub
                WHERE d.state = 'pending' AND r.synth_provider = 'external'
                ORDER BY d.created_at ASC
                LIMIT 1
                """
            ).fetchone()
            if row is None:
                return None
            cur = conn.execute(
                "UPDATE deliveries SET state = 'possibly_sent' WHERE id = ? AND state = 'pending'",
                (row["id"],),
            )
            if cur.rowcount != 1:
                return None
            return dict(row)

    def list_run_attachments_meta(self, run_id: str) -> list[dict[str, Any]]:
        """Return persisted attachment metadata for `run_id` (only rows whose file exists on disk)."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, filename, content_type, rel_path, size_bytes
                FROM run_attachments
                WHERE run_id = ?
                ORDER BY id ASC
                """,
                (run_id,),
            ).fetchall()
        base_dir = self._attachments_dir().resolve()
        out: list[dict[str, Any]] = []
        for r in rows:
            target = (self._attachments_dir() / str(r["rel_path"])).resolve()
            if target.is_relative_to(base_dir) and target.is_file():
                out.append(
                    {
                        "id": int(r["id"]),
                        "filename": str(r["filename"]),
                        "content_type": str(r["content_type"]),
                        "size_bytes": int(r["size_bytes"]),
                    }
                )
        return out

    def read_run_attachment(self, run_id: str, attachment_id: int) -> tuple[str, str, bytes] | None:
        """Read one persisted attachment after path and SHA-256 verification."""
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT filename, content_type, rel_path, sha256
                FROM run_attachments
                WHERE run_id = ? AND id = ?
                """,
                (run_id, attachment_id),
            ).fetchone()
        if row is None:
            return None
        base_dir = self._attachments_dir().resolve()
        target = (self._attachments_dir() / str(row["rel_path"])).resolve()
        if not target.is_relative_to(base_dir) or not target.is_file():
            return None
        raw = target.read_bytes()
        if hashlib.sha256(raw).hexdigest() != str(row["sha256"]):
            return None
        return (str(row["filename"]), str(row["content_type"]), raw)

    def get_delivery_for_run(self, run_id: str, person_sub: str) -> dict[str, Any] | None:
        """Return this user's delivery record for `run_id`, if any."""
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT state, recipient_email, error, created_at, sent_at
                FROM deliveries
                WHERE run_id = ? AND person_sub = ?
                """,
                (run_id, person_sub),
            ).fetchone()
            return dict(row) if row else None

    def get_adjacent_runs(
        self,
        run_id: str,
        person_sub: str,
        *,
        viewer_groups: frozenset[str] = frozenset(),
    ) -> tuple[str | None, str | None]:
        """Return `(newer_run_id, older_run_id)` within the same brief visible to `person_sub`."""
        grp_clause, grp_params = _group_sql_clause(viewer_groups, alias="b")
        with self.connect() as conn:
            cur = conn.execute(
                """
                SELECT r.brief_id, r.created_at, r.trigger
                FROM runs r
                JOIN briefs b ON b.id = r.brief_id
                WHERE r.run_id = ?
                """,
                (run_id,),
            ).fetchone()
            if cur is None:
                return (None, None)
            is_preview = str(cur["trigger"]) == "preview"
            trig_clause = (
                "r.trigger = 'preview' AND r.requested_by = ?"
                if is_preview
                else "r.trigger != 'preview'"
            )
            base_params: list[Any] = [
                cur["brief_id"],
                person_sub,
                *grp_params,
                person_sub,
            ]
            if is_preview:
                base_params.append(person_sub)
            newer = conn.execute(
                f"""
                SELECT r.run_id
                FROM runs r
                JOIN briefs b ON b.id = r.brief_id
                WHERE r.brief_id = ?
                  AND (b.visibility = 'curated' OR b.owner_sub = ?)
                  AND {grp_clause}
                  AND (r.recipient_sub IS NULL OR r.recipient_sub = ?)
                  AND {trig_clause}
                  AND (r.created_at > ? OR (r.created_at = ? AND r.run_id > ?))
                ORDER BY r.created_at ASC, r.run_id ASC
                LIMIT 1
                """,
                [*base_params, cur["created_at"], cur["created_at"], run_id],
            ).fetchone()
            older = conn.execute(
                f"""
                SELECT r.run_id
                FROM runs r
                JOIN briefs b ON b.id = r.brief_id
                WHERE r.brief_id = ?
                  AND (b.visibility = 'curated' OR b.owner_sub = ?)
                  AND {grp_clause}
                  AND (r.recipient_sub IS NULL OR r.recipient_sub = ?)
                  AND {trig_clause}
                  AND (r.created_at < ? OR (r.created_at = ? AND r.run_id < ?))
                ORDER BY r.created_at DESC, r.run_id DESC
                LIMIT 1
                """,
                [*base_params, cur["created_at"], cur["created_at"], run_id],
            ).fetchone()
            return (
                str(newer["run_id"]) if newer else None,
                str(older["run_id"]) if older else None,
            )

    def list_history_runs(
        self,
        person_sub: str,
        *,
        scope: str = "digests",
        brief_slug: str | None = None,
        query: str | None = None,
        subscribed_only: bool = False,
        since: str | None = None,
        until: str | None = None,
        limit: int = 40,
        offset: int = 0,
        viewer_groups: frozenset[str] = frozenset(),
    ) -> tuple[list[dict[str, Any]], bool]:
        """List visible runs LEFT JOIN deliveries & subscriptions for the History Reader."""
        grp_clause, grp_params = _group_sql_clause(viewer_groups, alias="b")
        clauses = [
            "(b.visibility = 'curated' OR b.owner_sub = ?)",
            grp_clause,
            "(r.recipient_sub IS NULL OR r.recipient_sub = ?)",
        ]
        params: list[Any] = [
            person_sub,
            person_sub,
            person_sub,
            person_sub,
            *grp_params,
            person_sub,
        ]
        if scope == "previews":
            clauses.append("r.trigger = 'preview' AND r.requested_by = ?")
            params.append(person_sub)
        elif scope == "issues":
            clauses.append(_ACTIVE_ISSUE_SQL)
        elif scope == "emailed":
            clauses.append("r.trigger != 'preview' AND d.id IS NOT NULL")
        else:
            clauses.append("r.trigger != 'preview'")
        if subscribed_only:
            clauses.append("COALESCE(s.enabled, 0) = 1")
        if brief_slug:
            clauses.append("b.slug = ?")
            params.append(brief_slug.strip().lower())
        search_clauses, search_params = _search_terms_sql(query)
        clauses.extend(search_clauses)
        params.extend(search_params)
        date_clauses, date_params = _date_bounds_sql(since, until)
        clauses.extend(date_clauses)
        params.extend(date_params)
        capped = max(1, min(limit, 100))
        safe_offset = max(0, offset)
        params.extend([capped + 1, safe_offset])
        sql = f"""
            SELECT r.run_id, r.brief_id, b.slug AS brief_slug, b.title AS brief_title,
                   b.archetype, b.schedule_json, r.slot_key, r.trigger,
                   r.state AS run_state, r.subject, r.brief_json, r.rendered_md,
                   CASE WHEN r.rendered_html IS NOT NULL AND r.rendered_html != '' THEN 1 ELSE 0 END AS has_html,
                   r.gauge_state, r.gauge_direction, r.n_new, r.synth_provider,
                   r.producer_json, r.footer_json, r.error AS run_error,
                   r.created_at, r.finished_at,
                   d.state AS delivery_state, d.recipient_email, d.error AS delivery_error, d.sent_at,
                   s.enabled AS sub_enabled,
                   CASE WHEN {_ACTIVE_ISSUE_SQL} THEN 1 ELSE 0 END AS is_active_issue
            FROM runs r
            JOIN briefs b ON b.id = r.brief_id
            LEFT JOIN deliveries d ON d.run_id = r.run_id AND d.person_sub = ?
            LEFT JOIN subscriptions s ON s.brief_id = b.id AND s.person_sub = ?
            LEFT JOIN dismissed_issues di ON di.run_id = r.run_id AND di.person_sub = ?
            WHERE {" AND ".join(clauses)}
            ORDER BY r.created_at DESC, r.run_id DESC
            LIMIT ? OFFSET ?
        """
        with self.connect() as conn:
            raw_rows = conn.execute(sql, params).fetchall()
            has_more = len(raw_rows) > capped
            items = [dict(r) for r in raw_rows[:capped]]
            if items:
                run_ids = [str(it["run_id"]) for it in items]
                placeholders = ", ".join("?" for _ in run_ids)
                att_rows = conn.execute(
                    f"""
                    SELECT run_id, id, filename, content_type, rel_path, size_bytes
                    FROM run_attachments
                    WHERE run_id IN ({placeholders})
                    ORDER BY id ASC
                    """,
                    run_ids,
                ).fetchall()
                base_dir = self._attachments_dir().resolve()
                att_map: dict[str, list[dict[str, Any]]] = {}
                for ar in att_rows:
                    target = (self._attachments_dir() / str(ar["rel_path"])).resolve()
                    if target.is_relative_to(base_dir) and target.is_file():
                        att_map.setdefault(str(ar["run_id"]), []).append(
                            {
                                "id": int(ar["id"]),
                                "filename": str(ar["filename"]),
                                "content_type": str(ar["content_type"]),
                                "size_bytes": int(ar["size_bytes"]),
                            }
                        )
                for it in items:
                    it["attachments"] = att_map.get(str(it["run_id"]), [])
            return items, has_more

    def count_history_scopes(
        self,
        person_sub: str,
        *,
        brief_slug: str | None = None,
        query: str | None = None,
        subscribed_only: bool = False,
        since: str | None = None,
        until: str | None = None,
        viewer_groups: frozenset[str] = frozenset(),
    ) -> dict[str, int]:
        """Count visible runs by History scope (`digests`, `issues`, `previews`)."""
        grp_clause, grp_params = _group_sql_clause(viewer_groups, alias="b")
        clauses = [
            "(b.visibility = 'curated' OR b.owner_sub = ?)",
            grp_clause,
            "(r.recipient_sub IS NULL OR r.recipient_sub = ?)",
            "(r.trigger != 'preview' OR r.requested_by = ?)",
        ]
        params: list[Any] = [
            person_sub,
            person_sub,
            person_sub,
            person_sub,
            person_sub,
            *grp_params,
            person_sub,
            person_sub,
        ]
        if subscribed_only:
            clauses.append("COALESCE(s.enabled, 0) = 1")
        if brief_slug:
            clauses.append("b.slug = ?")
            params.append(brief_slug.strip().lower())
        search_clauses, search_params = _search_terms_sql(query)
        clauses.extend(search_clauses)
        params.extend(search_params)
        date_clauses, date_params = _date_bounds_sql(since, until)
        clauses.extend(date_clauses)
        params.extend(date_params)
        with self.connect() as conn:
            row = conn.execute(
                f"""
                SELECT
                    SUM(CASE WHEN r.trigger != 'preview' THEN 1 ELSE 0 END) AS digests,
                    SUM(CASE WHEN {_ACTIVE_ISSUE_SQL} THEN 1 ELSE 0 END) AS issues,
                    SUM(CASE WHEN r.trigger = 'preview' AND r.requested_by = ? THEN 1 ELSE 0 END) AS previews
                FROM runs r
                JOIN briefs b ON b.id = r.brief_id
                LEFT JOIN deliveries d ON d.run_id = r.run_id AND d.person_sub = ?
                LEFT JOIN subscriptions s ON s.brief_id = b.id AND s.person_sub = ?
                LEFT JOIN dismissed_issues di ON di.run_id = r.run_id AND di.person_sub = ?
                WHERE {" AND ".join(clauses)}
                """,
                params,
            ).fetchone()
            if row is None:
                return {"digests": 0, "issues": 0, "previews": 0}
            return {
                "digests": int(row["digests"] or 0),
                "issues": int(row["issues"] or 0),
                "previews": int(row["previews"] or 0),
            }

    def dismiss_issue(self, run_id: str, *, person_sub: str) -> bool:
        """Per-user dismissal of an active issue without mutating run/delivery audit history."""
        now = _now_iso()
        with self.connect(immediate=True) as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO dismissed_issues (person_sub, run_id, dismissed_at)
                VALUES (?, ?, ?)
                """,
                (person_sub, run_id, now),
            )
            return cur.rowcount > 0

    def is_active_issue(
        self,
        run_id: str,
        *,
        person_sub: str,
        viewer_groups: frozenset[str] = frozenset(),
    ) -> bool:
        """Return True iff `run_id` is currently an unresolved, undismissed issue for `person_sub`."""
        grp_clause, grp_params = _group_sql_clause(viewer_groups, alias="b")
        with self.connect() as conn:
            row = conn.execute(
                f"""
                SELECT 1
                FROM runs r
                JOIN briefs b ON b.id = r.brief_id
                LEFT JOIN deliveries d ON d.run_id = r.run_id AND d.person_sub = ?
                LEFT JOIN dismissed_issues di ON di.run_id = r.run_id AND di.person_sub = ?
                WHERE r.run_id = ?
                  AND (b.visibility = 'curated' OR b.owner_sub = ?)
                  AND {grp_clause}
                  AND (r.recipient_sub IS NULL OR r.recipient_sub = ?)
                  AND {_ACTIVE_ISSUE_SQL}
                LIMIT 1
                """,
                [person_sub, person_sub, run_id, person_sub, *grp_params, person_sub],
            ).fetchone()
            return row is not None

    def brief_overview_metadata(
        self,
        person_sub: str,
        brief_ids: list[str],
        *,
        gauge_brief_ids: list[str] | None = None,
        viewer_groups: frozenset[str] = frozenset(),
    ) -> dict[str, dict[str, Any]]:
        """Batch-load overview metadata for `/?view=briefs` in a single SQLite connection.

        Returns a dict keyed by `brief_id` with:
        - `latest_run`: newest visible non-preview run (or None) with delivery status
        - `latest_rendered`: newest visible rendered run (includes own previews) with delivery & attachment count
        - `issue_count`: count of failed runs / failed-or-uncertain deliveries for this person
        - `source_health`: dict[source_key, row] for source health inspection
        - `gauge_points`: last 10 non-preview gauge readings (oldest -> newest) for gauge briefs
        """
        meta: dict[str, dict[str, Any]] = {
            bid: {
                "latest_run": None,
                "latest_rendered": None,
                "issue_count": 0,
                "source_health": {},
                "gauge_points": [],
            }
            for bid in brief_ids
        }
        if not brief_ids:
            return meta
        placeholders = ", ".join("?" for _ in brief_ids)
        grp_clause, grp_params = _group_sql_clause(viewer_groups, alias="b")
        with self.connect() as conn:
            # 1. Latest non-preview run per brief (with delivery status for person_sub).
            latest_rows = conn.execute(
                f"""
                WITH ranked AS (
                    SELECT r.run_id, r.brief_id, r.slot_key, r.trigger, r.state,
                           r.subject, r.brief_json, r.rendered_md, r.gauge_state,
                           r.gauge_direction, r.n_new, r.error, r.created_at,
                           d.state AS delivery_state, d.error AS delivery_error,
                           ROW_NUMBER() OVER (PARTITION BY r.brief_id ORDER BY r.created_at DESC, r.run_id DESC) AS rn
                    FROM runs r
                    JOIN briefs b ON b.id = r.brief_id
                    LEFT JOIN deliveries d ON d.run_id = r.run_id AND d.person_sub = ?
                    WHERE r.brief_id IN ({placeholders})
                      AND (b.visibility = 'curated' OR b.owner_sub = ?)
                      AND {grp_clause}
                      AND r.trigger != 'preview'
                      AND (r.recipient_sub IS NULL OR r.recipient_sub = ?)
                )
                SELECT * FROM ranked WHERE rn = 1
                """,
                [person_sub, *brief_ids, person_sub, *grp_params, person_sub],
            ).fetchall()
            for r in latest_rows:
                meta[str(r["brief_id"])]["latest_run"] = dict(r)

            # 2. Latest rendered run per brief (includes viewer's own previews + attachment count).
            rendered_rows = conn.execute(
                f"""
                WITH ranked AS (
                    SELECT r.run_id, r.brief_id, r.slot_key, r.trigger, r.state,
                           r.subject, r.brief_json, r.rendered_md, r.gauge_state,
                           r.gauge_direction, r.n_new, r.error, r.created_at,
                           d.state AS delivery_state, d.error AS delivery_error,
                           (SELECT COUNT(*) FROM run_attachments ra WHERE ra.run_id = r.run_id) AS attachment_count,
                           ROW_NUMBER() OVER (PARTITION BY r.brief_id ORDER BY r.created_at DESC, r.run_id DESC) AS rn
                    FROM runs r
                    JOIN briefs b ON b.id = r.brief_id
                    LEFT JOIN deliveries d ON d.run_id = r.run_id AND d.person_sub = ?
                    WHERE r.brief_id IN ({placeholders})
                      AND (b.visibility = 'curated' OR b.owner_sub = ?)
                      AND {grp_clause}
                      AND r.rendered_html IS NOT NULL AND r.rendered_html != ''
                      AND (r.recipient_sub IS NULL OR r.recipient_sub = ?)
                      AND (r.trigger != 'preview' OR r.requested_by = ?)
                )
                SELECT * FROM ranked WHERE rn = 1
                """,
                [person_sub, *brief_ids, person_sub, *grp_params, person_sub, person_sub],
            ).fetchall()
            for r in rendered_rows:
                meta[str(r["brief_id"])]["latest_rendered"] = dict(r)

            # 3. Per-brief active issue counts (unrecovered failed runs or unresolved deliveries).
            issue_rows = conn.execute(
                f"""
                SELECT r.brief_id, COUNT(*) AS n
                FROM runs r
                JOIN briefs b ON b.id = r.brief_id
                LEFT JOIN deliveries d ON d.run_id = r.run_id AND d.person_sub = ?
                LEFT JOIN dismissed_issues di ON di.run_id = r.run_id AND di.person_sub = ?
                WHERE r.brief_id IN ({placeholders})
                  AND (b.visibility = 'curated' OR b.owner_sub = ?)
                  AND {grp_clause}
                  AND (r.recipient_sub IS NULL OR r.recipient_sub = ?)
                  AND {_ACTIVE_ISSUE_SQL}
                GROUP BY r.brief_id
                """,
                [person_sub, person_sub, *brief_ids, person_sub, *grp_params, person_sub],
            ).fetchall()
            for r in issue_rows:
                meta[str(r["brief_id"])]["issue_count"] = int(r["n"] or 0)

            # 4. Source health rows for all briefs.
            sh_rows = conn.execute(
                f"SELECT * FROM source_health WHERE brief_id IN ({placeholders})",
                brief_ids,
            ).fetchall()
            for r in sh_rows:
                meta[str(r["brief_id"])]["source_health"][str(r["source_key"])] = dict(r)

            # 5. Recent 10 gauge readings for gauge briefs (oldest -> newest).
            gids = [bid for bid in (gauge_brief_ids or []) if bid in meta]
            if gids:
                g_ph = ", ".join("?" for _ in gids)
                g_rows = conn.execute(
                    f"""
                    WITH ranked AS (
                        SELECT r.brief_id, r.run_id, r.created_at, r.gauge_state, r.gauge_direction,
                               ROW_NUMBER() OVER (PARTITION BY r.brief_id ORDER BY r.created_at DESC, r.run_id DESC) AS rn
                        FROM runs r
                        JOIN briefs b ON b.id = r.brief_id
                        WHERE r.brief_id IN ({g_ph})
                          AND (b.visibility = 'curated' OR b.owner_sub = ?)
                          AND {grp_clause}
                          AND r.trigger != 'preview'
                          AND r.gauge_state IS NOT NULL
                          AND (r.recipient_sub IS NULL OR r.recipient_sub = ?)
                    )
                    SELECT brief_id, run_id, created_at, gauge_state, gauge_direction
                    FROM ranked
                    WHERE rn <= 10
                    ORDER BY brief_id ASC, rn DESC
                    """,
                    [*gids, person_sub, *grp_params, person_sub],
                ).fetchall()
                for r in g_rows:
                    meta[str(r["brief_id"])]["gauge_points"].append(dict(r))

        return meta

    def recent_deliveries_for_person(
        self,
        person_sub: str,
        *,
        limit: int = 30,
        viewer_groups: frozenset[str] = frozenset(),
    ) -> list[dict[str, Any]]:
        grp_clause, grp_params = _group_sql_clause(viewer_groups, alias="b")
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT d.*, r.subject, r.n_new, r.gauge_state, r.gauge_direction,
                       b.title AS brief_title, b.id AS brief_id, b.archetype
                FROM deliveries d
                JOIN runs r ON r.run_id = d.run_id
                JOIN briefs b ON b.id = r.brief_id
                WHERE d.person_sub = ? AND {grp_clause}
                ORDER BY d.created_at DESC LIMIT ?
                """,
                [person_sub, *grp_params, limit],
            ).fetchall()
            return [dict(r) for r in rows]

    def daily_source_calls_used(self, person_sub: str) -> int:
        day_ago = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT COALESCE(SUM(r.source_calls), 0) AS total
                FROM runs r
                JOIN briefs b ON b.id = r.brief_id
                WHERE (b.owner_sub = ? OR r.requested_by = ?)
                  AND r.created_at >= ?
                """,
                (person_sub, person_sub, day_ago),
            ).fetchone()
            return int(row["total"]) if row else 0

    # ---------- AI Brief Builder Job Queue --------------------------------

    def enqueue_builder_job(
        self,
        person_sub: str,
        prompt: str,
        *,
        seed_handles: list[str] | None = None,
        preferred_sources: list[str] | None = None,
        drafts_per_hour: int = 12,
    ) -> str:
        one_hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        job_id = f"bld_{uuid.uuid4().hex[:12]}"
        now = _now_iso()
        clean_preferred = [
            s.strip() for s in (preferred_sources or []) if isinstance(s, str) and s.strip()
        ]
        with self.connect(immediate=True) as conn:
            cnt = conn.execute(
                """
                SELECT COUNT(*) AS n FROM builder_jobs
                WHERE person_sub = ? AND created_at >= ?
                """,
                (person_sub, one_hour_ago),
            ).fetchone()
            assert cnt is not None
            if int(cnt["n"]) >= drafts_per_hour:
                raise QuotaExceededError(f"maximum {drafts_per_hour} builder drafts per hour")
            conn.execute(
                """
                INSERT INTO builder_jobs (
                    job_id, person_sub, prompt, seed_handles_json, preferred_sources_json, state, created_at
                ) VALUES (?, ?, ?, ?, ?, 'queued', ?)
                """,
                (
                    job_id,
                    person_sub,
                    prompt.strip(),
                    json.dumps(seed_handles or []),
                    json.dumps(clean_preferred),
                    now,
                ),
            )
            return job_id

    def claim_next_builder_job(self) -> dict[str, Any] | None:
        with self.connect(immediate=True) as conn:
            row = conn.execute(
                """
                SELECT * FROM builder_jobs
                WHERE state = 'queued'
                ORDER BY created_at ASC LIMIT 1
                """
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE builder_jobs SET state = 'running' WHERE job_id = ?", (row["job_id"],)
            )
            return dict(row)

    def finish_builder_job(
        self,
        job_id: str,
        *,
        state: str,
        draft_json: str | None = None,
        error: str = "",
    ) -> None:
        now = _now_iso()
        with self.connect(immediate=True) as conn:
            conn.execute(
                """
                UPDATE builder_jobs
                SET state = ?, draft_json = ?, error = ?, finished_at = ?
                WHERE job_id = ?
                """,
                (state, draft_json, error[:400], now, job_id),
            )

    def get_builder_job(self, job_id: str, *, viewer_sub: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM builder_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                return None
            if row["person_sub"] != viewer_sub:
                raise PermissionDeniedError("cannot view another user's builder job")
            return dict(row)

    # ---------- Recovery & Delivery Retry ---------------------------------

    def reap_stale_running(
        self,
        *,
        max_age_minutes: int = 0,
        reason: str = "worker restarted during execution",
    ) -> tuple[int, int]:
        """Transition orphaned `running` runs and builder jobs to `failed`.

        For scheduled runs that have zero delivery rows (meaning mail fan-out never
        started), rewrite `slot_key` so the unique index allows re-claiming the slot
        within `grace_minutes` after a restart.
        """
        now = _now_iso()
        cutoff = (
            (datetime.now(timezone.utc) - timedelta(minutes=max_age_minutes)).isoformat()
            if max_age_minutes > 0
            else None
        )
        with self.connect(immediate=True) as conn:
            if cutoff is None:
                conn.execute(
                    """
                    UPDATE runs
                    SET slot_key = slot_key || ':reaped:' || run_id
                    WHERE state = 'running'
                      AND trigger = 'scheduled'
                      AND NOT EXISTS (
                          SELECT 1 FROM deliveries d WHERE d.run_id = runs.run_id
                      )
                    """
                )
                r_cur = conn.execute(
                    """
                    UPDATE runs
                    SET state = 'failed', error = ?, finished_at = ?
                    WHERE state = 'running'
                    """,
                    (reason[:500], now),
                )
                j_cur = conn.execute(
                    """
                    UPDATE builder_jobs
                    SET state = 'failed', error = ?, finished_at = ?
                    WHERE state = 'running'
                    """,
                    (reason[:400], now),
                )
            else:
                conn.execute(
                    """
                    UPDATE runs
                    SET slot_key = slot_key || ':reaped:' || run_id
                    WHERE state = 'running'
                      AND trigger = 'scheduled'
                      AND created_at < ?
                      AND NOT EXISTS (
                          SELECT 1 FROM deliveries d WHERE d.run_id = runs.run_id
                      )
                    """,
                    (cutoff,),
                )
                r_cur = conn.execute(
                    """
                    UPDATE runs
                    SET state = 'failed', error = ?, finished_at = ?
                    WHERE state = 'running' AND created_at < ?
                    """,
                    (reason[:500], now, cutoff),
                )
                j_cur = conn.execute(
                    """
                    UPDATE builder_jobs
                    SET state = 'failed', error = ?, finished_at = ?
                    WHERE state = 'running' AND created_at < ?
                    """,
                    (reason[:400], now, cutoff),
                )
            return r_cur.rowcount, j_cur.rowcount

    def claim_next_retryable_delivery(
        self,
        now_utc: datetime | None = None,
        *,
        max_retries: int = 3,
    ) -> dict[str, Any] | None:
        """Atomically claim one `failed` + `retryable=1` (`not_submitted`) delivery due for retry."""
        now_iso = (now_utc or datetime.now(timezone.utc)).isoformat()
        with self.connect(immediate=True) as conn:
            row = conn.execute(
                """
                SELECT d.id, d.run_id, d.person_sub, d.recipient_email, d.delivery_key,
                       d.retry_count, r.subject, r.rendered_html, r.synth_provider,
                       r.brief_id, r.brief_json, r.producer_json, r.footer_json, r.created_at,
                       COALESCE(b.slug, '') AS brief_slug,
                       COALESCE(p.timezone, 'UTC') AS recipient_timezone
                FROM deliveries d
                JOIN runs r ON r.run_id = d.run_id
                LEFT JOIN briefs b ON b.id = r.brief_id
                LEFT JOIN people p ON p.subject = d.person_sub
                WHERE d.state = 'failed'
                  AND d.retryable = 1
                  AND d.retry_count < ?
                  AND (d.next_retry_at = '' OR d.next_retry_at <= ?)
                ORDER BY d.created_at ASC
                LIMIT 1
                """,
                (max_retries, now_iso),
            ).fetchone()
            if row is None:
                return None
            cur = conn.execute(
                """
                UPDATE deliveries
                SET state = 'possibly_sent',
                    retry_count = retry_count + 1,
                    next_retry_at = '',
                    error = ''
                WHERE id = ? AND state = 'failed' AND retryable = 1
                """,
                (row["id"],),
            )
            if cur.rowcount != 1:
                return None
            out = dict(row)
            out["retry_count"] = int(row["retry_count"] or 0) + 1
            return out

    def list_possibly_sent_deliveries(
        self,
        *,
        limit: int = 20,
        min_age_seconds: int = 60,
        max_age_hours: int = 48,
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Return bounded `possibly_sent` deliveries (1 min to 48 h old, newest first)."""
        now = now_utc or datetime.now(timezone.utc)
        upper = (now - timedelta(seconds=max(0, min_age_seconds))).isoformat()
        lower = (now - timedelta(hours=max(1, max_age_hours))).isoformat()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT d.id, d.run_id, d.person_sub, d.recipient_email, d.delivery_key, d.created_at
                FROM deliveries d
                WHERE d.state = 'possibly_sent'
                  AND d.created_at <= ?
                  AND d.created_at >= ?
                ORDER BY d.created_at DESC
                LIMIT ?
                """,
                (upper, lower, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def queue_failed_deliveries_for_retry(
        self,
        run_id: str,
        *,
        person_sub: str | None = None,
    ) -> int:
        """Mark definitively `failed` deliveries for `run_id` as immediately retryable by worker."""
        with self.connect(immediate=True) as conn:
            if person_sub is not None:
                cur = conn.execute(
                    """
                    UPDATE deliveries
                    SET retryable = 1, retry_count = 0, next_retry_at = ''
                    WHERE run_id = ? AND person_sub = ? AND state = 'failed'
                    """,
                    (run_id, person_sub),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE deliveries
                    SET retryable = 1, retry_count = 0, next_retry_at = ''
                    WHERE run_id = ? AND state = 'failed'
                    """,
                    (run_id,),
                )
            return cur.rowcount

    def failed_deliveries_for_run(self, run_id: str) -> list[dict[str, Any]]:
        """Return only definitively `failed` deliveries for `run_id` (never `sent`/`possibly_sent`)."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM deliveries
                WHERE run_id = ? AND state = 'failed'
                ORDER BY id ASC
                """,
                (run_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def claim_failed_delivery_for_retry(self, delivery_key: str) -> bool:
        """Atomically transition a `failed` delivery to `possibly_sent` before retrying transport."""
        with self.connect(immediate=True) as conn:
            cur = conn.execute(
                """
                UPDATE deliveries
                SET state = 'possibly_sent', error = ''
                WHERE delivery_key = ? AND state = 'failed'
                """,
                (delivery_key,),
            )
            return cur.rowcount == 1

    def requeue_confirmed_unsent_delivery(
        self,
        delivery_key: str,
        *,
        error: str = "confirmed unsent draft; requeued",
        max_retries: int = 3,
    ) -> bool:
        """Transition a `possibly_sent` delivery to retryable `failed` when Drafts proves non-send."""
        with self.connect(immediate=True) as conn:
            cur = conn.execute(
                """
                UPDATE deliveries
                SET state = 'failed',
                    retryable = 1,
                    next_retry_at = '',
                    error = ?
                WHERE delivery_key = ?
                  AND state = 'possibly_sent'
                  AND retry_count < ?
                """,
                (error, delivery_key, max_retries),
            )
            return cur.rowcount == 1

    # ---------- Shared newsletter archive & FTS5 -------------------------------

    @staticmethod
    def _fts5_query(query: str) -> str:
        """Convert user search text into a safe FTS5 AND query (each token double-quoted)."""
        tokens = [
            re.sub(r'[\x00-\x1f"*]+', "", t).strip()
            for t in (query or "").split()
            if re.sub(r'[\x00-\x1f"*]+', "", t).strip()
        ][:8]
        return " AND ".join(f'"{tok}"' for tok in tokens)

    def upsert_newsletter_issue(
        self,
        *,
        message_id: str,
        internet_message_id: str = "",
        publication: str,
        from_email: str = "",
        subject: str,
        published_at: str = "",
        received_at: str = "",
        canonical_url: str | None = None,
        body_md: str,
        char_count: int = 0,
        image_count: int = 0,
    ) -> tuple[int, bool]:
        """Insert or update an archived newsletter issue and keep its FTS5 row synced.

        Returns `(issue_id, created)`.
        """
        now = _now_iso()
        eff_chars = char_count or len(body_md)
        with self.connect(immediate=True) as conn:
            existing = conn.execute(
                "SELECT id, publication, subject, body_md FROM newsletter_issues WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            if existing is not None:
                issue_id = int(existing["id"])
                conn.execute(
                    """
                    INSERT INTO newsletter_issues_fts(newsletter_issues_fts, rowid, publication, subject, body_md)
                    VALUES ('delete', ?, ?, ?, ?)
                    """,
                    (
                        issue_id,
                        existing["publication"],
                        existing["subject"],
                        existing["body_md"],
                    ),
                )
                conn.execute(
                    """
                    UPDATE newsletter_issues
                    SET internet_message_id = ?, publication = ?, from_email = ?,
                        subject = ?, published_at = ?, received_at = ?,
                        canonical_url = ?, body_md = ?, char_count = ?,
                        image_count = ?, ingested_at = ?
                    WHERE id = ?
                    """,
                    (
                        internet_message_id,
                        publication,
                        from_email,
                        subject,
                        published_at,
                        received_at,
                        canonical_url,
                        body_md,
                        eff_chars,
                        image_count,
                        now,
                        issue_id,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO newsletter_issues_fts(rowid, publication, subject, body_md)
                    VALUES (?, ?, ?, ?)
                    """,
                    (issue_id, publication, subject, body_md),
                )
                return issue_id, False

            cur = conn.execute(
                """
                INSERT INTO newsletter_issues (
                    message_id, internet_message_id, publication, from_email, subject,
                    published_at, received_at, canonical_url, body_md, char_count,
                    image_count, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    message_id,
                    internet_message_id,
                    publication,
                    from_email,
                    subject,
                    published_at,
                    received_at,
                    canonical_url,
                    body_md,
                    eff_chars,
                    image_count,
                    now,
                ),
            )
            issue_id = int(cur.lastrowid or 0)
            conn.execute(
                """
                INSERT INTO newsletter_issues_fts(rowid, publication, subject, body_md)
                VALUES (?, ?, ?, ?)
                """,
                (issue_id, publication, subject, body_md),
            )
            return issue_id, True

    def get_newsletter_sync_state(self, mailbox: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM newsletter_sync_state WHERE mailbox = ?",
                (mailbox.strip(),),
            ).fetchone()
            return dict(row) if row is not None else None

    def save_newsletter_sync_state(
        self,
        mailbox: str,
        *,
        delta_link: str,
        last_error: str = "",
    ) -> None:
        now = _now_iso()
        with self.connect(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO newsletter_sync_state (mailbox, delta_link, last_sync_at, last_error)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(mailbox) DO UPDATE SET
                    delta_link = excluded.delta_link,
                    last_sync_at = excluded.last_sync_at,
                    last_error = excluded.last_error
                """,
                (mailbox.strip(), delta_link, now, last_error),
            )

    def _newsletter_pub_clause(
        self, publications: list[str] | None, *, alias: str = "ni"
    ) -> tuple[str | None, list[Any]]:
        clean = [p.strip().lower() for p in (publications or []) if p and p.strip()]
        if not clean:
            return None, []
        parts: list[str] = []
        params: list[Any] = []
        for pub in clean:
            needle = f"%{pub}%"
            parts.append(f"(LOWER({alias}.publication) LIKE ? OR LOWER({alias}.from_email) LIKE ?)")
            params.extend([needle, needle])
        return "(" + " OR ".join(parts) + ")", params

    def search_newsletter_issues(
        self,
        query: str,
        *,
        publication: str | None = None,
        publications: list[str] | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 15,
    ) -> list[dict[str, Any]]:
        """BM25-ranked FTS5 search over the shared newsletter archive."""
        fts_q = self._fts5_query(query)
        if not fts_q:
            return []
        pubs = list(publications or [])
        if publication and publication.strip():
            pubs.append(publication.strip())

        clauses = ["newsletter_issues_fts MATCH ?"]
        params: list[Any] = [fts_q]
        pub_sql, pub_params = self._newsletter_pub_clause(pubs, alias="ni")
        if pub_sql:
            clauses.append(pub_sql)
            params.extend(pub_params)
        date_clauses, date_params = _date_bounds_sql(
            since,
            until,
            col="COALESCE(NULLIF(ni.published_at, ''), ni.received_at)",
        )
        clauses.extend(date_clauses)
        params.extend(date_params)
        params.append(max(1, min(limit, 50)))

        sql = f"""
            SELECT ni.id, ni.message_id, ni.publication, ni.from_email, ni.subject,
                   ni.published_at, ni.received_at, ni.canonical_url, ni.body_md,
                   ni.char_count, ni.image_count,
                   snippet(newsletter_issues_fts, 2, '[', ']', '...', 32) AS snippet
            FROM newsletter_issues_fts
            JOIN newsletter_issues ni ON ni.id = newsletter_issues_fts.rowid
            WHERE {" AND ".join(clauses)}
            ORDER BY bm25(newsletter_issues_fts), COALESCE(NULLIF(ni.published_at, ''), ni.received_at) DESC
            LIMIT ?
        """
        with self.connect() as conn:
            try:
                return [dict(r) for r in conn.execute(sql, params).fetchall()]
            except sqlite3.OperationalError as exc:
                raise StoreError(f"invalid newsletter search query: {exc}") from exc

    def list_newsletter_issues_in_window(
        self,
        *,
        from_date: str,
        to_date: str,
        publications: list[str] | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        """Return archived newsletters whose published/received date falls within `[from_date, to_date]`."""
        clauses: list[str] = []
        params: list[Any] = []
        pub_sql, pub_params = self._newsletter_pub_clause(publications, alias="ni")
        if pub_sql:
            clauses.append(pub_sql)
            params.extend(pub_params)
        date_clauses, date_params = _date_bounds_sql(
            from_date,
            to_date,
            col="COALESCE(NULLIF(ni.published_at, ''), ni.received_at)",
        )
        clauses.extend(date_clauses)
        params.extend(date_params)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 50)))
        sql = f"""
            SELECT ni.id, ni.message_id, ni.publication, ni.from_email, ni.subject,
                   ni.published_at, ni.received_at, ni.canonical_url, ni.body_md,
                   ni.char_count, ni.image_count, '' AS snippet
            FROM newsletter_issues ni
            {where_sql}
            ORDER BY COALESCE(NULLIF(ni.published_at, ''), ni.received_at) DESC, ni.id DESC
            LIMIT ?
        """
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def get_newsletter_issue(self, issue_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM newsletter_issues WHERE id = ?",
                (issue_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def list_newsletter_publications(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT publication, from_email, COUNT(*) AS issue_count,
                       MAX(COALESCE(NULLIF(published_at, ''), received_at)) AS latest_at
                FROM newsletter_issues
                GROUP BY publication, from_email
                ORDER BY latest_at DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]
