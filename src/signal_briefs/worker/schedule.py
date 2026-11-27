"""Timezone-aware schedule evaluation and per-subscriber delivery gating."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..models import BriefDefinition, DayPattern, ScheduleSlot


def _safe_tz(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError):
        return ZoneInfo("UTC")


def _day_pattern_allows(local_dt: datetime, slot_label: str, pattern: DayPattern) -> bool:
    wd = local_dt.weekday()  # Mon=0 .. Sat=5, Sun=6
    if pattern == DayPattern.DAILY:
        return True
    if pattern == DayPattern.WEEKDAYS:
        return wd < 5
    # MARKET_WEEK: skips Sat (all) and Sun AM; resumes Sun PM
    if wd == 5:
        return False
    if wd == 6 and slot_label.upper() == "AM":
        return False
    return True


def due_slots_for_brief(
    brief: BriefDefinition,
    now_utc: datetime,
    *,
    grace_minutes: int = 30,
) -> list[tuple[ScheduleSlot, str, datetime]]:
    """Return `[(slot, canonical_slot_key, local_dt)]` due at `now_utc` within `grace_minutes`.

    Using a bounded catch-up window (default 30 min) prevents missed runs when a preview,
    builder job, or container restart overlaps `:00`. The unique index on
    `runs(brief_id, slot_key)` ensures at-most-once execution per slot.
    """
    if not brief.enabled:
        return []
    tz = _safe_tz(brief.schedule.timezone)
    local_dt = now_utc.astimezone(tz)
    grace = timedelta(minutes=max(1, grace_minutes))
    candidate_dates = [local_dt.date()]
    if local_dt.hour == 0 and local_dt.minute < grace_minutes:
        candidate_dates.append(local_dt.date() - timedelta(days=1))

    out: list[tuple[ScheduleSlot, str, datetime]] = []
    seen_keys: set[str] = set()
    for day in candidate_dates:
        for slot in brief.schedule.slots:
            slot_dt = datetime(
                day.year, day.month, day.day, slot.hour, slot.minute, tzinfo=tz
            )
            delta = local_dt - slot_dt
            if not (timedelta(0) <= delta < grace):
                continue
            if not _day_pattern_allows(slot_dt, slot.label, brief.schedule.day_pattern):
                continue
            slot_key = f"{day.isoformat()}:{slot.key}"
            if slot_key in seen_keys:
                continue
            seen_keys.add(slot_key)
            out.append((slot, slot_key, slot_dt))
    return out


def subscriber_should_receive(
    sub: dict,
    *,
    slot_key_name: str,
    now_utc: datetime,
    is_quiet: bool,
) -> tuple[bool, str]:
    """Return `(should_send, reason_if_suppressed)` for one subscriber."""
    if not sub.get("email"):
        return False, "no_email"
    if is_quiet and sub.get("skip_quiet"):
        return False, "quiet_window"

    slot_mode = str(sub.get("slot_mode") or "all")
    if slot_mode != "all" and slot_mode != slot_key_name:
        return False, "slot_filtered"

    tz = _safe_tz(str(sub.get("timezone") or "UTC"))
    local_now = now_utc.astimezone(tz)
    local_today = local_now.date().isoformat()

    global_pause = str(sub.get("global_pause_until") or "")
    if global_pause and global_pause >= local_today:
        return False, "global_paused"

    sub_pause = str(sub.get("pause_until") or "")
    if sub_pause and sub_pause >= local_today:
        return False, "paused"

    if sub.get("weekdays_only") and local_now.weekday() >= 5:
        return False, "weekend_paused"

    return True, ""


def format_slot_in_timezone(
    slot: ScheduleSlot,
    source_tz: str,
    target_tz: str,
    *,
    ref_utc: datetime | None = None,
) -> str:
    """Format a brief's schedule slot in a subscriber's local timezone."""
    now = ref_utc or datetime.now(timezone.utc)
    src = _safe_tz(source_tz)
    dst = _safe_tz(target_tz)
    base = now.astimezone(src).replace(hour=slot.hour, minute=slot.minute, second=0, microsecond=0)
    converted = base.astimezone(dst)
    return converted.strftime("%H:%M %Z")
