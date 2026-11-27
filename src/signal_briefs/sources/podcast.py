"""Podcast Digest source adapter (`POST /api/episodes/recent`)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import Any

import httpx

from ..config import PodcastSettings
from ..models import DateWindow, SourceItem, SourceResult, SourceSpec, is_safe_http_url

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
        limit: int = 30,
        max_summary_chars: int = 5000,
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

        raw_eps = body.get("episodes")
        if not isinstance(raw_eps, list) or not raw_eps:
            return SourceResult(key=key, summary="", items=[], error="no_results")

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
            return SourceResult(key=key, summary="", items=[], error="no_results")
        return SourceResult(key=key, summary="\n\n".join(blocks), items=items)

    async def fetch(
        self,
        spec: SourceSpec,
        window: DateWindow,
        *,
        owner_sub: str | None = None,
    ) -> list[SourceResult]:
        async with self._client() as client:
            if not spec.queries:
                return [
                    await self._fetch_one(
                        client,
                        key="podcasts",
                        query=None,
                        shows=spec.shows,
                        window=window,
                    )
                ]
            coros = [
                self._fetch_one(
                    client,
                    key=q.key,
                    query=q.query,
                    shows=spec.shows,
                    window=window,
                )
                for q in spec.queries
            ]
            return list(await asyncio.gather(*coros))
