"""The daily brief's listening list is ranked by code from what the source says."""

from __future__ import annotations

from signal_briefs.engine import (
    rank_episodes,
    render_archive_markdown,
    render_email_html,
    verify_citations,
)
from signal_briefs.models import (
    AlsoNew,
    Archetype,
    BriefCitation,
    BriefDefinition,
    EpisodeGuide,
    FilteredSources,
    SourceItem,
    SourceResult,
    SourceSpec,
    TopicBrief,
    Visibility,
)


def _item(name: str, score: int | None, *, url: str = "", passage: str = "") -> SourceItem:
    closing = f"{score}/10. Adds candour.\n\n{passage}" if score else "Skim. The first half."
    return SourceItem(
        url=url or f"https://cdn.example/{name}.mp3",
        item_key=f"podcast:{name}",
        author="Show",
        title=f"Show · {name}",
        source_kind="podcast",
        content=f"[1] Show · {name}\nTL;DR\n\nWe rate it 9/10 on air.\n\n"
        f"Worth listening in full?\n\n{closing}\n\nJargon\n\n- X — y",
    )


def _filtered(*items: SourceItem) -> FilteredSources:
    return FilteredSources(
        results=[SourceResult(key="podcasts", items=list(items))],
        new_item_keys=[i.item_key for i in items],
        n_new=len(items),
        n_dropped=0,
        failed_keys=[],
        quiet_keys=[],
        allowed_urls={i.url for i in items},
    )


def _guide(item: SourceItem, verdict: str = "listen", **extra: object) -> EpisodeGuide:
    return EpisodeGuide(
        show="Show",
        episode=str(item.title),
        verdict=verdict,
        citation=BriefCitation(author="Show", url=item.url),
        **extra,
    )


def _run(items: list[SourceItem], guides: list[EpisodeGuide]) -> TopicBrief:
    filtered = _filtered(*items)
    verified = verify_citations(TopicBrief(episode_guides=guides), filtered.allowed_urls)
    assert isinstance(verified, TopicBrief)
    return rank_episodes(verified, filtered)


def test_source_scores_rank_the_guide_and_at_most_three_are_listens() -> None:
    items = [_item(f"e{i}", s) for i, s in enumerate([2, 6, 5, 8, 7, 6])]
    out = _run(items, [_guide(i, "skim") for i in items])
    assert [(g.score, g.verdict) for g in out.episode_guides] == [
        (8, "listen"),
        (7, "listen"),
        (6, "listen"),
        (6, "skim"),
        (5, "skim"),
        (2, "skip"),
    ]


def test_best_passage_comes_from_the_source_with_a_link_that_starts_there() -> None:
    passage = "Best passage: [00:15:03]–[01:19:35] — the terminal value argument."
    audio = _item("audio", 7, passage=passage)
    video = _item("video", 6, passage=passage, url="https://www.youtube.com/watch?v=abc")
    out = _run([audio, video], [_guide(audio), _guide(video)])
    first, second = out.episode_guides
    assert first.passage == "00:15:03–01:19:35"
    assert first.passage_note == "the terminal value argument."
    assert first.passage_url == "https://cdn.example/audio.mp3#t=903"
    assert second.passage_url == "https://www.youtube.com/watch?v=abc&t=903s"


def test_model_cannot_supply_scores_passages_or_leftovers() -> None:
    item = _item("e", 3)
    guide = _guide(item, score=10, passage="00:00:01–00:00:02", passage_url="https://evil.example")
    out = _run([item], [guide])
    assert out.episode_guides[0].score == 3
    assert out.episode_guides[0].passage == out.episode_guides[0].passage_url == ""

    plain = TopicBrief(also_new=[AlsoNew(label="x", url="https://evil.example")])
    verified = verify_citations(plain, set())
    assert isinstance(verified, TopicBrief) and verified.also_new == []


def test_summaries_without_a_score_keep_the_models_verdict() -> None:
    items = [_item("old", None), _item("new", 7), _item("low", 2)]
    out = _run(items, [_guide(items[0], "skim"), _guide(items[1]), _guide(items[2])])
    assert [(g.score, g.verdict) for g in out.episode_guides] == [
        (7, "listen"),
        (None, "skim"),
        (2, "skip"),
    ]


def test_every_new_episode_is_named_even_when_the_guide_omits_it() -> None:
    items = [_item(f"e{i}", 4) for i in range(4)]
    out = _run(items, [_guide(items[0]), _guide(items[0])])
    assert len(out.episode_guides) == 1
    assert [e.label for e in out.also_new] == ["Show · e1", "Show · e2", "Show · e3"]


def test_ranked_guide_renders_in_mail_and_archive() -> None:
    top = _item("top", 7, passage="Best passage: [00:01:00]–[00:05:00] — the row & the reply.")
    low = _item("low", 2, passage="Best passage: [00:02:00]–[00:03:00] — nothing much.")
    out = _run([top, low, _item("left", 4)], [_guide(top), _guide(low)])
    definition = BriefDefinition(
        slug="podcast-daily",
        title="Podcast Daily",
        visibility=Visibility.CURATED,
        archetype=Archetype.TOPIC,
        sources=[SourceSpec(kind="podcast")],
    )
    common = dict(
        label="PM", today="2026-12-22", n_new=3, n_seen=0, n_sources=1, model="m", run_id="r"
    )
    page = render_email_html(definition, out, **common)  # type: ignore[arg-type]
    assert "▶ 00:01:00–00:05:00" in page and "the row &amp; the reply." in page
    assert "7/10" in page and "Also new:" in page and "Show · left" in page
    assert "00:02:00" not in page  # nothing to play in a skipped episode
    # The picks come first, before the themes and the full guide.
    assert page.index("Worth playing") < page.index("Episode Guide")
    assert page.index("https://cdn.example/top.mp3#t=60") < page.index("Episode Guide")
    unscored = _run([_item("old", None)], [_guide(_item("old", None))])
    assert "Worth playing" not in render_email_html(definition, unscored, **common)  # type: ignore[arg-type]
    note = render_archive_markdown(definition, out, **common)  # type: ignore[arg-type]
    assert "Best passage: [00:01:00–00:05:00](https://cdn.example/top.mp3#t=60)" in note
    assert "Also new: [Show · left](https://cdn.example/left.mp3)" in note
