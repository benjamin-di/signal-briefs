"""Turn synthesized episode guides into a ranked listening list.

The podcast service scores each episode (N/10) and names its best passage when
it summarizes the full transcript. Synthesis only sees the summaries, so those
facts are taken from the source text here, never from the model: which episodes
to play is a ranking within this brief, and an invented timestamp cannot appear.
"""

from __future__ import annotations

import re

from ..models import AlsoNew, EpisodeGuide, FilteredSources, SourceItem, TopicBrief

MAX_LISTEN = 3
LISTEN_SCORE = 6
SKIM_SCORE = 5

_VERDICT_HEADING = "worth listening in full?"
_SCORE_RE = re.compile(r"\b(10|[1-9])\s*/\s*10\b")
_PASSAGE_RE = re.compile(
    r"Best passage:?\s*\[?(\d{1,2}:\d{2}:\d{2})\]?\s*[–—-]\s*\[?(\d{1,2}:\d{2}:\d{2})\]?[\s.:;,–—-]*([^\n]*)",
    re.IGNORECASE,
)
_ORDER = {"listen": 0, "skim": 1, "skip": 2}


def _seconds(stamp: str) -> int:
    hours, minutes, seconds = (int(part) for part in stamp.split(":"))
    return hours * 3600 + minutes * 60 + seconds


def _verdict_text(item: SourceItem) -> str:
    at = item.content.lower().rfind(_VERDICT_HEADING)
    return item.content[at + len(_VERDICT_HEADING) :] if at >= 0 else ""


def _score(item: SourceItem) -> int | None:
    match = _SCORE_RE.search(_verdict_text(item))
    return int(match[1]) if match else None


def _passage(item: SourceItem) -> dict[str, str]:
    match = _PASSAGE_RE.search(_verdict_text(item))
    if not match or _seconds(match[2]) <= _seconds(match[1]):
        return {}
    start = _seconds(match[1])
    youtube = "youtube.com/watch" in item.url or "youtu.be/" in item.url
    if youtube:
        url = f"{item.url}{'&' if '?' in item.url else '?'}t={start}s"
    else:
        # Media fragment: browsers start a directly linked audio file there.
        url = f"{item.url.split('#', 1)[0]}#t={start}"
    return {
        "passage": f"{match[1]}–{match[2]}",
        "passage_url": url,
        "passage_note": match[3].strip()[:300],
    }


def rank_episodes(brief: TopicBrief, filtered: FilteredSources) -> TopicBrief:
    """Attach scores and passages, rank the guides, and name every episode left out."""
    items = {
        item.url: item
        for result in filtered.results
        for item in result.items
        if item.source_kind == "podcast"
    }
    if not items:
        return brief

    guides: list[EpisodeGuide] = []
    for guide in brief.episode_guides:
        item = items.get(guide.citation.url)
        if item is None or any(g.citation.url == guide.citation.url for g in guides):
            continue
        guides.append(guide.model_copy(update={"score": _score(item), **_passage(item)}))

    # Best first; an episode summarized before scores existed keeps its place
    # among the middling ones and the model's own verdict.
    guides.sort(key=lambda g: -(g.score if g.score is not None else SKIM_SCORE))
    listens = 0
    ranked: list[EpisodeGuide] = []
    for guide in guides:
        if guide.score is None:
            verdict = guide.verdict
        elif guide.score >= LISTEN_SCORE:
            verdict = "listen"
        else:
            verdict = "skim" if guide.score >= SKIM_SCORE else "skip"
        if verdict == "listen":
            listens += 1
            if listens > MAX_LISTEN:
                verdict = "skim"
        ranked.append(guide.model_copy(update={"verdict": verdict}))
    ranked.sort(key=lambda g: _ORDER[g.verdict])

    covered = {g.citation.url for g in ranked}
    also_new = [
        AlsoNew(label=item.title or item.author or "Episode", url=url, score=_score(item))
        for url, item in items.items()
        if url not in covered
    ]
    return brief.model_copy(update={"episode_guides": ranked, "also_new": also_new})
