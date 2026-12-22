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


def _episode_of(guide: EpisodeGuide, items: list[SourceItem]) -> SourceItem | None:
    """The episode a guide is about. Some shows publish every episode under one
    audio URL, so among several the cited key, then the title, decides."""
    same_url = [item for item in items if item.url == guide.citation.url]
    if len(same_url) > 1:
        title = guide.episode.rsplit(" (", 1)[0].strip().casefold()
        for item in same_url:
            if guide.citation.item_key and guide.citation.item_key == item.item_key:
                return item
        for item in same_url:
            if title and title in (item.title or "").casefold():
                return item
    return same_url[0] if same_url else None


def rank_episodes(brief: TopicBrief, filtered: FilteredSources) -> TopicBrief:
    """Attach scores and passages, rank the guides, and name every episode left out."""
    left = [
        item
        for result in filtered.results
        for item in result.items
        if item.source_kind == "podcast"
    ]
    if not left:
        return brief

    guides: list[EpisodeGuide] = []
    for guide in brief.episode_guides:
        item = _episode_of(guide, left)
        if item is None:  # not a new episode, or already in the guide
            continue
        left.remove(item)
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

    also_new = [
        AlsoNew(label=item.title or item.author or "Episode", url=item.url, score=_score(item))
        for item in left
    ]
    return brief.model_copy(update={"episode_guides": ranked, "also_new": also_new})
