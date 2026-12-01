"""xAI Responses API source adapters: x_handles, x_topics, and xai_web."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

import httpx

from ..config import NewsclipSettings, PodcastSettings, XAISettings
from ..models import DateWindow, SourceItem, SourceResult, SourceSpec
from .base import SourceRegistry
from .newsclip import NewsclipAdapter
from .podcast import PodcastAdapter

logger = logging.getLogger("signal_briefs.sources.xai")

_NO_RESULTS_RE = re.compile(
    r"\b(no\s+(?:results|posts|content|tweets)\s+found"
    r"|i\s+couldn'?t\s+find"
    r"|no\s+substantive\s+posts"
    r"|nothing\s+(?:to\s+report|matching))\b",
    re.IGNORECASE,
)
_HANDLE_FROM_URL = re.compile(r"(?:x|twitter)\.com/([^/?#]+)/status/", re.IGNORECASE)


def _handle_from_url(url: str) -> str | None:
    m = _HANDLE_FROM_URL.search(url or "")
    if not m:
        return None
    val = m.group(1)
    return None if val.lower() == "i" else val


def parse_responses_body(
    body: dict[str, Any],
    *,
    source_kind: str,
    max_results: int = 25,
) -> tuple[str, list[SourceItem]]:
    """Extract summary text and normalized SourceItems from an xAI /v1/responses payload."""
    parts: list[str] = []
    items: list[SourceItem] = []

    for block in body.get("output") or []:
        if not isinstance(block, dict) or block.get("type") != "message":
            continue
        for content in block.get("content") or []:
            if not isinstance(content, dict) or content.get("type") != "output_text":
                continue
            text = content.get("text")
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
            for ann in content.get("annotations") or []:
                if not isinstance(ann, dict) or ann.get("type") != "url_citation":
                    continue
                url = str(ann.get("url") or "").strip()
                if not url:
                    continue
                title_raw = ann.get("title")
                idx: int | None = None
                title: str | None = None
                if title_raw is not None:
                    try:
                        idx = int(title_raw)
                    except (TypeError, ValueError):
                        title = str(title_raw)[:200]
                items.append(
                    SourceItem(
                        url=url,
                        author=_handle_from_url(url),
                        title=title,
                        index=idx,
                        source_kind=source_kind,
                    )
                )

    return "\n\n".join(parts), items[:max_results]


class _BaseXAIAdapter:
    kind: str = ""

    def __init__(
        self,
        settings: XAISettings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        retry_delay: float = 1.0,
    ) -> None:
        self._settings = settings
        self._transport = transport
        self._retry_delay = retry_delay

    def _client(self) -> httpx.AsyncClient:
        if not self._settings.api_key and self._transport is None:
            raise RuntimeError("XAI_API_KEY is not configured")
        return httpx.AsyncClient(
            base_url=self._settings.base_url.rstrip("/"),
            timeout=self._settings.timeout_seconds,
            headers={
                "Authorization": f"Bearer {self._settings.api_key}",
                "Content-Type": "application/json",
            },
            transport=self._transport,
        )

    async def _call_one(
        self,
        client: httpx.AsyncClient,
        *,
        key: str,
        prompt: str,
        tool: dict[str, Any],
        max_results: int,
    ) -> SourceResult:
        payload: dict[str, Any] = {
            "model": self._settings.model,
            "input": [{"role": "user", "content": prompt}],
            "tools": [tool],
        }

        async def _attempt() -> SourceResult:
            resp = await client.post("/responses", json=payload)
            resp.raise_for_status()
            summary, items = parse_responses_body(
                resp.json(),
                source_kind=self.kind,
                max_results=max_results,
            )
            if not summary or _NO_RESULTS_RE.search(summary):
                return SourceResult(key=key, summary=summary, items=[], error="no_results")
            return SourceResult(key=key, summary=summary, items=items)

        res = SourceResult(key=key, error="exhausted")
        for attempt in (1, 2):
            try:
                res = await _attempt()
            except (httpx.HTTPError, ValueError) as exc:
                res = SourceResult(key=key, error=f"{type(exc).__name__}: {str(exc)[:200]}")
                if attempt == 1:
                    logger.warning("xai.retry key=%s err=%s", key, str(exc)[:160])
                    if self._retry_delay > 0:
                        await asyncio.sleep(self._retry_delay)
                    continue
                break
            if res.error == "no_results" and attempt == 1:
                if self._retry_delay > 0:
                    await asyncio.sleep(self._retry_delay)
                continue
            break
        return res


class XHandlesAdapter(_BaseXAIAdapter):
    """Parallel per-handle X-Search fan-out (`allowed_x_handles=[handle]`)."""

    kind = "x_handles"

    async def fetch(
        self,
        spec: SourceSpec,
        window: DateWindow,
        *,
        owner_sub: str | None = None,
        owner_person_id: str | None = None,
    ) -> list[SourceResult]:
        async with self._client() as client:
            coros = []
            for h in spec.handles:
                tool: dict[str, Any] = {
                    "type": "x_search",
                    "from_date": window.from_date,
                    "to_date": window.to_date,
                    "allowed_x_handles": [h],
                }
                if spec.enable_image_understanding:
                    tool["enable_image_understanding"] = True
                prompt = spec.query_template.replace("{handle}", h)
                coros.append(
                    self._call_one(client, key=h, prompt=prompt, tool=tool, max_results=15)
                )
            return list(await asyncio.gather(*coros))


class XTopicsAdapter(_BaseXAIAdapter):
    """Parallel open-firehose X-Search topic fan-out (`excluded_x_handles`)."""

    kind = "x_topics"

    async def fetch(
        self,
        spec: SourceSpec,
        window: DateWindow,
        *,
        owner_sub: str | None = None,
        owner_person_id: str | None = None,
    ) -> list[SourceResult]:
        excluded = list(spec.excluded_handles)
        if "grok" not in [h.lower() for h in excluded]:
            excluded.append("grok")
        async with self._client() as client:
            coros = []
            for q in spec.queries:
                tool: dict[str, Any] = {
                    "type": "x_search",
                    "from_date": window.from_date,
                    "to_date": window.to_date,
                    "excluded_x_handles": excluded,
                }
                if spec.enable_image_understanding:
                    tool["enable_image_understanding"] = True
                coros.append(
                    self._call_one(client, key=q.key, prompt=q.query, tool=tool, max_results=25)
                )
            return list(await asyncio.gather(*coros))


class XAIWebAdapter(_BaseXAIAdapter):
    """Parallel web search fan-out via xAI Responses `web_search` tool."""

    kind = "xai_web"

    async def fetch(
        self,
        spec: SourceSpec,
        window: DateWindow,
        *,
        owner_sub: str | None = None,
        owner_person_id: str | None = None,
    ) -> list[SourceResult]:
        async with self._client() as client:
            coros = []
            for q in spec.queries:
                tool: dict[str, Any] = {"type": "web_search"}
                prompt = f"{q.query}\n\nFocus on developments between {window.from_date} and {window.to_date}."
                coros.append(
                    self._call_one(client, key=q.key, prompt=prompt, tool=tool, max_results=20)
                )
            return list(await asyncio.gather(*coros))


def default_registry(
    xai_settings: XAISettings,
    *,
    newsclip_settings: NewsclipSettings | None = None,
    podcast_settings: PodcastSettings | None = None,
    store: Any = None,
    transport: httpx.AsyncBaseTransport | None = None,
    newsclip_transport: httpx.AsyncBaseTransport | None = None,
    podcast_transport: httpx.AsyncBaseTransport | None = None,
    retry_delay: float = 1.0,
) -> SourceRegistry:
    from .newsletter import NewsletterAdapter

    reg = SourceRegistry()
    reg.register(XHandlesAdapter(xai_settings, transport=transport, retry_delay=retry_delay))
    reg.register(XTopicsAdapter(xai_settings, transport=transport, retry_delay=retry_delay))
    reg.register(XAIWebAdapter(xai_settings, transport=transport, retry_delay=retry_delay))
    reg.register(
        NewsclipAdapter(
            newsclip_settings or NewsclipSettings(),
            transport=newsclip_transport,
        )
    )
    reg.register(
        PodcastAdapter(
            podcast_settings or PodcastSettings(),
            transport=podcast_transport,
        )
    )
    reg.register(NewsletterAdapter(store=store))
    return reg
