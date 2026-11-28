"""Render validated briefs to Outlook-safe HTML email, Markdown archive, and subject lines."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from ..build_identity import BUILD
from ..models import (
    AnyBrief,
    BriefCitation,
    BriefDefinition,
    GaugeBrief,
    PeopleBrief,
    TONE_MARK,
    Tone,
    TopicBrief,
    extract_x_status_id,
)

_TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"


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
    return "#b58900"


def _format_author(citation: BriefCitation | Any) -> str:
    """Prepend `@` only for X/Twitter citations; prefer explicit label for podcast/news/web."""
    author = str(getattr(citation, "author", "") or "").strip() or "source"
    label = str(getattr(citation, "label", "") or "").strip()
    url = str(getattr(citation, "url", "") or "")
    if extract_x_status_id(url) is not None:
        return author if author.startswith("@") else f"@{author}"
    return (label or author).lstrip("@")


def _make_env(*, autoescape: bool) -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(_TEMPLATE_DIR)),
        autoescape=select_autoescape(["html", "j2"]) if autoescape else False,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.globals["tone_mark"] = _tone_mark
    env.globals["direction_mark"] = _direction_mark
    env.globals["gauge_color"] = _gauge_color
    env.globals["format_author"] = _format_author
    return env


def _clean_subject(text: str, *, max_len: int = 112) -> str:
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
    env = _make_env(autoescape=True)
    if isinstance(brief, PeopleBrief):
        tmpl = env.get_template("email_people.html.j2")
    elif isinstance(brief, GaugeBrief):
        tmpl = env.get_template("email_gauge.html.j2")
    elif isinstance(brief, TopicBrief):
        tmpl = env.get_template("email_topic.html.j2")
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
        footer_line=BUILD.email_footer(),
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
    env = _make_env(autoescape=False)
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
