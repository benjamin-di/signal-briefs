# Signal Briefs

Multi-user scheduled intelligence briefs with pluggable sources (X/Twitter handles & topic searches first, extensible to web/RSS), structured tool-free synthesis, an AI-assisted brief builder with live dry-run preview, and an OIDC-authenticated web UI.

## What it does

- **Harmonised brief model**: One engine drives handle-tracking digests (*People & Themes*), evidence-anchored trackers (*Signal Gauge* with 3-state dial + counter-evidence), and general *Topic Digests*.
- **Pluggable source layer**: `SourceAdapter` protocol separates retrieval from synthesis and deduplication (`x_handles`, `x_topics`, with room for `xai_web`, RSS, or custom adapters).
- **Multi-user Connections UI**: Sign in via OIDC (`signin-window[oidc]`), subscribe to operator-curated briefs on canonical UTC slots (rendered in your local timezone), or create personal briefs with an AI Brief Builder, live dry-run preview, handle health badges, delivery history, and 30-day gauge trends.
- **Role-separated processes**: `serve` runs the web UI without search/model/mail credentials; `worker` executes scheduled slots, preview/builder jobs, durable send-intent mail fan-out, and optional Markdown archive exports.

## Quick start

```bash
uv sync --locked
signal-briefs init --config examples/signal-briefs.example.toml
signal-briefs serve --config examples/signal-briefs.example.toml --host 127.0.0.1 --port 8080
signal-briefs worker --config examples/signal-briefs.example.toml
```

See [Architecture](docs/ARCHITECTURE.md) for boundaries, security guarantees, and deployment layout.
