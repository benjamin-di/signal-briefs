"""Canonical 3-band email footer composer and provenance helpers.

Separates email chrome (View in Briefs, Brief settings, producer rev, local
generation timestamp) from stored archive HTML served inside the History
reader iframe.
"""

from __future__ import annotations

import html
import json
import re
from datetime import datetime, timezone, tzinfo
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..build_identity import BUILD
from ..models import AnyBrief, PeopleBrief, ProducerIdentity, RunFooter

FOOTER_SLOT = "<!-- BRIEFS_FOOTER -->"
_BODY_END_RE = re.compile(r"</body\s*>", re.IGNORECASE)
_HEAD_START_RE = re.compile(r"<head(?:\s[^>]*)?>", re.IGNORECASE)
_BASE_TAG_RE = re.compile(r"<base\b", re.IGNORECASE)


def _safe_http_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in raw):
        return ""
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return ""
    return raw


def parse_producer(raw: str | dict[str, Any] | ProducerIdentity | None) -> ProducerIdentity | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, ProducerIdentity):
        return raw
    data: Any = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return None
    if not isinstance(data, dict):
        return None
    try:
        return ProducerIdentity.model_validate(data)
    except ValueError:
        return None


def parse_footer(raw: str | dict[str, Any] | RunFooter | None) -> RunFooter | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, RunFooter):
        return raw
    data: Any = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return None
    if not isinstance(data, dict):
        return None
    try:
        return RunFooter.model_validate(data)
    except ValueError:
        return None


def build_native_footer(
    brief: AnyBrief,
    *,
    n_new: int,
    n_seen: int,
    n_sources: int,
    model: str,
) -> RunFooter:
    """Build structured RunFooter metadata for a native signal-briefs run."""
    src_noun = "source" if n_sources == 1 else "sources"
    scope = f"{n_new} new · {n_sources} {src_noun} ({n_seen} seen)"

    caveat_parts: list[str] = []
    failed = [
        str(s).strip() for s in (getattr(brief, "failed_sources", None) or []) if str(s).strip()
    ]
    if failed:
        caveat_parts.append(f"Failed sources: {', '.join(failed)}")
    if isinstance(brief, PeopleBrief):
        quiet = [a.author for a in brief.per_author if a.status == "quiet"]
        if quiet:
            caveat_parts.append(f"Quiet: {', '.join(f'@{a}' for a in quiet)}")

    diagnostics: dict[str, Any] = {
        "n_new": n_new,
        "n_seen": n_seen,
        "n_sources": n_sources,
    }
    if failed:
        diagnostics["failed_sources"] = failed

    return RunFooter(
        scope_summary=scope,
        coverage_note=" · ".join(caveat_parts),
        model=model.strip(),
        extra_links=[],
        diagnostics=diagnostics,
    )


def _format_generated_at(iso_ts: str, timezone_name: str = "UTC") -> str:
    raw = (iso_ts or "").strip()
    if not raw:
        return ""
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    tz: tzinfo
    try:
        tz = ZoneInfo((timezone_name or "UTC").strip() or "UTC")
    except (ValueError, ZoneInfoNotFoundError):
        tz = timezone.utc
    local = dt.astimezone(tz)
    tz_label = local.tzname() or "UTC"
    return f"{local.day} {local.strftime('%b %H:%M')} {tz_label}"


def _format_identity_span(ident: ProducerIdentity) -> str:
    rev_label = (
        f" ({html.escape(ident.short_revision)})"
        if ident.source_revision and ident.source_revision != "unknown"
        else ""
    )
    title_attr = html.escape(f"Source revision: {ident.source_revision}", quote=True)
    return (
        f'<span title="{title_attr}">'
        f"{html.escape(ident.service)} {html.escape(ident.version)}{rev_label}</span>"
    )


def render_email_footer_block(
    *,
    run_id: str,
    public_url: str = "",
    producer: ProducerIdentity | None = None,
    footer: RunFooter | None = None,
    generated_at: str = "",
    recipient_timezone: str = "UTC",
    standalone_table: bool = False,
) -> str:
    """Render the inline-styled, light/dark-safe 3-band email footer block."""
    bands: list[str] = []

    # Band 1: Conditional coverage caveat (omitted completely when healthy).
    coverage_note = (footer.coverage_note if footer else "").strip()
    if coverage_note:
        bands.append(
            '<div style="border-left:3px solid #d9a036;background:#fdf6e7;color:#734b00;'
            "padding:8px 11px;border-radius:0 5px 5px 0;margin:0 0 11px 0;"
            'font-size:12px;line-height:1.5;">'
            f"<strong>Coverage note:</strong> {html.escape(coverage_note)}"
            "</div>"
        )

    # Band 2: Action links (View in Briefs · Brief settings · optional domain links).
    link_html_parts: list[str] = []
    base = _safe_http_url(public_url).rstrip("/")
    if base:
        if run_id:
            run_href = html.escape(f"{base}/connections/runs/{run_id}", quote=True)
            link_html_parts.append(
                f'<a href="{run_href}" style="color:#1a73e8;text-decoration:none;font-weight:500;">'
                "View in Briefs</a>"
            )
        settings_href = html.escape(f"{base}/?view=briefs", quote=True)
        link_html_parts.append(
            f'<a href="{settings_href}" style="color:#1a73e8;text-decoration:none;font-weight:500;">'
            "Brief settings</a>"
        )
    if footer and footer.extra_links:
        for link in footer.extra_links:
            safe_href = _safe_http_url(link.url)
            if safe_href:
                link_html_parts.append(
                    f'<a href="{html.escape(safe_href, quote=True)}" '
                    'style="color:#1a73e8;text-decoration:none;font-weight:500;">'
                    f"{html.escape(link.label)}</a>"
                )
    if link_html_parts:
        sep = '<span style="color:#9aa1ac;margin:0 5px;">·</span>'
        bands.append(
            f'<div style="margin:0 0 6px 0;font-size:12px;line-height:1.5;">'
            f"{sep.join(link_html_parts)}</div>"
        )

    # Band 3: Quiet proportional provenance line (neutral mid-gray readable on light & dark).
    prov_parts: list[str] = []
    if footer and footer.scope_summary.strip():
        prov_parts.append(html.escape(footer.scope_summary.strip()))
    if footer and footer.model.strip():
        prov_parts.append(html.escape(footer.model.strip()))
    if footer and footer.components:
        for comp in footer.components:
            prov_parts.append(_format_identity_span(comp))
    if producer is not None:
        prov_parts.append(_format_identity_span(producer))
    eff_ts = (footer.generated_at if footer and footer.generated_at else "") or generated_at
    ts_label = _format_generated_at(eff_ts, recipient_timezone)
    if ts_label:
        prov_parts.append(html.escape(ts_label))
    if run_id:
        prov_parts.append(f"run {html.escape(run_id)}")

    if prov_parts:
        bands.append(
            '<div style="font-size:11px;line-height:1.5;color:#767d86;margin:0;">'
            + " · ".join(prov_parts)
            + "</div>"
        )

    if not bands:
        return ""

    comment_bits: list[str] = []
    if footer and footer.components:
        comp_str = ",".join(
            f"{c.service}@{c.version}"
            + (f"@{c.short_revision}" if c.source_revision != "unknown" else "")
            for c in footer.components
        )
        comment_bits.append(f"components={comp_str}")
    if producer is not None:
        comment_bits.append(f"producer={producer.service}@{producer.version}")
        comment_bits.append(f"rev={producer.source_revision}")
    comment_bits.append(f"via={BUILD.service}@{BUILD.version}@{BUILD.short_revision}")
    if eff_ts:
        comment_bits.append(f"generated_at={eff_ts}")
    if run_id:
        comment_bits.append(f"run={run_id}")
    comment = f"<!-- {' '.join(comment_bits).replace('--', '- -')} -->" if comment_bits else ""

    inner = (
        '<div style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif;'
        'border-top:1px solid #cfd4dc;padding-top:12px;margin:22px 0 0 0;color:#767d86;">'
        + "".join(bands)
        + f"</div>{comment}"
    )

    if not standalone_table:
        return inner

    return (
        '<table role="presentation" width="100%" align="center" cellpadding="0" cellspacing="0" '
        'border="0" style="width:100%;max-width:640px;border-collapse:collapse;margin:0 auto;">'
        f'<tr><td style="padding:0 20px 20px 20px;">{inner}</td></tr></table>'
    )


def compose_email_html(
    rendered_html: str,
    *,
    run_id: str,
    public_url: str = "",
    producer: ProducerIdentity | dict[str, Any] | str | None = None,
    footer: RunFooter | dict[str, Any] | str | None = None,
    generated_at: str = "",
    recipient_timezone: str = "UTC",
) -> str:
    """Attach the canonical email footer at send time without mutating stored archive HTML.

    - If `<!-- BRIEFS_FOOTER -->` is present, replaces it inline inside the producer's container.
    - Else if structured `producer` or `footer` metadata was supplied, appends a self-contained
      centered 640px table before `</body>`.
    - Else (legacy external HTML with neither slot nor metadata), returns `rendered_html` untouched
      to avoid double footers.
    """
    if not rendered_html:
        return rendered_html
    parsed_producer = parse_producer(producer)
    parsed_footer = parse_footer(footer)
    has_slot = FOOTER_SLOT in rendered_html
    if not has_slot and parsed_producer is None and parsed_footer is None:
        return rendered_html

    block = render_email_footer_block(
        run_id=run_id,
        public_url=public_url,
        producer=parsed_producer,
        footer=parsed_footer,
        generated_at=generated_at,
        recipient_timezone=recipient_timezone,
        standalone_table=not has_slot,
    )
    if not block:
        return rendered_html.replace(FOOTER_SLOT, "", 1) if has_slot else rendered_html

    if has_slot:
        return rendered_html.replace(FOOTER_SLOT, block, 1)

    ends = list(_BODY_END_RE.finditer(rendered_html))
    if ends:
        at = ends[-1].start()
        return rendered_html[:at] + block + rendered_html[at:]
    return rendered_html + block


def prepare_iframe_html(rendered_html: str) -> str:
    """Prepare archived brief HTML for the History sandboxed iframe.

    Strips any unexpanded footer slot and adds `<base target="_blank">` when absent so
    article/source links open in a new tab instead of navigating inside the iframe.
    """
    out = rendered_html.replace(FOOTER_SLOT, "") if FOOTER_SLOT in rendered_html else rendered_html
    if _BASE_TAG_RE.search(out):
        return out
    match = _HEAD_START_RE.search(out)
    if match:
        idx = match.end()
        return out[:idx] + '<base target="_blank">' + out[idx:]
    return '<base target="_blank">' + out
