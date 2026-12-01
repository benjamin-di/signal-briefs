"""Shared archived newsletter source adapter reading from Signal Briefs' FTS5 store."""

from __future__ import annotations

import hashlib
from typing import Any

from ..models import DateWindow, SourceItem, SourceResult, SourceSpec, is_safe_http_url
from ..store import Store

_FULL_PASSTHROUGH_CHARS = 8_000
_LONG_ISSUE_HEAD_CHARS = 1_600
_LONG_ISSUE_NO_QUERY_CHARS = 6_000
_MAX_ISSUES_PER_QUERY = 20


def _newsletter_item_key(canonical_url: str, message_id: str) -> str:
    raw = canonical_url.strip().rstrip("/") or message_id.strip()
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"newsletter:{digest}"


def _format_issue_body(issue: dict[str, Any], *, snippet: str = "") -> str:
    body = str(issue.get("body_md") or "").strip()
    if len(body) <= _FULL_PASSTHROUGH_CHARS:
        return body
    if snippet:
        head = body[:_LONG_ISSUE_HEAD_CHARS].rstrip()
        return f"{head}\n\n[Matched excerpts]\n{snippet.strip()}"
    return (
        body[:_LONG_ISSUE_NO_QUERY_CHARS].rstrip()
        + "\n\n[Truncated for brief synthesis; full issue is archived in Briefs]"
    )


class NewsletterAdapter:
    """Fetches recently archived newsletters from the shared household FTS5 store.

    Issues without a verified canonical `https://` URL remain archived and searchable
    via MCP but are skipped for synthesis citations so `verify_citations()` never
    drops bullets silently.
    """

    kind = "newsletter"

    def __init__(self, store: Store | None = None) -> None:
        self._store = store

    def _fetch_one(
        self,
        *,
        key: str,
        query: str | None,
        publications: list[str],
        window: DateWindow,
    ) -> SourceResult:
        if self._store is None:
            return SourceResult(key=key, error="newsletter_store_unconfigured")

        if query:
            rows = self._store.search_newsletter_issues(
                query,
                publications=publications or None,
                since=window.from_date,
                until=window.to_date,
                limit=_MAX_ISSUES_PER_QUERY,
            )
        else:
            rows = self._store.list_newsletter_issues_in_window(
                from_date=window.from_date,
                to_date=window.to_date,
                publications=publications or None,
                limit=_MAX_ISSUES_PER_QUERY,
            )

        if not rows:
            return SourceResult(key=key, summary="", items=[], error="no_results")

        items: list[SourceItem] = []
        blocks: list[str] = []
        for row in rows:
            url = str(row.get("canonical_url") or "").strip()
            if not is_safe_http_url(url):
                continue
            pub = str(row.get("publication") or "Newsletter").strip()[:120]
            subject = str(row.get("subject") or "Untitled issue").strip()[:240]
            pub_date = str(row.get("published_at") or row.get("received_at") or "").strip()[:10]
            msg_id = str(row.get("message_id") or "").strip()
            snippet = str(row.get("snippet") or "").strip()
            content_text = _format_issue_body(row, snippet=snippet)
            if not content_text:
                continue

            idx = len(items) + 1
            date_tag = f" · {pub_date}" if pub_date else ""
            label = f"{pub} · {subject}"
            block = f"[{idx}] {label}{date_tag}\nURL: {url}\n{content_text}"
            items.append(
                SourceItem(
                    url=url,
                    author=pub,
                    title=label,
                    index=idx,
                    source_kind=self.kind,
                    item_key=_newsletter_item_key(url, msg_id),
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
        owner_person_id: str | None = None,
    ) -> list[SourceResult]:
        if not spec.queries:
            return [
                self._fetch_one(
                    key="newsletters",
                    query=None,
                    publications=spec.publications,
                    window=window,
                )
            ]
        return [
            self._fetch_one(
                key=q.key,
                query=q.query,
                publications=spec.publications,
                window=window,
            )
            for q in spec.queries
        ]
