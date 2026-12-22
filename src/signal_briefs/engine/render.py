"""Render validated briefs to Outlook-safe HTML email, Markdown archive, and subject lines."""

from __future__ import annotations

import re
from functools import lru_cache, partial
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from ..models import (
    AnyBrief,
    BriefCitation,
    BriefDefinition,
    ExternalEmailHeader,
    GaugeBrief,
    PeopleBrief,
    TONE_MARK,
    Tone,
    TopicBrief,
    extract_x_status_id,
)
from .tokens import EMAIL_TOKENS

_TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
_FORBIDDEN_FRAGMENT_TAG_RE = re.compile(
    r"<\s*(?:!doctype|/?\s*(?:html|head|body|script|iframe|object|embed)\b)",
    re.IGNORECASE,
)
_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")


def _tone_mark(tone: Any) -> str:
    if isinstance(tone, Tone):
        return TONE_MARK.get(tone, "•")
    try:
        return TONE_MARK.get(Tone(tone), "•")
    except (ValueError, KeyError):
        return "•"


def _direction_mark(direction: str, labels: tuple[str, str, str]) -> str:
    low = direction.strip().lower()
    if low == labels[0].lower() or low in {"tightening", "rising", "up"}:
        return "↑"
    if low == labels[2].lower() or low in {"easing", "falling", "down"}:
        return "↓"
    return "→"


def _gauge_color(state: str, labels: tuple[str, str, str]) -> str:
    low = state.strip().lower()
    if low == labels[0].lower():
        return "#a83232"
    if low == labels[2].lower():
        return "#2e7d32"
    return "#946200"


def _gauge_class(state: str, labels: tuple[str, str, str]) -> str:
    low = state.strip().lower()
    if low == labels[0].lower():
        return "gauge-tight"
    if low == labels[2].lower():
        return "gauge-loose"
    return "gauge-balanced"


def _format_author(citation: BriefCitation | Any) -> str:
    """Prepend `@` only for X/Twitter citations; prefer explicit label for podcast/news/web."""
    author = str(getattr(citation, "author", "") or "").strip() or "source"
    label = str(getattr(citation, "label", "") or "").strip()
    url = str(getattr(citation, "url", "") or "")
    if extract_x_status_id(url) is not None:
        return author if author.startswith("@") else f"@{author}"
    return (label or author).lstrip("@")


@lru_cache(maxsize=2)
def _get_env(autoescape: bool) -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(_TEMPLATE_DIR)),
        autoescape=select_autoescape(["html", "j2"]) if autoescape else False,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.globals["tokens"] = EMAIL_TOKENS
    env.globals["tone_mark"] = _tone_mark
    env.globals["direction_mark"] = _direction_mark
    env.globals["gauge_color"] = _gauge_color
    env.globals["gauge_class"] = _gauge_class
    env.globals["format_author"] = _format_author
    env.globals["short_label"] = partial(_clean_single_line, max_len=80)
    return env


def _clean_single_line(text: str, *, max_len: int) -> str:
    cleaned = " ".join(text.replace("\r", " ").replace("\n", " ").split())
    if len(cleaned) <= max_len:
        return cleaned
    cutoff = max_len - 1
    candidate = cleaned[:cutoff]
    split_at = max(candidate.rfind(" "), candidate.rfind(","))
    if split_at >= int(max_len * 0.45):
        candidate = candidate[:split_at]
    candidate = candidate.rstrip(" ,·-—:;")
    return f"{candidate}…"


def _clean_subject(text: str, *, max_len: int = 112) -> str:
    return _clean_single_line(text, max_len=max_len)


def _build_preheader(brief: AnyBrief, definition: BriefDefinition) -> str:
    if isinstance(brief, GaugeBrief):
        arrow = _direction_mark(brief.gauge.direction, definition.editorial.gauge_direction_labels)
        lead = f"{brief.gauge.state.upper()} {arrow} {brief.gauge.direction}"
        if brief.gauge.one_line.strip():
            return _clean_single_line(f"{lead} — {brief.gauge.one_line}", max_len=160)
        return _clean_single_line(lead, max_len=160)
    if isinstance(brief, TopicBrief):
        if brief.executive_summary.strip():
            return _clean_single_line(brief.executive_summary, max_len=160)
        if brief.top_signal:
            return _clean_single_line(brief.top_signal[0].headline, max_len=160)
        if brief.developments:
            return _clean_single_line(brief.developments[0].label, max_len=160)
        if brief.also_new:
            return _clean_single_line(
                "New: " + "; ".join(e.label for e in brief.also_new), max_len=160
            )
        return "Quiet window — no new substantive items."
    if isinstance(brief, PeopleBrief):
        if brief.top_signal:
            return _clean_single_line(brief.top_signal[0].headline, max_len=160)
        if brief.themes:
            return _clean_single_line(
                f"{brief.themes[0].label}: {brief.themes[0].summary}", max_len=160
            )
        return "Quiet window — no new substantive posts."
    return ""


def render_subject(
    definition: BriefDefinition,
    brief: AnyBrief,
    *,
    label: str,
    today: str,
) -> str:
    if isinstance(brief, GaugeBrief):
        arrow = _direction_mark(brief.gauge.direction, definition.editorial.gauge_direction_labels)
        base = f"{definition.title} — {brief.gauge.state.upper()} {arrow} · {today}"
        themes = brief.subject_themes[:2]
        return _clean_subject(f"{base} · {', '.join(themes)}" if themes else base)
    themes = brief.subject_themes or (["quiet window"] if brief.n_new == 0 else [])
    base = f"{definition.title} — {label} {today}"
    return _clean_subject(f"{base} · {', '.join(themes)}" if themes else base)


def render_email_html(
    definition: BriefDefinition,
    brief: AnyBrief,
    *,
    label: str,
    today: str,
    n_new: int,
    n_seen: int,
    n_sources: int,
    model: str,
    run_id: str,
) -> str:
    env = _get_env(True)
    src_noun = "source" if n_sources == 1 else "sources"
    if isinstance(brief, PeopleBrief):
        tmpl = env.get_template("email_people.html.j2")
        page_title = f"{definition.title} — {label} {today}"
        header_kicker = f"{definition.title} · {label} · {today}"
        header_subtitle = f"{n_new} new items · {n_sources} {src_noun} ({n_seen} seen)"
    elif isinstance(brief, GaugeBrief):
        tmpl = env.get_template("email_gauge.html.j2")
        page_title = f"{definition.title} — {today}"
        header_kicker = f"{definition.title} · {today}"
        q_noun = "query" if n_sources == 1 else "queries"
        header_subtitle = f"{n_new} new items · {n_sources} {q_noun} ({n_seen} seen)"
    elif isinstance(brief, TopicBrief):
        tmpl = env.get_template("email_topic.html.j2")
        page_title = f"{definition.title} — {label} {today}"
        header_kicker = f"{definition.title} · {label} · {today}"
        header_subtitle = f"{n_new} new items · {n_sources} {src_noun} ({n_seen} seen)"
    else:
        raise TypeError(f"unsupported brief type: {type(brief)!r}")

    return tmpl.render(
        definition=definition,
        brief=brief,
        label=label,
        today=today,
        n_new=n_new,
        n_seen=n_seen,
        n_sources=n_sources,
        model=model,
        run_id=run_id,
        page_title=page_title,
        preheader=_build_preheader(brief, definition),
        header_kicker=header_kicker,
        header_subtitle=header_subtitle,
        header_pills=list(brief.tickers),
    )


def render_external_shell(
    *,
    title: str,
    body_html: str,
    header: ExternalEmailHeader | dict[str, Any] | None = None,
) -> str:
    """Wrap an external producer's inner HTML fragment in the canonical Briefs email shell."""
    raw_body = (body_html or "").strip()
    if not raw_body:
        raise ValueError("body_html must be a non-empty HTML fragment")
    if _FORBIDDEN_FRAGMENT_TAG_RE.search(raw_body):
        raise ValueError(
            "body_html must be an inner HTML fragment without full-document or script tags"
        )
    if "<!--" in _HTML_COMMENT_RE.sub("", raw_body):
        raise ValueError("body_html must not contain unclosed HTML comments")
    parsed_header: ExternalEmailHeader | None
    if header is None:
        parsed_header = None
    elif isinstance(header, ExternalEmailHeader):
        parsed_header = header
    else:
        parsed_header = ExternalEmailHeader.model_validate(header)

    env = _get_env(True)
    tmpl = env.get_template("email_external.html.j2")
    return tmpl.render(
        page_title=_clean_single_line(title, max_len=160) or "Brief",
        preheader=parsed_header.preheader if parsed_header else "",
        header_kicker=parsed_header.kicker if parsed_header else "",
        header_subtitle=parsed_header.summary_line if parsed_header else "",
        header_pills=list(parsed_header.pills) if parsed_header else [],
        body_html=raw_body,
    )


def render_archive_markdown(
    definition: BriefDefinition,
    brief: AnyBrief,
    *,
    label: str,
    today: str,
    n_new: int,
    n_seen: int,
    n_sources: int,
    model: str,
    run_id: str,
) -> str:
    env = _get_env(False)
    tmpl = env.get_template("archive.md.j2")
    return tmpl.render(
        definition=definition,
        brief=brief,
        archetype=definition.archetype.value,
        label=label,
        today=today,
        n_new=n_new,
        n_seen=n_seen,
        n_sources=n_sources,
        model=model,
        run_id=run_id,
    )
