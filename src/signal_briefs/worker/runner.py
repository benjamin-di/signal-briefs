"""Worker execution loop: scheduled briefs, live dry-run previews, and AI Brief Builder."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import signal
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from ..build_identity import BUILD
from ..config import Settings
from ..delivery import (
    DeliverySink,
    MailNotSent,
    SendOutcomeUnknown,
    build_mail_sink,
    write_markdown_archive,
)
from ..engine import (
    BRIEF_SCHEMA_BY_ARCHETYPE,
    build_builder_prompts,
    build_synthesis_prompts,
    rank_episodes,
    render_archive_markdown,
    render_email_html,
    render_external_shell,
    render_subject,
    verify_citations,
)
from ..engine.footer import build_native_footer, compose_email_html
from ..llm import LLMClient
from ..models import (
    AnyBrief,
    Archetype,
    AuthorEntry,
    BriefDefinition,
    BuilderDraft,
    DateWindow,
    ExternalEmailHeader,
    FilteredSources,
    GaugeBrief,
    GaugeReading,
    MailAttachment,
    PeopleBrief,
    is_safe_http_url,
    ProducerIdentity,
    RunFooter,
    SourceSpec,
    TopicBrief,
    Visibility,
)
from ..sources import (
    GraphNewsletterIngestor,
    PodcastAdapter,
    SourceRegistry,
    default_registry,
    filter_sources,
)
from ..store import Store
from .schedule import due_slots_for_brief, subscriber_should_receive

logger = logging.getLogger("signal_briefs.worker")


_RETRY_BACKOFF_SECONDS = (60, 300, 900)


def _next_retry_iso(retry_count: int, now_utc: datetime | None = None) -> str:
    idx = min(max(0, retry_count), len(_RETRY_BACKOFF_SECONDS) - 1)
    base = now_utc or datetime.now(timezone.utc)
    return (base + timedelta(seconds=_RETRY_BACKOFF_SECONDS[idx])).isoformat()


def _window_for_spec(spec: SourceSpec, brief: BriefDefinition, now_utc: datetime) -> DateWindow:
    days = brief.lookback_days if spec.kind in {"podcast", "newsclip", "newsletter"} else 1
    today = now_utc.date().isoformat()
    start = (now_utc.date() - timedelta(days=days)).isoformat()
    return DateWindow(from_date=start, to_date=today)


def _quiet_brief(brief: BriefDefinition, filtered: FilteredSources) -> AnyBrief:
    """Deterministically build a quiet-window brief without spending an LLM call."""
    if brief.archetype == Archetype.PEOPLE_THEMES:
        per_author = [AuthorEntry(author=k, status="quiet", posts=[]) for k in filtered.quiet_keys]
        return PeopleBrief(
            per_author=per_author,
            subject_themes=["quiet window"],
            failed_sources=list(filtered.failed_keys),
            n_new=0,
        )
    if brief.archetype == Archetype.GAUGE:
        _, s_mid, _ = brief.editorial.gauge_labels
        _, d_flat, _ = brief.editorial.gauge_direction_labels
        return GaugeBrief(
            gauge=GaugeReading(
                state=s_mid,
                direction=d_flat,
                one_line="Quiet window — no new substantive items found.",
            ),
            subject_themes=["quiet window"],
            failed_sources=list(filtered.failed_keys),
            n_new=0,
        )
    return TopicBrief(
        subject_themes=["quiet window"],
        failed_sources=list(filtered.failed_keys),
        n_new=0,
    )


def _count_citations(brief: AnyBrief) -> int:
    if isinstance(brief, PeopleBrief):
        return (
            len(brief.top_signal)
            + sum(len(t.contributors) for t in brief.themes)
            + sum(len(a.posts) for a in brief.per_author)
        )
    if isinstance(brief, GaugeBrief):
        return (
            len(brief.top_signal)
            + len(brief.metric_bullets)
            + len(brief.evidence_for)
            + len(brief.evidence_against)
        )
    return (
        len(brief.top_signal)
        + sum(len(d.contributors) for d in brief.developments)
        + len(brief.episode_guides)
        + len(brief.notable_takes)
    )


def _has_verified_content(brief: AnyBrief) -> bool:
    if isinstance(brief, PeopleBrief):
        return bool(
            brief.top_signal
            or brief.themes
            or any(a.status == "new_posts" and a.posts for a in brief.per_author)
        )
    if isinstance(brief, GaugeBrief):
        return bool(
            brief.top_signal or brief.metric_bullets or brief.evidence_for or brief.evidence_against
        )
    return bool(
        brief.top_signal
        or brief.developments
        or brief.episode_guides
        or brief.also_new
        or brief.notable_takes
    )


def _render_podcast_episode_html(env: dict[str, Any]) -> str:
    """Wrap sanitized podcast summary_html in the canonical shell when available."""
    summary_html = str(env.get("summary_html") or "").strip()
    if not summary_html:
        return str(env.get("body_html") or "")
    show = str(env.get("show") or "Podcast").strip()
    title = str(env.get("title") or "").strip()
    meta_bits: list[str] = []
    pub = str(env.get("published_at") or "").strip()
    if pub:
        meta_bits.append(f"Released {pub[:10]}")
    dur = env.get("duration_seconds")
    if isinstance(dur, (int, float)) and dur > 0:
        mins = int(round(dur / 60))
        meta_bits.append(f"{mins // 60}h {mins % 60}m" if mins >= 60 else f"{mins}m")
    summary_text = " ".join(str(env.get("summary_text") or "").split())
    preheader = summary_text[:160] if summary_text else title[:160]
    parts: list[str] = []
    if title:
        parts.append(
            f'<h1 style="margin:0 0 14px 0;font-size:20px;line-height:1.3;">{html.escape(title)}</h1>'
        )
    parts.append(summary_html)
    ep_url = str(env.get("url") or "").strip()
    if is_safe_http_url(ep_url):
        parts.append(
            '<p style="margin:18px 0 0 0;">'
            f'<a href="{html.escape(ep_url, quote=True)}" '
            'style="color:#1a73e8;text-decoration:none;font-weight:600;">'
            "Listen to the episode ↗</a></p>"
        )
    try:
        return render_external_shell(
            title=str(env.get("subject") or title or show),
            body_html="\n".join(parts),
            header=ExternalEmailHeader(
                kicker=f"Podcast · {show}",
                summary_line=" · ".join(meta_bits),
                preheader=preheader,
            ),
        )
    except ValueError:
        return str(env.get("body_html") or "")


class BriefWorker:
    """Executes scheduled briefs, queued dry-run previews, and AI Brief Builder jobs."""

    def __init__(
        self,
        settings: Settings,
        store: Store,
        *,
        registry: SourceRegistry | None = None,
        llm: LLMClient | None = None,
        mail_sink: DeliverySink | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.registry = registry or default_registry(
            settings.xai,
            newsclip_settings=settings.newsclip,
            podcast_settings=settings.podcast,
            store=store,
        )
        self.newsletter_ingestor = GraphNewsletterIngestor(settings.newsletter, store)
        self.llm = llm or LLMClient(settings.llm)
        self.mail_sink = mail_sink or build_mail_sink(settings.mail)

    def _podcast_adapter(self) -> PodcastAdapter:
        adapter = self.registry.get("podcast")
        if not isinstance(adapter, PodcastAdapter):
            raise RuntimeError("podcast source adapter is not registered")
        return adapter

    async def _deliver_to_subscribers(
        self,
        brief: BriefDefinition,
        *,
        run_id: str,
        subject: str,
        html_body: str,
        slot_key_name: str,
        now_utc: datetime,
        is_quiet: bool,
        attachments: list[MailAttachment] | None = None,
        producer: ProducerIdentity | dict[str, Any] | str | None = None,
        footer: RunFooter | dict[str, Any] | str | None = None,
        generated_at: str = "",
        allowed_person_ids: set[str] | None = None,
        only_person_sub: str | None = None,
    ) -> None:
        subscribers = self.store.active_subscribers(brief.id)
        eff_gen = generated_at or now_utc.isoformat()
        for sub in subscribers:
            person_sub = str(sub["person_sub"])
            if only_person_sub is not None and person_sub != only_person_sub:
                continue
            if allowed_person_ids is not None:
                pid = str(sub.get("person_id") or "").strip()
                if not pid or pid not in allowed_person_ids:
                    continue
            recipient = str(sub["email"])
            recipient_tz = str(sub.get("timezone") or "UTC")
            delivery_key = f"{run_id}:{person_sub}"
            should_send, reason = subscriber_should_receive(
                sub,
                slot_key_name=slot_key_name,
                now_utc=now_utc,
                is_quiet=is_quiet,
            )
            if not should_send:
                if self.store.record_delivery_intent(
                    run_id=run_id,
                    person_sub=person_sub,
                    recipient_email=recipient,
                    delivery_key=delivery_key,
                ):
                    self.store.finalize_delivery(
                        delivery_key=delivery_key,
                        state="suppressed",
                        error=reason,
                    )
                continue

            if not self.store.record_delivery_intent(
                run_id=run_id,
                person_sub=person_sub,
                recipient_email=recipient,
                delivery_key=delivery_key,
            ):
                continue

            composed_html = compose_email_html(
                html_body,
                run_id=run_id,
                public_url=self.settings.serve.public_url,
                brief_slug=brief.slug,
                producer=producer,
                footer=footer,
                generated_at=eff_gen,
                recipient_timezone=recipient_tz,
            )
            send_kwargs: dict[str, Any] = {
                "to": recipient,
                "subject": subject,
                "html_body": composed_html,
                "delivery_key": delivery_key,
            }
            if attachments:
                send_kwargs["attachments"] = attachments
            try:
                mail_id = await self.mail_sink.send(**send_kwargs)
            except MailNotSent as exc:
                logger.warning("delivery.not_submitted key=%s err=%s", delivery_key, exc)
                self.store.finalize_delivery(
                    delivery_key=delivery_key,
                    state="failed",
                    error=str(exc),
                    retryable=exc.retryable,
                    next_retry_at=_next_retry_iso(0, now_utc) if exc.retryable else "",
                )
                continue
            except SendOutcomeUnknown as exc:
                logger.error("delivery.unknown key=%s err=%s", delivery_key, exc)
                # Keep `possibly_sent` intact — never blindly replay.
                continue
            except Exception as exc:  # noqa: BLE001
                logger.exception(
                    "delivery.unexpected_error key=%s err=%s; preserving possibly_sent",
                    delivery_key,
                    exc,
                )
                continue
            try:
                self.store.finalize_delivery(
                    delivery_key=delivery_key,
                    state="sent",
                    mail_id=mail_id,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception(
                    "delivery.finalize_sent_failed key=%s mail_id=%s err=%s; preserving possibly_sent",
                    delivery_key,
                    mail_id,
                    exc,
                )

    async def _execute_immediate_preview(
        self,
        brief: BriefDefinition,
        *,
        run_id: str,
        now_utc: datetime,
        preview: bool,
        followed_by: str | None = None,
        recipient_sub: str | None = None,
    ) -> dict[str, Any]:
        adapter = self._podcast_adapter()
        spec = brief.primary_source
        window = _window_for_spec(spec, brief, now_utc)
        episodes = await adapter.fetch_delivered_episodes(
            spec, window, followed_by=followed_by, limit=10
        )
        if not episodes:
            self.store.finish_run(
                run_id,
                state="quiet",
                subject=f"{brief.title} — no delivered episodes in window",
                brief_json=json.dumps({"passthrough": True, "empty": True}),
                rendered_html="",
                rendered_md="",
                n_new=0,
                n_dropped=0,
                source_calls=1,
                synth_provider="podcast-digest-passthrough",
            )
            return {"run_id": run_id, "state": "quiet", "subject": brief.title}

        newest = episodes[0]
        env = await adapter.fetch_episode_envelope(
            feed_url=newest["feed_url"],
            guid=newest["guid"],
            include_attachments=(not preview) and brief.schedule.attach_transcript,
        )
        if env is None:
            self.store.finish_run(
                run_id,
                state="failed",
                error="episode envelope not found",
                source_calls=1,
                synth_provider="podcast-digest-passthrough",
            )
            return {"run_id": run_id, "state": "failed", "subject": ""}

        meta_json = json.dumps(
            {
                "passthrough": True,
                "feed_url": env["feed_url"],
                "guid": env["guid"],
                "show": env["show"],
                "title": env["title"],
                "url": env["url"],
            }
        )
        ep_html = _render_podcast_episode_html(env)
        ep_producer = env.get("producer") if isinstance(env.get("producer"), dict) else None
        ep_footer = RunFooter(
            scope_summary=str(env.get("show") or "").strip(),
            generated_at=now_utc.isoformat(),
        )
        self.store.finish_run(
            run_id,
            state="completed",
            subject=env["subject"],
            brief_json=meta_json,
            rendered_html=ep_html,
            rendered_md=env["summary_text"],
            n_new=1,
            n_dropped=0,
            source_calls=1,
            synth_provider="podcast-digest-passthrough",
            producer_json=json.dumps(ep_producer) if ep_producer else None,
            footer_json=ep_footer.model_dump_json(),
        )
        if not preview:
            if recipient_sub is None:
                self.store.record_seen_keys(brief.id, [newest["item_key"]])
            await self._deliver_to_subscribers(
                brief,
                run_id=run_id,
                subject=env["subject"],
                html_body=ep_html,
                slot_key_name="all",
                now_utc=now_utc,
                is_quiet=False,
                attachments=env["attachments"] if brief.schedule.attach_transcript else None,
                producer=ep_producer,
                footer=ep_footer,
                generated_at=now_utc.isoformat(),
                only_person_sub=recipient_sub,
            )
        return {"run_id": run_id, "state": "completed", "subject": env["subject"]}

    async def tick_immediate_brief(
        self,
        brief: BriefDefinition,
        now_utc: datetime,
        *,
        max_per_tick: int = 10,
    ) -> int:
        """Poll for newly delivered podcast episodes and fan out one email per episode."""
        adapter = self._podcast_adapter()
        spec = brief.primary_source
        window = _window_for_spec(spec, brief, now_utc)
        personal_followed_by: str | None = None
        if brief.visibility == Visibility.PERSONAL and not spec.shows and brief.owner_sub:
            person_row = self.store.get_person(brief.owner_sub)
            if person_row:
                pid = str(person_row.get("person_id") or "").strip()
                personal_followed_by = pid or None
        episodes = await adapter.fetch_delivered_episodes(
            spec, window, followed_by=personal_followed_by, limit=200
        )
        if not episodes:
            return 0

        # First-run watermark: record existing archive without flooding subscribers.
        if not self.store.has_any_seen_or_scheduled_runs(brief.id):
            keys = [ep["item_key"] for ep in episodes]
            self.store.record_seen_keys(brief.id, keys)
            logger.info("passthrough.watermark_seeded brief=%s count=%d", brief.slug, len(keys))
            return 0

        seen = self.store.load_seen_keys(brief.id, max(brief.lookback_days, 30))
        unseen = [ep for ep in episodes if ep["item_key"] not in seen]
        if not unseen:
            return 0

        # Deliver oldest-first so episodes arrive in chronological order.
        unseen.reverse()
        delivered = 0
        for ep in unseen[:max_per_tick]:
            if brief.owner_sub is not None:
                used = self.store.daily_source_calls_used(brief.owner_sub)
                if used + 1 > self.settings.quotas.daily_source_call_budget:
                    logger.warning("passthrough.quota_exceeded brief=%s", brief.slug)
                    break
            allowed_person_ids: set[str] | None = None
            if brief.visibility == Visibility.CURATED or personal_followed_by:
                try:
                    follows_enabled, followers = await adapter.fetch_episode_followers(
                        feed_url=ep["feed_url"],
                        show=ep["show"],
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "passthrough.followers_lookup_failed brief=%s show=%s err=%s; failing closed",
                        brief.slug,
                        ep["show"],
                        str(exc)[:160],
                    )
                    break
                if follows_enabled:
                    allowed_person_ids = followers
                if (
                    personal_followed_by
                    and allowed_person_ids is not None
                    and personal_followed_by not in allowed_person_ids
                ):
                    # Followed, but the owner starred other shows for single emails.
                    self.store.record_seen_keys(brief.id, [ep["item_key"]])
                    continue
            slot_key = f"item:{ep['item_key']}"
            run_id = self.store.claim_scheduled_run(brief.id, slot_key)
            if run_id is None:
                self.store.record_seen_keys(brief.id, [ep["item_key"]])
                continue
            try:
                env = await adapter.fetch_episode_envelope(
                    feed_url=ep["feed_url"],
                    guid=ep["guid"],
                    include_attachments=brief.schedule.attach_transcript,
                )
                if env is None:
                    self.store.finish_run(
                        run_id,
                        state="failed",
                        error="episode envelope not found",
                        source_calls=1,
                        synth_provider="podcast-digest-passthrough",
                    )
                    continue
                meta_json = json.dumps(
                    {
                        "passthrough": True,
                        "feed_url": env["feed_url"],
                        "guid": env["guid"],
                        "show": env["show"],
                        "title": env["title"],
                        "url": env["url"],
                    }
                )
                ep_html = _render_podcast_episode_html(env)
                ep_producer = env.get("producer") if isinstance(env.get("producer"), dict) else None
                ep_footer = RunFooter(
                    scope_summary=str(env.get("show") or "").strip(),
                    generated_at=now_utc.isoformat(),
                )
                self.store.finish_run(
                    run_id,
                    state="completed",
                    subject=env["subject"],
                    brief_json=meta_json,
                    rendered_html=ep_html,
                    rendered_md=env["summary_text"],
                    n_new=1,
                    n_dropped=0,
                    source_calls=1,
                    synth_provider="podcast-digest-passthrough",
                    producer_json=json.dumps(ep_producer) if ep_producer else None,
                    footer_json=ep_footer.model_dump_json(),
                )
                self.store.record_seen_keys(brief.id, [ep["item_key"]])
                ep_attachments = env["attachments"] if brief.schedule.attach_transcript else None
                if ep_attachments:
                    try:
                        self.store.save_run_attachments(run_id, ep_attachments)
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "passthrough.save_attachments_failed brief=%s run_id=%s",
                            brief.slug,
                            run_id,
                            exc_info=True,
                        )
                await self._deliver_to_subscribers(
                    brief,
                    run_id=run_id,
                    subject=env["subject"],
                    html_body=ep_html,
                    slot_key_name="all",
                    now_utc=now_utc,
                    is_quiet=False,
                    attachments=ep_attachments,
                    producer=ep_producer,
                    footer=ep_footer,
                    generated_at=now_utc.isoformat(),
                    allowed_person_ids=allowed_person_ids,
                )
                delivered += 1
            except Exception as exc:  # noqa: BLE001
                logger.exception("passthrough.failed brief=%s run_id=%s", brief.slug, run_id)
                self.store.finish_run(run_id, state="failed", error=str(exc))
        return delivered

    async def execute_brief_run(
        self,
        brief: BriefDefinition,
        *,
        run_id: str,
        label: str,
        now_utc: datetime,
        preview: bool = False,
        slot_key_name: str = "slot_b",
        recipient_sub: str | None = None,
        followed_by: str | None = None,
        seen_scope_prefix: str = "",
        synth_cache: dict[tuple[str, tuple[str, ...]], tuple[AnyBrief, str, int]] | None = None,
    ) -> dict[str, Any]:
        """Run retrieval -> filter -> tool-free synth -> citation verify -> render -> deliver."""
        if brief.schedule.mode == "immediate":
            return await self._execute_immediate_preview(
                brief,
                run_id=run_id,
                now_utc=now_utc,
                preview=preview,
                followed_by=followed_by,
                recipient_sub=recipient_sub,
            )
        logger.info(
            "run.start run_id=%s brief=%s label=%s preview=%s sources=%s",
            run_id,
            brief.slug,
            label,
            preview,
            ",".join(brief.source_kinds()),
        )
        today = now_utc.date().isoformat()
        yesterday = (now_utc.date() - timedelta(days=1)).isoformat()
        window = DateWindow(from_date=yesterday, to_date=today)

        # The window starts at midnight UTC, up to a day before `lookback_days` ago;
        # remember items for longer than it reaches, or its oldest ones come back.
        seen_keys = self.store.load_seen_keys(
            brief.id, brief.lookback_days + 2, scope_prefix=seen_scope_prefix
        )
        owner_person_id: str | None = followed_by
        if owner_person_id is None and brief.owner_sub:
            person_row = self.store.get_person(brief.owner_sub)
            if person_row:
                pid = str(person_row.get("person_id") or "").strip()
                owner_person_id = pid or None
        raw_results = await self.registry.fetch_all(
            brief.sources,
            lambda sp: _window_for_spec(sp, brief, now_utc),
            owner_sub=brief.owner_sub,
            owner_person_id=owner_person_id,
        )
        follow_fp = next((r.follow_fingerprint for r in raw_results if r.follow_fingerprint), "")
        filtered = filter_sources(raw_results, seen_keys)
        preview_recent = False
        if preview and filtered.n_new == 0 and any(r.items for r in raw_results):
            # Live preview on a recently-run brief should show a real sample from the
            # recent window rather than short-circuiting to an empty quiet stub.
            filtered = filter_sources(raw_results, set())
            preview_recent = True
        effective_label = f"{label} (recent)" if preview_recent else label
        source_calls = len(raw_results)

        if not preview:
            active_keys = [
                r.key
                for r in filtered.results
                if r.items and not (r.error and r.error != "no_results")
            ]
            failed_map = {
                r.key: (r.error or "error")
                for r in filtered.results
                if r.error and r.error != "no_results"
            }
            self.store.update_source_health(
                brief.id,
                active_keys=active_keys,
                quiet_keys=filtered.quiet_keys,
                failed_keys=failed_map,
            )

        dropped_citations = 0
        if filtered.n_new == 0:
            verified = _quiet_brief(brief, filtered)
            model_used = "quiet-short-circuit"
        else:
            cache_key = (
                (follow_fp, tuple(sorted(filtered.new_item_keys)))
                if synth_cache is not None
                else None
            )
            if cache_key is not None and synth_cache is not None and cache_key in synth_cache:
                verified, model_used, dropped_citations = synth_cache[cache_key]
            else:
                sys_prompt, user_prompt = build_synthesis_prompts(
                    brief,
                    filtered,
                    label=label,
                    today=today,
                    window=window,
                    n_seen=len(seen_keys),
                )
                schema_cls = BRIEF_SCHEMA_BY_ARCHETYPE[brief.archetype]
                raw_brief, model_used, _repaired = await self.llm.complete_json(
                    system_prompt=sys_prompt,
                    user_prompt=user_prompt,
                    schema=schema_cls,
                )
                before_cites = _count_citations(raw_brief)
                verified = verify_citations(raw_brief, filtered.allowed_urls)
                dropped_citations = max(0, before_cites - _count_citations(verified))
                verified = verified.model_copy(update={"n_new": filtered.n_new})
                if isinstance(verified, TopicBrief):
                    verified = rank_episodes(verified, filtered)
                if dropped_citations:
                    logger.warning(
                        "run.citations_dropped run_id=%s brief=%s dropped=%d",
                        run_id,
                        brief.slug,
                        dropped_citations,
                    )
                if cache_key is not None and synth_cache is not None:
                    synth_cache[cache_key] = (verified, model_used, dropped_citations)

        subject = render_subject(brief, verified, label=effective_label, today=today)
        html_body = render_email_html(
            brief,
            verified,
            label=effective_label,
            today=today,
            n_new=filtered.n_new,
            n_seen=len(seen_keys),
            n_sources=source_calls,
            model=model_used,
            run_id=run_id,
        )
        md_body = render_archive_markdown(
            brief,
            verified,
            label=effective_label,
            today=today,
            n_new=filtered.n_new,
            n_seen=len(seen_keys),
            n_sources=source_calls,
            model=model_used,
            run_id=run_id,
        )

        gauge_state = verified.gauge.state if isinstance(verified, GaugeBrief) else None
        gauge_dir = verified.gauge.direction if isinstance(verified, GaugeBrief) else None
        is_quiet = filtered.n_new == 0 or not _has_verified_content(verified)

        native_producer = BUILD.as_dict()
        native_footer = build_native_footer(
            verified,
            n_new=filtered.n_new,
            n_seen=len(seen_keys),
            n_sources=source_calls,
            model=model_used,
        )
        self.store.finish_run(
            run_id,
            state="quiet" if is_quiet else "completed",
            subject=subject,
            brief_json=verified.model_dump_json(),
            rendered_html=html_body,
            rendered_md=md_body,
            gauge_state=gauge_state,
            gauge_direction=gauge_dir,
            n_new=filtered.n_new,
            n_dropped=filtered.n_dropped,
            source_calls=source_calls,
            synth_provider=model_used,
            producer_json=json.dumps(native_producer),
            footer_json=native_footer.model_dump_json(),
        )
        logger.info(
            "run.done run_id=%s brief=%s state=%s n_new=%d n_dropped=%d dropped_cites=%d model=%s",
            run_id,
            brief.slug,
            "quiet" if is_quiet else "completed",
            filtered.n_new,
            filtered.n_dropped,
            dropped_citations,
            model_used,
        )

        if preview:
            return {
                "run_id": run_id,
                "state": "quiet" if is_quiet else "completed",
                "subject": subject,
            }

        # Persist seen keys before attempting any mail delivery so uncertain sends never replay posts.
        if filtered.new_item_keys:
            self.store.record_seen_keys(
                brief.id, filtered.new_item_keys, scope_prefix=seen_scope_prefix
            )

        # Fan out email to all eligible subscribers with durable send-intent per subscriber.
        await self._deliver_to_subscribers(
            brief,
            run_id=run_id,
            subject=subject,
            html_body=html_body,
            slot_key_name=slot_key_name,
            now_utc=now_utc,
            is_quiet=is_quiet,
            producer=native_producer,
            footer=native_footer,
            generated_at=now_utc.isoformat(),
            only_person_sub=recipient_sub,
        )

        if brief.archive_target and self.settings.archive_root:
            fm: dict[str, Any] = {
                "ts": now_utc.isoformat(),
                "brief": brief.slug,
                "label": label,
                "n_new": filtered.n_new,
                "status_ids": [
                    k.removeprefix("x:") for k in filtered.new_item_keys if k.startswith("x:")
                ],
                "item_keys": filtered.new_item_keys,
                "run_id": run_id,
                "subject": subject,
                "model": model_used,
            }
            if gauge_state is not None:
                fm["gauge_state"] = gauge_state
                fm["gauge_direction"] = gauge_dir
            write_markdown_archive(
                self.settings.archive_root,
                brief.archive_target,
                now=now_utc,
                label=label,
                frontmatter=fm,
                markdown_body=md_body,
            )

        return {"run_id": run_id, "state": "quiet" if is_quiet else "completed", "subject": subject}

    async def process_one_preview(self) -> bool:
        job = self.store.claim_next_queued_preview()
        if job is None:
            return False
        brief = self.store.get_brief(job["brief_id"])
        if brief is None:
            self.store.finish_run(job["run_id"], state="failed", error="brief not found")
            return True
        requester = job.get("requested_by")
        requester_person_id: str | None = None
        if requester:
            used = self.store.daily_source_calls_used(str(requester))
            if used + brief.estimated_calls() > self.settings.quotas.daily_source_call_budget:
                self.store.finish_run(
                    job["run_id"],
                    state="failed",
                    error="daily source call budget exceeded",
                )
                return True
            person_row = self.store.get_person(str(requester))
            if person_row:
                pid = str(person_row.get("person_id") or "").strip()
                requester_person_id = pid or None
        preview_followed_by: str | None = (
            requester_person_id
            if (
                brief.visibility == Visibility.CURATED
                and any(s.kind == "podcast" for s in brief.sources)
            )
            else None
        )
        try:
            await self.execute_brief_run(
                brief,
                run_id=job["run_id"],
                label="PREVIEW",
                now_utc=datetime.now(timezone.utc),
                preview=True,
                followed_by=preview_followed_by,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("preview.failed run_id=%s", job["run_id"])
            self.store.finish_run(job["run_id"], state="failed", error=str(exc))
        return True

    async def process_one_builder_job(self) -> bool:
        job = self.store.claim_next_builder_job()
        if job is None:
            return False
        try:
            seed_handles = json.loads(job["seed_handles_json"] or "[]")
            preferred_sources = json.loads(job.get("preferred_sources_json") or "[]")
            sys_prompt, user_prompt = build_builder_prompts(
                job["prompt"],
                seed_handles=seed_handles,
                preferred_sources=preferred_sources,
            )
            draft, _model, _repaired = await self.llm.complete_json(
                system_prompt=sys_prompt,
                user_prompt=user_prompt,
                schema=BuilderDraft,
            )
            self.store.finish_builder_job(
                job["job_id"],
                state="completed",
                draft_json=draft.model_dump_json(),
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("builder.failed job_id=%s", job["job_id"])
            self.store.finish_builder_job(job["job_id"], state="failed", error=str(exc))
        return True

    async def process_one_manual_run(self) -> bool:
        job = self.store.claim_next_queued_manual()
        if job is None:
            return False
        brief = self.store.get_brief(job["brief_id"])
        if brief is None:
            self.store.finish_run(job["run_id"], state="failed", error="brief not found")
            return True
        requester = job.get("requested_by")
        if requester:
            used = self.store.daily_source_calls_used(str(requester))
            if used + brief.estimated_calls() > self.settings.quotas.daily_source_call_budget:
                self.store.finish_run(
                    job["run_id"],
                    state="failed",
                    error="daily source call budget exceeded",
                )
                return True
        try:
            if brief.visibility == Visibility.CURATED and any(
                s.kind == "podcast" for s in brief.sources
            ):
                follow_summary = await self._podcast_adapter().fetch_follow_summary()
                if follow_summary is None:
                    self.store.finish_run(
                        job["run_id"],
                        state="failed",
                        error="podcast follow state unavailable",
                    )
                    return True
                if follow_summary.get("follows_enabled") is True:
                    requester_sub = str(requester or "").strip()
                    person_row = self.store.get_person(requester_sub) if requester_sub else None
                    requester_pid = str((person_row or {}).get("person_id") or "").strip()
                    if not requester_sub or not requester_pid:
                        self.store.finish_run(
                            job["run_id"],
                            state="failed",
                            error="manual curated podcast run requires subscriber person_id",
                        )
                        return True
                    await self.execute_brief_run(
                        brief,
                        run_id=job["run_id"],
                        label="MANUAL",
                        now_utc=datetime.now(timezone.utc),
                        preview=False,
                        slot_key_name="all",
                        recipient_sub=requester_sub,
                        followed_by=requester_pid,
                        seen_scope_prefix=f"sub:{requester_sub}:",
                    )
                    return True
            await self.execute_brief_run(
                brief,
                run_id=job["run_id"],
                label="MANUAL",
                now_utc=datetime.now(timezone.utc),
                preview=False,
                slot_key_name="all",
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("manual.failed run_id=%s", job["run_id"])
            self.store.finish_run(job["run_id"], state="failed", error=str(exc))
        return True

    async def tick_immediate_all(self, now_utc: datetime | None = None) -> int:
        """Poll all enabled non-external immediate briefs (e.g. podcast-episodes)."""
        now = now_utc or datetime.now(timezone.utc)
        ran = 0
        for brief in self.store.list_all_enabled_briefs():
            if brief.is_external() or brief.schedule.mode != "immediate":
                continue
            if now.minute % brief.schedule.poll_interval_minutes != 0:
                continue
            try:
                ran += await self.tick_immediate_brief(brief, now)
            except Exception:  # noqa: BLE001
                logger.exception("passthrough.poll_failed brief=%s", brief.slug)
        return ran

    async def tick_scheduled(
        self,
        now_utc: datetime | None = None,
        *,
        include_immediate: bool = True,
    ) -> int:
        """Evaluate all enabled briefs at `now_utc` and run any due slots or immediate polls."""
        now = now_utc or datetime.now(timezone.utc)
        ran = 0
        for brief in self.store.list_all_enabled_briefs():
            if brief.is_external():
                continue
            if brief.schedule.mode == "immediate":
                if not include_immediate:
                    continue
                if now.minute % brief.schedule.poll_interval_minutes != 0:
                    continue
                try:
                    ran += await self.tick_immediate_brief(brief, now)
                except Exception:  # noqa: BLE001
                    logger.exception("passthrough.poll_failed brief=%s", brief.slug)
                continue
            due = due_slots_for_brief(brief, now)
            if not due:
                continue
            if brief.visibility == Visibility.CURATED and any(
                s.kind == "podcast" for s in brief.sources
            ):
                follow_summary = await self._podcast_adapter().fetch_follow_summary()
                if follow_summary is None:
                    logger.warning(
                        "scheduled.podcast_follows_unavailable brief=%s; failing closed",
                        brief.slug,
                    )
                    continue
                if follow_summary.get("follows_enabled") is True:
                    raw_by_person = follow_summary.get("by_person")
                    by_person: dict[str, Any] = (
                        raw_by_person if isinstance(raw_by_person, dict) else {}
                    )
                    subscribers = self.store.active_subscribers(brief.id)
                    for slot, slot_key, _local_dt in due:
                        synth_cache: dict[
                            tuple[str, tuple[str, ...]], tuple[AnyBrief, str, int]
                        ] = {}
                        for sub in subscribers:
                            person_sub = str(sub["person_sub"])
                            person_id = str(sub.get("person_id") or "").strip()
                            if not person_id:
                                continue
                            pinfo = by_person.get(person_id)
                            if (
                                not isinstance(pinfo, dict)
                                or int(pinfo.get("followed_count") or 0) <= 0
                            ):
                                continue
                            self.store.seed_person_seen_from_brief(brief.id, person_sub)
                            run_id = self.store.claim_scheduled_run(
                                brief.id, slot_key, recipient_sub=person_sub
                            )
                            if run_id is None:
                                continue
                            try:
                                await self.execute_brief_run(
                                    brief,
                                    run_id=run_id,
                                    label=slot.label,
                                    now_utc=now,
                                    preview=False,
                                    slot_key_name=slot.key,
                                    recipient_sub=person_sub,
                                    followed_by=person_id,
                                    seen_scope_prefix=f"sub:{person_sub}:",
                                    synth_cache=synth_cache,
                                )
                                ran += 1
                            except Exception as exc:  # noqa: BLE001
                                logger.exception(
                                    "scheduled.failed brief=%s run_id=%s recipient=%s",
                                    brief.slug,
                                    run_id,
                                    person_sub,
                                )
                                self.store.finish_run(run_id, state="failed", error=str(exc))
                    continue
            for slot, slot_key, _local_dt in due:
                run_id = self.store.claim_scheduled_run(brief.id, slot_key)
                if run_id is None:
                    continue
                if brief.owner_sub is not None:
                    used = self.store.daily_source_calls_used(brief.owner_sub)
                    if (
                        used + brief.estimated_calls()
                        > self.settings.quotas.daily_source_call_budget
                    ):
                        self.store.finish_run(
                            run_id,
                            state="failed",
                            error="daily source call budget exceeded",
                        )
                        continue
                try:
                    await self.execute_brief_run(
                        brief,
                        run_id=run_id,
                        label=slot.label,
                        now_utc=now,
                        preview=False,
                        slot_key_name=slot.key,
                    )
                    ran += 1
                except Exception as exc:  # noqa: BLE001
                    logger.exception("scheduled.failed brief=%s run_id=%s", brief.slug, run_id)
                    self.store.finish_run(run_id, state="failed", error=str(exc))
        return ran

    async def _load_attachments_for_run(self, run: dict[str, Any]) -> list[MailAttachment] | None:
        persisted = self.store.load_run_attachments(str(run["run_id"]))
        if persisted:
            return persisted
        if run.get("synth_provider") == "podcast-digest-passthrough" and run.get("brief_json"):
            try:
                meta = json.loads(str(run["brief_json"]))
            except json.JSONDecodeError:
                meta = {}
            feed_url = str(meta.get("feed_url") or "")
            guid = str(meta.get("guid") or "")
            brief = self.store.get_brief(str(run["brief_id"]))
            if feed_url and guid and (brief is None or brief.schedule.attach_transcript):
                env = await self._podcast_adapter().fetch_episode_envelope(
                    feed_url=feed_url, guid=guid, include_attachments=True
                )
                if env and env.get("attachments"):
                    return env["attachments"]
        return None

    async def resend_failed_deliveries(self, run_id: str) -> dict[str, int]:
        """Retry only definitively `failed` deliveries for a completed run (never `possibly_sent`)."""
        run = self.store.get_run(run_id)
        if run is None or not run.get("rendered_html"):
            raise ValueError(f"run not found or has no rendered HTML: {run_id}")
        attachments: list[MailAttachment] | None = None
        try:
            attachments = await self._load_attachments_for_run(run)
        except Exception as exc:  # noqa: BLE001
            logger.warning("delivery.resend_attachment_fetch_failed run_id=%s err=%s", run_id, exc)
            if run.get("synth_provider") == "external":
                raise
        failed = self.store.failed_deliveries_for_run(run_id)
        sent = 0
        unknown = 0
        still_failed = 0
        for row in failed:
            delivery_key = str(row["delivery_key"])
            if not self.store.claim_failed_delivery_for_retry(delivery_key):
                continue
            send_kwargs: dict[str, Any] = {
                "to": str(row["recipient_email"]),
                "subject": str(run["subject"]),
                "html_body": compose_email_html(
                    str(run["rendered_html"]),
                    run_id=run_id,
                    public_url=self.settings.serve.public_url,
                    brief_slug=str(run.get("brief_slug") or ""),
                    producer=run.get("producer_json"),
                    footer=run.get("footer_json"),
                    generated_at=str(run.get("created_at") or ""),
                    recipient_timezone=str(row.get("timezone") or "UTC"),
                ),
                "delivery_key": delivery_key,
            }
            if attachments:
                send_kwargs["attachments"] = attachments
            try:
                mail_id = await self.mail_sink.send(**send_kwargs)
            except MailNotSent as exc:
                logger.warning("delivery.resend_not_submitted key=%s err=%s", delivery_key, exc)
                can_retry = exc.retryable and int(row.get("retry_count") or 0) < len(
                    _RETRY_BACKOFF_SECONDS
                )
                self.store.finalize_delivery(
                    delivery_key=delivery_key,
                    state="failed",
                    error=str(exc),
                    retryable=can_retry,
                    next_retry_at=_next_retry_iso(int(row.get("retry_count") or 0))
                    if can_retry
                    else "",
                )
                still_failed += 1
                continue
            except SendOutcomeUnknown as exc:
                logger.error("delivery.resend_unknown key=%s err=%s", delivery_key, exc)
                unknown += 1
                continue
            except Exception as exc:  # noqa: BLE001
                logger.exception(
                    "delivery.resend_unexpected_error key=%s err=%s; preserving possibly_sent",
                    delivery_key,
                    exc,
                )
                unknown += 1
                continue
            try:
                self.store.finalize_delivery(
                    delivery_key=delivery_key,
                    state="sent",
                    mail_id=mail_id,
                )
                logger.info("delivery.resent key=%s", delivery_key)
                sent += 1
            except Exception as exc:  # noqa: BLE001
                logger.exception(
                    "delivery.resend_finalize_sent_failed key=%s mail_id=%s err=%s; preserving possibly_sent",
                    delivery_key,
                    mail_id,
                    exc,
                )
                unknown += 1
        return {"attempted": len(failed), "sent": sent, "unknown": unknown, "failed": still_failed}

    async def _ping_healthchecks(self, suffix: str = "") -> None:
        if not self.settings.healthchecks_url:
            return
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                await client.get(self.settings.healthchecks_url.rstrip("/") + suffix)
        except httpx.HTTPError:
            pass

    async def drain_one_pending_external_delivery(self) -> bool:
        """Send one queued external delivery after atomically marking it `possibly_sent`."""
        row = self.store.claim_next_pending_external_delivery()
        if row is None:
            return False
        delivery_key = str(row["delivery_key"])
        try:
            attachments = self.store.load_run_attachments(str(row["run_id"]))
        except Exception as exc:  # noqa: BLE001
            logger.exception("external.delivery_prepare_failed key=%s", delivery_key)
            self.store.finalize_delivery(
                delivery_key=delivery_key,
                state="failed",
                error=str(exc),
                retryable=False,
            )
            return True

        send_kwargs: dict[str, Any] = {
            "to": str(row["recipient_email"]),
            "subject": str(row["subject"]),
            "html_body": compose_email_html(
                str(row["rendered_html"] or ""),
                run_id=str(row["run_id"]),
                public_url=self.settings.serve.public_url,
                brief_slug=str(row.get("brief_slug") or ""),
                producer=row.get("producer_json"),
                footer=row.get("footer_json"),
                generated_at=str(row.get("created_at") or ""),
                recipient_timezone=str(row.get("recipient_timezone") or "UTC"),
            ),
            "delivery_key": delivery_key,
        }
        if attachments:
            send_kwargs["attachments"] = attachments
        try:
            mail_id = await self.mail_sink.send(**send_kwargs)
        except MailNotSent as exc:
            logger.warning("external.delivery_not_submitted key=%s err=%s", delivery_key, exc)
            self.store.finalize_delivery(
                delivery_key=delivery_key,
                state="failed",
                error=str(exc),
                retryable=exc.retryable,
                next_retry_at=_next_retry_iso(0) if exc.retryable else "",
            )
            return True
        except SendOutcomeUnknown as exc:
            logger.error("external.delivery_unknown key=%s err=%s", delivery_key, exc)
            # Keep `possibly_sent` intact — never blindly replay.
            return True
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "external.delivery_unexpected_error key=%s err=%s; preserving possibly_sent",
                delivery_key,
                exc,
            )
            return True

        try:
            self.store.finalize_delivery(
                delivery_key=delivery_key,
                state="sent",
                mail_id=mail_id,
            )
            logger.info("external.delivery_sent key=%s", delivery_key)
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "external.delivery_finalize_sent_failed key=%s mail_id=%s err=%s; preserving possibly_sent",
                delivery_key,
                mail_id,
                exc,
            )
        return True

    async def drain_one_retryable_delivery(self, now_utc: datetime | None = None) -> bool:
        """Retry one `failed` + `retryable=1` (`not_submitted`) delivery whose backoff elapsed."""
        row = self.store.claim_next_retryable_delivery(now_utc)
        if row is None:
            return False
        delivery_key = str(row["delivery_key"])
        retry_count = int(row.get("retry_count") or 1)
        try:
            attachments = await self._load_attachments_for_run(row)
        except httpx.HTTPError as exc:
            logger.warning("delivery.retry_prepare_transient key=%s err=%s", delivery_key, exc)
            can_retry = retry_count < len(_RETRY_BACKOFF_SECONDS)
            self.store.finalize_delivery(
                delivery_key=delivery_key,
                state="failed",
                error=str(exc),
                retryable=can_retry,
                next_retry_at=_next_retry_iso(retry_count, now_utc) if can_retry else "",
            )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.exception("delivery.retry_prepare_failed key=%s", delivery_key)
            self.store.finalize_delivery(
                delivery_key=delivery_key,
                state="failed",
                error=str(exc),
                retryable=False,
            )
            return True

        send_kwargs: dict[str, Any] = {
            "to": str(row["recipient_email"]),
            "subject": str(row["subject"]),
            "html_body": compose_email_html(
                str(row["rendered_html"] or ""),
                run_id=str(row["run_id"]),
                public_url=self.settings.serve.public_url,
                brief_slug=str(row.get("brief_slug") or ""),
                producer=row.get("producer_json"),
                footer=row.get("footer_json"),
                generated_at=str(row.get("created_at") or ""),
                recipient_timezone=str(row.get("recipient_timezone") or "UTC"),
            ),
            "delivery_key": delivery_key,
        }
        if attachments:
            send_kwargs["attachments"] = attachments
        try:
            mail_id = await self.mail_sink.send(**send_kwargs)
        except MailNotSent as exc:
            logger.warning(
                "delivery.retry_not_submitted key=%s attempt=%d err=%s",
                delivery_key,
                retry_count,
                exc,
            )
            can_retry = exc.retryable and retry_count < len(_RETRY_BACKOFF_SECONDS)
            self.store.finalize_delivery(
                delivery_key=delivery_key,
                state="failed",
                error=str(exc),
                retryable=can_retry,
                next_retry_at=_next_retry_iso(retry_count, now_utc) if can_retry else "",
            )
            return True
        except SendOutcomeUnknown as exc:
            logger.error("delivery.retry_unknown key=%s err=%s", delivery_key, exc)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "delivery.retry_unexpected_error key=%s err=%s; preserving possibly_sent",
                delivery_key,
                exc,
            )
            return True

        try:
            self.store.finalize_delivery(
                delivery_key=delivery_key,
                state="sent",
                mail_id=mail_id,
            )
            logger.info("delivery.retry_sent key=%s attempt=%d", delivery_key, retry_count)
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "delivery.retry_finalize_sent_failed key=%s mail_id=%s err=%s; preserving possibly_sent",
                delivery_key,
                mail_id,
                exc,
            )
        return True

    _UNSENT_DRAFT_GRACE_SECONDS = 120.0

    @staticmethod
    def _parse_iso_utc(raw: str) -> datetime | None:
        text = str(raw or "").strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    async def reconcile_possibly_sent(self, now_utc: datetime | None = None) -> int:
        """Reconcile `possibly_sent` deliveries against SentItems and aged unsent Drafts."""
        now = now_utc or datetime.now(timezone.utc)
        rows = self.store.list_possibly_sent_deliveries(limit=20, now_utc=now)
        if not rows:
            return 0
        keys = [str(r["delivery_key"]) for r in rows]
        reconcile_batch = getattr(self.mail_sink, "reconcile_batch", None)
        lookup_batch = getattr(self.mail_sink, "lookup_sent_batch", None)
        found: dict[str, str] = {}
        unsent_drafts: dict[str, str] = {}
        if reconcile_batch is not None:
            try:
                found, unsent_drafts = await reconcile_batch(delivery_keys=keys)
            except Exception as exc:  # noqa: BLE001
                logger.warning("delivery.reconcile_batch_error err=%s: %s", type(exc).__name__, exc)
                return 0
        elif lookup_batch is not None:
            try:
                found = await lookup_batch(delivery_keys=keys)
            except Exception as exc:  # noqa: BLE001
                logger.warning("delivery.reconcile_batch_error err=%s: %s", type(exc).__name__, exc)
                return 0
        else:
            lookup = getattr(self.mail_sink, "lookup_sent", None)
            if lookup is None:
                return 0
            for dkey in keys:
                try:
                    mail_id = await lookup(delivery_key=dkey)
                    if mail_id:
                        found[dkey] = str(mail_id)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "delivery.reconcile_error key=%s err=%s: %s",
                        dkey,
                        type(exc).__name__,
                        exc,
                    )
        reconciled = 0
        for dkey, mail_id in found.items():
            self.store.finalize_delivery(delivery_key=dkey, state="sent", mail_id=mail_id)
            logger.info("delivery.reconciled_sent key=%s mail_id=%s", dkey, mail_id)
            reconciled += 1
        for dkey, created_at_iso in unsent_drafts.items():
            if dkey in found:
                continue
            created_dt = self._parse_iso_utc(created_at_iso)
            if created_dt is None:
                continue
            age = (now - created_dt).total_seconds()
            if age < self._UNSENT_DRAFT_GRACE_SECONDS:
                continue
            if self.store.requeue_confirmed_unsent_delivery(dkey):
                logger.info(
                    "delivery.reconciled_unsent_draft_requeued key=%s draft_age_s=%.0f",
                    dkey,
                    age,
                )
                reconciled += 1
        return reconciled

    async def _delivery_loop(self, stop: asyncio.Event, *, poll_seconds: float) -> None:
        """Fast loop: drains external deliveries, retries `not_submitted`, polls immediate briefs."""
        last_imm_minute = ""
        last_reconcile_minute = ""
        while not stop.is_set():
            did_work = await self.drain_one_pending_external_delivery()
            did_work = (await self.drain_one_retryable_delivery()) or did_work
            now = datetime.now(timezone.utc)
            minute_key = now.strftime("%Y-%m-%dT%H:%M")
            if minute_key != last_imm_minute:
                last_imm_minute = minute_key
                try:
                    if await self.tick_immediate_all(now):
                        did_work = True
                except Exception:  # noqa: BLE001
                    logger.exception("delivery_loop.immediate_failed")
            if now.minute % 5 == 0 and minute_key != last_reconcile_minute:
                last_reconcile_minute = minute_key
                try:
                    await self.reconcile_possibly_sent()
                except Exception:  # noqa: BLE001
                    logger.exception("delivery_loop.reconcile_failed")
            if not did_work:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=poll_seconds)
                except TimeoutError:
                    pass

    async def _scheduler_loop(self, stop: asyncio.Event, *, poll_seconds: float) -> None:
        """Synthesis loop: scheduled slot runs, manual runs, previews, and AI Builder jobs."""
        last_minute_key = ""
        last_prune_day = ""
        last_newsletter_sync_mono: float | None = None
        while not stop.is_set():
            did_work = False
            if self.store.has_queued_scheduler_work():
                did_work = await self.process_one_builder_job()
                did_work = (await self.process_one_preview()) or did_work
                did_work = (await self.process_one_manual_run()) or did_work
            now = datetime.now(timezone.utc)
            minute_key = now.strftime("%Y-%m-%dT%H:%M")
            if minute_key != last_minute_key:
                last_minute_key = minute_key
                r_stale, j_stale = self.store.reap_stale_running(
                    max_age_minutes=30,
                    reason="timed out after 30 minutes",
                )
                if r_stale or j_stale:
                    logger.warning("worker.reaped_stale runs=%d jobs=%d", r_stale, j_stale)
                if self.newsletter_ingestor.enabled:
                    interval_secs = max(1, self.settings.newsletter.poll_interval_minutes) * 60.0
                    now_mono = time.monotonic()
                    if (
                        last_newsletter_sync_mono is None
                        or (now_mono - last_newsletter_sync_mono) >= interval_secs
                    ):
                        last_newsletter_sync_mono = now_mono
                        try:
                            await self.newsletter_ingestor.sync_once()
                        except Exception:  # noqa: BLE001
                            logger.exception("worker.newsletter_sync_failed")
                await self.tick_scheduled(now, include_immediate=False)
                await self._ping_healthchecks()
            today_key = now.date().isoformat()
            if today_key != last_prune_day:
                last_prune_day = today_key
                try:
                    pruned = self.store.prune_old_attachments(
                        days=self.settings.quotas.attachment_retention_days
                    )
                    if pruned:
                        logger.info("worker.pruned_attachments dirs=%d", pruned)
                except Exception:  # noqa: BLE001
                    logger.exception("worker.prune_attachments_failed")
                try:
                    pruned_previews = self.store.prune_old_previews(
                        days=self.settings.quotas.preview_retention_days
                    )
                    if pruned_previews:
                        logger.info("worker.pruned_previews count=%d", pruned_previews)
                except Exception:  # noqa: BLE001
                    logger.exception("worker.prune_previews_failed")
            if not did_work:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=poll_seconds)
                except TimeoutError:
                    pass

    async def serve_forever(self, *, poll_seconds: float = 2.0) -> None:
        reaped_runs, reaped_jobs = self.store.reap_stale_running(max_age_minutes=0)
        logger.info(
            "worker.start reaped_runs=%d reaped_jobs=%d",
            reaped_runs,
            reaped_jobs,
        )
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:
                pass
        await asyncio.gather(
            self._delivery_loop(stop, poll_seconds=poll_seconds),
            self._scheduler_loop(stop, poll_seconds=poll_seconds),
        )
