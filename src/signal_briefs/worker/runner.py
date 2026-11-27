"""Worker execution loop: scheduled briefs, live dry-run previews, and AI Brief Builder."""

from __future__ import annotations

import asyncio
import json
import logging
import signal
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from ..config import Settings
from ..delivery import DeliverySink, SendOutcomeUnknown, build_mail_sink, write_markdown_archive
from ..engine import (
    BRIEF_SCHEMA_BY_ARCHETYPE,
    build_builder_prompts,
    build_synthesis_prompts,
    render_archive_markdown,
    render_email_html,
    render_subject,
    verify_citations,
)
from ..llm import LLMClient
from ..models import BriefDefinition, BuilderDraft, DateWindow, GaugeBrief
from ..sources import SourceRegistry, default_registry, filter_sources
from ..store import Store
from .schedule import due_slots_for_brief, subscriber_should_receive

logger = logging.getLogger("signal_briefs.worker")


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
        )
        self.llm = llm or LLMClient(settings.llm)
        self.mail_sink = mail_sink or build_mail_sink(settings.mail)

    async def execute_brief_run(
        self,
        brief: BriefDefinition,
        *,
        run_id: str,
        label: str,
        now_utc: datetime,
        preview: bool = False,
        slot_key_name: str = "slot_b",
    ) -> dict[str, Any]:
        """Run retrieval -> filter -> tool-free synth -> citation verify -> render -> deliver."""
        today = now_utc.date().isoformat()
        yesterday = (now_utc.date() - timedelta(days=1)).isoformat()
        window = DateWindow(from_date=yesterday, to_date=today)

        seen_keys = self.store.load_seen_keys(brief.id, brief.lookback_days)
        raw_results = await self.registry.fetch(brief.sources, window, owner_sub=brief.owner_sub)
        filtered = filter_sources(raw_results, seen_keys)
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
        verified = verify_citations(raw_brief, filtered.allowed_urls)
        verified = verified.model_copy(update={"n_new": filtered.n_new})

        subject = render_subject(brief, verified, label=label, today=today)
        html_body = render_email_html(
            brief,
            verified,
            label=label,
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
            label=label,
            today=today,
            n_new=filtered.n_new,
            n_seen=len(seen_keys),
            n_sources=source_calls,
            model=model_used,
            run_id=run_id,
        )

        gauge_state = verified.gauge.state if isinstance(verified, GaugeBrief) else None
        gauge_dir = verified.gauge.direction if isinstance(verified, GaugeBrief) else None
        is_quiet = filtered.n_new == 0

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
        )

        if preview:
            return {
                "run_id": run_id,
                "state": "quiet" if is_quiet else "completed",
                "subject": subject,
            }

        # Persist seen keys before attempting any mail delivery so uncertain sends never replay posts.
        if filtered.new_item_keys:
            self.store.record_seen_keys(brief.id, filtered.new_item_keys)

        # Fan out email to all eligible subscribers with durable send-intent per subscriber.
        subscribers = self.store.active_subscribers(brief.id)
        for sub in subscribers:
            person_sub = str(sub["person_sub"])
            recipient = str(sub["email"])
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

            try:
                mail_id = await self.mail_sink.send(
                    to=recipient,
                    subject=subject,
                    html_body=html_body,
                    delivery_key=delivery_key,
                )
                self.store.finalize_delivery(
                    delivery_key=delivery_key,
                    state="sent",
                    mail_id=mail_id,
                )
            except SendOutcomeUnknown as exc:
                logger.error("delivery.unknown key=%s err=%s", delivery_key, exc)
                # Keep `possibly_sent` intact — never blindly replay.
            except Exception as exc:  # noqa: BLE001
                logger.exception("delivery.failed key=%s", delivery_key)
                self.store.finalize_delivery(
                    delivery_key=delivery_key,
                    state="failed",
                    error=str(exc),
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
        if requester:
            used = self.store.daily_source_calls_used(str(requester))
            if (
                used + brief.sources.estimated_calls()
                > self.settings.quotas.daily_source_call_budget
            ):
                self.store.finish_run(
                    job["run_id"],
                    state="failed",
                    error="daily source call budget exceeded",
                )
                return True
        try:
            await self.execute_brief_run(
                brief,
                run_id=job["run_id"],
                label="PREVIEW",
                now_utc=datetime.now(timezone.utc),
                preview=True,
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
            sys_prompt, user_prompt = build_builder_prompts(
                job["prompt"], seed_handles=seed_handles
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

    async def tick_scheduled(self, now_utc: datetime | None = None) -> int:
        """Evaluate all enabled briefs at `now_utc` and run any due slots."""
        now = now_utc or datetime.now(timezone.utc)
        ran = 0
        for brief in self.store.list_all_enabled_briefs():
            for slot, slot_key, _local_dt in due_slots_for_brief(brief, now):
                run_id = self.store.claim_scheduled_run(brief.id, slot_key)
                if run_id is None:
                    continue
                if brief.owner_sub is not None:
                    used = self.store.daily_source_calls_used(brief.owner_sub)
                    if (
                        used + brief.sources.estimated_calls()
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

    async def _ping_healthchecks(self, suffix: str = "") -> None:
        if not self.settings.healthchecks_url:
            return
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                await client.get(self.settings.healthchecks_url.rstrip("/") + suffix)
        except httpx.HTTPError:
            pass

    async def serve_forever(self, *, poll_seconds: float = 2.0) -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:
                pass
        last_minute_key = ""
        while not stop.is_set():
            did_work = await self.process_one_builder_job()
            did_work = (await self.process_one_preview()) or did_work
            now = datetime.now(timezone.utc)
            minute_key = now.strftime("%Y-%m-%dT%H:%M")
            if minute_key != last_minute_key:
                last_minute_key = minute_key
                await self.tick_scheduled(now)
                await self._ping_healthchecks()
            if not did_work:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=poll_seconds)
                except TimeoutError:
                    pass
