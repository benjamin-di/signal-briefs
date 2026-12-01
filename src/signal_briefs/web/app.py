"""Starlette Connections UI for Signal Briefs (OIDC, strict CSP, zero worker credentials)."""

from __future__ import annotations

import hmac
import html
import json
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from importlib import resources
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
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
from ..engine.footer import parse_footer, parse_producer, prepare_iframe_html
from ..engine.render import render_external_shell
from ..mcp_server import create_mcp, groups_context, person_context, person_id_context
from ..models import (
    NEWSCLIP_PROVIDER_GROUPS,
    SOURCE_KIND_META,
    Archetype,
    BriefDefinition,
    DayPattern,
    EditorialConfig,
    ExternalEmailHeader,
    MailAttachment,
    ProducerIdentity,
    RunFooter,
    ScheduleConfig,
    ScheduleSlot,
    SlotMode,
    SourceSpec,
    TopicQuerySpec,
    Visibility,
    is_pause_active,
    is_safe_http_url,
)
from ..store import PermissionDeniedError, QuotaExceededError, Store, StoreError
from .ui import (
    HUB_CSP,
    format_day_heading,
    format_local_datetime,
    format_relative_age,
    format_slot_local,
    hub_page,
    render_hour_select,
    render_timezone_select,
)

_BRIEF_IFRAME_SANDBOX = "allow-popups allow-popups-to-escape-sandbox"


def _serialize_run_provenance(run: dict[str, Any]) -> dict[str, Any]:
    producer = parse_producer(run.get("producer_json"))
    footer = parse_footer(run.get("footer_json"))
    raw_synth = str(run.get("synth_provider") or "").strip()
    fallback_model = (
        raw_synth if raw_synth not in {"", "external", "podcast-digest-passthrough"} else ""
    )
    return {
        "run_id": str(run.get("run_id") or ""),
        "producer": (
            {
                "service": producer.service,
                "version": producer.version,
                "source_revision": producer.source_revision,
                "short_revision": producer.short_revision,
            }
            if producer is not None
            else None
        ),
        "components": (
            [
                {
                    "service": c.service,
                    "version": c.version,
                    "source_revision": c.source_revision,
                    "short_revision": c.short_revision,
                }
                for c in footer.components
            ]
            if footer
            else []
        ),
        "delivered_by": {
            "service": BUILD.service,
            "version": BUILD.version,
            "source_revision": BUILD.source_revision,
            "short_revision": BUILD.short_revision,
        },
        "generated_at": (footer.generated_at if footer and footer.generated_at else "")
        or str(run.get("created_at") or ""),
        "scope_summary": footer.scope_summary if footer else "",
        "coverage_note": footer.coverage_note if footer else "",
        "model": (footer.model if footer else "") or fallback_model,
        "extra_links": (
            [{"label": link.label, "url": link.url} for link in footer.extra_links]
            if footer
            else []
        ),
        "diagnostics": footer.diagnostics if footer else {},
    }


def _render_run_provenance_html(run: dict[str, Any], *, brief_slug: str = "") -> tuple[str, str]:
    """Return `(caveat_html, footer_chrome_html)` rendered natively outside the iframe."""
    prov = _serialize_run_provenance(run)
    coverage_note = str(prov["coverage_note"] or "").strip()
    caveat_html = (
        '<div class="callout warn reader-caveat">'
        f"<p><strong>Coverage note:</strong> {html.escape(coverage_note)}</p></div>"
        if coverage_note
        else ""
    )

    summary_bits: list[str] = []
    for comp in prov.get("components") or []:
        if isinstance(comp, dict):
            crev = str(comp.get("short_revision") or "")
            crev_part = f" ({crev})" if crev and crev != "unknown" else ""
            summary_bits.append(f"{comp['service']} {comp['version']}{crev_part}")
    prod = prov["producer"]
    if isinstance(prod, dict):
        rev = str(prod.get("short_revision") or "")
        rev_part = f" ({rev})" if rev and rev != "unknown" else ""
        summary_bits.append(f"{prod['service']} {prod['version']}{rev_part}")
    if prov["model"]:
        summary_bits.append(str(prov["model"]))
    if prov["run_id"]:
        summary_bits.append(f"run {prov['run_id']}")

    detail_rows: list[str] = []
    if isinstance(prod, dict):
        detail_rows.append(
            f'<div class="prov-row"><span>Source revision</span>'
            f"<code>{html.escape(str(prod['source_revision']))}</code></div>"
        )
    comps = prov.get("components") or []
    if comps:
        comp_labels = []
        for comp in comps:
            if isinstance(comp, dict):
                crev = str(comp.get("source_revision") or "")
                suffix = f" ({crev})" if crev and crev != "unknown" else ""
                comp_labels.append(f"{comp['service']} {comp['version']}{suffix}")
        if comp_labels:
            detail_rows.append(
                f'<div class="prov-row"><span>Components</span>'
                f"<code>{html.escape(' · '.join(comp_labels))}</code></div>"
            )
    deliv_by = prov.get("delivered_by")
    if isinstance(deliv_by, dict) and (
        not isinstance(prod, dict) or prod.get("service") != deliv_by.get("service")
    ):
        drev = str(deliv_by.get("short_revision") or "")
        dsuf = f" ({drev})" if drev and drev != "unknown" else ""
        deliv_text = f"{deliv_by['service']} {deliv_by['version']}{dsuf}"
        detail_rows.append(
            f'<div class="prov-row"><span>Delivered by</span>'
            f"<span>{html.escape(deliv_text)}</span></div>"
        )
    if prov["scope_summary"]:
        detail_rows.append(
            f'<div class="prov-row"><span>Scope</span>'
            f"<span>{html.escape(str(prov['scope_summary']))}</span></div>"
        )
    diagnostics = prov.get("diagnostics")
    if isinstance(diagnostics, dict) and diagnostics:
        diag_text = " · ".join(f"{k}={v}" for k, v in diagnostics.items())
        detail_rows.append(
            f'<div class="prov-row"><span>Diagnostics</span>'
            f"<code>{html.escape(diag_text)}</code></div>"
        )

    slug = (brief_slug or str(run.get("brief_slug") or "")).strip()
    settings_href = (
        f"/?view=briefs#brief-{html.escape(slug, quote=True)}" if slug else "/?view=briefs"
    )
    links_html = [f'<a href="{settings_href}">Brief settings</a>']
    for link in prov["extra_links"]:
        links_html.append(
            f'<a href="{html.escape(str(link["url"]), quote=True)}" '
            'target="_blank" rel="noopener noreferrer">'
            f"{html.escape(str(link['label']))} ↗</a>"
        )

    summary_text = " · ".join(summary_bits) if summary_bits else "Run metadata"
    if detail_rows:
        left_html = (
            '<details class="run-provenance">'
            f"<summary>{html.escape(summary_text)}</summary>"
            f'<div class="run-provenance-body">{"".join(detail_rows)}</div>'
            "</details>"
        )
    else:
        left_html = f'<span class="muted small">{html.escape(summary_text)}</span>'

    footer_chrome = (
        '<div class="reader-footer">'
        f'<div class="reader-footer-left">{left_html}</div>'
        f'<div class="reader-footer-links">{" · ".join(links_html)}</div>'
        "</div>"
    )
    return caveat_html, footer_chrome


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
    r"^(/connections/runs/[A-Za-z0-9_-]{1,64}|/connections/briefs/[A-Za-z0-9_-]{1,64}/sample|/\?view=(briefs|new|history))$"
)
_SAFE_SLUG_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _safe_return_path(raw: str | None) -> str | None:
    if not raw or len(raw) > 512:
        return None
    if _SAFE_RETURN_PATH_RE.fullmatch(raw):
        return raw
    if not raw.startswith("/?"):
        return None
    parsed = urlparse(raw)
    if parsed.scheme or parsed.netloc or parsed.path != "/" or parsed.fragment:
        return None
    pairs = parse_qsl(parsed.query, keep_blank_values=False)
    params = dict(pairs)
    if params.get("view") != "history":
        return None
    allowed_keys = {"view", "scope", "brief", "run", "days", "q", "offset", "subscribed"}
    if not set(params).issubset(allowed_keys):
        return None
    scope = params.get("scope", "")
    if scope and scope not in {"digests", "previews", "issues", "emailed"}:
        return None
    brief = params.get("brief", "")
    if brief and not _SAFE_SLUG_RE.fullmatch(brief):
        return None
    run = params.get("run", "")
    if run and not _SAFE_RUN_ID_RE.fullmatch(run):
        return None
    days = params.get("days", "")
    if days and days not in {"7", "30", "90"}:
        return None
    subscribed = params.get("subscribed", "")
    if subscribed and subscribed not in {"1"}:
        return None
    offset = params.get("offset", "")
    if offset and (not offset.isdigit() or int(offset) > 10000):
        return None
    q = params.get("q", "")
    if len(q) > 120:
        return None
    return raw


IdentityProvider = Callable[[Request], dict[str, Any] | None]


def _hub_html(content: str, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(
        content,
        status_code=status_code,
        headers={
            "Cache-Control": "no-store",
            # A no-referrer policy makes browser form POSTs send Origin: null.
            # Keep the real same-origin Origin for CSRF checks and omit cross-site referrers.
            "Referrer-Policy": "same-origin",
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


def _gauge_tone(state: str, labels: tuple[str, str, str]) -> str:
    low = state.strip().lower()
    if low == labels[0].strip().lower() or low in {"tight", "high", "red"}:
        return "high"
    if low == labels[2].strip().lower() or low in {"loose", "low", "green"}:
        return "low"
    return "mid"


def _gauge_arrow(direction: str, labels: tuple[str, str, str]) -> str:
    low = direction.strip().lower()
    if low == labels[0].strip().lower() or low in {"tightening", "rising", "up"}:
        return "↑"
    if low == labels[2].strip().lower() or low in {"easing", "falling", "down"}:
        return "↓"
    return "→"


def _strip_subject_prefix(subject: str, brief_title: str) -> str:
    text = (subject or "").strip()
    if not text:
        return ""
    if text.startswith("[Podcast] "):
        return text[len("[Podcast] ") :].strip()
    # Strip redundant leading "<Brief Title> — ..." or emoji + "<Brief Title> ..."
    if brief_title:
        m = re.match(
            rf"^(?:[^\w\s]\s*)?{re.escape(brief_title)}\s*(?:[—–-]\s*)?",
            text,
            re.IGNORECASE,
        )
        if m and m.end() < len(text):
            rest = text[m.end() :].strip()
            # Strip slot + date + middle dot prefix: "PM 2026-11-28 · ..." or "TIGHT ↑ · 2026-11-27 · ..."
            rest = re.sub(
                r"^(?:(?:AM|PM|PREVIEW)\s+)?\d{4}-\d{2}-\d{2}\s*[·•—–-]\s*",
                "",
                rest,
                flags=re.IGNORECASE,
            )
            rest = re.sub(
                r"^[A-Z0-9 _-]+\s*[↑↓→]\s*[·•]\s*\d{4}-\d{2}-\d{2}\s*[·•]\s*",
                "",
                rest,
            )
            if rest:
                return rest
    return text


def _search_excerpt(text: str, query: str, *, radius: int = 85) -> str:
    if not text:
        return ""
    low = text.lower()
    needle = query.strip().lower()
    idx = low.find(needle) if needle else -1
    match_len = len(needle)
    if idx == -1:
        for term in needle.split():
            found = low.find(term)
            if found != -1:
                idx = found
                match_len = len(term)
                break
    if idx == -1:
        return ""
    start = max(0, idx - radius)
    end = min(len(text), idx + match_len + radius)
    snippet = " ".join(text[start:end].split())
    if start > 0:
        snippet = "…" + snippet
    if end < len(text):
        snippet = snippet + "…"
    return snippet


def _extract_run_preview(row: dict[str, Any], *, query: str = "") -> tuple[str, list[str], str]:
    """Return `(lead_line, tickers[:4], slot_label)` for a History list row."""
    raw_json = row.get("brief_json")
    parsed: dict[str, Any] = {}
    if isinstance(raw_json, str) and raw_json.strip():
        try:
            obj = json.loads(raw_json)
            if isinstance(obj, dict):
                parsed = obj
        except json.JSONDecodeError:
            parsed = {}

    tickers: list[str] = []
    raw_tickers = parsed.get("tickers")
    if isinstance(raw_tickers, list):
        for tk in raw_tickers:
            s = str(tk or "").strip()
            if s and s not in tickers:
                tickers.append(s)
            if len(tickers) >= 4:
                break

    slot_label = ""
    slot_key = str(row.get("slot_key") or "")
    subj = str(row.get("subject") or "")
    if row.get("trigger") == "preview":
        slot_label = "Preview"
    elif " — AM " in subj or slot_key.endswith(":slot_a"):
        slot_label = "AM"
    elif " — PM " in subj or slot_key.endswith(":slot_b"):
        slot_label = "PM"

    if query.strip():
        excerpt = _search_excerpt(str(row.get("rendered_md") or ""), query)
        if excerpt:
            return excerpt, tickers, slot_label

    lead = ""
    arch = str(row.get("archetype") or "")
    if arch == "gauge":
        stripped = _strip_subject_prefix(subj, str(row.get("brief_title") or ""))
        if stripped:
            gstate = str(row.get("gauge_state") or "").strip().upper()
            lead = (
                f"{gstate} · {stripped}" if gstate and gstate not in stripped.upper() else stripped
            )
        if not lead:
            gauge = parsed.get("gauge")
            if isinstance(gauge, dict):
                lead = str(gauge.get("one_line") or "").strip()
    if not lead:
        top_sig = parsed.get("top_signal")
        if isinstance(top_sig, list) and top_sig and isinstance(top_sig[0], dict):
            lead = str(top_sig[0].get("headline") or "").strip()
    if not lead:
        lead = _strip_subject_prefix(subj, str(row.get("brief_title") or ""))
    if not lead:
        rstate = str(row.get("run_state") or "")
        lead = str(row.get("run_error") or f"Run {rstate}" if rstate else "(no summary)")
    return lead, tickers, slot_label


def _delivery_status_info(row: dict[str, Any]) -> tuple[str, str, str]:
    """Return `(dot_tone, receipt_label, badge_tone)` for a History run row."""
    dstate = str(row.get("delivery_state") or "")
    derr = str(row.get("delivery_error") or "")
    rstate = str(row.get("run_state") or row.get("state") or "")
    trigger = str(row.get("trigger") or "")
    if dstate == "sent":
        return ("ok", "Sent to email", "ok")
    if dstate == "failed":
        return ("bad", "Delivery failed", "bad")
    if dstate == "possibly_sent":
        return ("warn", "Delivery uncertain", "warn")
    if dstate == "pending":
        return ("info", "Queued for email", "info")
    if dstate == "suppressed":
        lbl = f"Skipped ({derr})" if derr else "Skipped"
        return ("neutral", lbl, "neutral")
    if rstate == "failed":
        return ("bad", "Run failed", "bad")
    if rstate == "quiet":
        return ("neutral", "Quiet window", "neutral")
    if trigger == "preview":
        return ("info", "Live preview", "info")
    if row.get("sub_enabled"):
        return ("neutral", "Archived", "neutral")
    return ("neutral", "Not emailed", "neutral")


def _history_url(
    *,
    scope: str = "digests",
    brief: str = "",
    q: str = "",
    days: int = 0,
    subscribed: bool = False,
    run: str = "",
    offset: int = 0,
) -> str:
    params: list[tuple[str, str]] = [("view", "history")]
    if scope and scope != "digests":
        params.append(("scope", scope))
    if brief:
        params.append(("brief", brief))
    if q:
        params.append(("q", q))
    if days in {7, 30, 90}:
        params.append(("days", str(days)))
    if subscribed:
        params.append(("subscribed", "1"))
    if run:
        params.append(("run", run))
    if offset > 0:
        params.append(("offset", str(offset)))
    return "/?" + urlencode(params)


def _format_bytes(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.0f} KB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def create_app(
    settings: Settings,
    store: Store,
    *,
    identity_override: IdentityProvider | None = None,
    podcast_transport: httpx.AsyncBaseTransport | None = None,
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

    def _human_source_chip(b: BriefDefinition) -> str:
        is_external = b.is_external()
        is_immediate = b.schedule.mode == "immediate"
        if b.archetype == Archetype.GAUGE:
            return "Gauge"
        if is_external:
            return "Alerts" if is_immediate else ""
        primary = b.primary_source
        if primary.kind == "podcast":
            return "Per-episode" if is_immediate else "Podcast"
        if primary.kind == "x_handles":
            n = len(primary.handles)
            return f"X · {n} accounts" if n else "X"
        if primary.kind == "x_topics":
            return "X topics"
        if primary.kind == "newsclip":
            return "News"
        if primary.kind == "newsletter":
            return "Newsletters"
        if primary.kind == "xai_web":
            return "Web"
        return ""

    def _effective_cadence_label(b: BriefDefinition, item: dict[str, Any], tz: str) -> str:
        is_external = b.is_external()
        is_immediate = b.schedule.mode == "immediate"
        slot_mode = str(item.get("slot_mode") or "all")
        parts: list[str] = []
        if b.schedule.cadence_labels and slot_mode in b.schedule.cadence_labels:
            if slot_mode == "all" and b.schedule.schedule_label:
                parts.append(b.schedule.schedule_label)
            else:
                parts.append(b.schedule.cadence_labels[slot_mode])
        elif b.schedule.schedule_label:
            parts.append(b.schedule.schedule_label)
        elif is_external and is_immediate:
            parts.append("Event-driven")
        elif is_immediate:
            parts.append(f"As episodes finish (every {b.schedule.poll_interval_minutes} min)")
        else:
            active_slots = b.schedule.slots
            if slot_mode == "slot_a" and len(active_slots) >= 1:
                active_slots = [active_slots[0]]
            elif slot_mode == "slot_b" and len(active_slots) >= 2:
                active_slots = [active_slots[1]]
            formatted = [format_slot_local(s, b.schedule.timezone, tz) for s in active_slots]
            if len(formatted) >= 2:
                # Avoid repeating timezone suffix across both slots when identical.
                tz_parts = [f.rsplit(" ", 1) for f in formatted]
                if all(len(p) == 2 for p in tz_parts) and len({p[1] for p in tz_parts}) == 1:
                    times = ", ".join(p[0] for p in tz_parts)
                    parts.append(f"{times} {tz_parts[0][1]}")
                else:
                    parts.append(", ".join(formatted))
            elif formatted:
                parts.append(formatted[0])
        if item.get("weekdays_only") and b.schedule.show_weekdays_only:
            parts.append("Weekdays")
        return " · ".join(p for p in parts if p)

    _podcast_summary_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}

    async def _fetch_podcast_follow_summary(person_id: str) -> dict[str, Any] | None:
        if not settings.podcast.url and podcast_transport is None:
            return None
        clean_pid = person_id.strip()
        cache_key = clean_pid or "__anon__"
        now_mono = time.monotonic()
        if podcast_transport is None and cache_key in _podcast_summary_cache:
            expires_at, cached = _podcast_summary_cache[cache_key]
            if now_mono < expires_at:
                return cached
        params: dict[str, str] = {"person_id": clean_pid} if clean_pid else {}
        headers: dict[str, str] = {}
        if settings.podcast.bearer_token:
            headers["Authorization"] = f"Bearer {settings.podcast.bearer_token}"
        result: dict[str, Any] | None = None
        try:
            async with httpx.AsyncClient(
                base_url=(settings.podcast.url or "http://podcast.local").rstrip("/"),
                timeout=2.0,
                headers=headers,
                follow_redirects=False,
                transport=podcast_transport,
            ) as client:
                resp = await client.get("/api/follows/summary", params=params)
                resp.raise_for_status()
                body = resp.json()
            if (
                isinstance(body, dict)
                and body.get("ok") is True
                and body.get("follows_enabled") is True
            ):
                result = body
        except (httpx.HTTPError, ValueError) as exc:
            _LOGGER.warning("podcast.follow_summary_ui_error err=%s", str(exc)[:160])
        if podcast_transport is None:
            _podcast_summary_cache[cache_key] = (now_mono + 15.0, result)
        return result

    def _render_briefs_view(
        person: dict[str, Any],
        viewer_groups: frozenset[str],
        *,
        podcast_follow_summary: dict[str, Any] | None = None,
    ) -> str:
        sub = str(person["subject"])
        tz = str(person["timezone"] or "UTC")
        raw_email = str(person["email"] or "").strip()
        entries = store.list_briefs_for_person(sub, viewer_groups=viewer_groups)

        brief_ids = [item["brief"].id for item in entries]
        gauge_ids = [
            item["brief"].id for item in entries if item["brief"].archetype == Archetype.GAUGE
        ]
        overview = store.brief_overview_metadata(
            sub,
            brief_ids,
            gauge_brief_ids=gauge_ids,
            viewer_groups=viewer_groups,
        )
        sample_brief_ids = store.brief_ids_with_samples()

        def _is_brief_paused(item: dict[str, Any]) -> bool:
            return is_pause_active(item.get("pause_until"), tz)

        active_count = sum(
            1
            for item in entries
            if item["subscribed"] and item["sub_enabled"] and not _is_brief_paused(item)
        )
        paused_count = sum(
            1
            for item in entries
            if item["subscribed"] and item["sub_enabled"] and _is_brief_paused(item)
        )
        total_issues = sum(
            int(overview.get(item["brief"].id, {}).get("issue_count") or 0)
            for item in entries
            if item["sub_enabled"] or item["brief"].owner_sub == sub
        )
        used_calls = store.daily_source_calls_used(sub)
        budget = settings.quotas.daily_source_call_budget
        global_pause = str(person.get("global_pause_until") or "").strip()
        global_pause_active = is_pause_active(global_pause, tz)
        rev = int(person["revision"])

        status_pills: list[str] = []
        if active_count:
            status_pills.append(badge(f"{active_count} active", "ok"))
        elif paused_count:
            status_pills.append(badge(f"{paused_count} paused", "warn"))
        else:
            status_pills.append(badge("No active briefs", "neutral"))
        if paused_count and active_count:
            status_pills.append(badge(f"{paused_count} paused", "warn"))
        if total_issues > 0:
            lbl = "1 issue" if total_issues == 1 else f"{total_issues} issues"
            status_pills.append(
                f'<a class="badge bad badge-link" href="/?view=history&amp;scope=issues">{html.escape(lbl)} →</a>'
            )

        clear_pause_form = (
            '<form class="inline-form" method="post" action="/connections/settings" data-async="reload">'
            f'<input type="hidden" name="revision" value="{rev}">'
            '<input type="hidden" name="global_pause_until" value="">'
            '<button type="submit" class="button secondary btn-xs">Clear pause</button>'
            "</form>"
            if global_pause_active
            else ""
        )
        global_pause_banner = (
            '<div class="callout warn briefs-pause-banner">'
            f"<p><b>Vacation pause until {html.escape(global_pause)}</b> — all scheduled email deliveries are paused.</p>"
            f"{clear_pause_form}"
            "</div>"
            if global_pause_active
            else ""
        )
        email_warn = (
            '<div class="callout warn"><p><b>Email not loaded from Pocket ID yet.</b> '
            '<a href="/connections/login">Sign in again</a> to refresh your email from Pocket ID.</p></div>'
            if not raw_email
            else ""
        )
        meta_bits: list[str] = []
        if raw_email:
            meta_bits.append(f"<b>{html.escape(raw_email)}</b>")
            meta_bits.append(f"{html.escape(tz)} · from Pocket ID")
        else:
            meta_bits.append(f"{html.escape(tz)} · from Pocket ID")
        meta_bits.append(f"Daily source calls: {used_calls} / {budget}")

        pause_popover = (
            '<details class="pause-popover">'
            '<summary class="button secondary btn-sm">Vacation pause</summary>'
            '<div class="pause-popover-panel">'
            '<form method="post" action="/connections/settings" data-async="reload">'
            f'<input type="hidden" name="revision" value="{rev}">'
            '<div class="stack">'
            '<div class="field"><label for="global-pause">Pause all briefs until</label>'
            f'<input id="global-pause" type="date" name="global_pause_until" value="{html.escape(global_pause if global_pause_active else "", quote=True)}"></div>'
            '<div class="form-error" role="alert"></div>'
            '<div class="actions"><button type="submit" class="button btn-sm">Save pause</button></div>'
            "</div></form>"
            f"{clear_pause_form}"
            "</div></details>"
        )

        utility_bar = (
            '<header class="briefs-bar">'
            '<div class="briefs-bar-left">'
            '<div class="briefs-bar-title">'
            "<h1>Briefs</h1>"
            f'<div class="briefs-bar-pills">{"".join(status_pills)}</div>'
            "</div>"
            f'<p class="briefs-bar-meta muted small">{" · ".join(meta_bits)}</p>'
            "</div>"
            '<div class="briefs-bar-actions">'
            f"{pause_popover}"
            '<a class="button btn-sm" href="/?view=new">+ New brief</a>'
            "</div>"
            "</header>"
            f"{global_pause_banner}"
            f"{email_warn}"
        )

        def _render_brief_row(item: dict[str, Any], *, is_off_group: bool = False) -> str:
            b: BriefDefinition = item["brief"]
            bmeta = overview.get(b.id) or {}
            latest = bmeta.get("latest_run")
            latest_rendered = bmeta.get("latest_rendered")
            sh_map: dict[str, dict[str, Any]] = bmeta.get("source_health") or {}
            gauge_pts: list[dict[str, Any]] = bmeta.get("gauge_points") or []

            is_external = b.is_external()
            is_immediate = b.schedule.mode == "immediate"
            sub_enabled = bool(item["sub_enabled"])
            paused_active = sub_enabled and _is_brief_paused(item)

            latest_failed = bool(latest and str(latest.get("state") or "") == "failed")
            deliv_failed = bool(
                latest and str(latest.get("delivery_state") or "") in {"failed", "possibly_sent"}
            )
            failing_sources = [
                k for k, v in sh_map.items() if int(v.get("consecutive_errors") or 0) >= 2
            ]
            degraded_sources = [
                k
                for k, v in sh_map.items()
                if int(v.get("consecutive_errors") or 0) >= 1
                or int(v.get("consecutive_quiet") or 0) >= 6
            ]

            if not sub_enabled:
                dot_tone = "neutral"
                dot_title = "Off"
            elif latest_failed or deliv_failed:
                dot_tone = "bad"
                dot_title = "Delivery failed" if deliv_failed else "Latest run failed"
            elif paused_active or failing_sources:
                dot_tone = "warn"
                dot_title = (
                    f"Paused until {item['pause_until']}"
                    if paused_active
                    else f"{len(failing_sources)} failing source(s)"
                )
            else:
                dot_tone = "ok"
                dot_title = "Active"

            slots_str = (
                ""
                if is_immediate
                else ", ".join(
                    f"{s.label} {format_slot_local(s, b.schedule.timezone, tz)}"
                    for s in b.schedule.slots
                )
            )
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

            source_chip = _human_source_chip(b)
            cadence_str = _effective_cadence_label(b, item, tz)
            att_count = int((latest_rendered or {}).get("attachment_count") or 0)

            top_badges: list[str] = []
            if source_chip:
                top_badges.append(f'<span class="meta-tag">{html.escape(source_chip)}</span>')
            if paused_active:
                top_badges.append(badge(f"Paused until {item['pause_until']}", "warn"))
            if deliv_failed:
                top_badges.append(badge("Delivery failed", "bad"))
            elif latest_failed:
                top_badges.append(badge("Latest run failed", "bad"))
            elif failing_sources:
                n_fail = len(failing_sources)
                top_badges.append(
                    badge(f"{n_fail} failing source" + ("s" if n_fail != 1 else ""), "warn")
                )

            lr_href = ""
            lr_age = ""
            lr_local = ""
            headline_html = ""
            if latest_rendered:
                lr_id = str(latest_rendered["run_id"])
                lr_href = _history_url(
                    scope="previews" if latest_rendered.get("trigger") == "preview" else "digests",
                    brief=b.slug,
                    run=lr_id,
                )
                _, _, lr_local = format_local_datetime(
                    str(latest_rendered.get("created_at") or ""), tz
                )
                lr_age = format_relative_age(str(latest_rendered.get("created_at") or ""))
                preview_row = {
                    **latest_rendered,
                    "brief_title": b.title,
                    "archetype": b.archetype.value,
                    "run_state": latest_rendered.get("state"),
                }
                lead, _, _ = _extract_run_preview(preview_row)
                if b.archetype == Archetype.GAUGE and latest_rendered.get("gauge_state"):
                    g_state = str(latest_rendered["gauge_state"])
                    g_dir = str(latest_rendered.get("gauge_direction") or "")
                    g_tone = _gauge_tone(g_state, b.editorial.gauge_labels)
                    g_arrow = _gauge_arrow(g_dir, b.editorial.gauge_direction_labels)
                    g_badge_tone = {"high": "bad", "low": "ok", "mid": "warn"}[g_tone]
                    spark_html = ""
                    if gauge_pts:
                        bars = "".join(
                            f'<span class="spark-bar spark-{_gauge_tone(str(p.get("gauge_state") or ""), b.editorial.gauge_labels)}" aria-hidden="true"></span>'
                            for p in gauge_pts[-10:]
                        )
                        spark_html = f'<span class="row-spark" aria-hidden="true">{bars}</span>'
                    clean_lead = lead
                    if clean_lead.upper().startswith(f"{g_state.upper()} · "):
                        clean_lead = clean_lead[len(g_state) + 3 :].strip()
                    headline_html = (
                        '<div class="signal-headline signal-gauge-line">'
                        f"{badge(f'{g_state.upper()} {g_arrow}', g_badge_tone)}"
                        f"{spark_html}"
                        f'<span class="signal-lead-text">{html.escape(clean_lead)}</span>'
                        "</div>"
                    )
                else:
                    headline_html = (
                        f'<p class="signal-headline">{html.escape(lead or b.description)}</p>'
                    )
                if is_off_group and b.description:
                    headline_html += (
                        f'<p class="signal-desc muted small">{html.escape(b.description)}</p>'
                    )
            else:
                desc_text = b.description or b.editorial.focus or "No runs yet."
                headline_html = f'<p class="signal-desc muted small">{html.escape(desc_text)}</p>'

            att_html = (
                f'<span class="item-att" title="{att_count} attachment(s)">📎</span>'
                if att_count > 0
                else ""
            )
            cadence_html = (
                f'<span class="signal-cadence muted small">{html.escape(cadence_str)}</span>'
                if cadence_str
                else ""
            )
            top_line = (
                '<div class="signal-top">'
                f'<i class="status-dot dot-{dot_tone}" title="{html.escape(dot_title, quote=True)}"></i>'
                f'<span class="signal-title">{html.escape(b.title)}</span>'
                f"{''.join(top_badges)}"
                f"{att_html}"
                f"{cadence_html}"
                "</div>"
            )
            if lr_href:
                main_block = (
                    f'<a class="signal-main" href="{html.escape(lr_href, quote=True)}">'
                    f"{top_line}{headline_html}</a>"
                )
            else:
                main_block = f'<div class="signal-main">{top_line}{headline_html}</div>'

            aside_bits: list[str] = []
            if lr_age:
                aside_bits.append(
                    f'<span class="signal-age muted small" title="{html.escape(lr_local, quote=True)}">{html.escape(lr_age)}</span>'
                )
            elif not latest_rendered:
                aside_bits.append('<span class="signal-age muted small">No runs yet</span>')
            if lr_href:
                aside_bits.append(
                    f'<a class="button quiet btn-xs signal-read-link" href="{html.escape(lr_href, quote=True)}">Read latest →</a>'
                )
            elif is_external and b.id in sample_brief_ids:
                aside_bits.append(
                    f'<a class="button secondary btn-xs" href="/connections/briefs/{html.escape(b.id, quote=True)}/sample">Preview</a>'
                )
            elif not is_external:
                aside_bits.append(
                    f'<button type="button" class="button secondary btn-xs" data-preview-brief="{html.escape(b.id, quote=True)}">Preview</button>'
                )
            if b.visibility == Visibility.PERSONAL:
                aside_bits.append(
                    f'<a class="button secondary btn-xs" href="/?view=edit&amp;id={html.escape(b.id, quote=True)}">Edit</a>'
                )

            next_enabled = "0" if sub_enabled else "1"
            toggle_label = f"Turn off {b.title}" if sub_enabled else f"Turn on {b.title}"
            aside_bits.append(
                '<form class="inline-form" method="post" action="/connections/subscription" data-async="reload">'
                f'<input type="hidden" name="brief_id" value="{html.escape(b.id, quote=True)}">'
                '<input type="hidden" name="mode" value="toggle">'
                f'<input type="hidden" name="enabled" value="{next_enabled}">'
                f'<button type="submit" class="toggle-switch{" is-on" if sub_enabled else ""}" '
                f'role="switch" aria-checked="{"true" if sub_enabled else "false"}" '
                f'aria-label="{html.escape(toggle_label, quote=True)}" '
                f'title="{html.escape(toggle_label, quote=True)}">'
                '<span class="toggle-thumb" aria-hidden="true"></span>'
                "</button></form>"
            )

            health_block = ""
            if degraded_sources:
                chips = "".join(
                    f'<span class="chip">{html.escape(k)} {_health_pill(sh_map.get(k))}</span>'
                    for k in degraded_sources[:12]
                )
                health_block = f'<div class="row-health"><span class="muted small">Source health:</span><div class="chips">{chips}</div></div>'

            desc_in_opts = (
                f'<p class="muted small row-opts-desc">{html.escape(b.description)}</p>'
                if b.description
                else ""
            )
            history_in_opts = f'<a class="button secondary btn-sm" href="{html.escape(_history_url(brief=b.slug), quote=True)}">All history</a>'
            options_drawer = (
                '<details class="card-options row-options">'
                "<summary>Delivery options</summary>"
                '<div class="row-options-body">'
                f"{desc_in_opts}"
                f"{health_block}"
                '<form method="post" action="/connections/subscription" data-async="reload">'
                f'<input type="hidden" name="brief_id" value="{html.escape(b.id, quote=True)}">'
                '<div class="stack">'
                '<label class="check"><input type="checkbox" name="enabled"'
                + (" checked" if sub_enabled else "")
                + f"> <b>{enable_label}</b></label>"
                + slot_radios
                + weekdays_control
                + skip_quiet_control
                + '<div class="field"><label>Pause until (optional)</label>'
                + f'<input type="date" name="pause_until" value="{html.escape(item["pause_until"] if paused_active else "", quote=True)}"></div>'
                + '<div class="form-error" role="alert"></div>'
                + '<div class="actions">'
                + '<button type="submit" class="button btn-sm">Save</button>'
                + history_in_opts
                + "</div>"
                + "</div></form></div></details>"
            )

            follow_pill_html = ""
            if (
                b.visibility == Visibility.CURATED
                and b.primary_source.kind == "podcast"
                and podcast_follow_summary is not None
                and podcast_follow_summary.get("follows_enabled") is True
            ):
                total_library = int(podcast_follow_summary.get("total_library") or 0)
                viewer_pid = str(person.get("person_id") or "").strip()
                raw_by_person = podcast_follow_summary.get("by_person")
                pinfo = (
                    raw_by_person.get(viewer_pid)
                    if (viewer_pid and isinstance(raw_by_person, dict))
                    else None
                )
                followed_count = (
                    int(pinfo.get("followed_count") or 0) if isinstance(pinfo, dict) else 0
                )
                raw_pod_url = str(
                    podcast_follow_summary.get("podcasts_url") or settings.podcast.public_url or ""
                ).strip()
                pod_link = (
                    f' · <a href="{html.escape(raw_pod_url, quote=True)}" '
                    'target="_blank" rel="noopener noreferrer">Manage podcasts ↗</a>'
                    if is_safe_http_url(raw_pod_url)
                    else ""
                )
                if followed_count > 0:
                    follow_pill_html = (
                        '<div class="signal-follow-bar">'
                        f'<span class="badge neutral signal-follow-pill">'
                        f"Following {followed_count} of {total_library} shows{pod_link}</span>"
                        "</div>"
                    )
                else:
                    follow_pill_html = (
                        '<div class="signal-follow-bar">'
                        f'<span class="badge warn signal-follow-pill">'
                        f"Following 0 of {total_library} shows — won't email until you follow a show{pod_link}</span>"
                        "</div>"
                    )

            return (
                f'<article class="signal-row{" is-off" if is_off_group else ""}" id="brief-{html.escape(b.slug, quote=True)}">'
                '<div class="signal-row-head">'
                f"{main_block}"
                f'<div class="signal-aside">{"".join(aside_bits)}</div>'
                "</div>"
                f"{follow_pill_html}"
                '<div class="preview-slot" aria-live="polite" hidden></div>'
                f"{options_drawer}"
                "</article>"
            )

        curated_active: list[str] = []
        curated_off: list[str] = []
        personal_rows: list[str] = []
        for item in entries:
            b = item["brief"]
            if b.visibility == Visibility.CURATED:
                if item["sub_enabled"]:
                    curated_active.append(_render_brief_row(item, is_off_group=False))
                else:
                    curated_off.append(_render_brief_row(item, is_off_group=True))
            else:
                personal_rows.append(_render_brief_row(item, is_off_group=not item["sub_enabled"]))

        sections: list[str] = []
        if curated_active:
            sections.append(
                '<section class="section">'
                f'<div class="section-head"><h2>Active <span class="section-count">{len(curated_active)}</span></h2></div>'
                f'<div class="panel signal-list">{"".join(curated_active)}</div>'
                "</section>"
            )
        if curated_off:
            sections.append(
                '<section class="section">'
                f'<div class="section-head"><h2>Available <span class="section-count">{len(curated_off)}</span></h2></div>'
                f'<div class="panel signal-list signal-list-muted">{"".join(curated_off)}</div>'
                "</section>"
            )
        if not curated_active and not curated_off:
            sections.append(
                '<section class="section"><div class="section-head"><h2>Curated Briefs</h2></div>'
                '<p class="muted small">No curated briefs configured.</p></section>'
            )

        if personal_rows:
            sections.append(
                '<section class="section">'
                f'<div class="section-head"><h2>Personal Briefs <span class="section-count">{len(personal_rows)}</span></h2></div>'
                f'<div class="panel signal-list">{"".join(personal_rows)}</div>'
                "</section>"
            )
        else:
            sections.append(
                '<div class="personal-empty muted small">'
                "<span>Personal briefs: none yet.</span>"
                '<a href="/?view=new">Draft one with the AI Brief Builder →</a>'
                "</div>"
            )

        preview_modal = '<div id="preview-output" class="panel" hidden></div>'
        return utility_bar + "".join(sections) + preview_modal

    def _render_editor_view(
        person: dict[str, Any],
        brief: BriefDefinition | None,
        *,
        current_suite: Suite | None = None,
    ) -> str:
        is_edit = brief is not None
        sub = str(person["subject"])
        tz = brief.schedule.timezone if brief else str(person["timezone"] or "UTC")
        title_val = brief.title if brief else ""
        desc_val = brief.description if brief else ""
        arch_val = brief.archetype.value if brief else Archetype.TOPIC.value
        ed = brief.editorial if brief else EditorialConfig()
        lookback_val = brief.lookback_days if brief else 2
        slot_a_hour = (
            brief.schedule.slots[0].hour if brief and len(brief.schedule.slots) >= 1 else 8
        )
        slot_b_hour = (
            brief.schedule.slots[1].hour if brief and len(brief.schedule.slots) >= 2 else None
        )
        day_pattern = brief.schedule.day_pattern.value if brief else DayPattern.DAILY.value
        delivery_mode_val = brief.schedule.mode if brief else "slots"
        attach_transcript_val = brief.schedule.attach_transcript if brief else True
        has_person_id = bool(str(person.get("person_id") or "").strip())
        used_calls = store.daily_source_calls_used(sub)
        daily_budget = settings.quotas.daily_source_call_budget

        newsclip_connect_url = ""
        if current_suite is not None:
            for link in current_suite.links:
                if "newsclip" in link.label.lower() or "newsclip" in link.url.lower():
                    newsclip_connect_url = link.url
                    break

        personal_kinds = [k for k, m in SOURCE_KIND_META.items() if m.get("personal_allowed")]
        initial_sources: list[dict[str, Any]] = (
            [s.model_dump(mode="json") for s in brief.sources]
            if brief is not None
            else [
                {
                    "kind": "newsclip",
                    "handles": [],
                    "query_template": "latest substantive posts from @{handle}",
                    "queries": [{"key": "q1", "query": "", "is_counter_evidence": False}],
                    "excluded_handles": ["grok"],
                    "providers": [],
                    "shows": [],
                    "enable_image_understanding": True,
                }
            ]
        )
        active_kinds = {str(s.get("kind") or "") for s in initial_sources}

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
        if brief is not None and len(brief.sources) > 1:
            extra_labels = ", ".join(html.escape(s.kind) for s in brief.sources[1:])
            extra_sources_note = (
                '<div class="callout info">'
                f"<p>Multi-source brief: 1 primary + {len(brief.sources) - 1} additional source(s) "
                f"(<b>{extra_labels}</b>) — edit or remove any source card below.</p></div>"
            )

        def _render_newsclip_chips(selected: set[str]) -> str:
            paywalled_btns = "".join(
                f'<button type="button" class="pill-btn{" active" if key in selected else ""}" '
                f'data-newsclip-provider="{html.escape(key, quote=True)}" '
                f'aria-pressed="{"true" if key in selected else "false"}">{html.escape(lbl)}</button>'
                for key, lbl in NEWSCLIP_PROVIDER_GROUPS["paywalled"]
            )
            open_btns = "".join(
                f'<button type="button" class="pill-btn{" active" if key in selected else ""}" '
                f'data-newsclip-provider="{html.escape(key, quote=True)}" '
                f'aria-pressed="{"true" if key in selected else "false"}">{html.escape(lbl)}</button>'
                for key, lbl in NEWSCLIP_PROVIDER_GROUPS["open"]
            )
            nc_link = (
                f' · <a href="{html.escape(newsclip_connect_url, quote=True)}" target="_blank" rel="noopener noreferrer">Manage Newsclip logins ↗</a>'
                if newsclip_connect_url
                else ""
            )
            pid_warn = (
                '<div class="callout warn small"><p><b>Newsclip requires <code>person_id</code> on your profile.</b> '
                '<a href="/connections/login">Sign in again</a> via Pocket ID if Newsclip searches fail.</p></div>'
                if not has_person_id
                else ""
            )
            return (
                f"{pid_warn}"
                '<div class="nc-group"><div class="group-lbl">Paywalled (uses your Newsclip login)'
                f'{nc_link}</div><div class="pill-row">{paywalled_btns}</div></div>'
                '<div class="nc-group"><div class="group-lbl">Open wire &amp; press</div>'
                f'<div class="pill-row">{open_btns}</div></div>'
                '<p class="muted small">Leave all unchecked to search every connected Newsclip provider.</p>'
            )

        def _render_query_rows(queries_list: list[dict[str, Any]], *, kind: str) -> str:
            placeholder_map = {
                "newsclip": "e.g. TSMC Arizona capex",
                "xai_web": "e.g. Primary-source announcements on CoWoS capacity and HBM4 supply",
                "x_topics": "e.g. Firsthand GPU rental pricing and lead-time reports",
                "podcast": "Optional 1–2 word keyword (e.g. Nvidia) — leave blank for all episodes",
                "newsletter": "Optional FTS5 keyword filter (e.g. ServiceNow) — leave blank for all recent issues",
            }
            ph = placeholder_map.get(kind, "Search query")
            rows_src = queries_list or (
                [{"key": "q1", "query": "", "is_counter_evidence": False}]
                if kind not in {"podcast", "newsletter"}
                else []
            )
            rows_html = []
            for idx, q in enumerate(rows_src, start=1):
                qkey = str(q.get("key") or f"q{idx}")
                qtext = str(q.get("query") or "")
                is_cnt = bool(q.get("is_counter_evidence"))
                rows_html.append(
                    '<div class="query-row" data-query-row="true">'
                    f'<input type="hidden" data-q-key value="{html.escape(qkey, quote=True)}">'
                    f'<input type="text" data-q-text value="{html.escape(qtext, quote=True)}" placeholder="{html.escape(ph, quote=True)}">'
                    '<label class="check counter-check" data-gauge-only'
                    + (" hidden" if arch_val != "gauge" else "")
                    + '><input type="checkbox" data-q-counter'
                    + (" checked" if is_cnt else "")
                    + "> Counter</label>"
                    '<button type="button" class="button secondary btn-xs" data-remove-query aria-label="Remove query">×</button>'
                    "</div>"
                )
            return (
                '<div class="query-list" data-query-list>'
                + "".join(rows_html)
                + '</div><div><button type="button" class="button secondary btn-xs" data-add-query>+ Add query</button></div>'
            )

        def _render_source_card(src: dict[str, Any]) -> str:
            kind = str(src.get("kind") or "newsclip")
            meta = SOURCE_KIND_META.get(kind, SOURCE_KIND_META["newsclip"])
            short_lbl = str(meta.get("short_label") or kind)
            hint = str(meta.get("query_hint") or "")
            body_parts: list[str] = []
            if kind == "newsclip":
                sel_provs = {str(p).lower() for p in (src.get("providers") or [])}
                body_parts.append(_render_newsclip_chips(sel_provs))
                body_parts.append(
                    f'<div class="group-lbl">Search queries <span class="hint-inline">— {html.escape(hint)}</span></div>'
                )
                body_parts.append(_render_query_rows(list(src.get("queries") or []), kind=kind))
            elif kind in {"xai_web", "x_topics"}:
                body_parts.append(
                    f'<div class="group-lbl">Research queries <span class="hint-inline">— {html.escape(hint)}</span></div>'
                )
                body_parts.append(_render_query_rows(list(src.get("queries") or []), kind=kind))
                if kind == "x_topics":
                    excl = ", ".join(src.get("excluded_handles") or ["grok"])
                    body_parts.append(
                        '<details class="card-advanced"><summary>Excluded handles</summary>'
                        f'<div class="field"><input type="text" data-src-excluded value="{html.escape(excl, quote=True)}" placeholder="grok"></div></details>'
                    )
            elif kind == "podcast":
                shows_txt = "\n".join(src.get("shows") or [])
                body_parts.append(
                    '<div class="field"><label>Podcast shows (optional)</label>'
                    f'<textarea rows="2" data-src-shows placeholder="Leave blank for all shows — partial names match (e.g. Acquired, BG2)">{html.escape(shows_txt)}</textarea></div>'
                )
                body_parts.append(
                    f'<div class="group-lbl">Keyword filter (optional) <span class="hint-inline">— {html.escape(hint)}</span></div>'
                )
                body_parts.append(_render_query_rows(list(src.get("queries") or []), kind=kind))
                body_parts.append(
                    '<div class="row-2">'
                    '<div class="field"><label>Podcast delivery mode</label>'
                    "<select data-src-delivery-mode>"
                    f'<option value="slots"{" selected" if delivery_mode_val == "slots" else ""}>Scheduled digest (AM/PM slots)</option>'
                    f'<option value="immediate"{" selected" if delivery_mode_val == "immediate" else ""}>Per-episode as ready (sole podcast source)</option>'
                    "</select></div>"
                    '<label class="check"><input type="checkbox" data-src-attach-transcript'
                    + (" checked" if attach_transcript_val else "")
                    + "> Attach cleaned transcript (per-episode mode)</label>"
                    "</div>"
                )
            elif kind == "newsletter":
                pubs_txt = "\n".join(src.get("publications") or [])
                body_parts.append(
                    '<div class="field"><label>Publications / senders (optional)</label>'
                    f'<textarea rows="2" data-src-publications placeholder="Leave blank for all newsletters — partial names/emails match (e.g. Example Digest, Research Note)">{html.escape(pubs_txt)}</textarea></div>'
                )
                body_parts.append(
                    f'<div class="group-lbl">Keyword filter (optional) <span class="hint-inline">— {html.escape(hint)}</span></div>'
                )
                body_parts.append(_render_query_rows(list(src.get("queries") or []), kind=kind))
            elif kind == "x_handles":
                handles_txt = "\n".join(src.get("handles") or [])
                tmpl = str(src.get("query_template") or "latest substantive posts from @{handle}")
                body_parts.append(
                    f'<div class="field"><label>X Handles <span class="hint-inline">— {html.escape(hint)}</span></label>'
                    f'<textarea rows="4" data-src-handles placeholder="handle1&#10;handle2">{html.escape(handles_txt)}</textarea></div>'
                )
                body_parts.append(
                    '<details class="card-advanced"><summary>Per-handle query template</summary>'
                    f'<div class="field"><input type="text" data-src-template value="{html.escape(tmpl, quote=True)}"></div></details>'
                )
            rm_hidden = " hidden" if len(initial_sources) <= 1 else ""
            return (
                f'<div class="source-card" data-source-card="{html.escape(kind, quote=True)}">'
                '<div class="source-card-head">'
                f'<div class="source-card-title"><h3>{html.escape(short_lbl)}</h3>'
                '<span class="meta-tag" data-source-count></span></div>'
                f'<button type="button" class="button secondary btn-xs" data-remove-source{rm_hidden}>Remove</button>'
                "</div>" + "".join(body_parts) + "</div>"
            )

        builder_panel = ""
        if not is_edit:
            builder_source_pills = (
                '<button type="button" class="pill-btn active" data-builder-source="auto" aria-pressed="true">Auto</button>'
                + "".join(
                    f'<button type="button" class="pill-btn" data-builder-source="{html.escape(k, quote=True)}" aria-pressed="false">'
                    f"{html.escape(str(SOURCE_KIND_META[k]['short_label']))}</button>"
                    for k in personal_kinds
                )
            )
            recipe_pills = "".join(
                f'<button type="button" class="pill-btn recipe" data-recipe="{key}">{html.escape(lbl)}</button>'
                for key, lbl in (
                    ("financial_press", "Financial Press Watch"),
                    ("podcast_digest", "Podcast Digest"),
                    ("signal_gauge", "Signal Gauge"),
                    ("x_accounts", "X Accounts"),
                )
            )
            builder_panel = (
                '<article class="panel builder-panel">'
                f'<div class="card-head"><h2>AI Brief Builder</h2>{badge("Multi-source", "info")}</div>'
                '<p class="muted small">Describe what you want to track and optionally pick which sources to use — or click a starter recipe to pre-fill the composer below.</p>'
                '<form id="builder-form" method="post" action="/connections/builder">'
                '<div class="stack">'
                '<div class="field"><label for="builder-goal">What do you want to monitor?</label>'
                '<textarea id="builder-goal" name="goal" rows="2" placeholder="e.g. Semiconductor export controls and TSMC capex across financial press and podcasts"></textarea></div>'
                '<div class="builder-row"><span class="group-lbl">Sources</span>'
                f'<div class="pill-row" role="group" aria-label="Preferred sources">{builder_source_pills}</div></div>'
                '<div id="builder-preferred-inputs"></div>'
                '<div class="builder-row"><span class="group-lbl">Starters</span>'
                f'<div class="pill-row" role="group" aria-label="Starter recipes">{recipe_pills}</div></div>'
                '<details class="card-advanced"><summary>Optional seeds (@handles, publications, or shows)</summary>'
                '<div class="field"><input id="builder-handles" name="seed_handles" type="text" placeholder="e.g. @SemiAnalysis_, Acquired, FT"></div></details>'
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

        source_tiles_html = "".join(
            f'<button type="button" class="src-tile{" selected" if k in active_kinds else ""}" '
            f'data-source-tile="{html.escape(k, quote=True)}" '
            f'aria-pressed="{"true" if k in active_kinds else "false"}">'
            f"<b>{html.escape(str(SOURCE_KIND_META[k]['short_label']))}</b>"
            f"<span>{html.escape(str(SOURCE_KIND_META[k]['description']))}</span></button>"
            for k in personal_kinds
        )
        source_cards_html = "".join(_render_source_card(s) for s in initial_sources)

        arch_cards = "".join(
            f'<button type="button" class="arch-card{" active" if arch_val == v else ""}" '
            f'data-arch-card="{v}" aria-pressed="{"true" if arch_val == v else "false"}">'
            f"<b>{html.escape(lbl)}</b><span>{html.escape(sub_lbl)}</span></button>"
            for v, lbl, sub_lbl in (
                ("topic", "Topic Digest", "Executive summary, key themes & notable takes"),
                ("gauge", "Signal Gauge", "3-state dial + explicit counter-evidence"),
                ("people_themes", "People & Themes", "Per-account digest (best for X Accounts)"),
            )
        )
        day_opts = "".join(
            f'<option value="{v}"' + (" selected" if day_pattern == v else "") + f">{lbl}</option>"
            for v, lbl in [
                ("daily", "Every day (7 days)"),
                ("weekdays", "Weekdays only (Mon–Fri)"),
                ("market_week", "Market week (Sun PM – Fri PM)"),
            ]
        )
        g_high, g_mid, g_low = ed.gauge_labels
        composer_meta = json.dumps(
            {
                "maxQueries": settings.quotas.max_queries_per_brief,
                "maxHandles": settings.quotas.max_handles_per_brief,
                "dailyUsed": used_calls,
                "dailyBudget": daily_budget,
                "hasPersonId": has_person_id,
                "newsclipConnectUrl": newsclip_connect_url,
                "newsclipGroups": {
                    grp: [{"key": k, "label": lbl} for k, lbl in items]
                    for grp, items in NEWSCLIP_PROVIDER_GROUPS.items()
                },
                "sourceMeta": {
                    k: {
                        "shortLabel": SOURCE_KIND_META[k]["short_label"],
                        "queryHint": SOURCE_KIND_META[k]["query_hint"],
                        "defaultLookback": SOURCE_KIND_META[k]["default_lookback_days"],
                    }
                    for k in personal_kinds
                },
            }
        )
        submit_actions = (
            '<button type="submit" class="button">Save changes</button>'
            '<a class="button secondary" href="/?view=briefs">Cancel</a>'
            if is_edit
            else (
                '<button type="submit" name="run_preview" value="1" class="button">Create &amp; run preview</button>'
                '<button type="submit" class="button secondary">Create brief</button>'
                '<a class="button quiet" href="/?view=briefs">Cancel</a>'
            )
        )

        form_html = (
            f'<form id="brief-editor-form" method="post" action="{action}" '
            f'data-composer-config="{html.escape(composer_meta, quote=True)}" '
            f'data-initial-sources="{html.escape(json.dumps(initial_sources), quote=True)}">'
            f'<input type="hidden" id="b-sources-json" name="sources_json" value="">'
            f'<input type="hidden" id="b-arch" name="archetype" value="{html.escape(arch_val, quote=True)}">'
            f'<input type="hidden" id="b-dmode" name="delivery_mode" value="{html.escape(delivery_mode_val, quote=True)}">'
            f'<input type="hidden" id="b-attach" name="attach_transcript" value="{"on" if attach_transcript_val else ""}">'
            '<div class="stack">'
            # Step 1: Sources
            '<article class="panel">'
            '<div class="card-head"><h2>1. Sources</h2>'
            f'<span id="source-count-badge" class="muted small">{len(initial_sources)} of 5 sources</span></div>'
            f'<div class="source-picker" role="group" aria-label="Select sources">{source_tiles_html}</div>'
            f"{extra_sources_note}"
            f'<div id="source-cards" class="stack">{source_cards_html}</div>'
            '<div id="composer-quota" class="quota-bar">'
            f'<span>Queries: <b id="q-used">0</b> / {settings.quotas.max_queries_per_brief} · '
            f'Handles: <b id="h-used">0</b> / {settings.quotas.max_handles_per_brief}</span>'
            f'<span>Est. <b id="c-used">0</b> calls/run · Today: {used_calls} / {daily_budget}</span>'
            "</div>"
            "</article>"
            # Step 2: Format & Editorial
            '<article class="panel">'
            "<h2>2. Format &amp; Editorial</h2>"
            f'<div class="arch-grid" role="group" aria-label="Report archetype">{arch_cards}</div>'
            '<div id="people-warn" class="callout info small" hidden>'
            "<p><b>Tip:</b> People &amp; Themes works best with X Accounts. For Newsclip, Web Search, or Podcasts, Topic Digest usually reads cleaner.</p></div>"
            f'<div class="field"><label for="b-title">Title</label><input id="b-title" name="title" required value="{html.escape(title_val, quote=True)}" placeholder="e.g. Semis &amp; Export Controls Brief"></div>'
            f'<div class="field"><label for="b-desc">Short description</label><input id="b-desc" name="description" value="{html.escape(desc_val, quote=True)}" placeholder="One-line summary shown on your Briefs list"></div>'
            '<div class="field"><label for="b-focus">Editorial focus</label>'
            f'<textarea id="b-focus" name="focus" rows="2">{html.escape(ed.focus)}</textarea></div>'
            f'<div id="gauge-fields" class="stack"{" hidden" if arch_val != "gauge" else ""}>'
            '<div class="row-3">'
            f'<div class="field"><label for="b-gl-high">Gauge high label</label><input id="b-gl-high" name="gauge_label_high" value="{html.escape(g_high, quote=True)}"></div>'
            f'<div class="field"><label for="b-gl-mid">Gauge mid label</label><input id="b-gl-mid" name="gauge_label_mid" value="{html.escape(g_mid, quote=True)}"></div>'
            f'<div class="field"><label for="b-gl-low">Gauge low label</label><input id="b-gl-low" name="gauge_label_low" value="{html.escape(g_low, quote=True)}"></div>'
            "</div>"
            '<div class="field"><label for="b-grules">Gauge evidence rules</label>'
            f'<textarea id="b-grules" name="gauge_rules" rows="2">{html.escape(ed.gauge_rules)}</textarea></div>'
            "</div>"
            '<details class="card-advanced"><summary>Advanced editorial (signal bar, noise filter, jargon audience)</summary>'
            '<div class="stack">'
            '<div class="row-2">'
            f'<div class="field"><label for="b-signal">Top-signal bar</label><input id="b-signal" name="signal_bar" value="{html.escape(ed.signal_bar, quote=True)}"></div>'
            f'<div class="field"><label for="b-noise">Noise filter</label><input id="b-noise" name="noise_filter" value="{html.escape(ed.noise_filter, quote=True)}"></div>'
            "</div>"
            f'<div class="field"><label for="b-jargon">Jargon audience</label><input id="b-jargon" name="jargon_audience" value="{html.escape(ed.jargon_audience, quote=True)}"></div>'
            "</div></details>"
            "</article>"
            # Step 3: Schedule & Lookback
            '<article class="panel">'
            "<h2>3. Schedule &amp; Lookback</h2>"
            f'<div id="immediate-schedule-note" class="callout info small"{" hidden" if delivery_mode_val != "immediate" else ""}>'
            "<p>Delivered immediately as each matching podcast episode finishes processing.</p></div>"
            f'<div id="slot-schedule-fields" class="stack"{" hidden" if delivery_mode_val == "immediate" else ""}>'
            '<div class="row-3">'
            f'<div class="field"><label for="b-tz">Schedule timezone</label>{render_timezone_select(tz, field_id="b-tz", name="schedule_timezone")}</div>'
            f'<div class="field"><label for="b-h1">Primary fire hour</label>{render_hour_select(slot_a_hour, field_id="b-h1", name="slot_a_hour")}</div>'
            f'<div class="field"><label for="b-h2">Second fire hour (optional)</label>{render_hour_select(slot_b_hour, field_id="b-h2", name="slot_b_hour", allow_empty=True)}</div>'
            "</div>"
            '<div class="row-2">'
            f'<div class="field"><label for="b-days">Day pattern</label><select id="b-days" name="day_pattern">{day_opts}</select></div>'
            f'<div class="field"><label for="b-lookback">Lookback window (days)</label><input id="b-lookback" type="number" name="lookback_days" min="1" max="14" value="{lookback_val}"></div>'
            "</div>"
            "</div>"
            '<div class="form-error" role="alert"></div>'
            f'<div class="actions">{submit_actions}</div>'
            "</article>"
            "</div></form>"
            + (f'<article class="panel">{delete_block}</article>' if delete_block else "")
        )
        return builder_panel + health_html + form_html

    def _render_history_view(
        person: dict[str, Any],
        viewer_groups: frozenset[str],
        query_params: Any = None,
    ) -> str:
        sub = str(person["subject"])
        tz = str(person.get("timezone") or "UTC")
        qp = query_params or {}
        raw_scope = str(qp.get("scope") or "").strip().lower()
        brief_filter = str(qp.get("brief") or "").strip().lower()
        search_q = str(qp.get("q") or "").strip()
        requested_run = str(qp.get("run") or "").strip()
        subscribed_only = str(qp.get("subscribed") or "").strip().lower() in {"1", "true", "on"}
        try:
            days_raw = int(str(qp.get("days") or "0"))
        except ValueError:
            days_raw = 0
        days_filter = days_raw if days_raw in {7, 30, 90} else 0
        since_iso = (
            (datetime.now(timezone.utc) - timedelta(days=days_filter)).date().isoformat()
            if days_filter
            else None
        )
        try:
            offset = max(0, int(str(qp.get("offset") or "0")))
        except ValueError:
            offset = 0

        entries = store.list_briefs_for_person(sub, viewer_groups=viewer_groups)
        counts = store.count_history_scopes(
            sub,
            brief_slug=brief_filter or None,
            query=search_q or None,
            subscribed_only=subscribed_only,
            since=since_iso,
            viewer_groups=viewer_groups,
        )
        brief_by_slug = {item["brief"].slug: item["brief"] for item in entries}
        brief_by_id = {item["brief"].id: item["brief"] for item in entries}

        if raw_scope in {"digests", "previews", "issues", "emailed"}:
            scope = raw_scope
        elif (
            counts["digests"] == 0
            and counts["previews"] > 0
            and not brief_filter
            and not search_q
            and not subscribed_only
        ):
            scope = "previews"
        else:
            scope = "digests"

        # 1. Compact Gauge Ribbon(s) for any Gauge briefs visible to the user (scoped when brief_filter/subscribed_only is active).
        gauge_cards: list[str] = []
        for item in entries:
            b: BriefDefinition = item["brief"]
            if b.archetype != Archetype.GAUGE:
                continue
            if brief_filter and b.slug != brief_filter:
                continue
            if subscribed_only and not brief_filter and not item["sub_enabled"]:
                continue
            pts = store.gauge_history(b.id, viewer_sub=sub, viewer_groups=viewer_groups, limit=30)
            if not pts:
                continue
            latest = pts[-1]
            latest_state = str(latest.get("gauge_state") or "")
            latest_dir = str(latest.get("gauge_direction") or "")
            tone = _gauge_tone(latest_state, b.editorial.gauge_labels)
            arrow = _gauge_arrow(latest_dir, b.editorial.gauge_direction_labels)
            badge_tone = {"high": "bad", "low": "ok", "mid": "warn"}[tone]
            verdict = ""
            if latest.get("brief_json"):
                try:
                    verdict = str(
                        (json.loads(str(latest["brief_json"])).get("gauge") or {}).get("one_line")
                        or ""
                    ).strip()
                except json.JSONDecodeError:
                    verdict = ""
            if not verdict:
                verdict = _strip_subject_prefix(str(latest.get("subject") or ""), b.title)
            _, _, latest_local = format_local_datetime(str(latest.get("created_at") or ""), tz)
            # Build compact 14-point spark strip (pad leading slots lightly when sparse).
            display_pts = pts[-14:]
            pad = max(0, 12 - len(display_pts))
            spark_parts = ['<i class="spark-empty" aria-hidden="true"></i>' for _ in range(pad)]
            for p in display_pts:
                ptone = _gauge_tone(str(p.get("gauge_state") or ""), b.editorial.gauge_labels)
                pdate, _, plocal = format_local_datetime(str(p.get("created_at") or ""), tz)
                prid = str(p["run_id"])
                plabel = f"{pdate} · {str(p.get('gauge_state') or '').upper()} ({p.get('gauge_direction') or ''})"
                spark_parts.append(
                    f'<a class="spark-bar spark-{ptone}" '
                    f'href="{html.escape(_history_url(scope=scope, brief=brief_filter, q=search_q, days=days_filter, subscribed=subscribed_only, run=prid), quote=True)}" '
                    f'data-run-select="{html.escape(prid, quote=True)}" '
                    f'aria-label="{html.escape(b.title + ": " + plabel, quote=True)}" '
                    f'title="{html.escape(plocal + " · " + plabel, quote=True)}"></a>'
                )
            latest_rid = str(latest["run_id"])
            latest_href = _history_url(
                scope=scope,
                brief=brief_filter,
                q=search_q,
                days=days_filter,
                subscribed=subscribed_only,
                run=latest_rid,
            )
            gauge_cards.append(
                '<div class="gauge-ribbon">'
                '<div class="gauge-ribbon-left">'
                f"{badge(f'{latest_state.upper()} {arrow}', badge_tone)}"
                '<div class="gauge-ribbon-copy">'
                f'<a class="gauge-ribbon-title" href="{html.escape(latest_href, quote=True)}" '
                f'data-run-select="{html.escape(latest_rid, quote=True)}">{html.escape(b.title)}</a>'
                f'<p class="gauge-ribbon-verdict">{html.escape(verdict)}</p>'
                "</div></div>"
                '<div class="gauge-ribbon-right">'
                f'<div class="gauge-spark" role="group" aria-label="{html.escape(b.title, quote=True)} recent gauge readings">'
                f"{''.join(spark_parts)}</div>"
                f'<span class="gauge-ribbon-meta">{len(pts)}d · {html.escape(latest_local)}</span>'
                "</div></div>"
            )
        gauges_html = (
            f'<section class="gauge-ribbons" aria-label="Signal gauges">{"".join(gauge_cards)}</section>'
            if gauge_cards
            else ""
        )

        # 2. Fetch History runs for the selected scope/filter.
        page_size = 35
        runs, has_more = store.list_history_runs(
            sub,
            scope=scope,
            brief_slug=brief_filter or None,
            query=search_q or None,
            subscribed_only=subscribed_only,
            since=since_iso,
            limit=page_size,
            offset=offset,
            viewer_groups=viewer_groups,
        )

        # Pick selected run for the split reader pane.
        selected_run: dict[str, Any] | None = None
        if requested_run:
            selected_run = next((r for r in runs if str(r["run_id"]) == requested_run), None)
            if selected_run is None:
                try:
                    fetched = store.get_run(
                        requested_run, viewer_sub=sub, viewer_groups=viewer_groups
                    )
                except PermissionDeniedError:
                    fetched = None
                if fetched is not None:
                    deliv = store.get_delivery_for_run(requested_run, sub)
                    selected_run = {
                        **fetched,
                        "run_state": fetched["state"],
                        "has_html": 1 if fetched.get("rendered_html") else 0,
                        "delivery_state": deliv["state"] if deliv else None,
                        "delivery_error": deliv["error"] if deliv else "",
                        "recipient_email": deliv["recipient_email"] if deliv else "",
                        "sent_at": deliv["sent_at"] if deliv else None,
                        "attachments": store.list_run_attachments_meta(requested_run),
                        "is_active_issue": 1
                        if store.is_active_issue(
                            requested_run, person_sub=sub, viewer_groups=viewer_groups
                        )
                        else 0,
                    }
        if selected_run is None and runs:
            selected_run = next((r for r in runs if r.get("has_html")), runs[0])
        selected_id = str(selected_run["run_id"]) if selected_run else ""

        # 3. Build Left Rail (Search + Brief Select + Scope Tabs + Day-grouped Items).
        brief_opts = ['<option value="">All briefs</option>']
        sub_entries = [it for it in entries if it["sub_enabled"]]
        other_entries = [it for it in entries if not it["sub_enabled"]]

        def _brief_option(it: dict[str, Any]) -> str:
            b_opt: BriefDefinition = it["brief"]
            sel = " selected" if b_opt.slug == brief_filter else ""
            return f'<option value="{html.escape(b_opt.slug, quote=True)}"{sel}>{html.escape(b_opt.title)}</option>'

        if sub_entries and other_entries:
            brief_opts.append(
                '<optgroup label="Subscribed">'
                + "".join(_brief_option(it) for it in sub_entries)
                + "</optgroup>"
            )
            brief_opts.append(
                '<optgroup label="Other">'
                + "".join(_brief_option(it) for it in other_entries)
                + "</optgroup>"
            )
        else:
            brief_opts.extend(_brief_option(it) for it in entries)

        scope_tabs: list[tuple[str, str, int]] = [
            ("digests", "Digests", counts["digests"]),
            ("previews", "Previews", counts["previews"]),
        ]
        if counts["issues"] > 0 or scope == "issues":
            scope_tabs.append(("issues", "Issues", counts["issues"]))
        scope_links = "".join(
            f'<a class="scope-pill{" active" if key == scope else ""}{" tone-bad" if key == "issues" and cnt > 0 else ""}" '
            f'href="{html.escape(_history_url(scope=key, brief=brief_filter, q=search_q, days=days_filter, subscribed=subscribed_only), quote=True)}">'
            f"{html.escape(lbl)}"
            + (f' <span class="scope-count">{cnt}</span>' if cnt > 0 else "")
            + "</a>"
            for key, lbl, cnt in scope_tabs
        )
        days_links = "".join(
            f'<a class="days-pill{" active" if dval == days_filter else ""}" '
            f'href="{html.escape(_history_url(scope=scope, brief=brief_filter, q=search_q, days=dval, subscribed=subscribed_only), quote=True)}">'
            f"{dlbl}</a>"
            for dval, dlbl in ((7, "7d"), (30, "30d"), (90, "90d"), (0, "All"))
        )
        sub_toggle_href = _history_url(
            scope=scope,
            brief=brief_filter,
            q=search_q,
            days=days_filter,
            subscribed=not subscribed_only,
        )
        sub_toggle_link = (
            f'<a class="days-pill days-pill-toggle{" active" if subscribed_only else ""}" '
            f'href="{html.escape(sub_toggle_href, quote=True)}"'
            + (' aria-pressed="true"' if subscribed_only else ' aria-pressed="false"')
            + ">Subscribed only</a>"
        )
        days_hidden = (
            f'<input type="hidden" name="days" value="{days_filter}">' if days_filter else ""
        )
        sub_hidden = '<input type="hidden" name="subscribed" value="1">' if subscribed_only else ""
        clear_q = (
            f'<a class="clear-search" href="{html.escape(_history_url(scope=scope, brief=brief_filter, days=days_filter, subscribed=subscribed_only), quote=True)}" '
            'aria-label="Clear search">×</a>'
            if search_q
            else ""
        )
        rail_controls = (
            '<div class="rail-controls">'
            '<form class="history-search-form" method="get" action="/">'
            '<input type="hidden" name="view" value="history">'
            f'<input type="hidden" name="scope" value="{html.escape(scope, quote=True)}">'
            f"{days_hidden}"
            f"{sub_hidden}"
            '<div class="search-wrap">'
            f'<input type="search" name="q" value="{html.escape(search_q, quote=True)}" '
            'placeholder="Search reports, $tickers, topics…" aria-label="Search reports">'
            f"{clear_q}"
            "</div>"
            '<div class="rail-filter-row">'
            f'<select name="brief" class="brief-select" aria-label="Filter by brief" data-auto-submit="true">{"".join(brief_opts)}</select>'
            f'<div class="scope-pills" role="navigation" aria-label="Report scope">{scope_links}</div>'
            "</div>"
            f'<div class="days-pills" role="navigation" aria-label="Time window and subscription filter">{days_links}{sub_toggle_link}</div>'
            "</form></div>"
        )

        # Render one list row.
        def _render_item(r: dict[str, Any]) -> str:
            rid = str(r["run_id"])
            is_sel = rid == selected_id
            _, hhmm, full_local = format_local_datetime(str(r.get("created_at") or ""), tz)
            dot_tone, receipt_lbl, _ = _delivery_status_info(r)
            lead, tickers, slot_lbl = _extract_run_preview(r, query=search_q)
            title_bit = (
                f"{r['brief_title']} · {slot_lbl}"
                if slot_lbl and slot_lbl != "Preview"
                else str(r["brief_title"])
            )
            fail_tag = (
                f" {badge('failed', 'bad')}"
                if dot_tone == "bad"
                else f" {badge('uncertain', 'warn')}"
                if dot_tone == "warn"
                else ""
            )
            atts = r.get("attachments") or []
            att_tag = (
                f'<span class="item-att" title="{len(atts)} attachment(s)">📎</span>'
                if atts
                else ""
            )
            ticker_html = ""
            if tickers:
                tk_links = "".join(
                    f'<a class="ticker-chip" href="{html.escape(_history_url(scope=scope, brief=brief_filter, q=tk, days=days_filter, subscribed=subscribed_only), quote=True)}">'
                    f"{html.escape(tk)}</a>"
                    for tk in tickers
                )
                ticker_html = f'<div class="ticker-row">{tk_links}</div>'
            item_href = _history_url(
                scope=scope,
                brief=brief_filter,
                q=search_q,
                days=days_filter,
                subscribed=subscribed_only,
                run=rid,
            )
            return (
                f'<div class="history-item{" is-selected" if is_sel else ""}" data-run-id="{html.escape(rid, quote=True)}">'
                f'<a class="history-item-link" href="{html.escape(item_href, quote=True)}" '
                f'data-run-select="{html.escape(rid, quote=True)}"'
                + (' aria-current="true"' if is_sel else "")
                + ">"
                '<div class="item-top">'
                f'<span class="item-brief"><i class="status-dot dot-{dot_tone}" title="{html.escape(receipt_lbl, quote=True)}"></i>'
                f"{html.escape(title_bit)}{fail_tag}{att_tag}</span>"
                f'<span class="item-time" title="{html.escape(full_local, quote=True)}">{html.escape(hhmm)}</span>'
                "</div>"
                f'<p class="item-lead">{html.escape(lead)}</p>'
                "</a>"
                f"{ticker_html}"
                "</div>"
            )

        # Group runs by local calendar day, collapsing immediate-mode floods when unfiltered.
        collapse_immediate = scope == "digests" and not brief_filter and not search_q
        day_buckets: list[tuple[str, list[dict[str, Any]]]] = []
        bucket_map: dict[str, list[dict[str, Any]]] = {}
        for r in runs:
            dkey, _, _ = format_local_datetime(str(r.get("created_at") or ""), tz)
            if dkey not in bucket_map:
                bucket_map[dkey] = []
                day_buckets.append((dkey, bucket_map[dkey]))
            bucket_map[dkey].append(r)

        def _is_immediate_run(r: dict[str, Any]) -> bool:
            raw_sched = r.get("schedule_json")
            if not isinstance(raw_sched, str) or not raw_sched:
                return False
            try:
                return str(json.loads(raw_sched).get("mode") or "") == "immediate"
            except json.JSONDecodeError:
                return False

        list_chunks: list[str] = []
        for dkey, day_runs in day_buckets:
            list_chunks.append(
                f'<div class="day-heading">{html.escape(format_day_heading(dkey, tz))}</div>'
            )
            if collapse_immediate:
                # Group same-day immediate runs per brief when 2+ occur on that day.
                imm_counts: dict[str, list[dict[str, Any]]] = {}
                for r in day_runs:
                    if _is_immediate_run(r):
                        imm_counts.setdefault(str(r["brief_id"]), []).append(r)
                emitted_groups: set[str] = set()
                for r in day_runs:
                    bid = str(r["brief_id"])
                    grp = imm_counts.get(bid)
                    if grp and len(grp) >= 2:
                        if bid in emitted_groups:
                            continue
                        emitted_groups.add(bid)
                        has_sel = any(str(x["run_id"]) == selected_id for x in grp)
                        inner = "".join(_render_item(x) for x in grp)
                        list_chunks.append(
                            f'<details class="immediate-group"{" open" if has_sel else ""}>'
                            f"<summary><b>{html.escape(str(r['brief_title']))}</b>"
                            f'<span class="muted small">{len(grp)} items</span></summary>'
                            f'<div class="immediate-group-body">{inner}</div>'
                            "</details>"
                        )
                    else:
                        list_chunks.append(_render_item(r))
            else:
                for r in day_runs:
                    list_chunks.append(_render_item(r))

        if not list_chunks:
            if search_q:
                empty_msg = f'No reports matched "{html.escape(search_q)}".'
            elif scope == "previews":
                empty_msg = "No live previews yet. Trigger one from any brief card."
            elif scope == "issues":
                empty_msg = "No delivery or run issues."
            else:
                empty_msg = "No reports recorded yet."
            list_chunks.append(f'<p class="rail-empty muted small">{empty_msg}</p>')

        pager_html = ""
        if offset > 0 or has_more:
            prev_link = (
                f'<a class="button secondary btn-sm" href="{html.escape(_history_url(scope=scope, brief=brief_filter, q=search_q, days=days_filter, subscribed=subscribed_only, offset=max(0, offset - page_size)), quote=True)}">← Newer</a>'
                if offset > 0
                else ""
            )
            next_link = (
                f'<a class="button secondary btn-sm" href="{html.escape(_history_url(scope=scope, brief=brief_filter, q=search_q, days=days_filter, subscribed=subscribed_only, offset=offset + page_size), quote=True)}">Older reports →</a>'
                if has_more
                else ""
            )
            pager_html = f'<div class="rail-pager">{prev_link}{next_link}</div>'

        rail_html = (
            '<aside class="history-rail" aria-label="Report list">'
            f"{rail_controls}"
            f'<div class="rail-list">{"".join(list_chunks)}</div>'
            f"{pager_html}"
            "</aside>"
        )

        # 4. Build Right Reader Pane (pre-loaded with selected_run).
        if selected_run is not None:
            s_rid = str(selected_run["run_id"])
            _, _, s_local = format_local_datetime(str(selected_run.get("created_at") or ""), tz)
            s_age = format_relative_age(str(selected_run.get("created_at") or ""))
            _, s_receipt, s_tone = _delivery_status_info(selected_run)
            s_can_retry = str(selected_run.get("delivery_state") or "") == "failed"
            s_retry_html = (
                f'<form class="inline-form" method="post" action="/connections/runs/{html.escape(s_rid, quote=True)}/retry" data-async="reload">'
                '<button type="submit" class="button secondary btn-xs">Retry send</button></form>'
                if s_can_retry
                else ""
            )
            s_can_dismiss = bool(selected_run.get("is_active_issue"))
            s_dismiss_html = (
                f'<form class="inline-form" method="post" action="/connections/runs/{html.escape(s_rid, quote=True)}/dismiss" data-async="reload">'
                '<button type="submit" class="button secondary btn-xs">Dismiss</button></form>'
                if s_can_dismiss
                else ""
            )
            s_err = str(selected_run.get("delivery_error") or selected_run.get("run_error") or "")
            s_err_banner = (
                f'<div class="reader-error callout bad"><p>{html.escape(s_err)}</p></div>'
                if s_err and s_tone == "bad"
                else ""
            )
            s_atts = selected_run.get("attachments") or []
            s_att_bar = ""
            if s_atts:
                att_chips = "".join(
                    f'<a class="att-chip" href="/connections/runs/{html.escape(s_rid, quote=True)}/attachments/{int(a["id"])}">'
                    f"📎 {html.escape(str(a['filename']))} <small>({html.escape(_format_bytes(int(a['size_bytes'])))})</small></a>"
                    for a in s_atts
                )
                s_att_bar = (
                    f'<div class="reader-attachments" id="reader-attachments">{att_chips}</div>'
                )
            else:
                s_att_bar = '<div class="reader-attachments" id="reader-attachments" hidden></div>'

            if selected_run.get("has_html"):
                reader_body = (
                    f'<iframe id="reader-frame" class="reader-frame" sandbox="{_BRIEF_IFRAME_SANDBOX}" '
                    f'src="/connections/runs/{html.escape(s_rid, quote=True)}/content" '
                    'title="Rendered brief"></iframe>'
                    '<div id="reader-empty" class="reader-empty" hidden></div>'
                )
            else:
                reader_body = (
                    f'<iframe id="reader-frame" class="reader-frame" sandbox="{_BRIEF_IFRAME_SANDBOX}" src="about:blank" '
                    'title="Rendered brief" hidden></iframe>'
                    f'<div id="reader-empty" class="reader-empty"><div class="callout info">'
                    f"<p>Run <code>{html.escape(s_rid)}</code> is <b>{html.escape(str(selected_run.get('run_state') or selected_run.get('state') or ''))}</b>"
                    " and has no rendered HTML report.</p></div></div>"
                )

            s_brief_id = str(selected_run.get("brief_id") or "")
            s_brief_def = brief_by_id.get(s_brief_id)
            s_caveat_html, s_footer_chrome = _render_run_provenance_html(
                selected_run,
                brief_slug=s_brief_def.slug if s_brief_def is not None else "",
            )
            s_can_preview = s_brief_def is not None and not s_brief_def.is_external()
            s_fresh_btn = (
                f'<button type="button" class="button secondary btn-xs" id="reader-fresh-preview" '
                f'data-preview-brief="{html.escape(s_brief_id, quote=True)}">Run fresh preview</button>'
                if s_can_preview
                else '<button type="button" class="button secondary btn-xs" id="reader-fresh-preview" hidden>Run fresh preview</button>'
            )
            full_params: list[tuple[str, str]] = []
            if scope and scope != "digests":
                full_params.append(("scope", scope))
            if brief_filter:
                full_params.append(("brief", brief_filter))
            if search_q:
                full_params.append(("q", search_q))
            if days_filter in {7, 30, 90}:
                full_params.append(("days", str(days_filter)))
            if subscribed_only:
                full_params.append(("subscribed", "1"))
            full_qs = ("?" + urlencode(full_params)) if full_params else ""
            full_href = f"/connections/runs/{s_rid}{full_qs}"
            mobile_list_href = _history_url(
                scope=scope,
                brief=brief_filter,
                q=search_q,
                days=days_filter,
                subscribed=subscribed_only,
            )
            filtered_brief = brief_by_slug.get(brief_filter) if brief_filter else None
            mobile_back_label = f"← {filtered_brief.title}" if filtered_brief else "← All reports"
            reader_html = (
                f'<section class="history-reader" id="history-reader" data-active-run="{html.escape(s_rid, quote=True)}">'
                '<div class="reader-bar">'
                '<div class="reader-meta">'
                f'<a class="button secondary btn-xs mobile-back-list" href="{html.escape(mobile_list_href, quote=True)}">{html.escape(mobile_back_label)}</a>'
                f'<b id="reader-title">{html.escape(str(selected_run["brief_title"]))}</b>'
                f'<span id="reader-time" class="muted small">{html.escape(s_local)}'
                + (f" ({html.escape(s_age)})" if s_age else "")
                + "</span>"
                f'<span id="reader-receipt">{badge(s_receipt, s_tone)}</span>'
                f'<span id="reader-retry">{s_retry_html}</span>'
                f'<span id="reader-dismiss">{s_dismiss_html}</span>'
                "</div>"
                '<div class="reader-actions">'
                f"{s_fresh_btn}"
                '<button type="button" class="button secondary btn-xs" id="reader-prev" title="Newer report (k)">← Prev</button>'
                '<button type="button" class="button secondary btn-xs" id="reader-next" title="Older report (j)">Next →</button>'
                f'<a class="button secondary btn-xs" id="reader-full" href="{html.escape(full_href, quote=True)}">Full page ↗</a>'
                "</div></div>"
                '<div id="preview-output" class="preview-slot reader-preview-slot" aria-live="polite" hidden></div>'
                f'<div id="reader-error-slot">{s_err_banner}</div>'
                f'<div id="reader-caveat-slot">{s_caveat_html}</div>'
                f"{s_att_bar}"
                f"{reader_body}"
                f'<div id="reader-footer-slot">{s_footer_chrome}</div>'
                "</section>"
            )
        else:
            reader_html = (
                '<section class="history-reader" id="history-reader">'
                '<div class="reader-empty"><p class="muted">Select a report from the list to read it here.</p></div>'
                "</section>"
            )

        filtered_brief_obj = brief_by_slug.get(brief_filter) if brief_filter else None
        if filtered_brief_obj is not None:
            clear_brief_href = _history_url(
                scope=scope, q=search_q, days=days_filter, subscribed=subscribed_only
            )
            subtitle_html = (
                '<div class="history-filter-bar">'
                f'<span class="muted small">Showing: <b>{html.escape(filtered_brief_obj.title)}</b></span>'
                f'<a class="filter-clear-pill" href="{html.escape(clear_brief_href, quote=True)}">× All briefs</a>'
                f'<a class="small" href="/?view=briefs#brief-{html.escape(filtered_brief_obj.slug, quote=True)}">Brief settings ↗</a>'
                "</div>"
            )
        else:
            subtitle_html = '<p class="muted small">All reports across your briefs, delivery status, and gauge trends.</p>'

        page_head = (
            '<div class="history-head">'
            f"<div><h1>History &amp; Gauges</h1>{subtitle_html}</div>"
            f'<span class="tz-pill">Times in {html.escape(tz)}</span>'
            "</div>"
        )
        ws_cls = (
            "history-workspace has-selected-run"
            if (requested_run and selected_run is not None)
            else "history-workspace"
        )
        return page_head + gauges_html + f'<div class="{ws_cls}">{rail_html}{reader_html}</div>'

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
                        _render_editor_view(person, None, current_suite=current_suite),
                        intro="Combine Newsclip, Web Search, Podcasts, and X — or let the AI Builder draft one for you.",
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
                        _render_editor_view(person, brief, current_suite=current_suite),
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
                        _render_history_view(person, viewer_groups, request.query_params),
                        active_view="history",
                        account_label=account_label,
                        suite=current_suite,
                        wide=True,
                        hide_page_top=True,
                    )
                )
            )
        if view == "settings":
            return _finish_home(
                RedirectResponse(
                    "/?view=briefs", status_code=303, headers={"Cache-Control": "no-store"}
                )
            )
        podcast_follow_summary = await _fetch_podcast_follow_summary(
            str(person.get("person_id") or "")
        )
        return _finish_home(
            _hub_html(
                hub_page(
                    "Briefs",
                    _render_briefs_view(
                        person,
                        viewer_groups,
                        podcast_follow_summary=podcast_follow_summary,
                    ),
                    active_view="briefs",
                    account_label=account_label,
                    suite=current_suite,
                    show_endpoint=True,
                    hide_page_top=True,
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
        mode = str(form.get("mode") or "").strip().lower()
        try:
            if mode == "toggle":
                raw_en = str(form.get("enabled") or "").strip().lower()
                enabled = raw_en in {"1", "true", "on", "yes"}
                store.set_subscription_enabled(
                    brief_id,
                    str(person["subject"]),
                    enabled=enabled,
                    viewer_groups=viewer_groups,
                )
            else:
                enabled = form.get("enabled") is not None
                slot_mode_raw = str(form.get("slot_mode") or "all")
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
        archetype = Archetype(str(form.get("archetype") or "topic"))

        raw_sources_json = str(form.get("sources_json") or "").strip()
        if raw_sources_json:
            try:
                parsed_raw = json.loads(raw_sources_json)
            except json.JSONDecodeError as exc:
                raise ValueError("invalid sources_json payload") from exc
            if not isinstance(parsed_raw, list) or not (1 <= len(parsed_raw) <= 5):
                raise ValueError("brief must configure between 1 and 5 sources")
            all_sources = [SourceSpec.model_validate(item) for item in parsed_raw]
            for sp in all_sources:
                if not SOURCE_KIND_META.get(sp.kind, {}).get("personal_allowed"):
                    raise ValueError(f"source kind {sp.kind!r} is not allowed on personal briefs")
        else:
            kind = str(form.get("source_kind") or "x_handles")
            raw_handles = re.split(r"[\n,]+", str(form.get("handles") or ""))
            handles = [h.strip().lstrip("@") for h in raw_handles if h.strip()]
            raw_excl = re.split(r"[\n,]+", str(form.get("excluded_handles") or "grok"))
            excluded = [h.strip().lstrip("@") for h in raw_excl if h.strip()]
            raw_providers = re.split(r"[\n,]+", str(form.get("providers") or ""))
            providers = [p.strip() for p in raw_providers if p.strip()]
            raw_shows = re.split(r"[\n,]+", str(form.get("shows") or ""))
            shows = [s.strip() for s in raw_shows if s.strip()]
            raw_pubs = re.split(r"[\n,]+", str(form.get("publications") or ""))
            publications = [p.strip() for p in raw_pubs if p.strip()]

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
                publications=publications,
            )
            all_sources = [primary_source, *(extra_sources or [])]

        ed_defaults = EditorialConfig()
        ed_kwargs: dict[str, Any] = {
            "focus": str(form.get("focus") or ed_defaults.focus).strip(),
            "signal_bar": str(form.get("signal_bar") or ed_defaults.signal_bar).strip(),
            "noise_filter": str(form.get("noise_filter") or ed_defaults.noise_filter).strip(),
            "jargon_audience": str(
                form.get("jargon_audience") or ed_defaults.jargon_audience
            ).strip(),
        }
        g_high = str(form.get("gauge_label_high") or "").strip()
        g_mid = str(form.get("gauge_label_mid") or "").strip()
        g_low = str(form.get("gauge_label_low") or "").strip()
        if g_high and g_mid and g_low:
            ed_kwargs["gauge_labels"] = (g_high, g_mid, g_low)
        g_rules = str(form.get("gauge_rules") or "").strip()
        if g_rules:
            ed_kwargs["gauge_rules"] = g_rules
        editorial = EditorialConfig(**ed_kwargs)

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
        is_sole_podcast = len(all_sources) == 1 and all_sources[0].kind == "podcast"
        delivery_mode = (
            str(form.get("delivery_mode") or "slots").strip() if is_sole_podcast else "slots"
        )
        if delivery_mode not in {"slots", "immediate"}:
            raise ValueError(f"invalid delivery_mode: {delivery_mode}")
        raw_attach = form.get("attach_transcript")
        attach_transcript = raw_attach is not None and str(raw_attach).strip().lower() not in {
            "",
            "0",
            "false",
            "off",
        }
        raw_lookback = str(form.get("lookback_days") or "").strip()
        lookback_days = int(raw_lookback) if raw_lookback else 2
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
            lookback_days=lookback_days,
        )

    async def create_brief(request: Request) -> Response:
        if err := _check_post(request):
            return err
        res = _require_auth(request)
        if isinstance(res, Response):
            return res
        ident, person = res
        viewer_groups = _extract_groups(ident)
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
        run_preview = str(form.get("run_preview") or "").strip().lower() in {
            "1",
            "true",
            "on",
            "yes",
        }
        preview_run_id: str | None = None
        if run_preview:
            try:
                preview_run_id = store.enqueue_preview_run(
                    created.id,
                    str(person["subject"]),
                    previews_per_hour=settings.quotas.previews_per_hour,
                    daily_source_call_budget=settings.quotas.daily_source_call_budget,
                    viewer_groups=viewer_groups,
                )
            except (PermissionDeniedError, StoreError, QuotaExceededError):
                preview_run_id = None
        if _wants_json(request):
            payload: dict[str, Any] = {"ok": True, "id": created.id}
            if preview_run_id:
                payload["preview_run_id"] = preview_run_id
            return JSONResponse(payload)
        if preview_run_id:
            return RedirectResponse(f"/connections/runs/{preview_run_id}", status_code=303)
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
        sub = str(person["subject"])
        tz = str(person.get("timezone") or "UTC")
        viewer_groups = _extract_groups(ident)
        account_label = str(person.get("display_name") or person.get("email") or ident["sub"])
        current_suite = _current_suite(request, ident, account_label)
        run_id = request.path_params["run_id"]
        try:
            run = store.get_run(run_id, viewer_sub=sub, viewer_groups=viewer_groups)
        except PermissionDeniedError:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if run is None:
            return JSONResponse({"error": "not found"}, status_code=404)

        deliv = store.get_delivery_for_run(run_id, sub)
        attachments = store.list_run_attachments_meta(run_id)
        _, _, local_label = format_local_datetime(str(run.get("created_at") or ""), tz)
        rel_age = format_relative_age(str(run.get("created_at") or ""))
        row_info = {
            **run,
            "run_state": run["state"],
            "delivery_state": deliv["state"] if deliv else None,
            "delivery_error": deliv["error"] if deliv else "",
            "sub_enabled": True if deliv else False,
        }
        _, receipt_label, receipt_tone = _delivery_status_info(row_info)
        can_retry = bool(deliv and str(deliv.get("state") or "") == "failed")
        can_dismiss = store.is_active_issue(run_id, person_sub=sub, viewer_groups=viewer_groups)
        err_text = str((deliv.get("error") if deliv else "") or run.get("error") or "")

        brief_id = str(run["brief_id"])
        brief_def = store.get_brief(brief_id, viewer_sub=sub, viewer_groups=viewer_groups)
        can_preview = brief_def is not None and not brief_def.is_external()

        if _wants_json(request):
            return JSONResponse(
                {
                    "run_id": run["run_id"],
                    "brief_id": brief_id,
                    "brief_slug": brief_def.slug if brief_def is not None else "",
                    "brief_title": run["brief_title"],
                    "can_preview": can_preview,
                    "state": run["state"],
                    "subject": run["subject"],
                    "n_new": run["n_new"],
                    "error": err_text,
                    "has_html": bool(run.get("rendered_html")),
                    "local_time": f"{local_label} ({rel_age})"
                    if local_label and rel_age
                    else local_label,
                    "receipt_label": receipt_label,
                    "receipt_tone": receipt_tone,
                    "can_retry": can_retry,
                    "can_dismiss": can_dismiss,
                    "attachments": [
                        {
                            "id": a["id"],
                            "filename": a["filename"],
                            "size_label": _format_bytes(int(a["size_bytes"])),
                            "url": f"/connections/runs/{run['run_id']}/attachments/{a['id']}",
                        }
                        for a in attachments
                    ],
                    "provenance": _serialize_run_provenance(run),
                    "content_url": f"/connections/runs/{run['run_id']}/content",
                    "url": f"/connections/runs/{run['run_id']}",
                }
            )
        ret_scope = str(request.query_params.get("scope") or "").strip().lower()
        ret_brief = str(request.query_params.get("brief") or "").strip().lower()
        ret_q = str(request.query_params.get("q") or "").strip()
        ret_subscribed = str(request.query_params.get("subscribed") or "").strip().lower() in {
            "1",
            "true",
            "on",
        }
        try:
            ret_days_raw = int(str(request.query_params.get("days") or "0"))
        except ValueError:
            ret_days_raw = 0
        ret_days = ret_days_raw if ret_days_raw in {7, 30, 90} else 0
        back_history_href = _history_url(
            scope=ret_scope
            if ret_scope in {"digests", "previews", "issues", "emailed"}
            else "digests",
            brief=ret_brief if _SAFE_SLUG_RE.fullmatch(ret_brief) else "",
            q=ret_q[:120],
            days=ret_days,
            subscribed=ret_subscribed,
        )
        dismiss_btn = (
            f'<form class="inline-form" method="post" action="/connections/runs/{html.escape(run_id, quote=True)}/dismiss" data-async="reload">'
            '<button type="submit" class="button secondary btn-sm">Dismiss</button></form>'
            if can_dismiss
            else ""
        )
        if not run.get("rendered_html"):
            err_block = (
                f'<div class="callout bad"><p>{html.escape(err_text)}</p></div>'
                if err_text and receipt_tone == "bad"
                else ""
            )
            return _hub_html(
                hub_page(
                    "Brief run",
                    '<article class="panel">'
                    f'<div class="card-head"><h2>Run status</h2>{badge(str(run["state"]), "bad" if run["state"] == "failed" else "info")}</div>'
                    f'<p class="muted">Run <code>{html.escape(run_id)}</code> is <b>{html.escape(run["state"])}</b>'
                    + (f" · {html.escape(local_label)}" if local_label else "")
                    + ".</p>"
                    f"{err_block}"
                    f'<div class="actions"><a class="button secondary" href="{html.escape(back_history_href, quote=True)}">← Back to History</a>{dismiss_btn}</div>'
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
        trigger_label = str(run.get("trigger") or "run").capitalize()
        meta_bits = [
            bit
            for bit in (
                str(run.get("subject") or ""),
                f"{trigger_label} · {local_label}" if local_label else trigger_label,
            )
            if bit
        ]
        newer_id, older_id = store.get_adjacent_runs(run_id, sub, viewer_groups=viewer_groups)
        newer_btn = (
            f'<a class="button secondary btn-sm" href="/connections/runs/{html.escape(newer_id, quote=True)}">← Newer</a>'
            if newer_id
            else ""
        )
        older_btn = (
            f'<a class="button secondary btn-sm" href="/connections/runs/{html.escape(older_id, quote=True)}">Older →</a>'
            if older_id
            else ""
        )
        retry_btn = (
            f'<form class="inline-form" method="post" action="/connections/runs/{html.escape(run_id, quote=True)}/retry" data-async="reload">'
            '<button type="submit" class="button secondary btn-sm">Retry send</button></form>'
            if can_retry
            else ""
        )
        fresh_btn = (
            f'<button type="button" class="button secondary btn-sm" data-preview-brief="{html.escape(brief_id, quote=True)}">Run fresh preview</button>'
            if can_preview
            else ""
        )
        preview_slot = (
            '<div id="preview-output" class="preview-slot" aria-live="polite" hidden></div>'
            if can_preview
            else ""
        )
        att_html = ""
        if attachments:
            chips = "".join(
                f'<a class="att-chip" href="/connections/runs/{html.escape(run_id, quote=True)}/attachments/{int(a["id"])}">'
                f"📎 {html.escape(str(a['filename']))} <small>({html.escape(_format_bytes(int(a['size_bytes'])))})</small></a>"
                for a in attachments
            )
            att_html = f'<div class="reader-attachments standalone">{chips}</div>'
        err_callout = (
            f'<div class="callout bad"><p>{html.escape(err_text)}</p></div>'
            if err_text and receipt_tone == "bad"
            else ""
        )
        caveat_html, footer_chrome = _render_run_provenance_html(
            run, brief_slug=brief_def.slug if brief_def is not None else ""
        )
        body = (
            '<div class="run-meta-bar">'
            f'<p class="muted small">{html.escape(" · ".join(meta_bits))}</p>'
            f'<div class="run-meta-badges">{badge(receipt_label, receipt_tone)}{retry_btn}{dismiss_btn}</div>'
            "</div>"
            f"{err_callout}"
            f"{caveat_html}"
            f"{att_html}"
            f'<iframe class="brief-frame" sandbox="{_BRIEF_IFRAME_SANDBOX}" src="{content_url}" title="Rendered brief"></iframe>'
            f"{footer_chrome}"
            '<div class="actions">'
            f'<a class="button secondary btn-sm" href="{html.escape(back_history_href, quote=True)}">← Back to History</a>'
            f"{newer_btn}{older_btn}"
            '<a class="button secondary btn-sm" href="/?view=briefs">Briefs</a>'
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

    async def download_run_attachment(request: Request) -> Response:
        res = _require_auth(request)
        if isinstance(res, Response):
            return res
        ident, person = res
        viewer_groups = _extract_groups(ident)
        run_id = request.path_params["run_id"]
        try:
            attachment_id = int(request.path_params["attachment_id"])
        except (TypeError, ValueError):
            return JSONResponse({"error": "not found"}, status_code=404)
        try:
            run = store.get_run(
                run_id, viewer_sub=str(person["subject"]), viewer_groups=viewer_groups
            )
        except PermissionDeniedError:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if run is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        loaded = store.read_run_attachment(run_id, attachment_id)
        if loaded is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        filename, content_type, raw = loaded
        safe_hdr_name = re.sub(r'["\\\r\n/]+', "_", filename).strip() or "attachment.bin"
        return Response(
            raw,
            media_type=content_type or "application/octet-stream",
            headers={
                "Content-Disposition": f'attachment; filename="{safe_hdr_name}"',
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
            },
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
            prepare_iframe_html(str(run["rendered_html"])),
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
        from ..engine.lint import lint_email_html

        lint_issues = lint_email_html(str(sample.get("rendered_html") or ""))
        lint_chip = (
            f" {badge(f'Lint: {len(lint_issues)} issue' + ('' if len(lint_issues) == 1 else 's'), 'warn')}"
            if lint_issues
            else ""
        )
        lint_note = (
            f'<p class="muted small">Template lint: {html.escape("; ".join(lint_issues[:5]))}</p>'
            if lint_issues
            else ""
        )
        body = (
            f'<div class="card-head">{badge("Sample preview", "info")}{lint_chip}</div>'
            f'<p class="muted small">{html.escape(" · ".join(meta_bits))}</p>'
            f"{lint_note}"
            f'<iframe class="brief-frame" sandbox="{_BRIEF_IFRAME_SANDBOX}" src="{content_url}" title="Sample brief preview"></iframe>'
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
            prepare_iframe_html(str(sample["rendered_html"])),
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
        allowed_kinds = {k for k, m in SOURCE_KIND_META.items() if m.get("personal_allowed")}
        preferred_sources = [
            str(s).strip()
            for s in form.getlist("preferred_sources")
            if str(s).strip() in allowed_kinds
        ]
        try:
            job_id = store.enqueue_builder_job(
                str(person["subject"]),
                goal,
                seed_handles=seeds,
                preferred_sources=preferred_sources,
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
        pause = str(form.get("global_pause_until") or "").strip()
        rev_raw = str(form.get("revision") or "").strip()
        try:
            expected_rev = int(rev_raw) if rev_raw else None
            updated = store.update_person_settings(
                str(person["subject"]),
                global_pause_until=pause,
                expected_revision=expected_rev,
            )
        except (ValueError, StoreError) as exc:
            if _wants_json(request):
                return JSONResponse({"error": str(exc)}, status_code=400)
            return RedirectResponse("/?view=briefs", status_code=303)
        if _wants_json(request):
            msg = "Vacation pause saved" if pause else "Vacation pause cleared"
            return JSONResponse({"ok": True, "revision": updated["revision"], "message": msg})
        return RedirectResponse("/?view=briefs", status_code=303)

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

    async def dismiss_run_issue(request: Request) -> Response:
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
        dismissed = store.dismiss_issue(run_id, person_sub=str(person["subject"]))
        if _wants_json(request):
            return JSONResponse(
                {
                    "ok": True,
                    "dismissed": dismissed,
                    "message": "Issue dismissed" if dismissed else "Issue already dismissed",
                }
            )
        return RedirectResponse("/?view=history&scope=issues", status_code=303)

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
        for req_field in ("person_sub", "item_key", "subject"):
            if not isinstance(payload.get(req_field), str):
                return JSONResponse(
                    {"error": f"{req_field} must be a non-empty string"},
                    status_code=400,
                )
        raw_rendered_html = payload.get("rendered_html")
        raw_body_html = payload.get("body_html")
        if raw_rendered_html is not None and not isinstance(raw_rendered_html, str):
            return JSONResponse({"error": "rendered_html must be a string"}, status_code=400)
        if raw_body_html is not None and not isinstance(raw_body_html, str):
            return JSONResponse({"error": "body_html must be a string"}, status_code=400)
        raw_header = payload.get("header")
        parsed_header: ExternalEmailHeader | None = None
        if raw_header is not None:
            if not isinstance(raw_header, dict):
                return JSONResponse({"error": "header must be an object"}, status_code=400)
            try:
                parsed_header = ExternalEmailHeader.model_validate(raw_header)
            except ValueError as exc:
                return JSONResponse({"error": f"invalid header: {exc}"}, status_code=400)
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
        raw_producer = payload.get("producer")
        producer_json: str | None = None
        if raw_producer is not None:
            if not isinstance(raw_producer, dict):
                return JSONResponse({"error": "producer must be an object"}, status_code=400)
            try:
                producer_json = ProducerIdentity.model_validate(raw_producer).model_dump_json()
            except ValueError as exc:
                return JSONResponse({"error": f"invalid producer: {exc}"}, status_code=400)
        raw_footer = payload.get("footer")
        footer_json: str | None = None
        if raw_footer is not None:
            if not isinstance(raw_footer, dict):
                return JSONResponse({"error": "footer must be an object"}, status_code=400)
            try:
                footer_json = RunFooter.model_validate(raw_footer).model_dump_json()
            except ValueError as exc:
                return JSONResponse({"error": f"invalid footer: {exc}"}, status_code=400)
        person_sub = payload["person_sub"].strip()
        item_key = payload["item_key"].strip()
        subject = payload["subject"].strip()
        if raw_rendered_html and raw_rendered_html.strip():
            rendered_html = raw_rendered_html
        elif raw_body_html and raw_body_html.strip():
            try:
                rendered_html = render_external_shell(
                    title=subject,
                    body_html=raw_body_html,
                    header=parsed_header,
                )
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
        else:
            rendered_html = ""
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
                {
                    "error": "person_sub, item_key, subject, and rendered_html or body_html are required"
                },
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
                producer_json=producer_json,
                footer_json=footer_json,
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
        if not isinstance(payload.get("subject"), str):
            return JSONResponse(
                {"error": "subject must be a non-empty string"},
                status_code=400,
            )
        raw_rendered_html = payload.get("rendered_html")
        raw_body_html = payload.get("body_html")
        if raw_rendered_html is not None and not isinstance(raw_rendered_html, str):
            return JSONResponse({"error": "rendered_html must be a string"}, status_code=400)
        if raw_body_html is not None and not isinstance(raw_body_html, str):
            return JSONResponse({"error": "body_html must be a string"}, status_code=400)
        raw_header = payload.get("header")
        parsed_header: ExternalEmailHeader | None = None
        if raw_header is not None:
            if not isinstance(raw_header, dict):
                return JSONResponse({"error": "header must be an object"}, status_code=400)
            try:
                parsed_header = ExternalEmailHeader.model_validate(raw_header)
            except ValueError as exc:
                return JSONResponse({"error": f"invalid header: {exc}"}, status_code=400)
        subject = payload["subject"].strip()
        if raw_rendered_html and raw_rendered_html.strip():
            rendered_html = raw_rendered_html
        elif raw_body_html and raw_body_html.strip():
            try:
                rendered_html = render_external_shell(
                    title=subject,
                    body_html=raw_body_html,
                    header=parsed_header,
                )
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
        else:
            rendered_html = ""
        if not subject or not rendered_html.strip():
            return JSONResponse(
                {"error": "subject and rendered_html or body_html are required"},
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
        Route(
            "/connections/runs/{run_id}/attachments/{attachment_id:int}",
            download_run_attachment,
            methods=["GET"],
        ),
        Route("/connections/runs/{run_id}/retry", retry_run_delivery, methods=["POST"]),
        Route("/connections/runs/{run_id}/dismiss", dismiss_run_issue, methods=["POST"]),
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
            person_hdr_name = settings.serve.mcp_person_header.strip().lower()
            person_id_val = hdrs.get(person_hdr_name, "").strip() if person_hdr_name else ""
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
            ptok = person_id_context.set(person_id_val)
            gtok = groups_context.set(parsed_groups)
            try:
                await mcp_asgi(dict(scope, path="/mcp"), receive, send)
            finally:
                groups_context.reset(gtok)
                person_id_context.reset(ptok)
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
