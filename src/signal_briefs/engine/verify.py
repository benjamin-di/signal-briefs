"""Deterministic post-synthesis citation URL verifier.

Every citation emitted by the LLM MUST use https:// AND match a verbatim URL
returned by the source adapters in this run. Fabricated or tampered URLs are
dropped deterministically before rendering.
"""

from __future__ import annotations

from ..models import (
    AnyBrief,
    AuthorEntry,
    BriefCitation,
    EpisodeGuide,
    EvidenceBullet,
    GaugeBrief,
    PeopleBrief,
    Theme,
    TopicBrief,
    TopSignal,
    is_safe_http_url,
)


def _valid_citation(c: BriefCitation, allowed_urls: set[str]) -> bool:
    return is_safe_http_url(c.url) and c.url in allowed_urls


def _filter_top_signals(items: list[TopSignal], allowed_urls: set[str]) -> list[TopSignal]:
    return [t for t in items if _valid_citation(t.citation, allowed_urls)]


def _filter_bullets(items: list[EvidenceBullet], allowed_urls: set[str]) -> list[EvidenceBullet]:
    return [b for b in items if _valid_citation(b.citation, allowed_urls)]


def _filter_themes(items: list[Theme], allowed_urls: set[str]) -> list[Theme]:
    out: list[Theme] = []
    for th in items:
        valid_contribs = [c for c in th.contributors if _valid_citation(c, allowed_urls)]
        if valid_contribs:
            out.append(th.model_copy(update={"contributors": valid_contribs}))
    return out


def _filter_episode_guides(items: list[EpisodeGuide], allowed_urls: set[str]) -> list[EpisodeGuide]:
    # Score and passage come from the source (engine.episodes), never from the model.
    from_source = {"score": None, "passage": "", "passage_url": "", "passage_note": ""}
    return [
        g.model_copy(update=from_source) for g in items if _valid_citation(g.citation, allowed_urls)
    ]


def verify_citations(brief: AnyBrief, allowed_urls: set[str]) -> AnyBrief:
    """Return a copy of `brief` containing only verified, safe HTTPS citations."""
    if isinstance(brief, PeopleBrief):
        authors: list[AuthorEntry] = []
        for entry in brief.per_author:
            if entry.status != "new_posts":
                authors.append(entry.model_copy(update={"posts": []}))
                continue
            kept = _filter_bullets(entry.posts, allowed_urls)
            if kept:
                authors.append(entry.model_copy(update={"posts": kept}))
            else:
                authors.append(entry.model_copy(update={"status": "quiet", "posts": []}))
        return brief.model_copy(
            update={
                "top_signal": _filter_top_signals(brief.top_signal, allowed_urls),
                "themes": _filter_themes(brief.themes, allowed_urls),
                "per_author": authors,
            }
        )

    if isinstance(brief, GaugeBrief):
        return brief.model_copy(
            update={
                "top_signal": _filter_top_signals(brief.top_signal, allowed_urls),
                "metric_bullets": _filter_bullets(brief.metric_bullets, allowed_urls),
                "evidence_for": _filter_bullets(brief.evidence_for, allowed_urls),
                "evidence_against": _filter_bullets(brief.evidence_against, allowed_urls),
            }
        )

    if isinstance(brief, TopicBrief):
        return brief.model_copy(
            update={
                "top_signal": _filter_top_signals(brief.top_signal, allowed_urls),
                "developments": _filter_themes(brief.developments, allowed_urls),
                "episode_guides": _filter_episode_guides(brief.episode_guides, allowed_urls),
                "notable_takes": _filter_bullets(brief.notable_takes, allowed_urls),
                "also_new": [],
            }
        )

    raise TypeError(f"unsupported brief type: {type(brief)!r}")
