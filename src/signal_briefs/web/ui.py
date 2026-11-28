"""HTML shell, strict CSP, and reusable form helpers for the Signal Briefs Connections UI."""

from __future__ import annotations

import html
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from signin_window.connections import Suite, SuiteLink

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

_GRID_ICON = (
    '<svg viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">'
    '<rect x="1" y="1" width="4" height="4" rx="1.2"/>'
    '<rect x="6" y="1" width="4" height="4" rx="1.2"/>'
    '<rect x="11" y="1" width="4" height="4" rx="1.2"/>'
    '<rect x="1" y="6" width="4" height="4" rx="1.2"/>'
    '<rect x="6" y="6" width="4" height="4" rx="1.2"/>'
    '<rect x="11" y="6" width="4" height="4" rx="1.2"/>'
    '<rect x="1" y="11" width="4" height="4" rx="1.2"/>'
    '<rect x="6" y="11" width="4" height="4" rx="1.2"/>'
    '<rect x="11" y="11" width="4" height="4" rx="1.2"/></svg>'
)
_MARK_HUES = 9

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


def _mark(label: str, *, small: bool = False) -> str:
    text = label.strip() or "?"
    hue = sum(text.lower().encode()) % _MARK_HUES
    size = " sm" if small else ""
    hue_class = f" h{hue}" if hue else ""
    return f'<span class="suite-mark{hue_class}{size}" aria-hidden="true">{html.escape(text[0])}</span>'


def _suite_bar(
    account_label: str,
    *,
    show_nav: bool,
    suite: Suite | None,
) -> str:
    current = next((link for link in suite.links if link.current), None) if suite else None
    label = current.label if current else "Signal Briefs"
    subtitle = suite.name if suite else "Connections"
    brand_inner = (
        f'{_mark(label)}<span class="suite-title"><b>{html.escape(label)}</b>'
        f"<small>{html.escape(subtitle)}</small></span>"
    )
    parts = ['<header class="suite-bar"><div class="suite-inner">']
    if show_nav:
        parts.append(f'<a class="suite-brand" href="/">{brand_inner}</a>')
    else:
        parts.append(f'<div class="suite-brand">{brand_inner}</div>')

    if show_nav and suite is not None:
        others = [link for link in suite.links if not link.current]
        if others:
            parts.append(
                '<nav class="suite-nav" aria-label="Your apps"><details class="suite-switch">'
                f'<summary aria-label="Apps">{_GRID_ICON}<span>Apps</span></summary>'
                '<div class="suite-menu">'
            )
            sections: dict[str, list[SuiteLink]] = {}
            for link in suite.links:
                sections.setdefault(link.section, []).append(link)
            for section, links in sections.items():
                if section:
                    parts.append(f"<h2>{html.escape(section)}</h2>")
                parts.append("<ul>")
                for link in links:
                    here = ' aria-current="page"' if link.current else ""
                    description = (
                        f"<small>{html.escape(link.description)}</small>"
                        if link.description
                        else ""
                    )
                    target = html.escape(link.url, quote=True)
                    parts.append(
                        f'<li><a href="{target}"{here}>{_mark(link.label, small=True)}'
                        f"<span><b>{html.escape(link.label)}</b>{description}</span></a></li>"
                    )
                parts.append("</ul>")
            parts.append("</div></details></nav>")

    if show_nav:
        chip_name = (
            suite.account.strip() if suite and suite.account.strip() else account_label.strip()
        )
        if chip_name:
            parts.append(
                f'<div class="suite-user"><i aria-hidden="true">{html.escape(chip_name[0])}</i>'
                f"<span>{html.escape(chip_name)}</span></div>"
            )
        parts.append(
            '<form class="inline-form" method="post" action="/connections/logout">'
            '<button type="submit" class="button quiet btn-sm">Sign out</button>'
            "</form>"
        )

    parts.append("</div></header>")
    return "".join(parts)


def _endpoint(suite: Suite | None) -> str:
    if suite is None or suite.endpoint is None:
        return ""
    endpoint = suite.endpoint
    return (
        f'<details class="endpoint"><summary>{html.escape(endpoint.title)}</summary>'
        + (f"<p>{html.escape(endpoint.help)}</p>" if endpoint.help else "")
        + f'<div class="address"><code id="connection-suite-endpoint">{html.escape(endpoint.url)}</code>'
        '<button type="button" class="button secondary" data-copy-code="connection-suite-endpoint" '
        'data-copied="Address copied">Copy address</button></div>'
        "</details>"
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


def _safe_tz(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except (ValueError, ZoneInfoNotFoundError):
        return ZoneInfo("UTC")


def _parse_utc_iso(iso_str: str) -> datetime | None:
    raw = (iso_str or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def format_local_datetime(iso_str: str, target_tz: str) -> tuple[str, str, str]:
    """Return `(local_date_iso, local_hhmm, full_human_label)` in `target_tz`."""
    dt = _parse_utc_iso(iso_str)
    if dt is None:
        return ("", "", "")
    local_dt = dt.astimezone(_safe_tz(target_tz))
    date_key = local_dt.date().isoformat()
    hhmm = local_dt.strftime("%H:%M")
    tz_abbr = local_dt.strftime("%Z") or target_tz
    day_num = local_dt.day
    full_label = f"{local_dt.strftime('%a')} {day_num} {local_dt.strftime('%b')}, {hhmm} {tz_abbr}"
    return (date_key, hhmm, full_label)


def format_day_heading(date_key: str, target_tz: str, *, now_utc: datetime | None = None) -> str:
    """Format `YYYY-MM-DD` as `Today · Sat 28 Nov`, `Yesterday · Fri 27 Nov`, or `Thu 26 Nov`."""
    if not date_key:
        return "Earlier"
    try:
        d = datetime.fromisoformat(date_key).date()
    except ValueError:
        return date_key
    today = (now_utc or datetime.now(timezone.utc)).astimezone(_safe_tz(target_tz)).date()
    delta = (today - d).days
    pretty = f"{d.strftime('%a')} {d.day} {d.strftime('%b')}"
    if delta == 0:
        return f"Today · {pretty}"
    if delta == 1:
        return f"Yesterday · {pretty}"
    return pretty


def format_relative_age(iso_str: str, *, now_utc: datetime | None = None) -> str:
    dt = _parse_utc_iso(iso_str)
    if dt is None:
        return ""
    now = now_utc or datetime.now(timezone.utc)
    secs = max(0, int((now - dt).total_seconds()))
    if secs < 90:
        return "just now"
    mins = secs // 60
    if mins < 60:
        return f"{mins}m ago"
    hours = mins // 60
    if hours < 48:
        return f"{hours}h ago"
    days = hours // 24
    return f"{days}d ago"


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
        f"<p>Source revision: <code>{revision}</code></p></details></footer>"
    )


def hub_page(
    title: str,
    body: str,
    *,
    intro: str = "",
    active_view: str = "briefs",
    account_label: str = "",
    show_nav: bool = True,
    suite: Suite | None = None,
    show_endpoint: bool = False,
    wide: bool = False,
    hide_page_top: bool = False,
) -> str:
    asset_v = html.escape(f"{BUILD.version}-{BUILD.short_revision}", quote=True)
    effective_suite = suite if show_nav else None
    tabs = [
        ("briefs", "Briefs"),
        ("new", "New Brief"),
        ("history", "History"),
    ]
    nav_links = "".join(
        f'<a href="/?view={key}"'
        + (' aria-current="page"' if key == active_view else "")
        + f">{html.escape(label)}</a>"
        for key, label in tabs
    )
    nav_html = (
        f'<nav class="app-nav" aria-label="Page sections">{nav_links}</nav>' if show_nav else ""
    )
    eyebrow_html = "" if effective_suite else '<div class="eyebrow">Signal Briefs</div>'
    intro_html = f'<p class="intro">{html.escape(intro)}</p>' if intro else ""
    page_top_html = (
        ""
        if hide_page_top
        else f'<div class="page-top">{eyebrow_html}<h1>{html.escape(title)}</h1>{intro_html}</div>'
    )
    shell_cls = "app-shell app-shell-wide" if wide else "app-shell"
    endpoint_html = _endpoint(effective_suite) if show_endpoint else ""
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light dark">'
        f"<title>{html.escape(title)} · Signal Briefs</title>"
        f'<link rel="stylesheet" href="/connections/assets/app.css?v={asset_v}">'
        f'<script src="/connections/assets/app.js?v={asset_v}" defer></script>'
        "</head><body>"
        '<a class="skip" href="#main">Skip to content</a>'
        f"{_suite_bar(account_label, show_nav=show_nav, suite=effective_suite)}"
        f'<div class="{shell_cls}">'
        f"{nav_html}"
        '<main id="main" tabindex="-1">'
        f"{page_top_html}"
        '<div id="status-banner" class="status-banner" role="status" aria-live="polite" hidden></div>'
        f"{body}"
        f"{endpoint_html}</main>"
        f"{_identity_footer()}"
        "</div></body></html>"
    )
