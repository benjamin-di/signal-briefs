"""SourceAdapter protocol, registry, and deterministic cross-run / within-run deduplication."""

from __future__ import annotations

import asyncio
from typing import Callable, Protocol

from ..models import DateWindow, FilteredSources, SourceItem, SourceResult, SourceSpec


class SourceAdapter(Protocol):
    """Contract every retrieval source implements."""

    kind: str

    async def fetch(
        self,
        spec: SourceSpec,
        window: DateWindow,
        *,
        owner_sub: str | None = None,
        owner_person_id: str | None = None,
    ) -> list[SourceResult]: ...


class SourceRegistry:
    """Registry mapping SourceSpec.kind -> SourceAdapter."""

    def __init__(self) -> None:
        self._adapters: dict[str, SourceAdapter] = {}

    def register(self, adapter: SourceAdapter) -> None:
        self._adapters[adapter.kind] = adapter

    def get(self, kind: str) -> SourceAdapter:
        if kind not in self._adapters:
            raise KeyError(f"unsupported source adapter: {kind!r}")
        return self._adapters[kind]

    async def fetch(
        self,
        spec: SourceSpec,
        window: DateWindow,
        *,
        owner_sub: str | None = None,
        owner_person_id: str | None = None,
    ) -> list[SourceResult]:
        return await self.get(spec.kind).fetch(
            spec,
            window,
            owner_sub=owner_sub,
            owner_person_id=owner_person_id,
        )

    async def fetch_all(
        self,
        specs: list[SourceSpec],
        window_for_spec: Callable[[SourceSpec], DateWindow],
        *,
        owner_sub: str | None = None,
        owner_person_id: str | None = None,
    ) -> list[SourceResult]:
        """Fetch one or more SourceSpecs concurrently and flatten results in order."""
        if len(specs) == 1:
            return await self.fetch(
                specs[0],
                window_for_spec(specs[0]),
                owner_sub=owner_sub,
                owner_person_id=owner_person_id,
            )
        batches = await asyncio.gather(
            *(
                self.fetch(
                    sp,
                    window_for_spec(sp),
                    owner_sub=owner_sub,
                    owner_person_id=owner_person_id,
                )
                for sp in specs
            )
        )
        out: list[SourceResult] = []
        for batch in batches:
            out.extend(batch)
        return out


def filter_sources(
    results: list[SourceResult],
    seen_keys: set[str],
) -> FilteredSources:
    """Drop items already in seen_keys or duplicated across overlapping queries.

    Preserves input result order so earlier queries win on duplicates.
    Also collects the exact set of verbatim allowed URLs for citation verification.
    """
    filtered: list[SourceResult] = []
    new_keys: set[str] = set()
    allowed_urls: set[str] = set()
    n_dropped = 0
    failed: list[str] = []
    quiet: list[str] = []

    for res in results:
        if res.error and res.error != "no_results":
            failed.append(res.key)
            filtered.append(res)
            continue

        kept_items: list[SourceItem] = []
        for item in res.items:
            if not item.item_key:
                kept_items.append(item)
                if item.url:
                    allowed_urls.add(item.url)
                continue
            if item.item_key in seen_keys or item.item_key in new_keys:
                n_dropped += 1
                continue
            kept_items.append(item)
            new_keys.add(item.item_key)
            if item.url:
                allowed_urls.add(item.url)

        if not kept_items:
            filtered_summary = ""
        elif any(it.content for it in res.items):
            # Rebuild summary from kept items only so dropped/seen items never leak into
            # the synthesis prompt and trigger dropped-citation failures.
            filtered_summary = "\n\n".join(it.content for it in kept_items if it.content)
        else:
            filtered_summary = res.summary

        filtered.append(
            SourceResult(
                key=res.key,
                summary=filtered_summary,
                items=kept_items,
                error=res.error,
                follow_fingerprint=res.follow_fingerprint,
            )
        )
        if not kept_items and (not res.error or res.error == "no_results"):
            quiet.append(res.key)

    return FilteredSources(
        results=filtered,
        new_item_keys=sorted(new_keys),
        n_new=len(new_keys),
        n_dropped=n_dropped,
        failed_keys=failed,
        quiet_keys=quiet,
        allowed_urls=allowed_urls,
    )
