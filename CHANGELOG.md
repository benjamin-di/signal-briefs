# Changelog

## [0.6.1] - 2026-11-27

### Fixed
- Settings page now lets users set and update their delivery email address (since `signin-window` OIDC scope omits `email`), with a clear warning banner on the Briefs page when no delivery email is set yet.
- Brief cards now show a clear `Subscribe — enable this brief` checkbox and plain-English `Only email when there are new items (skip empty emails on quiet windows)` copy.
- Live preview now renders live elapsed progress and the `Open preview →` link inline inside the clicked brief's card (visible immediately on mobile), extends the poll timeout from 90s to 180s, and lists completed previews under **Recent Live Previews** on the History tab.

### Upgrade
- Action required: None
- Rollback: Compatible with `0.6.0` with no schema changes.

## [0.6.0] - 2026-11-27

### Added
- Multi-source briefs (`BriefDefinition.sources` accepts 1–5 `SourceSpec` entries with single-object backward compatibility, concurrent `SourceRegistry.fetch_all()`, per-source `lookback_days` windows for `podcast`/`newsclip`, and full `sources`/`schedule` support in `briefs_create`/`briefs_update`).
- `signal-briefs resend --run-id <id>` CLI command to retry definitively `failed` email deliveries without ever replaying `sent` or `possibly_sent` rows.
- `briefs_subscribe` warns when the caller's profile has no email address yet.

### Fixed
- `MCPMailSink` now sends `Accept: application/json, text/event-stream` and `mail_send` arguments `body` + `content_type="HTML"`, and inspects FastMCP `structuredContent` / `content` for tool errors and `outcome == "unknown"`.
- `/mcp` is now served via stateless FastMCP (`stateless_http=True, json_response=True`) through an ASGI dispatch middleware (under `TrustedHostMiddleware`) so `POST /mcp` returns `200 OK` without a `307 Temporary Redirect`.
- `BriefWorker` reaps stale `running` runs and builder jobs on startup and periodically, uses a 30-minute catch-up window for scheduled slots, configures stderr logging in `worker`/`run-once`, and short-circuits LLM synthesis on quiet windows.
- Web brief editor exposes `providers` (newsclip) and `shows` (podcast) fields and preserves additional sources intact when editing multi-source briefs.
- Email and Markdown templates only prepend `@` to X/Twitter citations.

### Upgrade
- Action required: None. Compatible minor upgrade from `0.5.0`; no SQLite schema migration is required and existing single-object `sources_json` rows load automatically.
- Rollback: Compatible with `0.5.0` for all single-source briefs (multi-source briefs use JSON arrays in `sources_json` and require `0.6.0`).
