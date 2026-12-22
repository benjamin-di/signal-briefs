"""Podcast Digest source adapter (`POST /api/episodes/recent`)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import Any

import httpx

from ..config import PodcastSettings
from ..models import (
    DateWindow,
    MailAttachment,
    SourceItem,
    SourceResult,
    SourceSpec,
    is_safe_http_url,
)

logger = logging.getLogger("signal_briefs.sources.podcast")


def _format_duration(seconds: Any) -> str:
    try:
        secs = int(seconds)
    except (TypeError, ValueError):
        return ""
    if secs <= 0:
        return ""
    mins = round(secs / 60)
    if mins >= 60:
        h, m = divmod(mins, 60)
        return f"{h}h{m:02d}m" if m else f"{h}h"
    return f"{mins}m"


def _podcast_item_key(guid: str, url: str) -> str:
    raw = guid.strip() or url.strip().rstrip("/")
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"podcast:{digest}"


class PodcastAdapter:
    """Fetches recently summarized podcast episodes from a podcast-digest-mcp server.

    Podcast archives are single-tenant/shared (no per-user paywalled cookies), so
    this adapter works for both curated and personal briefs.
    """

    kind = "podcast"

    def __init__(
        self,
        settings: PodcastSettings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._transport = transport

    def _client(self) -> httpx.AsyncClient:
        if not self._settings.url and self._transport is None:
            raise RuntimeError("SIGNAL_BRIEFS_PODCAST_URL is not configured")
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._settings.bearer_token:
            headers["Authorization"] = f"Bearer {self._settings.bearer_token}"
        return httpx.AsyncClient(
            base_url=(self._settings.url or "http://podcast.local").rstrip("/"),
            timeout=self._settings.timeout_seconds,
            headers=headers,
            follow_redirects=False,
            transport=self._transport,
        )

    async def _fetch_one(
        self,
        client: httpx.AsyncClient,
        *,
        key: str,
        query: str | None,
        shows: list[str],
        window: DateWindow,
        followed_by: str | None = None,
        # Every episode of a catch-up after an outage, each with its whole
        # summary: the closing score and best passage are at the end of it.
        limit: int = 100,
        max_summary_chars: int = 12_000,
    ) -> SourceResult:
        payload: dict[str, Any] = {
            "from_date": window.from_date,
            "to_date": window.to_date,
            "limit": limit,
            "max_summary_chars": max_summary_chars,
        }
        if shows:
            payload["shows"] = shows
        if query:
            payload["query"] = query
        if followed_by and followed_by.strip():
            payload["followed_by"] = followed_by.strip()

        try:
            resp = await client.post("/api/episodes/recent", json=payload)
            resp.raise_for_status()
            body = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("podcast.fetch_error key=%s err=%s", key, str(exc)[:160])
            return SourceResult(key=key, error=f"{type(exc).__name__}: {str(exc)[:200]}")

        if not isinstance(body, dict) or body.get("ok") is not True:
            err = body.get("error") or body.get("reason") if isinstance(body, dict) else "invalid"
            return SourceResult(key=key, error=f"podcast_error:{err}")

        follow_fingerprint = str(body.get("follow_fingerprint") or "").strip()
        raw_eps = body.get("episodes")
        if not isinstance(raw_eps, list) or not raw_eps:
            return SourceResult(
                key=key,
                summary="",
                items=[],
                error="no_results",
                follow_fingerprint=follow_fingerprint,
            )

        items: list[SourceItem] = []
        blocks: list[str] = []
        for ep in raw_eps[:limit]:
            if not isinstance(ep, dict):
                continue
            url = str(ep.get("url") or "").strip()
            if not is_safe_http_url(url):
                continue
            show = str(ep.get("show") or "Podcast").strip()[:120]
            title = str(ep.get("title") or "Untitled episode").strip()[:240]
            guid = str(ep.get("guid") or "").strip()
            dur = _format_duration(ep.get("duration_seconds"))
            pub = str(ep.get("published_at") or ep.get("emailed_at") or "").strip()[:10]
            summary = str(ep.get("summary") or "").strip()[:max_summary_chars]
            if not summary:
                continue
            idx = len(items) + 1
            dur_tag = f" ({dur})" if dur else ""
            pub_tag = f" · {pub}" if pub else ""
            label = f"{show} · {title}{dur_tag}"
            block = f"[{idx}] {label}{pub_tag}\nURL: {url}\n{summary}"
            items.append(
                SourceItem(
                    url=url,
                    author=show,
                    title=label,
                    index=idx,
                    source_kind=self.kind,
                    item_key=_podcast_item_key(guid, url),
                    content=block,
                )
            )
            blocks.append(block)

        if not items:
            return SourceResult(
                key=key,
                summary="",
                items=[],
                error="no_results",
                follow_fingerprint=follow_fingerprint,
            )
        return SourceResult(
            key=key,
            summary="\n\n".join(blocks),
            items=items,
            follow_fingerprint=follow_fingerprint,
        )

    async def fetch(
        self,
        spec: SourceSpec,
        window: DateWindow,
        *,
        owner_sub: str | None = None,
        owner_person_id: str | None = None,
        followed_by: str | None = None,
    ) -> list[SourceResult]:
        effective_followed_by = (
            followed_by
            if followed_by is not None
            else (owner_person_id if (not spec.shows and owner_person_id) else None)
        )
        async with self._client() as client:
            if not spec.queries:
                return [
                    await self._fetch_one(
                        client,
                        key="podcasts",
                        query=None,
                        shows=spec.shows,
                        window=window,
                        followed_by=effective_followed_by,
                    )
                ]
            coros = [
                self._fetch_one(
                    client,
                    key=q.key,
                    query=q.query,
                    shows=spec.shows,
                    window=window,
                    followed_by=effective_followed_by,
                )
                for q in spec.queries
            ]
            return list(await asyncio.gather(*coros))

    async def fetch_episode_followers(
        self,
        *,
        feed_url: str,
        show: str,
    ) -> tuple[bool, set[str]]:
        """Query `POST /api/episodes/followers` for who wants a separate email for an episode.

        That is everyone following the show, less those who starred other shows only
        (`email_followers`; a server without stars returns just `followers`).
        Raises on HTTP/network/invalid response so callers fail closed.
        """
        payload = {"feed_url": feed_url, "show": show}
        async with self._client() as client:
            resp = await client.post("/api/episodes/followers", json=payload)
            resp.raise_for_status()
            body = resp.json()

        if not isinstance(body, dict) or body.get("ok") is not True:
            err = body.get("error") or body.get("reason") if isinstance(body, dict) else "invalid"
            raise RuntimeError(f"podcast_followers_error:{err}")
        follows_enabled = body.get("follows_enabled")
        if not isinstance(follows_enabled, bool):
            raise RuntimeError("podcast_followers_error:invalid_follows_enabled")
        raw_followers = body.get("email_followers", body.get("followers"))
        if not isinstance(raw_followers, list):
            raise RuntimeError("podcast_followers_error:invalid_followers")
        followers = {str(p).strip() for p in raw_followers if isinstance(p, str) and p.strip()}
        return follows_enabled, followers

    async def fetch_follow_summary(
        self,
        person_id: str | None = None,
        *,
        timeout_seconds: float = 3.0,
    ) -> dict[str, Any] | None:
        """Fetch `GET /api/follows/summary` with a short timeout; returns None on failure."""
        if not self._settings.url and self._transport is None:
            return None
        params: dict[str, str] = {}
        if person_id and person_id.strip():
            params["person_id"] = person_id.strip()
        headers: dict[str, str] = {}
        if self._settings.bearer_token:
            headers["Authorization"] = f"Bearer {self._settings.bearer_token}"
        try:
            async with httpx.AsyncClient(
                base_url=(self._settings.url or "http://podcast.local").rstrip("/"),
                timeout=timeout_seconds,
                headers=headers,
                follow_redirects=False,
                transport=self._transport,
            ) as client:
                resp = await client.get("/api/follows/summary", params=params)
                resp.raise_for_status()
                body = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("podcast.follow_summary_error err=%s", str(exc)[:160])
            return None
        if not isinstance(body, dict) or body.get("ok") is not True:
            return None
        return body

    async def fetch_delivered_episodes(
        self,
        spec: SourceSpec,
        window: DateWindow,
        *,
        followed_by: str | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        """Lightweight poll for delivered episodes (metadata only, no summary text)."""
        payload: dict[str, Any] = {
            "from_date": window.from_date,
            "to_date": window.to_date,
            "limit": limit,
            "delivered_only": True,
            "include_summary": False,
        }
        if spec.shows:
            payload["shows"] = spec.shows
        if spec.queries:
            payload["query"] = spec.queries[0].query
        if followed_by and followed_by.strip():
            payload["followed_by"] = followed_by.strip()

        async with self._client() as client:
            resp = await client.post("/api/episodes/recent", json=payload)
            resp.raise_for_status()
            body = resp.json()

        if not isinstance(body, dict) or body.get("ok") is not True:
            err = body.get("error") or body.get("reason") if isinstance(body, dict) else "invalid"
            raise RuntimeError(f"podcast_error:{err}")

        raw_eps = body.get("episodes")
        if not isinstance(raw_eps, list):
            return []

        out: list[dict[str, Any]] = []
        for ep in raw_eps[:limit]:
            if not isinstance(ep, dict):
                continue
            feed_url = str(ep.get("feed_url") or "").strip()
            guid = str(ep.get("guid") or "").strip()
            if not feed_url or not guid:
                continue
            url = str(ep.get("url") or "").strip()
            out.append(
                {
                    "item_key": _podcast_item_key(guid, url),
                    "feed_url": feed_url,
                    "guid": guid,
                    "show": str(ep.get("show") or "Podcast").strip()[:120],
                    "title": str(ep.get("title") or "Untitled episode").strip()[:240],
                    "url": url if is_safe_http_url(url) else "",
                    "published_at": str(ep.get("published_at") or ""),
                    "emailed_at": str(ep.get("emailed_at") or ""),
                    "duration_seconds": ep.get("duration_seconds"),
                }
            )
        return out

    async def fetch_episode_envelope(
        self,
        *,
        feed_url: str,
        guid: str,
        include_attachments: bool = True,
    ) -> dict[str, Any] | None:
        """Fetch one episode's rendered classic email envelope from podcast-digest-mcp."""
        payload = {
            "feed_url": feed_url,
            "guid": guid,
            "include_attachments": include_attachments,
        }
        async with self._client() as client:
            resp = await client.post("/api/episodes/envelope", json=payload)
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            body = resp.json()

        if not isinstance(body, dict) or body.get("ok") is not True:
            if isinstance(body, dict) and body.get("found") is False:
                return None
            err = body.get("error") or body.get("reason") if isinstance(body, dict) else "invalid"
            raise RuntimeError(f"podcast_envelope_error:{err}")

        attachments: list[MailAttachment] = []
        for raw_att in body.get("attachments") or []:
            if not isinstance(raw_att, dict):
                continue
            fname = str(raw_att.get("filename") or "").strip()
            b64 = str(raw_att.get("content_base64") or "").strip()
            if not fname or not b64:
                continue
            ctype = str(raw_att.get("content_type") or "application/octet-stream").strip()
            attachments.append(
                MailAttachment(filename=fname, content_type=ctype, content_base64=b64)
            )

        return {
            "show": str(body.get("show") or "Podcast"),
            "title": str(body.get("title") or "Untitled episode"),
            "guid": str(body.get("guid") or guid),
            "feed_url": str(body.get("feed_url") or feed_url),
            "url": str(body.get("url") or ""),
            "published_at": str(body.get("published_at") or ""),
            "emailed_at": str(body.get("emailed_at") or ""),
            "duration_seconds": body.get("duration_seconds"),
            "subject": str(body.get("subject") or ""),
            "body_html": str(body.get("body_html") or ""),
            "summary_html": str(body.get("summary_html") or ""),
            "summary_text": str(body.get("summary_text") or ""),
            "attachments": attachments,
            "producer": body.get("producer") if isinstance(body.get("producer"), dict) else None,
        }
