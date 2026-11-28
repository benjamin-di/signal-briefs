"""Starlette Connections UI for Signal Briefs (OIDC, strict CSP, zero worker credentials)."""

from __future__ import annotations

import hmac
import html
import json
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from importlib import resources
from typing import Any, Callable
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from signin_window.connections import Suite, SuiteDirectory, badge
from signin_window.oidc import BrowserAuth, OIDCConfig
from starlette.applications import Starlette
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from ..build_identity import BUILD
from ..config import Settings
from ..mcp_server import create_mcp, groups_context, person_context
from ..models import (
    SOURCE_KIND_META,
    Archetype,
    BriefDefinition,
    DayPattern,
    EditorialConfig,
    MailAttachment,
    ScheduleConfig,
    ScheduleSlot,
    SlotMode,
    SourceSpec,
    TopicQuerySpec,
    Visibility,
)
from ..store import PermissionDeniedError, QuotaExceededError, Store, StoreError
from .ui import HUB_CSP, format_slot_local, hub_page, render_hour_select, render_timezone_select

_STATIC_ASSETS = {
    "app.css": "text/css; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
}

_BRIEF_CONTENT_CSP = (
    "default-src 'none'; "
    "style-src 'unsafe-inline'; "
    "img-src https: data:; "
    "frame-ancestors 'self'; "
    "base-uri 'none'; "
    "form-action 'none'"
)

_SAFE_RETURN_PATH_RE = re.compile(
    r"^(/connections/runs/[A-Za-z0-9_-]{1,64}|/connections/briefs/[A-Za-z0-9_-]{1,64}/sample|/\?view=(briefs|new|history|settings))$"
)


def _safe_return_path(raw: str | None) -> str | None:
    if not raw or not _SAFE_RETURN_PATH_RE.fullmatch(raw):
        return None
    return raw


IdentityProvider = Callable[[Request], dict[str, Any] | None]


def _hub_html(content: str, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(
        content,
        status_code=status_code,
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": HUB_CSP,
        },
    )


def _wants_json(request: Request) -> bool:
    return "application/json" in request.headers.get("accept", "").lower()


def _origin_ok(request: Request, public_url: str) -> bool:
    expected = urlparse(public_url)
    expected_origin = f"{expected.scheme}://{expected.netloc}"
    return request.headers.getlist("origin") == [expected_origin]


def _slugify(title: str, owner_sub: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", title.strip().lower()).strip("-")[:36] or "brief"
    suffix = re.sub(r"[^a-z0-9]+", "", owner_sub.lower())[:6] or "u"
    return f"{base}-{suffix}-{uuid.uuid4().hex[:6]}"


_LOGGER = logging.getLogger(__name__)
_SUITE_ENV = "SIGNIN_WINDOW_SUITE"


def _suite_from_env() -> SuiteDirectory | None:
    text = os.environ.get(_SUITE_ENV, "").strip()
    if not text:
        return None
    try:
        return SuiteDirectory.from_json(text)
    except ValueError as exc:
        _LOGGER.warning("Ignoring %s: %s", _SUITE_ENV, exc)
        return None


def _health_pill(health: dict[str, Any] | None) -> str:
    if not health:
        return badge("new", "neutral")
    errs = int(health.get("consecutive_errors") or 0)
    quiet = int(health.get("consecutive_quiet") or 0)
    if errs >= 2:
        return badge(f"not found ({errs}x)", "bad")
    if errs == 1:
        return badge("error (1x)", "warn")
    if quiet >= 6:
        return badge(f"quiet ({quiet}x)", "warn")
    return badge("active", "ok")


def create_app(
    settings: Settings,
    store: Store,
    *,
    identity_override: IdentityProvider | None = None,
) -> Starlette:
    """Build the Connections Starlette application.

    In production, configures `signin-window[oidc]` `BrowserAuth`.
    In offline tests, `identity_override` supplies synthetic verified identities.
    """
    auth: BrowserAuth | None = None
    if identity_override is None and settings.oidc.issuer and settings.oidc.client_id:
        settings.session_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(settings.session_dir, 0o700)
        auth = BrowserAuth(
            OIDCConfig(
                issuer=settings.oidc.issuer,
                client_id=settings.oidc.client_id,
                client_secret=settings.oidc.client_secret,
                public_url=settings.serve.public_url,
                state_dir=settings.session_dir,
                cookie_name=settings.oidc.cookie_name,
                required_group=settings.oidc.required_group,
                claim_names=("email", "person_id", "zoneinfo"),
            ),
            home="/",
        )
        # Ensure OIDC requests the `email` scope so Pocket ID includes `email` in id_token claims.
        auth.client.client_kwargs["scope"] = "openid profile email groups"

    fallback_suite_dir = _suite_from_env() if identity_override is not None else None

    def _current_suite(request: Request, ident: dict[str, Any], account_label: str) -> Suite | None:
        if auth is not None:
            return auth.suite(request)
        if fallback_suite_dir is None:
            return None
        raw_groups = ident.get("groups")
        groups = (
            [g for g in raw_groups if isinstance(g, str)]
            if isinstance(raw_groups, (list, tuple, set, frozenset))
            else []
        )
        return fallback_suite_dir.suite(
            groups=groups,
            current=settings.serve.public_url,
            account=account_label,
        )

    def _extract_person_id(ident: dict[str, Any]) -> str:
        raw = ident.get("person_id")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        claims = ident.get("claims")
        if isinstance(claims, dict):
            claim_val = claims.get("person_id")
            if isinstance(claim_val, str) and claim_val.strip():
                return claim_val.strip()
        return ""

    def _extract_zoneinfo(ident: dict[str, Any]) -> str:
        raw = ident.get("zoneinfo")
        if not (isinstance(raw, str) and raw.strip()):
            claims = ident.get("claims")
            raw = claims.get("zoneinfo") if isinstance(claims, dict) else None
        if not isinstance(raw, str) or not raw.strip():
            return ""
        candidate = raw.strip()
        try:
            ZoneInfo(candidate)
        except (ValueError, ZoneInfoNotFoundError):
            return ""
        return candidate

    def _extract_groups(ident: dict[str, Any]) -> frozenset[str]:
        raw = ident.get("groups")
        if raw is None:
            claims = ident.get("claims")
            if isinstance(claims, dict):
                raw = claims.get("groups")
        if isinstance(raw, (list, tuple, set, frozenset)):
            return frozenset(g.strip() for g in raw if isinstance(g, str) and g.strip())
        return frozenset()

    def _current_identity(request: Request) -> dict[str, Any] | None:
        if identity_override is not None:
            ident = identity_override(request)
        elif auth is not None:
            ident = auth.identity(request)
        else:
            ident = None
        if ident is not None:
            claims = ident.get("claims") or {}
            store.upsert_person(
                str(ident["sub"]),
                email=str(ident.get("email") or claims.get("email") or ""),
                display_name=str(ident.get("label") or ident.get("name") or ""),
                person_id=_extract_person_id(ident),
                default_timezone=_extract_zoneinfo(ident),
                active=True,
            )
        return ident

    next_cookie_secure = urlparse(settings.serve.public_url).scheme == "https"
    raw_next_name = f"{settings.oidc.cookie_name}-next"
    next_cookie_name = (
        raw_next_name if next_cookie_secure else raw_next_name.removeprefix("__Host-")
    )

    def _clear_next_cookie(response: Response) -> Response:
        response.delete_cookie(
            next_cookie_name,
            path="/",
            httponly=True,
            samesite="lax",
            secure=next_cookie_secure,
        )
        return response

    def _require_auth(request: Request) -> tuple[dict[str, Any], dict[str, Any]] | Response:
        ident = _current_identity(request)
        if ident is None:
            if _wants_json(request):
                return JSONResponse({"error": "authentication required"}, status_code=401)
            if auth is not None:
                resp = RedirectResponse("/connections/login", status_code=303)
                if request.method == "GET":
                    candidate = request.url.path + (
                        f"?{request.url.query}" if request.url.query else ""
                    )
                    if target := _safe_return_path(candidate):
                        resp.set_cookie(
                            next_cookie_name,
                            target,
                            max_age=300,
                            path="/",
                            httponly=True,
                            samesite="lax",
                            secure=next_cookie_secure,
                        )
                return resp
            return _hub_html(
                hub_page(
                    "Sign in required",
                    '<article class="panel"><div class="callout info">'
                    "<p>Sign in to manage your scheduled briefs. Configure OIDC in "
                    "<code>signal-briefs.toml</code> to enable sign-in.</p>"
                    "</div></article>",
                    show_nav=False,
                ),
                status_code=401,
            )
        sub = str(ident["sub"])
        person = store.get_person(sub)
        if person is None:
            person = store.upsert_person(
                sub,
                email=str(ident.get("email") or (ident.get("claims") or {}).get("email") or ""),
                display_name=str(ident.get("label") or ident.get("name") or ""),
                person_id=_extract_person_id(ident),
                default_timezone=_extract_zoneinfo(ident),
            )
        return ident, person

    def _check_post(request: Request) -> Response | None:
        if auth is not None:
            if not auth.origin_ok(request):
                return JSONResponse({"error": "invalid origin"}, status_code=403)
        elif not _origin_ok(request, settings.serve.public_url):
            return JSONResponse({"error": "invalid origin"}, status_code=403)
        return None

    # ---------- View renderers --------------------------------------------

    def _render_briefs_view(person: dict[str, Any], viewer_groups: frozenset[str]) -> str:
        sub = str(person["subject"])
        tz = str(person["timezone"] or "UTC")
        raw_email = str(person["email"] or "").strip()
        entries = store.list_briefs_for_person(sub, viewer_groups=viewer_groups)

        active_count = sum(
            1
            for item in entries
            if item["subscribed"] and item["sub_enabled"] and not item["pause_until"]
        )
        paused_count = sum(
            1
            for item in entries
            if item["subscribed"] and item["sub_enabled"] and item["pause_until"]
        )
        hero_badge = (
            badge(f"{active_count} active", "ok")
            if active_count
            else badge(f"{paused_count} paused", "warn")
            if paused_count
            else badge("No active briefs", "neutral")
        )
        if raw_email:
            hero_copy = f"<p>Delivering scheduled briefs to <b>{html.escape(raw_email)}</b> ({html.escape(tz)}).</p>"
        else:
            hero_copy = (
                '<div class="callout warn"><p><b>Email not loaded from Pocket ID yet.</b> '
                '<a href="/connections/login">Sign in again</a> to refresh your email from Pocket ID.</p></div>'
            )
        hero = (
            '<article class="panel hero">'
            f'<div class="card-head"><h2>Delivery overview</h2>{hero_badge}</div>'
            f"{hero_copy}"
            '<div class="actions">'
            '<a class="button" href="/?view=new">+ New brief</a>'
            '<a class="button secondary" href="/?view=settings">Delivery settings</a>'
            "</div></article>"
        )

        curated_cards: list[str] = []
        personal_cards: list[str] = []
        sample_brief_ids = store.brief_ids_with_samples()

        for item in entries:
            b: BriefDefinition = item["brief"]
            latest = store.latest_run_for_brief(b.id, viewer_sub=sub, viewer_groups=viewer_groups)
            latest_rendered = store.latest_rendered_run_for_brief(
                b.id, viewer_sub=sub, viewer_groups=viewer_groups
            )
            if not item["subscribed"] or not item["sub_enabled"]:
                pill = badge("Off", "neutral")
            elif item["pause_until"]:
                pill = badge(f"Paused until {item['pause_until']}", "warn")
            else:
                pill = badge("Active", "ok")

            is_external = b.is_external()
            is_immediate = b.schedule.mode == "immediate"
            slots_str = (
                ""
                if is_immediate
                else ", ".join(
                    f"{s.label} {format_slot_local(s, b.schedule.timezone, tz)}"
                    for s in b.schedule.slots
                )
            )
            if b.schedule.schedule_label:
                schedule_line = f"Schedule: {b.schedule.schedule_label}"
            elif is_external and is_immediate:
                schedule_line = "Schedule: Event-driven alerts"
            elif is_immediate:
                schedule_line = (
                    f"Schedule: As episodes finish (every {b.schedule.poll_interval_minutes} min)"
                )
            else:
                schedule_line = f"Schedule ({tz}): {slots_str}"
            last_meta = "No runs yet"
            if latest:
                if latest.get("gauge_state"):
                    last_meta = (
                        f"Last: {latest['gauge_state'].upper()} ({latest['gauge_direction']}) · "
                        f"{latest['n_new']} new"
                    )
                elif (is_immediate or is_external) and latest.get("subject"):
                    last_meta = f"Last: {latest['subject']}"
                else:
                    last_meta = f"Last: {latest['n_new']} new items ({latest['state']})"

            slot_radios = ""
            opts: list[tuple[str, str]]
            if b.schedule.cadence_labels:
                opts = list(b.schedule.cadence_labels.items())
            elif not is_immediate and len(b.schedule.slots) >= 2:
                opts = [
                    ("all", f"All slots ({slots_str})"),
                    ("slot_a", f"{b.schedule.slots[0].label} only"),
                    ("slot_b", f"{b.schedule.slots[1].label} only"),
                ]
            else:
                opts = []
            if opts:
                slot_radios = (
                    '<fieldset class="radios"><legend>Cadence</legend>'
                    + "".join(
                        f'<label class="check"><input type="radio" name="slot_mode" value="{val}"'
                        + (" checked" if item["slot_mode"] == val else "")
                        + f"> {html.escape(lbl)}</label>"
                        for val, lbl in opts
                    )
                    + "</fieldset>"
                )

            edit_link = (
                f'<a class="button secondary btn-sm" href="/?view=edit&id={html.escape(b.id, quote=True)}">Edit brief</a>'
                if b.visibility == Visibility.PERSONAL
                else ""
            )
            enable_label = (
                f"Subscribe — email to {html.escape(raw_email)}"
                if raw_email
                else "Subscribe — enable this brief"
            )
            weekdays_control = (
                '<label class="check"><input type="checkbox" name="weekdays_only"'
                + (" checked" if item["weekdays_only"] else "")
                + "> Weekdays only (Mon–Fri)</label>"
                if b.schedule.show_weekdays_only
                else ""
            )
            skip_quiet_control = (
                '<input type="hidden" name="skip_quiet" value="on">'
                if is_immediate or not b.schedule.show_skip_quiet
                else (
                    '<label class="check"><input type="checkbox" name="skip_quiet"'
                    + (" checked" if item["skip_quiet"] else "")
                    + "> Only email when there are new items "
                    + '<span class="muted small">(skip empty emails on quiet windows)</span></label>'
                )
            )
            mode_tag = (
                '<span class="meta-tag">alerts</span>'
                if is_external and is_immediate
                else '<span class="meta-tag">per-episode</span>'
                if is_immediate
                else f'<span class="meta-tag">{html.escape(b.archetype.value)}</span>'
            )
            preview_action = (
                f'<a class="button secondary btn-sm" href="/connections/runs/{html.escape(str(latest_rendered["run_id"]), quote=True)}">Preview</a>'
                if latest_rendered
                else f'<a class="button secondary btn-sm" href="/connections/briefs/{html.escape(b.id, quote=True)}/sample">Preview</a>'
                if is_external and b.id in sample_brief_ids
                else ""
                if is_external
                else f'<button type="button" class="button secondary btn-sm" data-preview-brief="{html.escape(b.id, quote=True)}">Preview</button>'
            )
            card = (
                '<article class="panel">'
                f'<div class="card-head"><div><h2>{html.escape(b.title)}</h2>'
                '<div class="meta-tags">'
                f"{mode_tag}"
                f'<span class="meta-tag">{html.escape(" + ".join(b.source_kinds()))}</span>'
                f"</div></div>{pill}</div>"
                f'<p class="muted small">{html.escape(b.description or b.editorial.focus)}</p>'
                f'<p class="muted small">{html.escape(schedule_line)} · {html.escape(last_meta)}</p>'
                '<form method="post" action="/connections/subscription" data-async="reload">'
                f'<input type="hidden" name="brief_id" value="{html.escape(b.id, quote=True)}">'
                '<div class="stack">'
                '<label class="check"><input type="checkbox" name="enabled"'
                + (" checked" if item["sub_enabled"] else "")
                + f"> <b>{enable_label}</b></label>"
                + slot_radios
                + weekdays_control
                + skip_quiet_control
                + '<div class="field"><label>Pause until (optional)</label>'
                + f'<input type="date" name="pause_until" value="{html.escape(item["pause_until"], quote=True)}"></div>'
                + '<div class="form-error" role="alert"></div>'
                + '<div class="actions">'
                + '<button type="submit" class="button btn-sm">Save</button>'
                + edit_link
                + preview_action
                + "</div>"
                + '<div class="preview-slot" aria-live="polite" hidden></div>'
                + "</div></form></article>"
            )
            if b.visibility == Visibility.CURATED:
                curated_cards.append(card)
            else:
                personal_cards.append(card)

        curated_section = (
            '<section class="section"><div class="section-head"><h2>Curated Briefs</h2></div>'
            + (
                f'<div class="cards-grid">{"".join(curated_cards)}</div>'
                if curated_cards
                else '<p class="muted small">No curated briefs configured.</p>'
            )
            + "</section>"
        )
        personal_section = (
            '<section class="section">'
            '<div class="section-head"><h2>Your Personal Briefs</h2>'
            '<a class="button secondary btn-sm" href="/?view=new">+ New brief</a></div>'
            + (
                f'<div class="cards-grid">{"".join(personal_cards)}</div>'
                if personal_cards
                else '<p class="muted small">You have no personal briefs yet. Create one with the AI Brief Builder.</p>'
            )
            + "</section>"
        )
        preview_modal = '<div id="preview-output" class="panel" hidden></div>'
        return hero + curated_section + personal_section + preview_modal

    def _render_editor_view(person: dict[str, Any], brief: BriefDefinition | None) -> str:
        is_edit = brief is not None
        tz = brief.schedule.timezone if brief else str(person["timezone"] or "UTC")
        title_val = brief.title if brief else ""
        desc_val = brief.description if brief else ""
        arch_val = brief.archetype.value if brief else Archetype.PEOPLE_THEMES.value
        primary_src = brief.primary_source if brief else None
        extra_sources = brief.sources[1:] if brief and len(brief.sources) > 1 else []
        kind_val = primary_src.kind if primary_src else "x_handles"
        handles_val = "\n".join(primary_src.handles) if primary_src else ""
        tmpl_val = (
            primary_src.query_template if primary_src else "latest substantive posts from @{handle}"
        )
        excl_val = ", ".join(primary_src.excluded_handles) if primary_src else "grok"
        providers_val = ", ".join(primary_src.providers) if primary_src else ""
        shows_val = "\n".join(primary_src.shows) if primary_src else ""
        queries_val = (
            "\n".join(
                f"{q.key} | {'counter' if q.is_counter_evidence else 'main'} | {q.query}"
                for q in primary_src.queries
            )
            if primary_src
            else ""
        )
        ed = brief.editorial if brief else EditorialConfig()
        slot_a_hour = (
            brief.schedule.slots[0].hour if brief and len(brief.schedule.slots) >= 1 else 8
        )
        slot_b_hour = (
            brief.schedule.slots[1].hour if brief and len(brief.schedule.slots) >= 2 else None
        )
        day_pattern = brief.schedule.day_pattern.value if brief else DayPattern.DAILY.value

        health_html = ""
        if brief is not None:
            hmap = store.get_source_health(brief.id)
            keys: list[str] = []
            for src in brief.sources:
                if src.kind == "x_handles":
                    keys.extend(src.handles)
                elif src.kind == "podcast" and not src.queries:
                    keys.append("podcasts")
                else:
                    keys.extend(q.key for q in src.queries)
            if keys:
                chips = "".join(
                    f'<span class="chip">{html.escape(k)} {_health_pill(hmap.get(k))}</span>'
                    for k in keys
                )
                health_html = f'<div class="panel"><h3>Source Health</h3><div class="chips">{chips}</div></div>'

        extra_sources_note = ""
        if extra_sources:
            extra_labels = ", ".join(html.escape(s.kind) for s in extra_sources)
            extra_sources_note = (
                '<div class="callout info">'
                f"<p>This brief also includes {len(extra_sources)} additional source(s) "
                f"(<b>{extra_labels}</b>) configured via MCP/TOML. Saving changes below edits "
                "the primary source and preserves those additional sources intact.</p></div>"
            )

        builder_panel = ""
        if not is_edit:
            builder_panel = (
                '<article class="panel builder-panel">'
                f'<div class="card-head"><h2>AI Brief Builder</h2>{badge("Recommended", "info")}</div>'
                '<p class="muted small">Describe what you want to monitor in 1–2 sentences. '
                "We will draft balanced queries (including counter-evidence for gauges) and fill the form below.</p>"
                '<form id="builder-form" method="post" action="/connections/builder">'
                '<div class="stack">'
                '<div class="field"><label for="builder-goal">What do you want to track?</label>'
                '<textarea id="builder-goal" name="goal" rows="2" placeholder="e.g. Track whether datacenter GPU rental scarcity is easing or tightening"></textarea></div>'
                '<div class="field"><label for="builder-handles">Optional seed handles (comma-separated)</label>'
                '<input id="builder-handles" name="seed_handles" type="text" placeholder="@handle1, @handle2"></div>'
                '<div class="form-error" role="alert"></div>'
                '<div class="actions"><button type="submit" class="button">Draft brief with AI</button>'
                '<span id="builder-status" class="muted small"></span></div>'
                "</div></form></article>"
            )

        action = (
            f"/connections/briefs/{html.escape(brief.id, quote=True)}"
            if brief
            else "/connections/briefs"
        )
        delete_block = (
            '<details class="manage"><summary>Delete brief…</summary>'
            "<p>Deleting this brief removes its schedule and settings permanently.</p>"
            f'<form method="post" action="/connections/briefs/{html.escape(brief.id, quote=True)}/delete" class="inline-form">'
            '<button type="submit" class="button danger">Delete brief</button></form></details>'
            if brief
            else ""
        )

        arch_opts = "".join(
            f'<option value="{v}"' + (" selected" if arch_val == v else "") + f">{lbl}</option>"
            for v, lbl in [
                ("people_themes", "People & Themes (follow accounts)"),
                ("gauge", "Signal Gauge (3-state dial + counter-evidence)"),
                ("topic", "Topic Digest (general developments)"),
            ]
        )
        kind_opts = "".join(
            f'<option value="{v}"'
            + (" selected" if kind_val == v else "")
            + f">{html.escape(str(meta['label']))}</option>"
            for v, meta in SOURCE_KIND_META.items()
            if meta.get("personal_allowed")
        )
        day_opts = "".join(
            f'<option value="{v}"' + (" selected" if day_pattern == v else "") + f">{lbl}</option>"
            for v, lbl in [
                ("daily", "Every day (7 days)"),
                ("weekdays", "Weekdays only (Mon–Fri)"),
                ("market_week", "Market week (Sun PM – Fri PM)"),
            ]
        )
        delivery_mode_val = brief.schedule.mode if brief else "slots"
        attach_transcript_val = brief.schedule.attach_transcript if brief else True
        delivery_mode_opts = "".join(
            f'<option value="{v}"'
            + (" selected" if delivery_mode_val == v else "")
            + f">{lbl}</option>"
            for v, lbl in [
                ("slots", "Scheduled digest (AM/PM slots)"),
                ("immediate", "Per-episode as ready (Podcast Digest only)"),
            ]
        )

        form_html = (
            f'<article class="panel"><form id="brief-editor-form" method="post" action="{action}">'
            '<div class="stack">'
            f'<div class="field"><label for="b-title">Title</label><input id="b-title" name="title" required value="{html.escape(title_val, quote=True)}"></div>'
            f'<div class="field"><label for="b-desc">Short description</label><input id="b-desc" name="description" value="{html.escape(desc_val, quote=True)}"></div>'
            '<div class="row-2">'
            f'<div class="field"><label for="b-arch">Report archetype</label><select id="b-arch" name="archetype">{arch_opts}</select></div>'
            f'<div class="field"><label for="b-kind">Source adapter</label><select id="b-kind" name="source_kind">{kind_opts}</select></div>'
            "</div>"
            '<div class="field" data-source-field="handles"><label for="b-handles">X Handles (one per line or comma-separated, for x_handles)</label>'
            f'<textarea id="b-handles" name="handles" rows="4" placeholder="handle1&#10;handle2">{html.escape(handles_val)}</textarea></div>'
            f'<div class="field" data-source-field="query_template"><label for="b-qtmpl">Per-handle query template</label><input id="b-qtmpl" name="query_template" value="{html.escape(tmpl_val, quote=True)}"></div>'
            '<div class="field" data-source-field="queries"><label for="b-queries">Topic queries (one per line: <code>key | main|counter | query text</code>)</label>'
            f'<textarea id="b-queries" name="queries" rows="5" placeholder="procurement | main | Firsthand GPU rental reports...&#10;easing | counter | Evidence scarcity is easing...">{html.escape(queries_val)}</textarea></div>'
            f'<div class="field" data-source-field="excluded_handles"><label for="b-excl">Excluded handles</label><input id="b-excl" name="excluded_handles" value="{html.escape(excl_val, quote=True)}"></div>'
            '<div class="row-2">'
            f'<div class="field" data-source-field="providers"><label for="b-providers">Newsclip providers (comma-separated, optional)</label><input id="b-providers" name="providers" placeholder="ft, wsj, bloomberg" value="{html.escape(providers_val, quote=True)}"></div>'
            f'<div class="field" data-source-field="shows"><label for="b-shows">Podcast shows (one per line or comma-separated, optional)</label><textarea id="b-shows" name="shows" rows="2" placeholder="All shows if blank">{html.escape(shows_val)}</textarea></div>'
            "</div>"
            + extra_sources_note
            + '<div class="field"><label for="b-focus">Editorial focus</label>'
            f'<textarea id="b-focus" name="focus" rows="2">{html.escape(ed.focus)}</textarea></div>'
            '<div class="row-2">'
            f'<div class="field"><label for="b-signal">Top-signal bar</label><input id="b-signal" name="signal_bar" value="{html.escape(ed.signal_bar, quote=True)}"></div>'
            f'<div class="field"><label for="b-noise">Noise filter</label><input id="b-noise" name="noise_filter" value="{html.escape(ed.noise_filter, quote=True)}"></div>'
            "</div>"
            '<div class="row-3">'
            f'<div class="field"><label for="b-tz">Schedule timezone</label>{render_timezone_select(tz, field_id="b-tz", name="schedule_timezone")}</div>'
            f'<div class="field"><label for="b-h1">Primary fire hour</label>{render_hour_select(slot_a_hour, field_id="b-h1", name="slot_a_hour")}</div>'
            f'<div class="field"><label for="b-h2">Second fire hour (optional)</label>{render_hour_select(slot_b_hour, field_id="b-h2", name="slot_b_hour", allow_empty=True)}</div>'
            "</div>"
            '<div class="row-2">'
            f'<div class="field" data-source-field="delivery_mode"><label for="b-dmode">Delivery mode</label><select id="b-dmode" name="delivery_mode">{delivery_mode_opts}</select></div>'
            f'<div class="field"><label for="b-days">Day pattern</label><select id="b-days" name="day_pattern">{day_opts}</select></div>'
            "</div>"
            '<label class="check" data-source-field="attach_transcript"><input type="checkbox" name="attach_transcript"'
            + (" checked" if attach_transcript_val else "")
            + "> Attach cleaned transcript (for per-episode podcast briefs)</label>"
            '<div class="form-error" role="alert"></div>'
            '<div class="actions">'
            f'<button type="submit" class="button">{"Save changes" if is_edit else "Create brief"}</button>'
            '<a class="button secondary" href="/?view=briefs">Cancel</a>'
            "</div></div></form>" + delete_block + "</article>"
        )
        return builder_panel + health_html + form_html

    def _render_history_view(person: dict[str, Any], viewer_groups: frozenset[str]) -> str:
        sub = str(person["subject"])
        entries = store.list_briefs_for_person(sub, viewer_groups=viewer_groups)

        # Render compact 30-day gauge strips for any Gauge briefs visible to the user.
        gauge_strips: list[str] = []
        for item in entries:
            b: BriefDefinition = item["brief"]
            if b.archetype != Archetype.GAUGE:
                continue
            pts = store.gauge_history(b.id, viewer_sub=sub, viewer_groups=viewer_groups, limit=30)
            if not pts:
                continue
            cells = "".join(
                f'<a class="gauge-cell gauge-{html.escape(str(p["gauge_state"]).lower(), quote=True)}" '
                f'href="/connections/runs/{html.escape(p["run_id"], quote=True)}" '
                f'title="{html.escape(str(p["created_at"])[:10])} · {html.escape(str(p["gauge_state"]).upper())} ({html.escape(str(p["gauge_direction"]))})"></a>'
                for p in pts
            )
            gauge_strips.append(
                f'<article class="panel"><h3>{html.escape(b.title)} — 30-day Gauge</h3>'
                f'<div class="gauge-strip">{cells}</div></article>'
            )

        deliveries = store.recent_deliveries_for_person(sub, limit=30, viewer_groups=viewer_groups)
        if deliveries:
            rows = []
            for d in deliveries:
                state = str(d["state"])
                tone = {
                    "sent": "ok",
                    "possibly_sent": "warn",
                    "failed": "bad",
                }.get(state, "neutral")
                retry_btn = (
                    f'<form class="inline-form" method="post" action="/connections/runs/{html.escape(d["run_id"], quote=True)}/retry" data-async="reload">'
                    '<button type="submit" class="button secondary btn-sm">Retry</button></form>'
                    if state == "failed"
                    else ""
                )
                rows.append(
                    "<li>"
                    '<div class="row-main"><div class="row-head">'
                    f'<a href="/connections/runs/{html.escape(d["run_id"], quote=True)}"><b>{html.escape(d["brief_title"])}</b></a>'
                    f"{badge(state, tone)}{retry_btn}</div>"
                    f'<p class="muted small">{html.escape(d["subject"] or "(no subject)")}</p></div>'
                    f'<span class="muted small">{html.escape(str(d["created_at"])[:16].replace("T", " "))} UTC</span>'
                    "</li>"
                )
            hist_html = f'<article class="panel"><h2>Recent Deliveries</h2><ul class="rows">{"".join(rows)}</ul></article>'
        else:
            hist_html = '<article class="panel"><h2>Recent Deliveries</h2><p class="muted small">No deliveries recorded yet.</p></article>'

        all_runs = store.list_runs_for_person(
            sub, include_previews=True, limit=20, viewer_groups=viewer_groups
        )
        previews = [r for r in all_runs if r.get("trigger") == "preview"]
        if previews:
            prows = []
            for r in previews:
                rstate = str(r["state"])
                rtone = {"completed": "ok", "quiet": "neutral", "failed": "bad"}.get(rstate, "info")
                psubj = str(r["subject"] or f"{r['n_new']} new items")
                prows.append(
                    "<li>"
                    '<div class="row-main"><div class="row-head">'
                    f'<a href="/connections/runs/{html.escape(r["run_id"], quote=True)}"><b>{html.escape(r["brief_title"])}</b></a>'
                    f"{badge(rstate, rtone)}</div>"
                    f'<p class="muted small">{html.escape(psubj)}</p></div>'
                    f'<span class="muted small">{html.escape(str(r["created_at"])[:16].replace("T", " "))} UTC</span>'
                    "</li>"
                )
            previews_html = f'<article class="panel"><h2>Recent Live Previews</h2><ul class="rows">{"".join(prows)}</ul></article>'
        else:
            previews_html = ""

        return "".join(gauge_strips) + hist_html + previews_html

    def _render_settings_view(person: dict[str, Any]) -> str:
        sub = str(person["subject"])
        used_calls = store.daily_source_calls_used(sub)
        budget = settings.quotas.daily_source_call_budget
        current_email = str(person["email"] or "").strip()
        email_dd = (
            html.escape(current_email)
            if current_email
            else 'Not loaded yet — <a href="/connections/login">refresh from Pocket ID</a>'
        )
        saved_tz = str(person["timezone"] or "UTC")
        return (
            '<article class="panel">'
            '<div class="card-head"><h2>Account &amp; Delivery Settings</h2></div>'
            '<dl class="facts">'
            "<dt>Delivery email (from Pocket ID)</dt>"
            f"<dd>{email_dd}</dd>"
            "<dt>Daily source calls</dt>"
            f"<dd>{used_calls} / {budget}</dd>"
            "</dl>"
            '<form method="post" action="/connections/settings" data-async="reload">'
            f'<input type="hidden" name="revision" value="{int(person["revision"])}">'
            '<div class="stack">'
            '<div class="field"><label for="pref-tz">Default timezone</label>'
            + render_timezone_select(saved_tz)
            + f'<p class="tz-hint" id="tz-mismatch-hint" data-saved-tz="{html.escape(saved_tz, quote=True)}" hidden></p>'
            + "</div>"
            '<div class="field"><label for="global-pause">Vacation pause until (all briefs)</label>'
            f'<input id="global-pause" type="date" name="global_pause_until" value="{html.escape(str(person["global_pause_until"] or ""), quote=True)}"></div>'
            '<div class="form-error" role="alert"></div>'
            '<div class="actions"><button type="submit" class="button">Save settings</button></div>'
            "</div></form></article>"
        )

    # ---------- HTTP handlers ---------------------------------------------

    async def legacy_connections_redirect(request: Request) -> Response:
        target = f"/?{request.url.query}" if request.url.query else "/"
        return RedirectResponse(target, status_code=308, headers={"Cache-Control": "no-store"})

    async def connections_home(request: Request) -> Response:
        res = _require_auth(request)
        if isinstance(res, Response):
            return res
        ident, person = res
        viewer_groups = _extract_groups(ident)
        raw_next = request.cookies.get(next_cookie_name)
        if raw_next is not None and not request.url.query:
            if target := _safe_return_path(raw_next):
                return _clear_next_cookie(
                    RedirectResponse(target, status_code=303, headers={"Cache-Control": "no-store"})
                )
        view = request.query_params.get("view", "briefs")
        account_label = str(person.get("display_name") or person.get("email") or ident["sub"])
        current_suite = _current_suite(request, ident, account_label)

        def _finish_home(response: Response) -> Response:
            if raw_next is not None:
                return _clear_next_cookie(response)
            return response

        if view == "new":
            return _finish_home(
                _hub_html(
                    hub_page(
                        "New Brief",
                        _render_editor_view(person, None),
                        intro="Use the AI Brief Builder or configure sources and schedule directly.",
                        active_view="new",
                        account_label=account_label,
                        suite=current_suite,
                    )
                )
            )
        if view == "edit":
            bid = request.query_params.get("id", "")
            try:
                brief = store.get_brief(
                    bid, viewer_sub=str(person["subject"]), viewer_groups=viewer_groups
                )
            except PermissionDeniedError:
                return _finish_home(
                    _hub_html(
                        hub_page(
                            "Forbidden",
                            '<article class="panel"><div class="callout bad">'
                            "<p>Access denied.</p></div></article>",
                            show_nav=False,
                        ),
                        status_code=403,
                    )
                )
            if brief is None or brief.visibility != Visibility.PERSONAL:
                return _finish_home(
                    _hub_html(
                        hub_page(
                            "Not found",
                            '<article class="panel"><div class="callout warn">'
                            "<p>Brief not found.</p></div>"
                            '<div class="actions"><a class="button secondary" href="/?view=briefs">Back to briefs</a></div>'
                            "</article>",
                            show_nav=False,
                        ),
                        status_code=404,
                    )
                )
            return _finish_home(
                _hub_html(
                    hub_page(
                        f"Edit {brief.title}",
                        _render_editor_view(person, brief),
                        active_view="briefs",
                        account_label=account_label,
                        suite=current_suite,
                    )
                )
            )
        if view == "history":
            return _finish_home(
                _hub_html(
                    hub_page(
                        "History & Gauges",
                        _render_history_view(person, viewer_groups),
                        intro="Recent deliveries and 30-day gauge trends.",
                        active_view="history",
                        account_label=account_label,
                        suite=current_suite,
                    )
                )
            )
        if view == "settings":
            return _finish_home(
                _hub_html(
                    hub_page(
                        "Settings",
                        _render_settings_view(person),
                        active_view="settings",
                        account_label=account_label,
                        suite=current_suite,
                    )
                )
            )
        return _finish_home(
            _hub_html(
                hub_page(
                    "Briefs",
                    _render_briefs_view(person, viewer_groups),
                    intro="Subscribe to curated digests or manage your personal scheduled briefs.",
                    active_view="briefs",
                    account_label=account_label,
                    suite=current_suite,
                    show_endpoint=True,
                )
            )
        )

    async def save_subscription(request: Request) -> Response:
        if err := _check_post(request):
            return err
        res = _require_auth(request)
        if isinstance(res, Response):
            return res
        ident, person = res
        viewer_groups = _extract_groups(ident)
        form = await request.form()
        brief_id = str(form.get("brief_id") or "")
        enabled = form.get("enabled") is not None
        slot_mode_raw = str(form.get("slot_mode") or "all")
        try:
            slot_mode = SlotMode(slot_mode_raw)
            store.upsert_subscription(
                brief_id,
                str(person["subject"]),
                enabled=enabled,
                slot_mode=slot_mode,
                weekdays_only=form.get("weekdays_only") is not None,
                pause_until=str(form.get("pause_until") or "").strip(),
                skip_quiet=form.get("skip_quiet") is not None,
                viewer_groups=viewer_groups,
            )
        except PermissionDeniedError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, StoreError) as exc:
            if _wants_json(request):
                return JSONResponse({"error": str(exc)}, status_code=400)
            return RedirectResponse("/?view=briefs", status_code=303)
        if _wants_json(request):
            return JSONResponse({"ok": True, "message": "Subscription saved"})
        return RedirectResponse("/?view=briefs", status_code=303)

    def _parse_brief_form(
        form: Any,
        *,
        owner_sub: str,
        existing_slug: str | None = None,
        extra_sources: list[SourceSpec] | None = None,
    ) -> BriefDefinition:
        title = str(form.get("title") or "").strip()
        desc = str(form.get("description") or "").strip()
        archetype = Archetype(str(form.get("archetype") or "people_themes"))
        kind = str(form.get("source_kind") or "x_handles")
        raw_handles = re.split(r"[\n,]+", str(form.get("handles") or ""))
        handles = [h.strip().lstrip("@") for h in raw_handles if h.strip()]
        raw_excl = re.split(r"[\n,]+", str(form.get("excluded_handles") or "grok"))
        excluded = [h.strip().lstrip("@") for h in raw_excl if h.strip()]
        raw_providers = re.split(r"[\n,]+", str(form.get("providers") or ""))
        providers = [p.strip() for p in raw_providers if p.strip()]
        raw_shows = re.split(r"[\n,]+", str(form.get("shows") or ""))
        shows = [s.strip() for s in raw_shows if s.strip()]

        queries: list[TopicQuerySpec] = []
        for idx, line in enumerate(str(form.get("queries") or "").splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            parts = [p.strip() for p in stripped.split("|", 2)]
            if len(parts) == 3:
                qkey, qmode, qtext = parts
                queries.append(
                    TopicQuerySpec(
                        key=qkey,
                        query=qtext,
                        is_counter_evidence=qmode.lower().startswith("counter"),
                    )
                )
            else:
                queries.append(TopicQuerySpec(key=f"q{idx}", query=stripped))

        primary_source = SourceSpec(
            kind=kind,  # type: ignore[arg-type]
            handles=handles,
            query_template=str(
                form.get("query_template") or "latest substantive posts from @{handle}"
            ).strip(),
            queries=queries,
            excluded_handles=excluded,
            providers=providers,
            shows=shows,
        )
        all_sources = [primary_source, *(extra_sources or [])]
        editorial = EditorialConfig(
            focus=str(form.get("focus") or EditorialConfig().focus).strip(),
            signal_bar=str(form.get("signal_bar") or EditorialConfig().signal_bar).strip(),
            noise_filter=str(form.get("noise_filter") or EditorialConfig().noise_filter).strip(),
        )
        sched_tz = str(form.get("schedule_timezone") or "UTC").strip()
        try:
            ZoneInfo(sched_tz)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError(f"invalid timezone: {sched_tz}") from exc
        h1 = int(str(form.get("slot_a_hour") or "8"))
        slots = [ScheduleSlot(key="slot_a", hour=h1, minute=0, label="AM" if h1 < 12 else "PM")]
        h2_raw = str(form.get("slot_b_hour") or "").strip()
        if h2_raw != "":
            h2 = int(h2_raw)
            if h2 != h1:
                slots.append(
                    ScheduleSlot(key="slot_b", hour=h2, minute=0, label="PM" if h2 >= 12 else "AM")
                )
        delivery_mode = (
            str(form.get("delivery_mode") or "slots").strip() if kind == "podcast" else "slots"
        )
        if delivery_mode not in {"slots", "immediate"}:
            raise ValueError(f"invalid delivery_mode: {delivery_mode}")
        attach_transcript = form.get("attach_transcript") is not None
        schedule = ScheduleConfig(
            timezone=sched_tz,
            mode=delivery_mode,  # type: ignore[arg-type]
            attach_transcript=attach_transcript,
            slots=slots,
            day_pattern=DayPattern(str(form.get("day_pattern") or "daily")),
        )
        return BriefDefinition(
            slug=existing_slug or _slugify(title, owner_sub),
            title=title,
            description=desc,
            owner_sub=owner_sub,
            visibility=Visibility.PERSONAL,
            archetype=Archetype.TOPIC if delivery_mode == "immediate" else archetype,
            sources=all_sources,
            editorial=editorial,
            schedule=schedule,
        )

    async def create_brief(request: Request) -> Response:
        if err := _check_post(request):
            return err
        res = _require_auth(request)
        if isinstance(res, Response):
            return res
        _ident, person = res
        form = await request.form()
        try:
            brief = _parse_brief_form(form, owner_sub=str(person["subject"]))
            created = store.create_personal_brief(
                str(person["subject"]),
                brief,
                max_personal_briefs=settings.quotas.max_personal_briefs,
                max_handles=settings.quotas.max_handles_per_brief,
                max_queries=settings.quotas.max_queries_per_brief,
            )
        except (ValueError, StoreError, QuotaExceededError) as exc:
            status = 429 if isinstance(exc, QuotaExceededError) else 400
            if _wants_json(request):
                return JSONResponse({"error": str(exc)}, status_code=status)
            return _hub_html(
                hub_page(
                    "Validation error",
                    f'<article class="panel"><div class="callout bad"><p>{html.escape(str(exc))}</p></div>'
                    '<div class="actions"><a class="button secondary" href="/?view=new">Back to editor</a></div>'
                    "</article>",
                    show_nav=False,
                ),
                status_code=status,
            )
        if _wants_json(request):
            return JSONResponse({"ok": True, "id": created.id})
        return RedirectResponse("/?view=briefs", status_code=303)

    async def update_brief(request: Request) -> Response:
        if err := _check_post(request):
            return err
        res = _require_auth(request)
        if isinstance(res, Response):
            return res
        ident, person = res
        viewer_groups = _extract_groups(ident)
        bid = request.path_params["brief_id"]
        form = await request.form()
        try:
            existing = store.get_brief(
                bid, viewer_sub=str(person["subject"]), viewer_groups=viewer_groups
            )
            if existing is None:
                return JSONResponse({"error": "brief not found"}, status_code=404)
            updated = _parse_brief_form(
                form,
                owner_sub=str(person["subject"]),
                existing_slug=existing.slug,
                extra_sources=existing.sources[1:] if len(existing.sources) > 1 else None,
            )
            store.update_personal_brief(
                str(person["subject"]),
                bid,
                updated,
                max_handles=settings.quotas.max_handles_per_brief,
                max_queries=settings.quotas.max_queries_per_brief,
            )
        except PermissionDeniedError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, StoreError, QuotaExceededError) as exc:
            status = 429 if isinstance(exc, QuotaExceededError) else 400
            return JSONResponse({"error": str(exc)}, status_code=status)
        if _wants_json(request):
            return JSONResponse({"ok": True})
        return RedirectResponse("/?view=briefs", status_code=303)

    async def delete_brief(request: Request) -> Response:
        if err := _check_post(request):
            return err
        res = _require_auth(request)
        if isinstance(res, Response):
            return res
        _ident, person = res
        bid = request.path_params["brief_id"]
        try:
            store.delete_personal_brief(str(person["subject"]), bid)
        except PermissionDeniedError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        if _wants_json(request):
            return JSONResponse({"ok": True})
        return RedirectResponse("/?view=briefs", status_code=303)

    async def enqueue_preview(request: Request) -> Response:
        if err := _check_post(request):
            return err
        res = _require_auth(request)
        if isinstance(res, Response):
            return res
        ident, person = res
        viewer_groups = _extract_groups(ident)
        bid = request.path_params["brief_id"]
        try:
            run_id = store.enqueue_preview_run(
                bid,
                str(person["subject"]),
                previews_per_hour=settings.quotas.previews_per_hour,
                daily_source_call_budget=settings.quotas.daily_source_call_budget,
                viewer_groups=viewer_groups,
            )
        except PermissionDeniedError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (StoreError, QuotaExceededError) as exc:
            status = 429 if isinstance(exc, QuotaExceededError) else 400
            return JSONResponse({"error": str(exc)}, status_code=status)
        return JSONResponse({"ok": True, "run_id": run_id, "state": "queued"})

    async def read_run(request: Request) -> Response:
        res = _require_auth(request)
        if isinstance(res, Response):
            return res
        ident, person = res
        viewer_groups = _extract_groups(ident)
        account_label = str(person.get("display_name") or person.get("email") or ident["sub"])
        current_suite = _current_suite(request, ident, account_label)
        run_id = request.path_params["run_id"]
        try:
            run = store.get_run(
                run_id, viewer_sub=str(person["subject"]), viewer_groups=viewer_groups
            )
        except PermissionDeniedError:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if run is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        if _wants_json(request):
            return JSONResponse(
                {
                    "run_id": run["run_id"],
                    "state": run["state"],
                    "subject": run["subject"],
                    "n_new": run["n_new"],
                    "error": run["error"],
                    "url": f"/connections/runs/{run['run_id']}",
                }
            )
        if not run.get("rendered_html"):
            return _hub_html(
                hub_page(
                    "Brief run",
                    '<article class="panel">'
                    f'<div class="card-head"><h2>Run status</h2>{badge(str(run["state"]), "info")}</div>'
                    f'<p class="muted">Run <code>{html.escape(run_id)}</code> is <b>{html.escape(run["state"])}</b>.</p>'
                    '<div class="actions"><a class="button secondary" href="/?view=history">← Back to History</a></div>'
                    "</article>",
                    active_view="history",
                    account_label=account_label,
                    suite=current_suite,
                )
            )
        # Render brief HTML inside a sandboxed iframe served from a dedicated /content
        # endpoint with its own CSP allowing inline email styles (srcdoc inherits HUB_CSP
        # which strips inline/<style> rules and breaks dark-mode colors).
        content_url = f"/connections/runs/{html.escape(run_id, quote=True)}/content"
        brief_id = str(run["brief_id"])
        brief_def = store.get_brief(
            brief_id, viewer_sub=str(person["subject"]), viewer_groups=viewer_groups
        )
        can_preview = brief_def is not None and not brief_def.is_external()
        trigger_label = str(run.get("trigger") or "run").capitalize()
        created_label = str(run.get("created_at") or "")[:16].replace("T", " ")
        meta_bits = [
            bit
            for bit in (
                str(run.get("subject") or ""),
                f"{trigger_label} · {created_label} UTC" if created_label else trigger_label,
            )
            if bit
        ]
        fresh_btn = (
            f'<button type="button" class="button secondary" data-preview-brief="{html.escape(brief_id, quote=True)}">Run fresh preview</button>'
            if can_preview
            else ""
        )
        preview_slot = (
            '<div id="preview-output" class="preview-slot" aria-live="polite" hidden></div>'
            if can_preview
            else ""
        )
        body = (
            f'<p class="muted small">{html.escape(" · ".join(meta_bits))}</p>'
            f'<iframe class="brief-frame" sandbox="" src="{content_url}" title="Rendered brief"></iframe>'
            '<div class="actions">'
            '<a class="button secondary" href="/?view=briefs">← Back to Briefs</a>'
            '<a class="button secondary" href="/?view=history">← Back to History</a>'
            f"{fresh_btn}"
            "</div>"
            f"{preview_slot}"
        )
        return _hub_html(
            hub_page(
                str(run["brief_title"]),
                body,
                active_view="history",
                account_label=account_label,
                suite=current_suite,
            )
        )

    async def read_run_content(request: Request) -> Response:
        res = _require_auth(request)
        if isinstance(res, Response):
            return res
        ident, person = res
        viewer_groups = _extract_groups(ident)
        run_id = request.path_params["run_id"]
        try:
            run = store.get_run(
                run_id, viewer_sub=str(person["subject"]), viewer_groups=viewer_groups
            )
        except PermissionDeniedError:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if run is None or not run.get("rendered_html"):
            return JSONResponse({"error": "not found"}, status_code=404)
        return HTMLResponse(
            str(run["rendered_html"]),
            status_code=200,
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Frame-Options": "SAMEORIGIN",
                "Content-Security-Policy": _BRIEF_CONTENT_CSP,
            },
        )

    async def read_brief_sample(request: Request) -> Response:
        res = _require_auth(request)
        if isinstance(res, Response):
            return res
        ident, person = res
        viewer_groups = _extract_groups(ident)
        account_label = str(person.get("display_name") or person.get("email") or ident["sub"])
        current_suite = _current_suite(request, ident, account_label)
        brief_id = request.path_params["brief_id"]
        try:
            sample = store.get_brief_sample(
                brief_id, viewer_sub=str(person["subject"]), viewer_groups=viewer_groups
            )
        except PermissionDeniedError:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if sample is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        content_url = f"/connections/briefs/{html.escape(brief_id, quote=True)}/sample/content"
        meta_bits = [
            bit
            for bit in (
                str(sample.get("subject") or ""),
                "Example layout using synthetic data — your real runs will appear here once delivered.",
            )
            if bit
        ]
        body = (
            f'<div class="card-head">{badge("Sample preview", "info")}</div>'
            f'<p class="muted small">{html.escape(" · ".join(meta_bits))}</p>'
            f'<iframe class="brief-frame" sandbox="" src="{content_url}" title="Sample brief preview"></iframe>'
            '<div class="actions">'
            '<a class="button secondary" href="/?view=briefs">← Back to Briefs</a>'
            "</div>"
        )
        return _hub_html(
            hub_page(
                str(sample["brief_title"]),
                body,
                active_view="briefs",
                account_label=account_label,
                suite=current_suite,
            )
        )

    async def read_brief_sample_content(request: Request) -> Response:
        res = _require_auth(request)
        if isinstance(res, Response):
            return res
        ident, person = res
        viewer_groups = _extract_groups(ident)
        brief_id = request.path_params["brief_id"]
        try:
            sample = store.get_brief_sample(
                brief_id, viewer_sub=str(person["subject"]), viewer_groups=viewer_groups
            )
        except PermissionDeniedError:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if sample is None or not sample.get("rendered_html"):
            return JSONResponse({"error": "not found"}, status_code=404)
        return HTMLResponse(
            str(sample["rendered_html"]),
            status_code=200,
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Frame-Options": "SAMEORIGIN",
                "Content-Security-Policy": _BRIEF_CONTENT_CSP,
            },
        )

    async def enqueue_builder(request: Request) -> Response:
        if err := _check_post(request):
            return err
        res = _require_auth(request)
        if isinstance(res, Response):
            return res
        _ident, person = res
        form = await request.form()
        goal = str(form.get("goal") or "").strip()
        if len(goal) < 8:
            return JSONResponse(
                {"error": "Describe your monitoring goal in at least 8 characters."},
                status_code=400,
            )
        seed_raw = re.split(r"[\n,]+", str(form.get("seed_handles") or ""))
        seeds = [h.strip().lstrip("@") for h in seed_raw if h.strip()]
        try:
            job_id = store.enqueue_builder_job(
                str(person["subject"]),
                goal,
                seed_handles=seeds,
                drafts_per_hour=settings.quotas.builder_drafts_per_hour,
            )
        except QuotaExceededError as exc:
            return JSONResponse({"error": str(exc)}, status_code=429)
        return JSONResponse({"ok": True, "job_id": job_id, "state": "queued"})

    async def read_builder_job(request: Request) -> Response:
        res = _require_auth(request)
        if isinstance(res, Response):
            return res
        _ident, person = res
        job_id = request.path_params["job_id"]
        try:
            job = store.get_builder_job(job_id, viewer_sub=str(person["subject"]))
        except PermissionDeniedError:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if job is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        return JSONResponse(
            {
                "job_id": job["job_id"],
                "state": job["state"],
                "draft": json.loads(job["draft_json"]) if job.get("draft_json") else None,
                "error": job["error"],
            }
        )

    async def save_settings(request: Request) -> Response:
        if err := _check_post(request):
            return err
        res = _require_auth(request)
        if isinstance(res, Response):
            return res
        _ident, person = res
        form = await request.form()
        tz = str(form.get("timezone") or "UTC").strip()
        pause = str(form.get("global_pause_until") or "").strip()
        rev_raw = str(form.get("revision") or "").strip()
        email_val: str | None = None
        if "email" in form:
            candidate = str(form.get("email") or "").strip()
            if candidate and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", candidate):
                if _wants_json(request):
                    return JSONResponse({"error": "Invalid email address"}, status_code=400)
                return RedirectResponse("/?view=settings", status_code=303)
            email_val = candidate
        try:
            ZoneInfo(tz)
            expected_rev = int(rev_raw) if rev_raw else None
            updated = store.update_person_settings(
                str(person["subject"]),
                timezone_name=tz,
                global_pause_until=pause,
                email=email_val,
                expected_revision=expected_rev,
            )
        except (ValueError, ZoneInfoNotFoundError, StoreError) as exc:
            if _wants_json(request):
                return JSONResponse({"error": str(exc)}, status_code=400)
            return RedirectResponse("/?view=settings", status_code=303)
        if _wants_json(request):
            return JSONResponse(
                {"ok": True, "revision": updated["revision"], "message": "Settings saved"}
            )
        return RedirectResponse("/?view=settings", status_code=303)

    async def serve_asset(request: Request) -> Response:
        name = request.path_params["name"]
        content_type = _STATIC_ASSETS.get(name)
        if not content_type:
            return Response(status_code=404)
        data = resources.files("signal_briefs.web.assets").joinpath(name).read_bytes()
        return Response(
            data,
            media_type=content_type,
            headers={"Cache-Control": "public, max-age=3600", "X-Content-Type-Options": "nosniff"},
        )

    async def health(_request: Request) -> Response:
        return JSONResponse({"status": "ok", "build": BUILD.as_dict()})

    _MAX_PUBLISH_BODY_BYTES = 5 * 1024 * 1024
    _MAX_SAMPLE_BODY_BYTES = 2 * 1024 * 1024

    async def retry_run_delivery(request: Request) -> Response:
        if err := _check_post(request):
            return err
        res = _require_auth(request)
        if isinstance(res, Response):
            return res
        ident, person = res
        viewer_groups = _extract_groups(ident)
        run_id = request.path_params["run_id"]
        try:
            run = store.get_run(
                run_id, viewer_sub=str(person["subject"]), viewer_groups=viewer_groups
            )
        except PermissionDeniedError:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if run is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        queued = store.queue_failed_deliveries_for_retry(run_id, person_sub=str(person["subject"]))
        if _wants_json(request):
            return JSONResponse(
                {
                    "ok": True,
                    "queued_retries": queued,
                    "message": "Retry queued" if queued else "No failed delivery to retry",
                }
            )
        return RedirectResponse("/?view=history", status_code=303)

    def _authorize_publisher(request: Request, slug: str) -> Response | None:
        auth_hdr = request.headers.get("authorization", "")
        token = auth_hdr[7:].strip() if auth_hdr.startswith("Bearer ") else ""
        if len(token) < 32 or not settings.publishers:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        matched = None
        for pub in settings.publishers:
            if len(pub.bearer_token) >= 32 and hmac.compare_digest(
                token.encode(), pub.bearer_token.encode()
            ):
                matched = pub
                break
        if matched is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if slug.strip().lower() not in matched.allowed_slugs:
            return JSONResponse({"error": "forbidden for slug"}, status_code=403)
        return None

    async def internal_external_subscribers(request: Request) -> Response:
        slug = str(request.path_params["slug"]).strip().lower()
        if err := _authorize_publisher(request, slug):
            return err
        brief = store.get_brief_by_slug(slug)
        if brief is None or not brief.is_external():
            return JSONResponse({"error": "external brief not found"}, status_code=404)
        include_disabled = request.query_params.get("include_disabled", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        slot = request.query_params.get("slot", "all").strip() or "all"
        is_quiet = request.query_params.get("quiet", "").strip().lower() in {"1", "true", "yes"}
        at_raw = request.query_params.get("at", "").strip()
        at_dt: datetime | None = None
        if at_raw:
            try:
                parsed = datetime.fromisoformat(at_raw.replace("Z", "+00:00"))
                at_dt = (
                    parsed.replace(tzinfo=timezone.utc)
                    if parsed.tzinfo is None
                    else parsed.astimezone(timezone.utc)
                )
            except ValueError:
                return JSONResponse({"error": "invalid at timestamp"}, status_code=400)
        return JSONResponse(
            {
                "slug": brief.slug,
                "subscribers": store.list_external_subscribers(
                    brief.slug,
                    include_disabled=include_disabled,
                    slot=slot,
                    at=at_dt,
                    is_quiet=is_quiet,
                ),
            }
        )

    async def internal_external_delivery_status(request: Request) -> Response:
        slug = str(request.path_params["slug"]).strip().lower()
        if err := _authorize_publisher(request, slug):
            return err
        brief = store.get_brief_by_slug(slug)
        if brief is None or not brief.is_external():
            return JSONResponse({"error": "external brief not found"}, status_code=404)
        delivery_key = str(request.path_params["delivery_key"]).strip()
        if not delivery_key:
            return JSONResponse({"error": "delivery_key is required"}, status_code=400)
        status = store.get_external_delivery_status(brief.id, delivery_key)
        if status is None:
            return JSONResponse({"error": "delivery not found"}, status_code=404)
        return JSONResponse({"ok": True, **status})

    async def internal_external_publish(request: Request) -> Response:
        slug = str(request.path_params["slug"]).strip().lower()
        if err := _authorize_publisher(request, slug):
            return err
        brief = store.get_brief_by_slug(slug)
        if brief is None or not brief.is_external():
            return JSONResponse({"error": "external brief not found"}, status_code=404)
        content_len_hdr = request.headers.get("content-length")
        if content_len_hdr:
            try:
                if int(content_len_hdr) > _MAX_PUBLISH_BODY_BYTES:
                    return JSONResponse({"error": "payload too large"}, status_code=413)
            except ValueError:
                return JSONResponse({"error": "invalid content-length"}, status_code=400)
        buf = bytearray()
        async for chunk in request.stream():
            buf.extend(chunk)
            if len(buf) > _MAX_PUBLISH_BODY_BYTES:
                return JSONResponse({"error": "payload too large"}, status_code=413)
        try:
            payload = json.loads(buf.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"error": "payload must be a JSON object"}, status_code=400)
        for req_field in ("person_sub", "item_key", "subject", "rendered_html"):
            if not isinstance(payload.get(req_field), str):
                return JSONResponse(
                    {"error": f"{req_field} must be a non-empty string"},
                    status_code=400,
                )
        if "rendered_md" in payload and not isinstance(payload["rendered_md"], str):
            return JSONResponse({"error": "rendered_md must be a string"}, status_code=400)
        if "recipient_email" in payload and not isinstance(payload["recipient_email"], str):
            return JSONResponse({"error": "recipient_email must be a string"}, status_code=400)
        raw_deliver = payload.get("deliver", True)
        if not isinstance(raw_deliver, bool):
            return JSONResponse({"error": "deliver must be a boolean"}, status_code=400)
        raw_slot = payload.get("slot", "all")
        if not isinstance(raw_slot, str) or not raw_slot.strip():
            return JSONResponse({"error": "slot must be a non-empty string"}, status_code=400)
        raw_quiet = payload.get("is_quiet", False)
        if not isinstance(raw_quiet, bool):
            return JSONResponse({"error": "is_quiet must be a boolean"}, status_code=400)
        raw_attachments = payload.get("attachments")
        parsed_attachments: list[MailAttachment] | None = None
        if raw_attachments is not None:
            if not isinstance(raw_attachments, list):
                return JSONResponse({"error": "attachments must be a list"}, status_code=400)
            try:
                parsed_attachments = [MailAttachment.model_validate(a) for a in raw_attachments]
            except ValueError as exc:
                return JSONResponse({"error": f"invalid attachment: {exc}"}, status_code=400)
        person_sub = payload["person_sub"].strip()
        item_key = payload["item_key"].strip()
        subject = payload["subject"].strip()
        rendered_html = payload["rendered_html"]
        rendered_md = str(payload.get("rendered_md", ""))
        recipient_email = str(payload.get("recipient_email", "")).strip()
        if recipient_email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", recipient_email):
            return JSONResponse({"error": "invalid recipient_email"}, status_code=400)
        deliver = raw_deliver
        try:
            n_new = int(payload.get("n_new", 1))
        except (TypeError, ValueError):
            return JSONResponse({"error": "n_new must be an integer"}, status_code=400)
        if not person_sub or not item_key or not subject or not rendered_html:
            return JSONResponse(
                {"error": "person_sub, item_key, subject, and rendered_html are required"},
                status_code=400,
            )
        if len(item_key) > 160 or len(person_sub) > 200:
            return JSONResponse({"error": "person_sub or item_key too long"}, status_code=400)
        try:
            result = store.publish_external_run(
                brief_id=brief.id,
                person_sub=person_sub,
                recipient_email=recipient_email,
                item_key=item_key,
                subject=subject,
                rendered_html=rendered_html,
                rendered_md=rendered_md,
                n_new=n_new,
                deliver=deliver,
                slot=raw_slot.strip(),
                is_quiet=raw_quiet,
                enforce_gating=True,
                attachments=parsed_attachments,
            )
        except PermissionDeniedError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except StoreError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, **result})

    async def internal_external_sample(request: Request) -> Response:
        slug = str(request.path_params["slug"]).strip().lower()
        if err := _authorize_publisher(request, slug):
            return err
        brief = store.get_brief_by_slug(slug)
        if brief is None or not brief.is_external():
            return JSONResponse({"error": "external brief not found"}, status_code=404)
        content_len_hdr = request.headers.get("content-length")
        if content_len_hdr:
            try:
                if int(content_len_hdr) > _MAX_SAMPLE_BODY_BYTES:
                    return JSONResponse({"error": "payload too large"}, status_code=413)
            except ValueError:
                return JSONResponse({"error": "invalid content-length"}, status_code=400)
        buf = bytearray()
        async for chunk in request.stream():
            buf.extend(chunk)
            if len(buf) > _MAX_SAMPLE_BODY_BYTES:
                return JSONResponse({"error": "payload too large"}, status_code=413)
        try:
            payload = json.loads(buf.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"error": "payload must be a JSON object"}, status_code=400)
        for req_field in ("subject", "rendered_html"):
            if not isinstance(payload.get(req_field), str):
                return JSONResponse(
                    {"error": f"{req_field} must be a non-empty string"},
                    status_code=400,
                )
        subject = payload["subject"].strip()
        rendered_html = payload["rendered_html"]
        if not subject or not rendered_html.strip():
            return JSONResponse(
                {"error": "subject and rendered_html are required"},
                status_code=400,
            )
        try:
            result = store.upsert_brief_sample(
                brief.id,
                subject=subject,
                rendered_html=rendered_html,
            )
        except StoreError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "slug": brief.slug, **result})

    routes: list[Any] = [
        Route("/", connections_home, methods=["GET"]),
        Route("/health", health, methods=["GET"]),
        Route(
            "/internal/external/{slug}/subscribers",
            internal_external_subscribers,
            methods=["GET"],
        ),
        Route(
            "/internal/external/{slug}/publish",
            internal_external_publish,
            methods=["POST"],
        ),
        Route(
            "/internal/external/{slug}/sample",
            internal_external_sample,
            methods=["PUT"],
        ),
        Route(
            "/internal/external/{slug}/deliveries/{delivery_key:path}",
            internal_external_delivery_status,
            methods=["GET"],
        ),
        Route("/connections", legacy_connections_redirect, methods=["GET"]),
        Route("/connections/", legacy_connections_redirect, methods=["GET"]),
        Route("/connections/assets/{name}", serve_asset, methods=["GET"]),
        Route("/connections/subscription", save_subscription, methods=["POST"]),
        Route("/connections/briefs", create_brief, methods=["POST"]),
        Route("/connections/briefs/{brief_id}", update_brief, methods=["POST"]),
        Route("/connections/briefs/{brief_id}/delete", delete_brief, methods=["POST"]),
        Route("/connections/briefs/{brief_id}/preview", enqueue_preview, methods=["POST"]),
        Route("/connections/briefs/{brief_id}/sample", read_brief_sample, methods=["GET"]),
        Route(
            "/connections/briefs/{brief_id}/sample/content",
            read_brief_sample_content,
            methods=["GET"],
        ),
        Route("/connections/runs/{run_id}", read_run, methods=["GET"]),
        Route("/connections/runs/{run_id}/content", read_run_content, methods=["GET"]),
        Route("/connections/runs/{run_id}/retry", retry_run_delivery, methods=["POST"]),
        Route("/connections/builder", enqueue_builder, methods=["POST"]),
        Route("/connections/builder/{job_id}", read_builder_job, methods=["GET"]),
        Route("/connections/settings", save_settings, methods=["POST"]),
    ]
    if auth is not None:
        routes.extend(auth.routes())

    mcp_lifespan = None
    mcp_guarded: ASGIApp | None = None
    if settings.serve.mcp_bearer_token:
        mcp_server = create_mcp(settings, store)
        mcp_asgi = mcp_server.http_app(path="/mcp", stateless_http=True, json_response=True)
        expected_token = settings.serve.mcp_bearer_token

        async def _guarded_mcp(scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] != "http":
                await mcp_asgi(scope, receive, send)
                return
            hdrs = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in scope.get("headers") or []
            }
            auth_hdr = hdrs.get("authorization", "")
            token = auth_hdr[7:] if auth_hdr.startswith("Bearer ") else ""
            if len(expected_token) < 32 or not hmac.compare_digest(
                token.encode(), expected_token.encode()
            ):
                resp = JSONResponse({"error": "unauthorized"}, status_code=401)
                await resp(scope, receive, send)
                return
            subject = hdrs.get("x-fleet-subject", "").strip()
            if not subject:
                resp = JSONResponse({"error": "missing X-Fleet-Subject"}, status_code=400)
                await resp(scope, receive, send)
                return
            groups_hdr_name = settings.serve.mcp_groups_header.strip().lower()
            group_tokens: set[str] = set()
            if groups_hdr_name:
                for raw_k, raw_v in scope.get("headers") or []:
                    if raw_k.decode("latin-1").lower() == groups_hdr_name:
                        for part in raw_v.decode("latin-1").split(","):
                            cleaned = part.strip()
                            if cleaned:
                                group_tokens.add(cleaned)
            parsed_groups = frozenset(group_tokens)
            tok = person_context.set(subject)
            gtok = groups_context.set(parsed_groups)
            try:
                await mcp_asgi(dict(scope, path="/mcp"), receive, send)
            finally:
                groups_context.reset(gtok)
                person_context.reset(tok)

        mcp_guarded = _guarded_mcp

        @asynccontextmanager
        async def _lifespan(_app: Starlette):
            async with mcp_asgi.lifespan(_app):
                yield

        mcp_lifespan = _lifespan

    app = Starlette(routes=routes, lifespan=mcp_lifespan)
    if mcp_guarded is not None:
        guarded = mcp_guarded

        class _MCPDispatchMiddleware:
            def __init__(self, inner: ASGIApp) -> None:
                self.inner = inner

            async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
                if scope["type"] == "http" and scope.get("path") in ("/mcp", "/mcp/"):
                    await guarded(scope, receive, send)
                    return
                await self.inner(scope, receive, send)

        app.add_middleware(_MCPDispatchMiddleware)
    if settings.serve.allowed_hosts:
        app.add_middleware(
            TrustedHostMiddleware,
            allowed_hosts=list(settings.serve.allowed_hosts),
        )
    if auth is not None:
        app = auth.middleware(app)  # type: ignore[assignment]
    return app
