"""HTML shell, strict CSP, and reusable form helpers for the Signal Briefs Connections UI."""

from __future__ import annotations

import html
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from ..build_identity import BUILD
from ..models import ScheduleSlot

HUB_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'; "
    "form-action 'self'"
)

_COMMON_TIMEZONES = (
    "UTC",
    "America/New_York",
    "America/Chicago",
    "America/Los_Angeles",
    "Europe/London",
    "Europe/Berlin",
    "Europe/Zurich",
    "Europe/Paris",
    "Asia/Hong_Kong",
    "Asia/Singapore",
    "Asia/Tokyo",
    "Australia/Sydney",
)
_ALL_IANA_TIMEZONES = tuple(
    sorted(
        tz
        for tz in available_timezones()
        if "/" in tz and not tz.startswith("Etc/") and tz not in _COMMON_TIMEZONES
    )
)


def render_timezone_select(
    selected_tz: str, *, field_id: str = "pref-tz", name: str = "timezone"
) -> str:
    def _opt(tz: str) -> str:
        sel = " selected" if tz == selected_tz else ""
        esc = html.escape(tz, quote=True)
        return f'<option value="{esc}"{sel}>{html.escape(tz)}</option>'

    common = list(_COMMON_TIMEZONES)
    if (
        selected_tz
        and selected_tz not in _COMMON_TIMEZONES
        and selected_tz not in _ALL_IANA_TIMEZONES
    ):
        common.insert(0, selected_tz)
    common_opts = "".join(_opt(tz) for tz in common)
    all_opts = "".join(_opt(tz) for tz in _ALL_IANA_TIMEZONES)
    return (
        f'<select id="{html.escape(field_id, quote=True)}" name="{html.escape(name, quote=True)}" required>'
        f'<optgroup label="Common">{common_opts}</optgroup>'
        f'<optgroup label="All timezones">{all_opts}</optgroup>'
        "</select>"
    )


def render_hour_select(
    selected_hour: int | None,
    *,
    field_id: str,
    name: str,
    allow_empty: bool = False,
) -> str:
    opts = ['<option value="">Off</option>'] if allow_empty else []
    for h in range(24):
        sel = " selected" if selected_hour == h else ""
        opts.append(f'<option value="{h}"{sel}>{h:02d}:00</option>')
    return (
        f'<select id="{html.escape(field_id, quote=True)}" name="{html.escape(name, quote=True)}">'
        + "".join(opts)
        + "</select>"
    )


def format_slot_local(slot: ScheduleSlot, source_tz: str, target_tz: str) -> str:
    try:
        src = ZoneInfo(source_tz)
    except (ValueError, ZoneInfoNotFoundError):
        src = ZoneInfo("UTC")
    try:
        dst = ZoneInfo(target_tz)
    except (ValueError, ZoneInfoNotFoundError):
        dst = ZoneInfo("UTC")
    now = datetime.now(timezone.utc)
    base = now.astimezone(src).replace(hour=slot.hour, minute=slot.minute, second=0, microsecond=0)
    return base.astimezone(dst).strftime("%H:%M %Z")


def _identity_footer() -> str:
    service = html.escape(BUILD.service, quote=True)
    version = html.escape(BUILD.version, quote=True)
    revision = html.escape(BUILD.source_revision, quote=True)
    return (
        '<footer id="connection-identity" class="app-footer" '
        f'data-service="{service}" data-version="{version}" '
        f'data-source-revision="{revision}" title="Source revision: {revision}">'
        "<span>Scheduled intelligence briefs with verified citations.</span>"
        f"<details><summary>{service} v{version} · {html.escape(BUILD.short_revision)}</summary>"
        f"<div>Source revision: <code>{revision}</code></div></details></footer>"
    )


def hub_page(
    title: str,
    body: str,
    *,
    intro: str = "",
    active_view: str = "briefs",
    account_label: str = "",
    show_nav: bool = True,
) -> str:
    asset_v = html.escape(f"{BUILD.version}-{BUILD.short_revision}", quote=True)
    tabs = [
        ("briefs", "Briefs"),
        ("new", "New Brief"),
        ("history", "History"),
        ("settings", "Settings"),
    ]
    nav_links = "".join(
        f'<a href="/connections/?view={key}"'
        + (' aria-current="page"' if key == active_view else "")
        + f">{html.escape(label)}</a>"
        for key, label in tabs
    )
    account_html = ""
    if show_nav:
        name_span = (
            f'<span class="account-name">{html.escape(account_label)}</span>'
            if account_label
            else ""
        )
        account_html = (
            f'<div class="account">{name_span}'
            '<form class="inline-form" method="post" action="/connections/logout">'
            '<button type="submit" class="button subtle btn-sm">Sign out</button>'
            "</form></div>"
        )
    nav_html = (
        f'<nav class="app-nav" aria-label="Page sections">{nav_links}</nav>' if show_nav else ""
    )
    intro_html = f'<p class="muted">{html.escape(intro)}</p>' if intro else ""
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light dark">'
        f"<title>{html.escape(title)} · Signal Briefs</title>"
        f'<link rel="stylesheet" href="/connections/assets/app.css?v={asset_v}">'
        f'<script src="/connections/assets/app.js?v={asset_v}" defer></script>'
        "</head><body>"
        '<a class="skip" href="#main">Skip to content</a>'
        '<div class="app-shell">'
        '<header class="app-header">'
        '<a class="brand" href="/connections/"><span class="brand-mark" aria-hidden="true">S</span>Signal Briefs</a>'
        f"{account_html}</header>"
        f"{nav_html}"
        '<main id="main" tabindex="-1">'
        f'<div class="page-top"><div><div class="eyebrow">Signal Briefs</div><h1>{html.escape(title)}</h1>{intro_html}</div></div>'
        '<div id="status-banner" class="status-banner" role="status" aria-live="polite"></div>'
        f"{body}</main>"
        f"{_identity_footer()}"
        "</div></body></html>"
    )
