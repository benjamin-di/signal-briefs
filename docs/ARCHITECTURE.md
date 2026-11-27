# Architecture

One SQLite database (WAL mode, explicit transactions) owns shared curated briefs, person-scoped personal briefs, subscriptions, run history, deduplication state (`seen_items`), source health, delivery receipts, and queued preview/builder jobs.

## Process & capability boundaries

- **`store/`**: Sole importer of `sqlite3`. Owns schema, migrations, transactions, and per-person authorization checks.
- **`sources/`**: Pluggable `SourceAdapter` implementations (`x_handles`, `x_topics`, future `xai_web`/`rss`). Normalizes upstream results into `SourceResult` and `SourceItem` with source-agnostic `item_key`s.
- **`engine/`**: Pure synthesis prompt compilation, strict Pydantic schemas (`PeopleBrief`, `GaugeBrief`, `TopicBrief`), deterministic citation URL verification, and Outlook-safe Jinja2 HTML/Markdown rendering. No database or direct HTTP imports.
- **`llm/`**: Tool-free OpenAI-compatible Responses HTTP client (`tools=[]`, `tool_choice="none"`) for brief synthesis and the AI Brief Builder.
- **`delivery/`**: Pluggable `DeliverySink` (`smtp`, `mcp_mail`, `noop`) and optional post-delivery Markdown `ArchiveExporter`.
- **`web/`**: Starlette Connections UI with `signin-window[oidc]`, strict CSP, exact-origin POST checks, and CSRF/revision validation. Holds no search, model, or mail credentials — preview and builder requests enqueue jobs in SQLite for `worker`.
- **`worker/`**: Owns the 1-minute schedule tick, persistent slot claims, shared-brief fan-out, durable `possibly_sent` delivery records, preview/builder job execution, and Healthchecks pings.

An AST boundary check (`scripts/check-boundaries.py`) enforces these module boundaries in CI.

## Shared vs. personal scheduling

- **Curated (shared) briefs** run once per canonical UTC slot (displayed in each subscriber's local timezone) and fan out mail delivery to subscribed users according to their per-subscription `slot_mode`, `weekdays_only`, `pause_until`, and `skip_quiet` preferences.
- **Personal briefs** run on the owner's configured local timezone, fire hours, and day pattern, subject to per-user brief and daily source-call quotas.
