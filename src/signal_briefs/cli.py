"""CLI entrypoint for signal-briefs (`init`, `serve`, `worker`, `run-once`, `import-legacy`, `health`)."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import uvicorn

from .build_identity import BUILD
from .config import load_curated_briefs, load_settings
from .engine import extract_legacy_seen_keys
from .mcp_server import create_mcp, person_context
from .store import Store
from .web import create_app
from .worker import BriefWorker


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="signal-briefs")
    ap.add_argument("--config", type=Path, default=None, help="Path to signal-briefs.toml")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="Initialize SQLite database and sync curated briefs")

    srv = sub.add_parser("serve", help="Run the Connections web UI server")
    srv.add_argument("--host", default="127.0.0.1")
    srv.add_argument("--port", type=int, default=8080)

    sub.add_parser("worker", help="Run the background scheduler and job worker")

    once = sub.add_parser("run-once", help="Run a single brief immediately")
    once.add_argument("--slug", required=True)
    once.add_argument("--preview", action="store_true")

    resend = sub.add_parser(
        "resend", help="Retry definitively failed email deliveries for a completed run"
    )
    resend.add_argument("--run-id", required=True)

    imp = sub.add_parser(
        "import-legacy", help="Import seen X status_ids from legacy Markdown archives"
    )
    imp.add_argument("--slug", required=True)
    imp.add_argument("--archive-dir", type=Path, required=True)

    hlth = sub.add_parser("health", help="Check database readiness")
    hlth.add_argument("--json", action="store_true", dest="as_json")

    mcp_cmd = sub.add_parser("mcp", help="Run the MCP server over stdio")
    mcp_cmd.add_argument("--person", default="local", help="Subject identity for stdio sessions")

    return ap.parse_args(argv)


def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        force=True,
    )


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    settings = load_settings(args.config)

    if args.cmd == "init":
        store = Store(settings.db_path)
        synced = 0
        if settings.curated_config and settings.curated_config.is_file():
            briefs = load_curated_briefs(settings.curated_config)
            synced = len(store.sync_curated_briefs(briefs))
        print(f"Initialized {settings.db_path} ({synced} curated briefs synced)")
        return 0

    if args.cmd == "health":
        store = Store(settings.db_path)
        briefs = store.list_all_enabled_briefs()
        payload = {
            "status": "ok",
            "build": BUILD.as_dict(),
            "enabled_briefs": len(briefs),
        }
        if args.as_json:
            print(json.dumps(payload))
        else:
            print(f"ok ({len(briefs)} enabled briefs)")
        return 0

    if args.cmd == "import-legacy":
        store = Store(settings.db_path)
        brief = store.get_brief_by_slug(args.slug)
        if brief is None:
            print(f"Brief not found: {args.slug}", file=sys.stderr)
            return 2
        if brief.is_external():
            print(
                f"Brief {args.slug!r} is an external brief published by its producer.",
                file=sys.stderr,
            )
            return 2
        keys = extract_legacy_seen_keys(args.archive_dir)
        store.record_seen_keys(brief.id, keys)
        print(f"Imported {len(keys)} seen item keys into {brief.slug}")
        return 0

    if args.cmd == "serve":
        store = Store(settings.db_path)
        if settings.curated_config and settings.curated_config.is_file():
            store.sync_curated_briefs(load_curated_briefs(settings.curated_config))
        app = create_app(settings, store)
        uvicorn.run(app, host=args.host, port=args.port, timeout_keep_alive=65)
        return 0

    if args.cmd == "worker":
        _configure_logging()
        store = Store(settings.db_path)
        if settings.curated_config and settings.curated_config.is_file():
            store.sync_curated_briefs(load_curated_briefs(settings.curated_config))
        worker = BriefWorker(settings, store)
        asyncio.run(worker.serve_forever())
        return 0

    if args.cmd == "resend":
        _configure_logging()
        store = Store(settings.db_path)
        worker = BriefWorker(settings, store)
        try:
            summary = asyncio.run(worker.resend_failed_deliveries(args.run_id))
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(json.dumps(summary))
        return 0

    if args.cmd == "run-once":
        _configure_logging()
        store = Store(settings.db_path)
        brief = store.get_brief_by_slug(args.slug)
        if brief is None:
            print(f"Brief not found: {args.slug}", file=sys.stderr)
            return 2
        if brief.is_external():
            print(
                f"Brief {args.slug!r} is an external brief published by its producer.",
                file=sys.stderr,
            )
            return 2
        run_id = uuid.uuid4().hex[:12]
        now = datetime.now(timezone.utc)
        with store.connect(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO runs (run_id, brief_id, slot_key, trigger, state, created_at)
                VALUES (?, ?, ?, ?, 'running', ?)
                """,
                (
                    run_id,
                    brief.id,
                    f"manual:{run_id}",
                    "preview" if args.preview else "manual",
                    now.isoformat(),
                ),
            )
        worker = BriefWorker(settings, store)
        result = asyncio.run(
            worker.execute_brief_run(
                brief,
                run_id=run_id,
                label="MANUAL",
                now_utc=now,
                preview=args.preview,
            )
        )
        print(json.dumps(result))
        return 0

    if args.cmd == "mcp":
        store = Store(settings.db_path)
        tok = person_context.set(args.person)
        try:
            create_mcp(settings, store).run()
        finally:
            person_context.reset(tok)
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
