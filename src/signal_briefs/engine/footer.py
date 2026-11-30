"""Canonical 3-band email footer composer and provenance helpers.

Separates email chrome (View in Briefs, Brief settings, producer rev) from
stored archive HTML served inside the History reader iframe.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone, tzinfo
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..build_identity import BUILD
from ..models import AnyBrief, PeopleBrief, ProducerIdentity, RunFooter
from .render import _get_env
from .tokens import CAVEAT_DARK_STYLE

FOOTER_SLOT = "<!-- BRIEFS_FOOTER -->"
_BODY_END_RE = re.compile(r"</body\s*>", re.IGNORECASE)
_HEAD_START_RE = re.compile(r"<head(?:\s[^>]*)?>", re.IGNORECASE)
_HEAD_END_RE = re.compile(r"</head\s*>", re.IGNORECASE)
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


def _identity_item(ident: ProducerIdentity) -> dict[str, str]:
    rev_label = (
        f" ({ident.short_revision})"
        if ident.source_revision and ident.source_revision != "unknown"
        else ""
    )
    return {
        "text": f"{ident.service} {ident.version}{rev_label}",
        "title": f"Source revision: {ident.source_revision}",
    }


def render_email_footer_block(
    *,
    run_id: str,
    public_url: str = "",
    brief_slug: str = "",
    producer: ProducerIdentity | None = None,
    footer: RunFooter | None = None,
    generated_at: str = "",
    recipient_timezone: str = "UTC",
    standalone_table: bool = False,
) -> str:
    """Render the canonical, light/dark-safe 3-band email footer block via Jinja2."""
    coverage_note = (footer.coverage_note if footer else "").strip()

    action_links: list[dict[str, Any]] = []
    base = _safe_http_url(public_url).rstrip("/")
    slug = (brief_slug or "").strip()
    if base:
        if run_id:
            action_links.append(
                {
                    "label": "View in Briefs",
                    "url": f"{base}/connections/runs/{run_id}",
                    "external": False,
                }
            )
        settings_url = f"{base}/?view=briefs#brief-{slug}" if slug else f"{base}/?view=briefs"
        action_links.append({"label": "Brief settings", "url": settings_url, "external": False})
    if footer and footer.extra_links:
        for link in footer.extra_links:
            safe_href = _safe_http_url(link.url)
            if safe_href:
                action_links.append({"label": link.label, "url": safe_href, "external": True})

    prov_items: list[dict[str, str]] = []
    if footer and footer.scope_summary.strip():
        prov_items.append({"text": footer.scope_summary.strip(), "title": ""})
    if footer and footer.model.strip():
        prov_items.append({"text": footer.model.strip(), "title": ""})
    if footer and footer.components:
        for comp in footer.components:
            prov_items.append(_identity_item(comp))
    if producer is not None:
        prov_items.append(_identity_item(producer))
    eff_ts = (footer.generated_at if footer and footer.generated_at else "") or generated_at
    ts_label = _format_generated_at(eff_ts, recipient_timezone)
    if ts_label:
        prov_items.append({"text": ts_label, "title": ""})
    if run_id:
        prov_items.append({"text": f"run {run_id}", "title": ""})

    if not coverage_note and not action_links and not prov_items:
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
    comment_text = " ".join(comment_bits).replace("--", "- -") if comment_bits else ""

    tmpl = _get_env(True).get_template("_footer.html.j2")
    return tmpl.render(
        coverage_note=coverage_note,
        action_links=action_links,
        prov_items=prov_items,
        comment_text=comment_text,
        standalone_table=standalone_table,
    ).strip()


def _inject_footer_dark_style(doc: str) -> str:
    """Ensure external/passthrough HTML gets dark-mode CSS for .briefs-caveat and .briefs-footer."""
    if ".briefs-caveat" in doc and ".briefs-footer" in doc:
        return doc
    match = _HEAD_END_RE.search(doc)
    if match:
        at = match.start()
        return doc[:at] + CAVEAT_DARK_STYLE + doc[at:]
    return CAVEAT_DARK_STYLE + doc


def compose_email_html(
    rendered_html: str,
    *,
    run_id: str,
    public_url: str = "",
    brief_slug: str = "",
    producer: ProducerIdentity | dict[str, Any] | str | None = None,
    footer: RunFooter | dict[str, Any] | str | None = None,
    generated_at: str = "",
    recipient_timezone: str = "UTC",
) -> str:
    """Attach the canonical email footer at send time without mutating stored archive HTML.

    - If `<!-- BRIEFS_FOOTER -->` is present, replaces it inline inside the producer's container.
    - Else if structured `producer` or `footer` metadata was supplied, appends a self-contained
      centered 680px table before `</body>`.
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
        brief_slug=brief_slug,
        producer=parsed_producer,
        footer=parsed_footer,
        generated_at=generated_at,
        recipient_timezone=recipient_timezone,
        standalone_table=not has_slot,
    )
    if not block:
        return rendered_html.replace(FOOTER_SLOT, "", 1) if has_slot else rendered_html

    styled_html = _inject_footer_dark_style(rendered_html)
    if has_slot:
        return styled_html.replace(FOOTER_SLOT, block, 1)

    ends = list(_BODY_END_RE.finditer(styled_html))
    if ends:
        at = ends[-1].start()
        return styled_html[:at] + block + styled_html[at:]
    return styled_html + block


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
