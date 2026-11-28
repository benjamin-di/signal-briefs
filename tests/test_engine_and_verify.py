"""Tests for synthesis prompts, hard citation verification, rendering, LLMClient, and migration."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from signal_briefs.config import LLMSettings
from signal_briefs.engine import (
    build_synthesis_prompts,
    extract_legacy_seen_keys,
    render_archive_markdown,
    render_email_html,
    render_subject,
    verify_citations,
)
from signal_briefs.llm import LLMClient
from signal_briefs.models import (
    Archetype,
    AuthorEntry,
    BriefCitation,
    BriefDefinition,
    DateWindow,
    EvidenceBullet,
    FilteredSources,
    GaugeBrief,
    GaugeReading,
    PeopleBrief,
    SourceSpec,
    Tone,
    TopSignal,
    TopicBrief,
    TopicQuerySpec,
)


def test_verify_citations_drops_invented_and_unsafe_urls() -> None:
    allowed = {"https://x.com/real/status/111"}
    brief = PeopleBrief(
        top_signal=[
            TopSignal(
                headline="Real signal",
                rationale="Verified",
                citation=BriefCitation(author="real", url="https://x.com/real/status/111"),
            ),
            TopSignal(
                headline="Hallucinated",
                rationale="Fake URL",
                citation=BriefCitation(author="fake", url="https://x.com/fake/status/999"),
            ),
            TopSignal(
                headline="XSS attempt",
                rationale="Unsafe scheme",
                citation=BriefCitation(author="xss", url="javascript:alert(1)"),
            ),
        ],
        per_author=[
            AuthorEntry(
                author="ghost",
                status="new_posts",
                posts=[
                    EvidenceBullet(
                        bullet="Invented post",
                        citation=BriefCitation(
                            author="ghost", url="https://x.com/ghost/status/404"
                        ),
                    )
                ],
            )
        ],
    )
    verified = verify_citations(brief, allowed)
    assert isinstance(verified, PeopleBrief)
    assert len(verified.top_signal) == 1
    assert verified.top_signal[0].citation.url == "https://x.com/real/status/111"
    # Author whose only post was hallucinated is downgraded to quiet.
    assert verified.per_author[0].status == "quiet"
    assert verified.per_author[0].posts == []

    # P1 regression: status='not_found' with injected posts must never leak URLs.
    injected = PeopleBrief(
        per_author=[
            AuthorEntry(
                author="bad",
                status="not_found",
                posts=[
                    EvidenceBullet(
                        bullet="xss",
                        citation=BriefCitation(author="bad", url="javascript:alert(1)"),
                    )
                ],
            )
        ]
    )
    cleaned = verify_citations(injected, allowed)
    assert isinstance(cleaned, PeopleBrief)
    assert cleaned.per_author[0].posts == []


def test_render_subject_strips_newlines() -> None:
    defn = BriefDefinition(
        slug="subj-test",
        title="Brief\r\nTitle",
        archetype=Archetype.PEOPLE_THEMES,
        sources=SourceSpec(kind="x_handles", handles=["alice"]),
    )
    brief = PeopleBrief(subject_themes=["DRAM\nBcc: evil@example.com"], n_new=1)
    subj = render_subject(defn, brief, label="AM", today="2026-11-27")
    assert "\r" not in subj and "\n" not in subj


def test_gauge_render_preserves_explicit_empty_counter_evidence_and_escapes_html() -> None:
    defn = BriefDefinition(
        slug="gpu-gauge",
        title="Compute <Watch>",
        archetype=Archetype.GAUGE,
        sources=SourceSpec(
            kind="x_topics",
            queries=[
                TopicQuerySpec(key="easing", query="easing signals", is_counter_evidence=True)
            ],
        ),
    )
    brief = GaugeBrief(
        gauge=GaugeReading(
            state="tight", direction="tightening", one_line="Zero B200 spot <script>"
        ),
        evidence_for=[
            EvidenceBullet(
                bullet="Sold out across 10 providers",
                citation=BriefCitation(
                    author="founder",
                    url="https://x.com/founder/status/555",
                    tone=Tone.BULL,
                ),
            )
        ],
        evidence_against=[],
        subject_themes=["B200", "pricing"],
        n_new=1,
    )
    html_out = render_email_html(
        defn,
        brief,
        label="PM",
        today="2026-11-27",
        n_new=1,
        n_seen=10,
        n_sources=3,
        model="test-model",
        run_id="abc123",
    )
    assert "&lt;script&gt;" in html_out
    assert "<script>" not in html_out
    assert "None found — counter-evidence query ran" in html_out
    subj = render_subject(defn, brief, label="PM", today="2026-11-27")
    assert "TIGHT ↑" in subj

    md_out = render_archive_markdown(
        defn,
        brief,
        label="PM",
        today="2026-11-27",
        n_new=1,
        n_seen=10,
        n_sources=3,
        model="test-model",
        run_id="abc123",
    )
    assert "**Gauge:** TIGHT (tightening)" in md_out


@pytest.mark.asyncio
async def test_llm_client_enforces_tool_free_and_repairs_once() -> None:
    payloads: list[dict] = []
    call_num = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_num
        call_num += 1
        payloads.append(json.loads(request.content))
        if call_num == 1:
            return httpx.Response(200, json={"output_text": "not valid json"})
        return httpx.Response(
            200,
            json={
                "output_text": json.dumps(
                    {
                        "top_signal": [],
                        "themes": [],
                        "per_author": [],
                        "jargon": [],
                        "tickers": [],
                        "subject_themes": ["quiet window"],
                        "failed_sources": [],
                        "n_new": 0,
                    }
                )
            },
        )

    client = LLMClient(
        LLMSettings(api_key="test-key", model="daily-test"),
        transport=httpx.MockTransport(handler),
    )
    defn = BriefDefinition(
        slug="test-people",
        title="Test People",
        archetype=Archetype.PEOPLE_THEMES,
        sources=SourceSpec(kind="x_handles", handles=["alice"]),
    )
    sys_p, user_p = build_synthesis_prompts(
        defn,
        FilteredSources(
            results=[], new_item_keys=[], n_new=0, n_dropped=0, failed_keys=[], quiet_keys=[]
        ),
        label="AM",
        today="2026-11-27",
        window=DateWindow(from_date="2026-11-26", to_date="2026-11-27"),
        n_seen=0,
    )
    brief, model_used, repaired = await client.complete_json(
        system_prompt=sys_p,
        user_prompt=user_p,
        schema=PeopleBrief,
    )
    assert repaired is True
    assert model_used == "daily-test"
    assert brief.subject_themes == ["quiet window"]
    assert all(p["tools"] == [] and p["tool_choice"] == "none" for p in payloads)


def test_extract_legacy_seen_keys(tmp_path: Path) -> None:
    (tmp_path / "2026-11-26T2000-PM.md").write_text(
        "---\nts: 2026-11-26\nstatus_ids:\n  - '1234567890'\n  - '9876543210'\n---\n\nbody\n",
        encoding="utf-8",
    )
    (tmp_path / "malformed.md").write_text("no frontmatter here", encoding="utf-8")
    keys = extract_legacy_seen_keys(tmp_path)
    assert keys == ["x:1234567890", "x:9876543210"]


def test_format_author_only_prepends_at_for_x_citations() -> None:
    defn = BriefDefinition(
        slug="mixed-render",
        title="Mixed Render",
        archetype=Archetype.TOPIC,
        sources=[SourceSpec(kind="x_handles", handles=["founder"]), SourceSpec(kind="podcast")],
    )
    brief = TopicBrief(
        top_signal=[
            TopSignal(
                headline="X take",
                rationale="Direct post",
                citation=BriefCitation(author="founder", url="https://x.com/founder/status/123"),
            ),
            TopSignal(
                headline="Podcast take",
                rationale="Episode quote",
                citation=BriefCitation(author="Acquired", url="https://acquired.fm/ep1"),
            ),
        ],
        n_new=2,
    )
    html_out = render_email_html(
        defn,
        brief,
        label="AM",
        today="2026-11-27",
        n_new=2,
        n_seen=0,
        n_sources=2,
        model="m",
        run_id="r1",
    )
    md_out = render_archive_markdown(
        defn,
        brief,
        label="AM",
        today="2026-11-27",
        n_new=2,
        n_seen=0,
        n_sources=2,
        model="m",
        run_id="r1",
    )
    assert "@founder</a>" in html_out
    assert ">Acquired</a>" in html_out and "@Acquired" not in html_out
    assert "[@founder](https://x.com/founder/status/123)" in md_out
    assert "[Acquired](https://acquired.fm/ep1)" in md_out and "@Acquired" not in md_out


def test_clean_subject_trims_at_word_boundary_with_ellipsis() -> None:
    from signal_briefs.engine.render import _clean_subject

    short = "Podcast Daily — PM 2026-11-28 · Nvidia export controls"
    assert _clean_subject(short) == short

    long_subj = (
        "Podcast Daily — PM 2026-11-28 · Nvidia export controls, AI human-data market, "
        "AI application-layer startup economics and margin compression"
    )
    trimmed = _clean_subject(long_subj, max_len=96)
    assert len(trimmed) <= 96
    assert trimmed.endswith("…")
    assert "application-lay…" not in trimmed
    assert not trimmed[:-1].endswith((",", " ", "·"))


def test_topic_podcast_depth_verify_and_render() -> None:
    from signal_briefs.models import EpisodeGuide, Theme

    defn = BriefDefinition(
        slug="podcast-daily",
        title="Podcast Daily",
        archetype=Archetype.TOPIC,
        sources=[SourceSpec(kind="podcast")],
    )
    sys_p, _user_p = build_synthesis_prompts(
        defn,
        FilteredSources(
            results=[], new_item_keys=[], n_new=0, n_dropped=0, failed_keys=[], quiet_keys=[]
        ),
        label="PM",
        today="2026-11-27",
        window=DateWindow(from_date="2026-11-20", to_date="2026-11-27"),
        n_seen=0,
    )
    assert '"episode_guides"' in sys_p
    assert '"executive_summary"' in sys_p
    assert '"bull_case"' in sys_p

    valid_url = "https://cdn.example/ep1.mp3"
    brief = TopicBrief(
        executive_summary="AI capex financing is splitting into cash-rich hyperscalers vs. levered neoclouds.",
        developments=[
            Theme(
                label="AI capex funding",
                summary="Multiple shows flagged debt-funded GPU buildouts.",
                bull_case="Hyperscalers still project 15%+ ROIC.",
                bear_case="Neocloud debt (~$66B) creates reflexivity risk if rates rise.",
                implication="Watch CoreWeave bonds and Dec capex guides.",
                contributors=[
                    BriefCitation(
                        author="In Good Company",
                        label="In Good Company · Ruchir Sharma (32m)",
                        url=valid_url,
                        tone=Tone.BEAR,
                    )
                ],
            )
        ],
        episode_guides=[
            EpisodeGuide(
                show="In Good Company",
                episode="Ruchir Sharma on 2027 (32m)",
                speakers="Nicolai Tangen (NBIM) & Ruchir Sharma (Rockefeller)",
                verdict="listen",
                verdict_reason="Dense first 21m on flows, deficits, and AI financing.",
                takeaways=["80% of global equity flows went to US vs 28% of GDP."],
                citation=BriefCitation(author="In Good Company", url=valid_url, tone=Tone.BEAR),
            ),
            EpisodeGuide(
                show="Hallucinated Show",
                episode="Fake Episode",
                verdict="skip",
                takeaways=["Should be dropped by citation verifier."],
                citation=BriefCitation(
                    author="Fake", url="https://evil.example/invented.mp3", tone=Tone.NEUTRAL
                ),
            ),
        ],
        tickers=["$NVDA", "$CRWV"],
        n_new=1,
    )
    verified = verify_citations(brief, {valid_url})
    assert isinstance(verified, TopicBrief)
    assert len(verified.episode_guides) == 1
    assert verified.episode_guides[0].show == "In Good Company"

    html_out = render_email_html(
        defn,
        verified,
        label="PM",
        today="2026-11-27",
        n_new=1,
        n_seen=0,
        n_sources=1,
        model="fleet-daily",
        run_id="r-pod-1",
    )
    assert "The Big Picture" in html_out
    assert "Bull case:" in html_out
    assert "Bear case:" in html_out
    assert "Episode Guide" in html_out
    assert "LISTEN" in html_out
    assert "In Good Company · Ruchir Sharma (32m)" in html_out
    assert "Hallucinated Show" not in html_out

    md_out = render_archive_markdown(
        defn,
        verified,
        label="PM",
        today="2026-11-27",
        n_new=1,
        n_seen=0,
        n_sources=1,
        model="fleet-daily",
        run_id="r-pod-1",
    )
    assert "## The Big Picture" in md_out
    assert "## Episode guide" in md_out
    assert "[LISTEN]" in md_out
