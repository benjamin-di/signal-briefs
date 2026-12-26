# Changelog

## [0.33.1] - 2026-12-26

### Fixed

- Idle workers use a single read to check the builder, preview and manual queues. Queue and delivery lookups avoid scanning completed history. The store creates four partial indexes automatically on first startup.

### Upgrade

- Action required: none.
- Rollback: compatible. Restore 0.33.0. The indexes can remain in place.

## [0.33.0] - 2026-12-22

### Changed

- Podcast briefs open with a "Worth playing" box: up to three episodes, each linked at its best passage. The full guide stays at the end.
- Long episode titles in the source lines of themes are shortened.

### Upgrade

- Action required: none.
- Rollback: compatible. Restore 0.32.0.

## [0.32.0] - 2026-12-22

### Changed

- Podcast summaries reach synthesis complete instead of cut at 5,000 characters, and a catch-up of up to 200 episodes is covered.
- Per-episode emails follow the podcast service's starred shows, also in personal briefs built on followed shows.

### Added

- Podcast briefs rank episodes by the score each one got from its full transcript, with at most three "listen" picks and a link that starts at the best passage. Scores and timestamps come from the source, never from the model.
- New episodes missing from the guide are listed under "Also new".

### Fixed

- A brief is sent when there are new episodes even if synthesis singles none of them out.
- Items on the first day of the look-back window can no longer be reported twice.
- Episodes published under one shared audio URL stay separate.

### Upgrade

- Action required: none. Works with podcast-digest 1.13 and later; scores and passages appear from 1.14.0.
- Rollback: compatible. Restore 0.31.2 with its locked dependencies.

## [0.31.2] - 2026-12-12

### Fixed
- Keep explicit logout in effect when reopening the application and resume the selected page after sign-in.

### Upgrade
- Action required: none.
- Rollback: compatible. Restore 0.31.1 with its locked dependencies.

## [0.31.1] - 2026-12-06

### Fixed
- Reconcile `possibly_sent` deliveries against both `SentItems` (`found`) and aged unsent `Drafts` (`unsent_drafts`, `>= 120s`), automatically requeuing confirmed unsent drafts for retry while staying fail-closed for fresh drafts or absent keys.
- Log exception class names (`type(exc).__name__`) on `reconcile.transport_error` so timeouts like `httpx.ReadTimeout` no longer produce blank `err=` logs.
- Use a future date in `test_publisher_auth_subscribers_and_idempotent_publish` so the `pause_until` assertion stays deterministic after 2026-12-01.

### Upgrade
- Action required: none.
- Rollback: compatible — standard image rollback to `0.31.0` is safe (no schema or state migration).

## [0.31.0] - 2026-12-01

### Added

- Shared newsletter archive (`newsletter_issues`, `newsletter_issues_fts`, `newsletter_sync_state`) with additive SQLite FTS5 indexing and pure-stdlib HTML-to-Markdown cleaning + fail-closed subscriber-JWT/auth-token URL scrubbing (Substack `redirect/2` & `app-link/post` canonicalization, sell-side Matrix query-token stripping).
- Worker-only Microsoft Graph Delta poller (`GraphNewsletterIngestor`) with pagination cursor persistence, `410 Gone` reset recovery, strict Graph delta URL validation, and monotonic polling interval.
- Native `newsletter` `SourceAdapter` (FTS5 passage retrieval for long issues, full pass-through for <=8k-char notes, strict `verify_citations()` integration) for both curated and personal briefs.
- Unified `briefs_search(query, kinds=["reports", "newsletters"])` (preserving `briefs_search_reports`) and paginated `briefs_read_newsletter` MCP tools, plus Web UI and AI Brief Builder support for `newsletter` sources.

### Upgrade

- Action required: Optional — configure `[newsletter]` / `SIGNAL_BRIEFS_NEWSLETTER_GRAPH_*` env vars on `signal-briefs-worker` to enable Graph Delta mailbox ingestion; stays idle when unconfigured.
- Rollback: Compatible with `0.30.0`; new SQLite tables (`newsletter_issues`, `newsletter_issues_fts`, `newsletter_sync_state`) are strictly additive.

## [0.30.0] - 2026-11-30

### Added

- Stdlib DOM + dark-mode CSS cascade + WCAG AA contrast email linter (`signal_briefs.engine.lint`) enforced in CI for all native and shell templates and surfaced on `/connections/briefs/{id}/sample`.
- Reusable `.btn-primary`, `.gauge-tight`, `.gauge-balanced`, and `.gauge-loose` dark-mode classes in `_base.html.j2`.

### Fixed

- Dark-mode contrast on native gauge headlines and footer provenance text, plus WCAG AA light-mode contrast on `link_light` (`#1565c0`) and `footer_text` (`#5f6670`).

### Upgrade

- Action required: None.
- Rollback: Compatible with `0.29.0`; no SQLite schema or configuration changes.

## [0.29.0] - 2026-11-30

### Added

- Reusable dark-mode CSS rules for `.badge-info` and `.badge-danger` in `_base.html.j2` so Fragment-in-Shell external briefs can render info and danger status badges cleanly in dark mode.

### Upgrade

- Action required: None.
- Rollback: Compatible with `0.28.2`; no SQLite schema or configuration changes.

## [0.28.2] - 2026-11-30

### Fixed

- Stamp `VCS_REF` into `src/signal_briefs/build_identity.json` during Docker builds so native briefs report their real source revision instead of `unknown`.
- Reject unclosed HTML comments in `render_external_shell` so malformed producer fragments cannot swallow the `<!-- BRIEFS_FOOTER -->` slot.
- Deep-link email `Brief settings` to `/?view=briefs#brief-<slug>` and append `↗` to external `extra_links` to match History UI chrome.

### Upgrade

- Action required: None.
- Rollback: Compatible with `0.28.1`; no SQLite schema or configuration changes.

## [0.28.1] - 2026-11-29

### Fixed

- Upgrade `signin-window[oidc]` to `>=0.17.1,<0.18` for 12-hour browser sessions, atomic per-state pending OIDC login tracking, and OIDC Back-Channel Logout (`/connections/backchannel-logout`).

### Upgrade

- Action required: None.
- Rollback: compatible with 0.28.0.

## [0.28.0] - 2026-11-29

### Added

- Persist `X-Fleet-Person` on MCP calls (`_guarded_mcp`) and select `p.person_id` in `Store.active_subscribers()` so per-person source adapters resolve subscribers cleanly.
- Filter curated `podcast-episodes` fan-out via fail-closed `POST /api/episodes/followers` without writing `suppressed` rows for unfollowed shows (keeping `scope=emailed` clean).
- Run curated `podcast-daily` per subscriber (`recipient_sub` at `claim_scheduled_run()` insert time, migrated unique index `(brief_id, slot_key, COALESCE(recipient_sub, ''))`, scoped `seen_items` seeded from legacy brief-level `seen_items`, and in-tick LLM synthesis cache keyed by `follow_fingerprint`), failing closed when follow state is unavailable.
- Scope manual runs and live previews on curated podcast briefs and empty-`shows` personal podcast briefs to the caller's followed shows, and render a `Following N of M shows` pill linking to Podcasts on curated podcast brief cards.

### Upgrade

- Action required: None (`idx_runs_scheduled_slot` migrates automatically on startup; existing `podcast-daily` subscribers inherit legacy `seen_items` on first per-person tick).
- Rollback: Compatible with `0.27.1`; `runs` and `seen_items` remain readable by prior versions.

## [0.27.1] - 2026-11-29

### Fixed

- Set `Referrer-Policy: same-origin` on hub HTML pages so browser form `POST` submissions (Create brief, Save changes, Delete brief) send the real same-origin `Origin` header instead of `Origin: null`.
- Render the personal-brief Delete `<form>` outside the main Brief editor `<form>` so clicking **Delete brief** posts to `/connections/briefs/<id>/delete` instead of submitting the outer update form.

### Upgrade

- Action required: None.
- Rollback: Compatible with `0.27.0`; no SQLite schema or configuration changes.

## [0.27.0] - 2026-11-29

### Added

- Auto-resolve superseded run failures in `Issues` once a subsequent `completed` or `quiet` non-preview run succeeds for the same brief (preserving immutable run history in `Digests` and MCP `briefs_recent_reports(issues_only=True)`).
- Per-user issue dismissal (`dismissed_issues` table, `POST /connections/runs/{run_id}/dismiss`, and `Dismiss` action in History split reader and full-page run view) so unresolved delivery failures or acknowledged run failures can be cleared without mutating audit history.
- Scoped the `/?view=briefs` header `N issues →` pill to briefs the viewer is subscribed to or owns.
- Multi-term History search (`_search_terms_sql`), `Subscribed only` History filter, grouped brief dropdown (`Subscribed` / `Other`), `#brief-<slug>` footer deep-links, and MCP `subscribed_only` parity on `briefs_recent_reports` and `briefs_search_reports`.

### Upgrade

- Action required: None. Additive `dismissed_issues` table is created automatically on startup via `CREATE TABLE IF NOT EXISTS`.
- Rollback: Compatible with `0.26.0`; older versions ignore the additive `dismissed_issues` table.

## [0.26.0] - 2026-11-29

### Added

- Full field-level MCP parity with the Web UI brief editor: added optional `jargon_audience` on `briefs_create` and `briefs_update`, plus optional `description` and `archetype` on `briefs_update`, locked down by `test_mcp_and_web_source_parity`.

### Upgrade

- Action required: None. Additive optional MCP tool parameters only.
- Rollback: Compatible with `0.25.1`; no SQLite schema changes.

## [0.25.1] - 2026-11-29

### Fixed

- Fixed mobile horizontal overflow on form grids (`.row-2`, `.row-3`) and `<select>` / checkbox fields inside narrow cards (such as Podcast delivery mode in the Briefs composer) by using `minmax(0, 1fr)` grid tracks and `min-width: 0` / `width: 100%` on form fields and selects.

### Upgrade

- Action required: none
- Rollback: Compatible with `0.25.0`.

## [0.25.0] - 2026-11-29

### Changed

- Redesigned `/?view=briefs` into a compact 1-row Utility Bar (with Vacation pause popover and conditional issue badge) and a single-column Grouped Signal List (`Active`, `Available`, and compact `Personal` sections) with human-readable labels, effective cadence, inline gauge sparklines, and delivery/source health indicators.
- Added atomic 1-click On/Off subscription toggles (`Store.set_subscription_enabled`) that preserve saved cadence, weekdays-only, pause, and skip-quiet settings, and batched overview queries into a single SQLite connection (`Store.brief_overview_metadata`).
- Updated `Read latest →` and row links to activate `brief=<slug>` in History, added an active filter bar with one-click clear, scoped scope-pill counts and gauge ribbons when filtered, fixed mobile (`<=959px`) History reading via `.has-selected-run` + back-to-list navigation, restored `Run fresh preview` in the split reader bar, preserved filters across pagination/ticker/Full-page/Back-to-History links and OIDC re-login, and ignored expired pause dates via shared `is_pause_active()`.

### Upgrade

- Action required: None. No database schema migrations; all existing subscription and History URLs remain backward-compatible.
- Rollback: Compatible with `0.24.0`.

## [0.24.0] - 2026-11-29

### Added

- Source-first 3-step Multi-Source Composer on `/?view=new` and `/?view=edit` supporting 1–5 combined sources (`newsclip`, `xai_web`, `podcast`, `x_topics`, `x_handles`), Paywalled vs. Open Newsclip provider toggle chips, structured repeating query rows, live query/handle/call-budget bar, `lookback_days` and gauge controls, starter recipes, and **Create & run preview**.
- Source-aware AI Brief Builder with source selector pills (`Auto` or any subset of adapters), multi-source `BuilderDraft.sources` list support, additive `builder_jobs.preferred_sources_json` column, and per-source query discipline (short keyword queries for Newsclip, optional AND-matched keywords for Podcasts).
- MCP parity updates: `briefs_create` derives source/provider guidance from shared `SOURCE_KIND_META` and `NEWSCLIP_PROVIDER_GROUPS` and accepts `run_preview=True`; `briefs_settings` exposes `quotas` and `person_id_present`.

### Upgrade

- Action required: None. Additive SQLite column `builder_jobs.preferred_sources_json` with default `'[]'`; flat-field form POSTs and single-object `BuilderDraft.sources` remain backward-compatible.
- Rollback: Compatible with `0.23.0` (verified with `make rollback-check`).

## [0.23.0] - 2026-11-29

### Changed

- `compose_email_html` now renders the 3-band footer via Jinja2 and injects scoped dark-mode CSS for `.briefs-caveat` and `.briefs-footer` into external/passthrough HTML lacking those rules.
- Cached Jinja2 `Environment` instances in `engine/render.py` instead of instantiating per render.

### Added

- Canonical v2 Jinja2 email design system (`_base.html.j2`, `_macros.html.j2`, `_footer.html.j2`, `tokens.py`) shared across all native briefs (`email_topic`, `email_gauge`, `email_people`) with 680px MSO ghost tables, hidden inbox preheaders, and unified light/dark styling.
- Optional `body_html` + `header` (Fragment-in-Shell) mode on `POST /internal/external/{slug}/publish` and `PUT /internal/external/{slug}/sample`, wrapping sanitized external fragments in the canonical Briefs shell while preserving `rendered_html` passthrough.
- Forward-compatible `summary_html` shell-wrapping for `podcast-episodes` passthrough runs, and plain-text multipart body support in `SMTPSink`.

### Upgrade

- Action required: None. Additive API fields (`body_html`, `header`); existing `rendered_html` callers are unchanged.
- Rollback: Compatible with `0.22.0`; no SQLite schema changes.

## [0.22.0] - 2026-11-29

### Added

- Local-timezone generation timestamp (`29 Nov 07:00 HKT`, using each recipient's Pocket ID timezone) in Band 3 of the canonical email footer, with optional `footer.generated_at` override.
- Optional `footer.components` list (`ProducerIdentity[]`) to surface upstream engine/report pins (e.g. `portfolio-overview`, `news-digest`) alongside the composing producer in both email Band 3 and the History provenance drawer, plus `Delivered by signal-briefs` in History.
- Structured footer metadata (`scope_summary`, `generated_at`, optional `producer`) on `podcast-episodes` passthrough runs.

### Upgrade

- Action required: None.
- Rollback: Compatible with `0.21.0`; no SQLite schema changes.

## [0.21.0] - 2026-11-29

### Changed

- Native brief email templates (`email_topic`, `email_gauge`, `email_people`) now use the `<!-- BRIEFS_FOOTER -->` slot and omit `Failed queries: none.` noise on healthy runs.

### Added

- Canonical 3-band email footer composition at delivery time (`engine/footer.py`): conditional coverage caveat, action links (`View in Briefs`, `Brief settings`, optional domain links), and compact producer version + 8-char source revision + run ID.
- Optional structured `producer` and `footer` metadata on `POST /internal/external/{slug}/publish`, persisted immutably in `runs.producer_json` and `runs.footer_json` across delivery retries.
- Native History (`/?view=history`) and `/connections/runs/{run_id}` provenance/diagnostics chrome outside the sandboxed iframe, with expandable full 40-char source revision, diagnostics, and external links.
- External article/source links inside the History iframe now open in new tabs (`sandbox="allow-popups allow-popups-to-escape-sandbox"` + `<base target="_blank">`) while keeping `HUB_CSP` strict.

### Upgrade

- Action required: None. Additive nullable `producer_json` and `footer_json` columns are added automatically on startup.
- Rollback: Compatible with `0.20.0`; older builds ignore the two nullable `runs` columns.

## [0.20.0] - 2026-11-29

### Added

- Durable attachment archiving across all report types: `publish_external_run()` now persists `run_attachments` even when `deliver=False` or gated/suppressed, and `BriefWorker` persists `Podcast Episodes` transcript attachments to `run_attachments` so every emailed or archived document is downloadable from History.
- Configurable `attachment_retention_days` (default `90`, up from `14`) and `preview_retention_days` (default `30`, with periodic `prune_old_previews()` cleanup in the worker).
- Date-window filtering across History UI (`7d` · `30d` · `90d` · `All` via `?days=`) and MCP (`since`, `until`, `offset`, and `issues_only` on `briefs_recent_reports`; `since`/`until` on `briefs_search_reports`), plus enriched `delivery_state`, `lead_headline`, `tickers`, `attachment_count`, and `briefs_read_report` `attachments` metadata with zero new MCP tools.
- Read-first `Briefs` dashboard cards: latest run headline and `Read latest →` deep-link straight into the History split-reader (`/?view=history&run=<id>`), with per-brief subscription/cadence/pause controls folded into a collapsible `Delivery options` drawer.

### Upgrade

- Action required: None.
- Rollback: Compatible with `0.19.0`; no SQLite schema changes.

## [0.19.0] - 2026-11-29

### Added

- Run-centric Master-Detail Intelligence Reader on `/?view=history`: lists all visible runs (LEFT JOIN `deliveries` and `subscriptions`) grouped by local calendar day in the viewer's Pocket ID timezone, with a side-by-side split reader on desktop/iPad (`>=960px`, progressive JS with `j`/`k` navigation and graceful full-page fallback on mobile/no-JS).
- Compact Signal Gauge Ribbon displaying current state/direction (mapped by index against `editorial.gauge_labels`), `gauge.one_line` verdict, and a clickable spark-strip that loads historical readings directly into the reader pane.
- Server-driven search (`q`), brief filter (`brief`), scope tabs (`Digests`, `Previews`, and `Issues` when failures exist), clickable `$TICKER` cross-filter pills, same-day collapsing for `immediate`-mode briefs, and pagination.
- Authenticated attachment download route (`GET /connections/runs/{run_id}/attachments/{attachment_id}` with strict tenant/group enforcement and `nosniff`/`attachment` headers), plus local timestamps, delivery receipts, and Prev/Next navigation on `/connections/runs/{run_id}`.

### Fixed

- `_clean_subject()` now truncates at word/comma boundaries with `…` instead of slicing mid-word at 96 characters.

### Upgrade

- Action required: None.
- Rollback: Compatible with `0.18.0`; no SQLite schema changes.

## [0.18.0] - 2026-11-29

### Changed

- Make Pocket ID's OIDC `zoneinfo` claim authoritative for `people.timezone` on every login (preserving existing timezone or `UTC` when absent or invalid), removing the local default-timezone selector and browser-timezone mismatch hint.
- Remove the Settings tab and redirect `/?view=settings` to `/?view=briefs`; fold daily source-call quota and a collapsible global vacation pause control (with active warning badge and one-click clear) into the Briefs overview card.
- Restrict `POST /connections/settings` and `briefs_settings` MCP to `global_pause_until` updates (ignoring posted `timezone`/`email` and removing the `timezone_name` write parameter while keeping read-only `timezone` in MCP output).

### Upgrade

- Action required: None. Users who want a non-default timezone set the `zoneinfo` custom claim on their Pocket ID user; existing stored timezones are preserved until a valid `zoneinfo` claim arrives.
- Rollback: Compatible with `0.17.1`; no SQLite schema or configuration changes.

## [0.17.1] - 2026-11-28

### Fixed

- Reconcile `possibly_sent` deliveries via the narrow bot-only `mail_sent_delivery_keys` MCP tool (falling back to `mail_search`/`mail_get` only on unknown-tool error) and log structured warnings on RPC/tool errors.
- Preserve `possibly_sent` across all four `BriefWorker` send paths whenever `mail_sink.send()` raises an unclassified exception or `finalize_delivery(state="sent")` fails, preventing false downgrades to replayable `failed` rows; widen `SMTPSink` send guard to `(OSError, smtplib.SMTPException)`.
- Enforce strict `YYYY-MM-DD` ISO date validation on `pause_until` and `global_pause_until` at the `Store` boundary and parse dates defensively in `subscriber_should_receive()`.

### Upgrade

- Action required: None.
- Rollback: Compatible with `0.17.0`; no SQLite schema changes.

## [0.17.0] - 2026-11-28

### Added

- Centralized subscriber gating (`subscriber_should_receive`) exposed on `GET /internal/external/{slug}/subscribers` (`eligible`, `reason`, `schedule_hour`) and enforced authoritatively on `POST /internal/external/{slug}/publish` (recording `suppressed` deliveries when gated).
- Filesystem-backed external run attachments (`/data/attachments/<run_id>/` + additive `run_attachments` table, pruned after 14 days for terminal deliveries) and `GET /internal/external/{slug}/deliveries/{delivery_key}` status readback.
- Concurrent `BriefWorker` loops (`_delivery_loop` for external deliveries, `not_submitted` backoff retries, immediate polls, and batched SentItems reconciliation; `_scheduler_loop` for slot synthesis, manual runs, previews, and AI Builder jobs).
- Static per-source field table (`SOURCE_KIND_META`) driving progressive Web UI field visibility, AI Brief Builder support for `newsclip` and `podcast`, History tab `Retry` action for failed deliveries, and MCP parity (`briefs_list` schedule/cadence metadata, multi-slot minutes/lookback/gauge CRUD, `briefs_read_report` sample fallback, `briefs_trigger`, `briefs_resend`).

### Fixed

- `NewsclipAdapter` wire contract: sends resolved `person_id` for `X-Fleet-Person`, `filters.published_after`, and parses `result.results[].{headline,provider,published}`.
- `MCPMailSink` strict 3-state classification (`sent` / `MailNotSent` / `SendOutcomeUnknown`) and fail-closed attachment validation (never silently drops oversized attachments).
- Startup `reap_stale_running()` frees uncommitted scheduled `slot_key` rows (zero delivery rows) so restarts inside `grace_minutes` re-claim without losing a brief.

### Upgrade

- Action required: None; `run_attachments` and additive `deliveries.{retryable,retry_count,next_retry_at}` columns are created idempotently on startup.
- Rollback: Compatible with `0.16.0` (`make rollback-check` verified; additive table and defaulted columns only, no `CHECK` constraint changes).

## [0.16.0] - 2026-11-28

### Added

- Producer-pushed synthetic sample previews for external curated briefs: additive `brief_samples` SQLite table, scoped `PUT /internal/external/{slug}/sample` publisher endpoint, OIDC + `required_group`-gated `/connections/briefs/{brief_id}/sample` (+ `/content` with `_BRIEF_CONTENT_CSP` and sandboxed iframe), and instant `Preview` card fallback when a user has no real runs yet (automatically switching to the latest real run once delivered).

### Upgrade

- Action required: None; `brief_samples` is created idempotently on startup.
- Rollback: Compatible with `0.15.0` (`make rollback-check` verified; additive table only, `runs` and MCP search untouched).

## [0.15.0] - 2026-11-28

### Added

- Declarative card-control metadata on `ScheduleConfig` (`schedule_label`, `cadence_labels`, `show_weekdays_only`, `show_skip_quiet`), stored in `schedule_json` with zero SQLite migration, allowing curated and external briefs to render truthful schedule labels, custom Cadence radio options, and hide inapplicable checkboxes.
- External briefs now display their latest run subject line on the Briefs card (`Last: {subject}`).
- Optional `?include_disabled=1` query parameter on `GET /internal/external/{slug}/subscribers` (and `"enabled": bool` on subscriber rows) so opt-out-aware external publishers can distinguish explicitly disabled subscriptions from unconfigured users while preserving default `enabled = 1` filtering.

### Upgrade

- Action required: None.
- Rollback: Compatible with `0.14.0` (`make rollback-check` verified; no SQLite schema changes).

## [0.14.0] - 2026-11-28

### Added

- Request-scoped `required_group` access control on curated briefs (`BriefDefinition.required_group` + additive `briefs.required_group` SQLite migration) enforced fail-closed across Web UI (live OIDC `groups`) and MCP (configurable `X-Fleet-Groups` header, zero DB group cache).
- Disabling pre-existing active subscriptions in `sync_curated_briefs` whenever a curated brief adds or changes `required_group`.

### Upgrade

- Action required: None; `briefs.required_group` is added idempotently under `BEGIN IMMEDIATE` on startup.
- Rollback: Compatible with `0.13.0` (`make rollback-check` verified). Remove any `required_group`-gated brief from `curated.toml` and SQLite before downgrading to `0.13.0`.

## [0.13.0] - 2026-11-28

### Added

- Seed `people.timezone` from Pocket ID's OIDC `zoneinfo` claim on first login or while still on default `UTC`, without overwriting explicit Settings or `briefs_settings` MCP overrides and safely ignoring invalid values.
- Show a progressive-enhancement hint in Settings with a one-click switch when the browser's local timezone differs from the saved delivery timezone.

### Upgrade

- Action required: none.
- Rollback: compatible with `0.12.0`; no schema change.

## [0.12.0] - 2026-11-28

### Added

- Capture the OIDC `person_id` claim on sign-in, persist it via an idempotent `people.person_id` SQLite migration without clobbering existing values, and expose `person_id` on `GET /internal/external/{slug}/subscribers` for external per-person publishers.

### Upgrade

- Action required: None; `people.person_id` is added idempotently on startup and populates automatically on each user's next OIDC sign-in.
- Rollback: Compatible with `0.11.1`; `people.person_id` is an additive column.

## [0.11.1] - 2026-11-28

### Changed

- Make the Briefs card `Preview` action instant-first: opens the latest rendered run visible to the signed-in user (including their own previews and skipping failed/empty runs), falling back to live dry-run generation only when no rendered run exists yet.
- Add a `Run fresh preview` button (with live progress output) and `← Back to Briefs` navigation inside the run viewer for non-external briefs.

### Upgrade

- Action required: None.
- Rollback: Compatible with `0.11.0`.

## [0.11.0] - 2026-11-28

### Added

- Per-person external passthrough briefs (`SourceSpec.kind = "external"`), additive `runs.recipient_sub` fail-closed isolation across Web UI, `/connections/runs/*`, `gauge_history`, and all `briefs_*` MCP tools.
- Per-publisher slug-scoped bearer auth (`[publishers.<name>]`), `GET /internal/external/{slug}/subscribers`, idempotent `POST /internal/external/{slug}/publish` (2 MiB streaming cap, active-person & Pocket ID email authority), and atomic `pending -> possibly_sent` delivery drain in `BriefWorker`.

### Upgrade

- Action required: None for existing briefs; `runs.recipient_sub` is added idempotently under `BEGIN IMMEDIATE` on startup.
- Rollback: Compatible with `0.10.1` for all non-external briefs (`make rollback-check` verifies additive `runs.recipient_sub` compatibility). If any `external` brief was synced, remove it from `curated.toml` and delete its `briefs` row from SQLite (with `PRAGMA foreign_keys = ON;` so `runs`/`deliveries` cascade) before downgrading to `0.10.1`.

## [0.10.1] - 2026-11-28

### Fixed

- Preserve allowlisted local return paths (`/connections/runs/<id>` and `/?view=...`) across OIDC sign-in redirects via a short-lived `HttpOnly` return cookie so clicking a preview or history run after session expiry returns directly to that run.
- Set `X-Frame-Options: SAMEORIGIN` on `/connections/runs/<id>/content` so OIDC response middleware does not inject `X-Frame-Options: DENY` onto the same-origin brief iframe.
- Handle HTTP `401` and non-OK responses during live preview and AI builder polling in `app.js` instead of spinning until timeout.

### Upgrade

- Action required: None.
- Rollback: Compatible with `0.10.0`.

## [0.10.0] - 2026-11-27

### Added

- Per-episode immediate passthrough delivery (`ScheduleConfig.mode = "immediate"`) for single-source `podcast` briefs: polls `podcast-digest-mcp` every 5 minutes (configurable), seeds a first-run watermark to prevent backfill floods, claims each episode atomically via `item:<key>`, and delivers the classic `[Podcast]` HTML summary and cleaned `.md` transcript attachment (capped at 2.5 MB decoded) with zero extra LLM calls.
- Attachment forwarding in `DeliverySink` (`MCPMailSink`, `SMTPSink`, `NoopSink`) and automatic attachment re-fetch on `signal-briefs resend`.
- Web UI and MCP support for immediate podcast briefs (hides AM/PM cadence radios on cards; allows personal show-filtered per-episode podcast briefs; instant verbatim Live Preview).

### Upgrade

- Action required: none. Compatible minor upgrade from `0.9.1`; delivery mode lives in `schedule_json` with backward-compatible defaults.
- Rollback: compatible with `0.9.1` with no SQLite schema changes.

## [0.9.1] - 2026-11-27

### Fixed

- Raise uvicorn HTTP keep-alive timeout to 65 seconds so reverse proxies can reuse idle upstream connections across 60-second windows.

### Upgrade

- Action required: None.
- Rollback: Compatible with `0.9.0`.

## [0.9.0] - 2026-11-27

### Changed
- Serve the Signal Briefs web home at canonical root `/` using `signin-window 0.15.0`, and permanently redirect legacy `GET /connections` and `GET /connections/` (`308`, `Cache-Control: no-store`, preserving query parameters) to `/` while keeping OIDC, preview/run, and POST action routes under `/connections/*`.

### Upgrade
- Action required: None.
- Rollback: Compatible with `0.8.1` with no schema changes.

## [0.8.1] - 2026-11-27

### Fixed
- `filter_sources()` now rebuilds `SourceResult.summary` exclusively from kept `SourceItem.content` entries (populated by `PodcastAdapter` and `NewsclipAdapter`), preventing already-seen episodes/articles from leaking into the synthesis prompt and being dropped by `verify_citations()`.

### Upgrade
- Action required: None
- Rollback: Compatible with `0.8.0` with no schema changes.

## [0.8.0] - 2026-11-27

### Added
- Dedicated `/connections/runs/{run_id}/content` endpoint with email-safe CSP (`default-src 'none'; style-src 'unsafe-inline'; img-src https: data:; frame-ancestors 'self'`) so rendered brief iframes display full typography and dark-mode styles without relaxing `HUB_CSP`.
- Institutional-grade `TopicBrief` depth and email/Markdown templates: `executive_summary` ("The Big Picture"), `bull_case` / `bear_case` theme framing, citation display `label`, and citation-verified `episode_guides` (`LISTEN` / `SKIM` / `SKIP` verdicts, speakers, and conclusion-first takeaways) for podcast briefs.

### Fixed
- Rendered brief preview page (`/connections/runs/{run_id}`) no longer uses `srcdoc` under `HUB_CSP` (`style-src 'self'`), fixing invisible white-on-white unstyled text in dark mode; `.brief-frame` now uses `var(--surface)`.
- Live preview now falls back to synthesizing recent-window items (`PREVIEW (recent)`) when all fetched items were already seen by prior scheduled runs, instead of short-circuiting to an empty quiet window (still without mutating `seen_items` or sending mail).
- `PodcastAdapter` increases `max_summary_chars` from 2500 to 5000 so full episode summaries (including predictions and listen-worthiness) are not truncated before synthesis.

### Upgrade
- Action required: None. Compatible minor upgrade from `0.7.1`; all new `TopicBrief` fields have defaults so stored runs load unchanged.
- Rollback: Compatible with `0.7.1` with no SQLite schema changes.

## [0.7.1] - 2026-11-27

### Fixed
- Normalize `MCPMailSink` wire `delivery_key` deterministically to `[A-Za-z0-9_-]{1,128}` so colon-delimited `run_id:person_sub` keys are accepted by `ben365-mcp`.

### Upgrade
- Action required: None
- Rollback: Compatible with `0.7.0` with no schema changes.

## [0.7.0] - 2026-11-27

### Added
- `briefs_settings` MCP tool for full Web UI parity: read and update default timezone, global vacation pause (`global_pause_until`), daily source-call quota usage, Pocket ID email status, and optional per-person email delivery history (`include_deliveries=True`).

### Upgrade
- Action required: None
- Rollback: Compatible with `0.6.2` with no schema changes.

## [0.6.2] - 2026-11-27

### Fixed
- Request the `email` OIDC scope (`openid profile email groups`) on Pocket ID login so `id_token` populates the user's delivery email automatically without manual entry.
- Display the Pocket ID delivery email read-only in Settings, with a one-click refresh link if a pre-`0.6.2` session has not loaded it yet.

### Upgrade
- Action required: None
- Rollback: Compatible with `0.6.1` with no schema changes.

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
