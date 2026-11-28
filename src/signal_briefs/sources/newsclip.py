"""Owner-scoped Newsclip source adapter (`/api/search` under authenticated owner subject)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from ..config import NewsclipSettings
from ..models import DateWindow, SourceItem, SourceResult, SourceSpec

logger = logging.getLogger("signal_briefs.sources.newsclip")


class NewsclipAdapter:
    """Calls a Newsclip server's `/api/search` strictly scoped to the brief owner's subject.

    Paywalled publisher sessions belong to individual users: this adapter refuses
    calls without an authenticated `owner_sub`.
    """

    kind = "newsclip"

    def __init__(
        self,
        settings: NewsclipSettings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._transport = transport

    def _client(self, owner_sub: str) -> httpx.AsyncClient:
        if not self._settings.url and self._transport is None:
            raise RuntimeError("SIGNAL_BRIEFS_NEWSCLIP_URL is not configured")
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            self._settings.user_header: owner_sub,
        }
        if self._settings.bearer_token:
            headers["Authorization"] = f"Bearer {self._settings.bearer_token}"
        if self._settings.host_header:
            headers["Host"] = self._settings.host_header
        return httpx.AsyncClient(
            base_url=(self._settings.url or "http://newsclip.local").rstrip("/"),
            timeout=self._settings.timeout_seconds,
            headers=headers,
            follow_redirects=False,
            transport=self._transport,
        )

    async def _search_one(
        self,
        client: httpx.AsyncClient,
        *,
        key: str,
        query: str,
        providers: list[str],
        window: DateWindow,
        max_results: int = 20,
    ) -> SourceResult:
        payload: dict[str, Any] = {
            "query": query,
            "filters": {
                "limit": max_results,
                "published_after": f"{window.from_date}T00:00:00Z",
            },
        }
        if providers:
            payload["providers"] = providers

        try:
            resp = await client.post("/api/search", json=payload)
            resp.raise_for_status()
            body = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("newsclip.search_error key=%s err=%s", key, str(exc)[:160])
            return SourceResult(key=key, error=f"{type(exc).__name__}: {str(exc)[:200]}")

        if not isinstance(body, dict) or body.get("ok") is not True:
            cat = body.get("category") if isinstance(body, dict) else "invalid"
            return SourceResult(key=key, error=f"newsclip_error:{cat}")

        result = body.get("result") or {}
        raw_items = result.get("results") if isinstance(result, dict) else []
        if not isinstance(raw_items, list) or not raw_items:
            return SourceResult(key=key, summary="", items=[], error="no_results")

        items: list[SourceItem] = []
        lines: list[str] = []
        for idx, hit in enumerate(raw_items[:max_results], start=1):
            if not isinstance(hit, dict):
                continue
            url = str(hit.get("url") or "").strip()
            if not url:
                continue
            title = str(hit.get("headline") or "").strip()[:240]
            source = str(hit.get("provider") or "newsclip").strip()
            snippet = str(hit.get("snippet") or "").strip()[:320]
            published = str(hit.get("published") or "").strip()[:10]
            meta = f" ({published})" if published else ""
            line = f"[{idx}] [{source}]{meta} {title} — {snippet}".strip(" —")
            items.append(
                SourceItem(
                    url=url,
                    author=source,
                    title=title or None,
                    index=idx,
                    source_kind=self.kind,
                    content=line,
                )
            )
            lines.append(line)

        if not items:
            return SourceResult(key=key, summary="", items=[], error="no_results")
        return SourceResult(key=key, summary="\n".join(lines), items=items)

    def _resolve_header_identity(
        self,
        *,
        owner_sub: str | None,
        owner_person_id: str | None,
    ) -> str:
        """Select the identity value matching `user_header`; fail closed if missing."""
        hdr_lower = self._settings.user_header.strip().lower()
        clean_pid = (owner_person_id or "").strip()
        clean_sub = (owner_sub or "").strip()
        if hdr_lower == "x-fleet-person":
            if not clean_pid:
                raise PermissionError(
                    "newsclip source requires person_id on your profile; sign in again via Web UI"
                )
            return clean_pid
        if clean_pid:
            return clean_pid
        if not clean_sub:
            raise PermissionError("newsclip source requires an authenticated owner_sub")
        return clean_sub

    async def fetch(
        self,
        spec: SourceSpec,
        window: DateWindow,
        *,
        owner_sub: str | None = None,
        owner_person_id: str | None = None,
    ) -> list[SourceResult]:
        identity = self._resolve_header_identity(
            owner_sub=owner_sub,
            owner_person_id=owner_person_id,
        )
        async with self._client(identity) as client:
            coros = [
                self._search_one(
                    client,
                    key=q.key,
                    query=q.query,
                    providers=spec.providers,
                    window=window,
                )
                for q in spec.queries
            ]
            return list(await asyncio.gather(*coros))
