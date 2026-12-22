"""Which podcast episodes reach the reader: every new one, once, and by their stars."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
from test_podcast_follows import _make_podcast_daily, _make_podcast_episodes, _RecordingMailSink

from signal_briefs.config import PodcastSettings, Settings
from signal_briefs.models import TopicBrief, Visibility
from signal_briefs.sources.base import SourceRegistry
from signal_briefs.sources.podcast import PodcastAdapter
from signal_briefs.store.database import Store
from signal_briefs.worker.runner import BriefWorker

NOW = datetime.now(timezone.utc)
FEED = "https://feeds.example.com/daily.xml"


def _episode(n: int, *, sent: datetime, url: str = "") -> dict[str, Any]:
    return {
        "feed_url": FEED,
        "guid": f"g{n}",
        "title": f"Title {n}",
        "show": "Daily Show",
        "url": url or f"https://cdn.example.com/{n}.mp3",
        "summary": "Worth listening in full?\n\n4/10. Fine.",
        "emailed_at": sent.isoformat(),
    }


class _SilentModel:
    """A synthesis that mentions no episode at all."""

    async def complete_json(self, **_kw: Any) -> tuple[TopicBrief, str, bool]:
        return TopicBrief(), "fake", False


class _World:
    def __init__(self, tmp_path: Any, *, daily: bool = False, personal: bool = False) -> None:
        self.episodes: list[dict[str, Any]] = []  # newest first, like the service
        self.wanting = ["ana"]
        self.store = Store(tmp_path / "briefs.db")
        self.store.upsert_person("sub-a", email="a@example.com", person_id="ana")
        definition = (_make_podcast_daily if daily else _make_podcast_episodes)()
        if personal:
            self.brief = self.store.create_personal_brief(
                "sub-a",
                definition.model_copy(
                    update={"visibility": Visibility.PERSONAL, "owner_sub": "sub-a"}
                ),
            )
        else:
            self.brief = self.store.sync_curated_briefs([definition])[0]
            self.store.upsert_subscription(self.brief.id, "sub-a")
        registry = SourceRegistry()
        registry.register(
            PodcastAdapter(
                PodcastSettings(url="http://podcast.local", bearer_token="placeholder"),
                transport=httpx.MockTransport(self._serve),
            )
        )
        self.mail = _RecordingMailSink()
        self.worker = BriefWorker(
            Settings(data_dir=tmp_path),
            self.store,
            registry=registry,
            llm=_SilentModel(),  # type: ignore[arg-type]
            mail_sink=self.mail,  # type: ignore[arg-type]
        )

    def _serve(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path.endswith("/recent"):
            page = self.episodes[: min(body["limit"], 200)]
            return httpx.Response(200, json={"ok": True, "episodes": page})
        if request.url.path.endswith("/followers"):
            return httpx.Response(
                200, json={"ok": True, "follows_enabled": True, "followers": self.wanting}
            )
        episode = next(e for e in self.episodes if e["guid"] == body["guid"])
        return httpx.Response(
            200,
            json={
                **episode,
                "ok": True,
                "subject": episode["title"],
                "body_html": "<p>x</p>",
                "summary_text": "x",
                "attachments": [],
            },
        )

    async def poll(self) -> list[str]:
        before = len(self.mail.sent)
        await self.worker.tick_immediate_brief(self.brief, datetime.now(timezone.utc))
        return [m["subject"] for m in self.mail.sent[before:]]

    async def run_daily(self, slot: str) -> dict[str, Any]:
        run_id = self.store.claim_scheduled_run(self.brief.id, slot)
        assert run_id
        await self.worker.execute_brief_run(
            self.brief,
            run_id=run_id,
            label="AM",
            now_utc=NOW,
            recipient_sub="sub-a",
            followed_by="ana",
        )
        run = self.store.get_run(run_id)
        assert run
        return json.loads(run["brief_json"])


@pytest.mark.asyncio
@pytest.mark.parametrize("personal", [False, True])
async def test_single_emails_follow_the_stars(tmp_path: Any, personal: bool) -> None:
    world = _World(tmp_path, personal=personal)
    world.episodes = [_episode(0, sent=NOW - timedelta(hours=1))]
    assert await world.poll() == []  # the archive when the brief starts
    later = datetime.now(timezone.utc)

    world.wanting = []
    world.episodes.insert(0, _episode(1, sent=later + timedelta(seconds=1)))
    assert await world.poll() == []

    world.wanting = ["ana"]
    world.episodes.insert(0, _episode(2, sent=later + timedelta(seconds=2)))
    assert await world.poll() == ["Title 2"]


@pytest.mark.asyncio
async def test_whole_archive_counts_as_seen_when_the_brief_starts(tmp_path: Any) -> None:
    world = _World(tmp_path)
    archive = [_episode(n, sent=NOW - timedelta(hours=n + 1)) for n in range(80)]
    world.episodes = archive
    assert await world.poll() == []
    world.episodes = [
        _episode(99, sent=datetime.now(timezone.utc) + timedelta(seconds=1)),
        *archive,
    ]
    assert await world.poll() == ["Title 99"]


@pytest.mark.asyncio
async def test_a_large_catch_up_is_mailed_completely(tmp_path: Any) -> None:
    world = _World(tmp_path)
    world.episodes = [_episode(999, sent=NOW - timedelta(hours=1))]
    await world.poll()
    start = datetime.now(timezone.utc)
    world.episodes[:0] = [_episode(n, sent=start + timedelta(seconds=200 - n)) for n in range(101)]
    sent = [subject for _ in range(12) for subject in await world.poll()]
    assert sorted(sent) == sorted(f"Title {n}" for n in range(101))


@pytest.mark.asyncio
async def test_brief_is_mailed_when_synthesis_only_leaves_new_episodes_to_name(
    tmp_path: Any,
) -> None:
    world = _World(tmp_path, daily=True)
    shared = "https://cdn.example.com/latest.mp3"  # one address for every episode
    world.episodes = [_episode(n, sent=NOW, url=shared) for n in (1, 2)]
    brief = await world.run_daily("day:slot_a")
    assert [e["label"] for e in brief["also_new"]] == [
        "Daily Show · Title 1",
        "Daily Show · Title 2",
    ]
    assert len(world.mail.sent) == 1
    assert "Daily Show · Title 2" in str(world.mail.sent[0])
    assert "Quiet window" not in str(world.mail.sent[0])


@pytest.mark.asyncio
async def test_episodes_from_the_first_day_of_the_window_do_not_come_back(tmp_path: Any) -> None:
    world = _World(tmp_path, daily=True)
    days = world.brief.lookback_days
    world.episodes = [_episode(1, sent=NOW - timedelta(days=days))]
    await world.run_daily("day0:slot_a")
    with world.store.connect(immediate=True) as conn:
        seen = (NOW - timedelta(days=days, hours=20)).isoformat()
        conn.execute("UPDATE seen_items SET first_seen_at = ?", (seen,))
    assert (await world.run_daily("day7:slot_a"))["also_new"] == []
