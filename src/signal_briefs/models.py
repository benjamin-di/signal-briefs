"""Shared Pydantic contracts for briefs, pluggable sources, synthesis outputs, and runs."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator

_STATUS_RE = re.compile(
    r"https?://(?:x|twitter)\.com/(?:[^/\s\"<]+/status/|i/status/)(\d+)",
    re.IGNORECASE,
)
_HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,30}$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$")
_GROUP_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,64}$")


def extract_x_status_id(url: str) -> str | None:
    if not url:
        return None
    m = _STATUS_RE.search(url)
    return m.group(1) if m else None


def canonical_item_key(url: str, *, source_kind: str = "") -> str:
    """Return a source-agnostic deduplication key for a cited URL."""
    status_id = extract_x_status_id(url)
    if status_id:
        return f"x:{status_id}"
    normalized = url.strip().rstrip("/")
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]
    prefix = source_kind or "url"
    return f"{prefix}:{digest}"


def is_safe_http_url(url: str) -> bool:
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False
    return parsed.scheme == "https" and bool(parsed.netloc)


# ---------- Brief configuration contracts ---------------------------------


class Archetype(str, Enum):
    PEOPLE_THEMES = "people_themes"
    GAUGE = "gauge"
    TOPIC = "topic"


class Visibility(str, Enum):
    CURATED = "curated"
    PERSONAL = "personal"


class DayPattern(str, Enum):
    DAILY = "daily"
    WEEKDAYS = "weekdays"
    MARKET_WEEK = "market_week"  # skips Sat AM/PM + Sun AM; resumes Sun PM


class SlotMode(str, Enum):
    ALL = "all"
    SLOT_A = "slot_a"
    SLOT_B = "slot_b"


class TopicQuerySpec(BaseModel):
    key: str = Field(..., min_length=1, max_length=32)
    query: str = Field(..., min_length=5, max_length=1200)
    is_counter_evidence: bool = False

    @field_validator("key")
    @classmethod
    def _clean_key(cls, v: str) -> str:
        slug = re.sub(r"[^a-z0-9_-]+", "_", v.strip().lower()).strip("_")
        if not slug:
            raise ValueError("query key must contain alphanumeric characters")
        return slug


class SourceSpec(BaseModel):
    """Pluggable source specification for a brief."""

    kind: Literal[
        "x_handles", "x_topics", "xai_web", "newsclip", "podcast", "newsletter", "external"
    ] = "x_handles"
    handles: list[str] = Field(default_factory=list)
    query_template: str = "latest substantive posts from @{handle}"
    queries: list[TopicQuerySpec] = Field(default_factory=list)
    excluded_handles: list[str] = Field(default_factory=lambda: ["grok"])
    providers: list[str] = Field(default_factory=list)
    shows: list[str] = Field(default_factory=list)
    publications: list[str] = Field(default_factory=list)
    enable_image_understanding: bool = True
    per_person: bool = True

    @field_validator("handles", "excluded_handles")
    @classmethod
    def _normalize_handles(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for raw in v:
            h = raw.strip().lstrip("@")
            if not h:
                continue
            if not _HANDLE_RE.fullmatch(h):
                raise ValueError(f"invalid handle: {raw!r}")
            low = h.lower()
            if low not in seen:
                seen.add(low)
                out.append(h)
        return out

    @field_validator("providers")
    @classmethod
    def _normalize_providers(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for raw in v:
            p = re.sub(r"[^a-z0-9_-]+", "", raw.strip().lower())
            if p and p not in out:
                out.append(p)
        return out

    @model_validator(mode="after")
    def _validate_kind_payload(self) -> "SourceSpec":
        if self.kind == "x_handles" and not self.handles:
            raise ValueError("x_handles source requires at least one handle")
        if self.kind in {"x_topics", "xai_web", "newsclip"} and not self.queries:
            raise ValueError(f"{self.kind} source requires at least one query")
        return self

    def estimated_calls(self) -> int:
        if self.kind == "external":
            return 0
        if self.kind == "x_handles":
            return len(self.handles)
        if self.kind in {"podcast", "newsletter"}:
            return max(1, len(self.queries))
        return len(self.queries)


class EditorialConfig(BaseModel):
    focus: str = Field(
        default="Summarize the most substantive new developments with concrete specifics.",
        max_length=1000,
    )
    signal_bar: str = Field(
        default="Specific numbers, primary-source quotes, or contrarian evidence.",
        max_length=600,
    )
    noise_filter: str = Field(
        default="Drop chatter, generic praise, engagement bait, and duplicate rehashes.",
        max_length=600,
    )
    jargon_audience: str = Field(
        default="Informed generalist; decode niche acronyms and technical terms.",
        max_length=400,
    )
    gauge_labels: tuple[str, str, str] = ("tight", "balanced", "loose")
    gauge_direction_labels: tuple[str, str, str] = ("tightening", "stable", "easing")
    gauge_rules: str = Field(
        default="Anchor the gauge strictly to cited evidence; require at least two independent counter-signals before shifting direction.",
        max_length=800,
    )


class MailAttachment(BaseModel):
    """Base64-encoded file attachment for outbound brief emails."""

    filename: str = Field(..., min_length=1, max_length=255)
    content_type: str = Field(default="application/octet-stream", min_length=1, max_length=120)
    content_base64: str = Field(..., min_length=1)


class ScheduleSlot(BaseModel):
    key: str = Field(..., min_length=1, max_length=24)
    hour: int = Field(..., ge=0, le=23)
    minute: int = Field(default=0, ge=0, le=59)
    label: str = Field(default="PM", min_length=1, max_length=12)


class ScheduleConfig(BaseModel):
    timezone: str = "UTC"
    mode: Literal["slots", "immediate"] = "slots"
    poll_interval_minutes: int = Field(default=5, ge=1, le=60)
    attach_transcript: bool = True
    slots: list[ScheduleSlot] = Field(
        default_factory=lambda: [ScheduleSlot(key="slot_b", hour=19, minute=0, label="PM")]
    )
    day_pattern: DayPattern = DayPattern.DAILY
    schedule_label: str = Field(default="", max_length=120)
    cadence_labels: dict[Literal["all", "slot_a", "slot_b"], str] = Field(default_factory=dict)
    show_weekdays_only: bool = True
    show_skip_quiet: bool = True

    @field_validator("slots")
    @classmethod
    def _validate_slots(cls, v: list[ScheduleSlot]) -> list[ScheduleSlot]:
        if not (1 <= len(v) <= 4):
            raise ValueError("schedule must define between 1 and 4 slots")
        return v

    @field_validator("schedule_label", mode="before")
    @classmethod
    def _strip_schedule_label(cls, v: object) -> object:
        if isinstance(v, str):
            return v.strip()
        return v

    @field_validator("cadence_labels", mode="before")
    @classmethod
    def _validate_cadence_labels(cls, v: object) -> object:
        if v is None:
            return {}
        if not isinstance(v, dict):
            return v
        cleaned: dict[str, str] = {}
        for raw_k, raw_v in v.items():
            if not isinstance(raw_k, str) or not isinstance(raw_v, str):
                raise ValueError("cadence_labels keys and values must be strings")
            k = raw_k.strip()
            lbl = raw_v.strip()
            if not lbl:
                raise ValueError(f"cadence_labels[{k!r}] must not be empty")
            if len(lbl) > 100:
                raise ValueError(f"cadence_labels[{k!r}] must be at most 100 characters")
            cleaned[k] = lbl
        return cleaned


class BriefDefinition(BaseModel):
    id: str = ""
    slug: str
    title: str = Field(..., min_length=2, max_length=100)
    description: str = Field(default="", max_length=400)
    owner_sub: str | None = None
    visibility: Visibility = Visibility.PERSONAL
    archetype: Archetype = Archetype.PEOPLE_THEMES
    sources: list[SourceSpec] = Field(..., min_length=1, max_length=5)
    editorial: EditorialConfig = Field(default_factory=EditorialConfig)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    lookback_days: int = Field(default=2, ge=1, le=14)
    archive_target: str | None = None
    required_group: str = ""
    enabled: bool = True

    @field_validator("sources", mode="before")
    @classmethod
    def _coerce_sources_list(cls, v: object) -> object:
        if isinstance(v, (SourceSpec, dict)):
            return [v]
        return v

    @field_validator("slug")
    @classmethod
    def _validate_slug(cls, v: str) -> str:
        s = v.strip().lower()
        if not _SLUG_RE.fullmatch(s):
            raise ValueError(f"invalid brief slug: {v!r}")
        return s

    @field_validator("required_group")
    @classmethod
    def _validate_required_group(cls, v: str) -> str:
        g = v.strip()
        if g and not _GROUP_RE.fullmatch(g):
            raise ValueError(f"invalid required_group: {v!r}")
        return g

    @model_validator(mode="after")
    def _enforce_newsclip_personal_only(self) -> "BriefDefinition":
        if self.required_group and self.visibility != Visibility.CURATED:
            raise ValueError("required_group is only allowed on curated briefs")
        if self.visibility == Visibility.CURATED and any(
            s.kind == "newsclip" for s in self.sources
        ):
            raise ValueError("newsclip briefs must be personal (owner-scoped paywall sessions)")
        if any(s.kind == "external" for s in self.sources):
            if self.visibility != Visibility.CURATED or len(self.sources) != 1:
                raise ValueError("external briefs must be curated single-source briefs")
        if self.schedule.mode == "immediate" and (
            len(self.sources) != 1 or self.sources[0].kind not in {"podcast", "external"}
        ):
            raise ValueError("immediate delivery mode requires a single podcast or external source")
        return self

    def is_external(self) -> bool:
        return len(self.sources) == 1 and self.sources[0].kind == "external"

    @property
    def primary_source(self) -> SourceSpec:
        return self.sources[0]

    def source_kinds(self) -> list[str]:
        seen: list[str] = []
        for s in self.sources:
            if s.kind not in seen:
                seen.append(s.kind)
        return seen

    def estimated_calls(self) -> int:
        return sum(s.estimated_calls() for s in self.sources)

    def total_handles(self) -> int:
        return sum(len(s.handles) for s in self.sources if s.kind == "x_handles")

    def total_queries(self) -> int:
        return sum(
            len(s.queries) for s in self.sources if s.kind in {"x_topics", "xai_web", "newsclip"}
        )


# ---------- Source adapter output contracts -------------------------------


class DateWindow(BaseModel):
    from_date: str  # YYYY-MM-DD
    to_date: str  # YYYY-MM-DD


class SourceItem(BaseModel):
    """One normalized, source-agnostic citation returned by a SourceAdapter."""

    url: str
    item_key: str = ""
    author: str | None = None
    title: str | None = None
    index: int | None = None
    source_kind: str = ""
    content: str = ""

    @model_validator(mode="after")
    def _derive_item_key(self) -> "SourceItem":
        if not self.item_key and self.url:
            self.item_key = canonical_item_key(self.url, source_kind=self.source_kind)
        return self


class SourceResult(BaseModel):
    """One per-handle or per-query fetch result from a SourceAdapter."""

    key: str
    summary: str = ""
    items: list[SourceItem] = Field(default_factory=list)
    error: str | None = None
    follow_fingerprint: str = ""

    @property
    def item_keys(self) -> list[str]:
        return [item.item_key for item in self.items if item.item_key]


class FilteredSources(BaseModel):
    results: list[SourceResult]
    new_item_keys: list[str]
    n_new: int
    n_dropped: int
    failed_keys: list[str]
    quiet_keys: list[str]
    allowed_urls: set[str] = Field(default_factory=set)


# ---------- Synthesis output contracts (3 archetypes) ---------------------


class Tone(str, Enum):
    BULL = "bullish"
    BEAR = "bearish"
    NEUTRAL = "neutral"
    SPEC = "speculative"


TONE_MARK = {
    Tone.BULL: "↑",
    Tone.BEAR: "↓",
    Tone.NEUTRAL: "•",
    Tone.SPEC: "?",
}


class BriefCitation(BaseModel):
    author: str = "unknown"
    url: str
    item_key: str = ""
    tone: Tone = Tone.NEUTRAL
    unverified: bool = False
    label: str = ""

    @model_validator(mode="after")
    def _derive_key(self) -> "BriefCitation":
        if not self.item_key and self.url:
            self.item_key = canonical_item_key(self.url)
        return self


class TopSignal(BaseModel):
    headline: str
    rationale: str
    citation: BriefCitation


class Theme(BaseModel):
    label: str
    summary: str
    contributors: list[BriefCitation] = Field(default_factory=list)
    bull_case: str | None = None
    bear_case: str | None = None
    implication: str | None = None


class EpisodeGuide(BaseModel):
    show: str
    episode: str
    speakers: str = ""
    verdict: Literal["listen", "skim", "skip"] = "skim"
    verdict_reason: str = ""
    takeaways: list[str] = Field(default_factory=list)
    citation: BriefCitation
    # Set from the source by engine.episodes, never by the model.
    score: int | None = None
    passage: str = ""
    passage_url: str = ""
    passage_note: str = ""

    @field_validator("takeaways", mode="before")
    @classmethod
    def _clamp_takeaways(cls, v: object) -> object:
        if isinstance(v, list):
            return v[:5]
        return v


class AlsoNew(BaseModel):
    """A new episode the synthesis left out of the guide."""

    label: str
    url: str
    score: int | None = None


class EvidenceBullet(BaseModel):
    bullet: str
    citation: BriefCitation


class AuthorEntry(BaseModel):
    author: str
    status: Literal["new_posts", "quiet", "not_found"]
    posts: list[EvidenceBullet] = Field(default_factory=list)

    @model_validator(mode="after")
    def _clear_posts_unless_new(self) -> "AuthorEntry":
        if self.status != "new_posts":
            self.posts = []
        return self


class JargonEntry(BaseModel):
    term: str
    definition: str


_PEOPLE_CAPS = {"top_signal": 3, "themes": 5, "jargon": 8, "subject_themes": 3}


class PeopleBrief(BaseModel):
    top_signal: list[TopSignal] = Field(default_factory=list)
    themes: list[Theme] = Field(default_factory=list)
    per_author: list[AuthorEntry] = Field(default_factory=list)
    jargon: list[JargonEntry] = Field(default_factory=list)
    tickers: list[str] = Field(default_factory=list)
    subject_themes: list[str] = Field(default_factory=list)
    failed_sources: list[str] = Field(default_factory=list)
    n_new: int = 0

    @field_validator("top_signal", "themes", "jargon", "subject_themes", mode="before")
    @classmethod
    def _clamp(cls, v: object, info: ValidationInfo) -> object:
        if isinstance(v, list):
            return v[: _PEOPLE_CAPS[info.field_name or ""]]
        return v


class GaugeState(str, Enum):
    HIGH = "tight"
    MID = "balanced"
    LOW = "loose"


class GaugeDirection(str, Enum):
    UP = "tightening"
    FLAT = "stable"
    DOWN = "easing"


DIRECTION_MARK = {
    GaugeDirection.UP: "↑",
    GaugeDirection.FLAT: "→",
    GaugeDirection.DOWN: "↓",
}


class GaugeReading(BaseModel):
    state: str
    direction: str
    one_line: str


_GAUGE_CAPS = {
    "top_signal": 3,
    "metric_bullets": 6,
    "evidence_for": 6,
    "evidence_against": 6,
    "jargon": 8,
    "subject_themes": 3,
}


class GaugeBrief(BaseModel):
    gauge: GaugeReading
    top_signal: list[TopSignal] = Field(default_factory=list)
    metric_bullets: list[EvidenceBullet] = Field(default_factory=list)
    evidence_for: list[EvidenceBullet] = Field(default_factory=list)
    evidence_against: list[EvidenceBullet] = Field(default_factory=list)
    jargon: list[JargonEntry] = Field(default_factory=list)
    tickers: list[str] = Field(default_factory=list)
    subject_themes: list[str] = Field(default_factory=list)
    failed_sources: list[str] = Field(default_factory=list)
    n_new: int = 0

    @field_validator(
        "top_signal",
        "metric_bullets",
        "evidence_for",
        "evidence_against",
        "jargon",
        "subject_themes",
        mode="before",
    )
    @classmethod
    def _clamp(cls, v: object, info: ValidationInfo) -> object:
        if isinstance(v, list):
            return v[: _GAUGE_CAPS[info.field_name or ""]]
        return v


_TOPIC_CAPS = {
    "top_signal": 5,
    "developments": 8,
    "episode_guides": 10,
    "notable_takes": 10,
    "jargon": 10,
    "subject_themes": 3,
}


class TopicBrief(BaseModel):
    executive_summary: str = ""
    top_signal: list[TopSignal] = Field(default_factory=list)
    developments: list[Theme] = Field(default_factory=list)
    episode_guides: list[EpisodeGuide] = Field(default_factory=list)
    also_new: list[AlsoNew] = Field(default_factory=list)
    notable_takes: list[EvidenceBullet] = Field(default_factory=list)
    jargon: list[JargonEntry] = Field(default_factory=list)
    tickers: list[str] = Field(default_factory=list)
    subject_themes: list[str] = Field(default_factory=list)
    failed_sources: list[str] = Field(default_factory=list)
    n_new: int = 0

    @field_validator(
        "top_signal",
        "developments",
        "episode_guides",
        "notable_takes",
        "jargon",
        "subject_themes",
        mode="before",
    )
    @classmethod
    def _clamp(cls, v: object, info: ValidationInfo) -> object:
        if isinstance(v, list):
            return v[: _TOPIC_CAPS[info.field_name or ""]]
        return v


AnyBrief = PeopleBrief | GaugeBrief | TopicBrief


class BuilderDraft(BaseModel):
    """Structured draft produced by the AI Brief Builder."""

    title: str = Field(..., min_length=2, max_length=100)
    description: str = Field(default="", max_length=300)
    archetype: Archetype
    sources: list[SourceSpec] = Field(..., min_length=1, max_length=5)
    editorial: EditorialConfig
    suggested_day_pattern: DayPattern = DayPattern.DAILY
    suggested_lookback_days: int = Field(default=2, ge=1, le=14)

    @field_validator("sources", mode="before")
    @classmethod
    def _coerce_sources_list(cls, v: object) -> object:
        if isinstance(v, (SourceSpec, dict)):
            return [v]
        return v


# ---------- Static per-source field table (shared by Web UI & MCP) --------

NEWSCLIP_PROVIDER_GROUPS: dict[str, tuple[tuple[str, str], ...]] = {
    "paywalled": (
        ("ft", "FT"),
        ("wsj", "WSJ"),
        ("bloomberg", "Bloomberg"),
        ("economist", "Economist"),
        ("nyt", "NYT"),
    ),
    "open": (
        ("reuters", "Reuters"),
        ("cnbc", "CNBC"),
        ("ap", "AP"),
        ("guardian", "Guardian"),
        ("axios", "Axios"),
    ),
}

NEWSCLIP_PROVIDER_KEYS: tuple[str, ...] = tuple(
    key for group in NEWSCLIP_PROVIDER_GROUPS.values() for key, _label in group
)

SOURCE_KIND_META: dict[str, dict[str, Any]] = {
    "newsclip": {
        "label": "Newsclip (financial & wire press)",
        "short_label": "Newsclip",
        "description": "FT, WSJ, Reuters & 7 more",
        "query_hint": "Short 2–5 word keyword queries work best for publisher search.",
        "default_lookback_days": 2,
        "fields": ("queries", "providers"),
        "delivery_modes": ("slots",),
        "personal_allowed": True,
        "supports_live_preview": True,
    },
    "xai_web": {
        "label": "Web Search Queries",
        "short_label": "Web Search",
        "description": "Open web research",
        "query_hint": "Natural-language research questions or topics.",
        "default_lookback_days": 2,
        "fields": ("queries",),
        "delivery_modes": ("slots",),
        "personal_allowed": True,
        "supports_live_preview": True,
    },
    "podcast": {
        "label": "Podcast Digest (recent episode summaries)",
        "short_label": "Podcasts",
        "description": "Transcribed episodes",
        "query_hint": "Optional 1–2 word keyword filter (all words must match; leave blank for all episodes).",
        "default_lookback_days": 7,
        "fields": ("shows", "queries", "delivery_mode", "attach_transcript"),
        "delivery_modes": ("slots", "immediate"),
        "personal_allowed": True,
        "supports_live_preview": True,
    },
    "newsletter": {
        "label": "Newsletters (shared archive)",
        "short_label": "Newsletters",
        "description": "Substack & research emails",
        "query_hint": "Optional keyword filter (FTS5 match; leave blank for all recent issues).",
        "default_lookback_days": 7,
        "fields": ("publications", "queries"),
        "delivery_modes": ("slots",),
        "personal_allowed": True,
        "supports_live_preview": True,
    },
    "x_topics": {
        "label": "X Topic Queries (open firehose)",
        "short_label": "X Topics",
        "description": "Open X firehose",
        "query_hint": "Natural-language X search prompts (firsthand specifics work best).",
        "default_lookback_days": 2,
        "fields": ("queries", "excluded_handles"),
        "delivery_modes": ("slots",),
        "personal_allowed": True,
        "supports_live_preview": True,
    },
    "x_handles": {
        "label": "X Handles (one search per handle)",
        "short_label": "X Accounts",
        "description": "Follow @handles",
        "query_hint": "One @handle per line (each handle counts as 1 call/run).",
        "default_lookback_days": 2,
        "fields": ("handles", "query_template"),
        "delivery_modes": ("slots",),
        "personal_allowed": True,
        "supports_live_preview": True,
    },
    "external": {
        "label": "External Publisher (curated passthrough)",
        "short_label": "External",
        "description": "Curated passthrough",
        "query_hint": "",
        "default_lookback_days": 2,
        "fields": (),
        "delivery_modes": ("slots", "immediate"),
        "personal_allowed": False,
        "supports_live_preview": False,
    },
}


# ---------- Canonical per-subscriber delivery gating ----------------------


def _safe_zoneinfo(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError):
        return ZoneInfo("UTC")


def is_pause_active(
    pause_until: Any,
    tz_name: str = "UTC",
    *,
    now_utc: datetime | None = None,
) -> bool:
    """Return True if a `YYYY-MM-DD` pause date is today or in the future in `tz_name`."""
    from datetime import date as _date

    text = str(pause_until or "").strip()
    if not text or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return False
    try:
        pause_date = _date.fromisoformat(text)
    except ValueError:
        return False
    tz = _safe_zoneinfo(str(tz_name or "UTC"))
    local_date = (now_utc or datetime.now(timezone.utc)).astimezone(tz).date()
    return pause_date >= local_date


def subscriber_should_receive(
    sub: dict[str, Any],
    *,
    slot_key_name: str,
    now_utc: datetime,
    is_quiet: bool,
) -> tuple[bool, str]:
    """Return `(should_send, reason_if_suppressed)` for one subscriber.

    Single canonical gating function shared by native fan-out, external
    `/subscribers` eligibility queries, and authoritative `/publish` checks.
    """
    if "enabled" in sub and not sub.get("enabled"):
        return False, "unsubscribed"
    if not str(sub.get("email") or "").strip():
        return False, "no_email"
    if is_quiet and sub.get("skip_quiet"):
        return False, "quiet_window"

    slot_mode = str(sub.get("slot_mode") or "all")
    if slot_key_name != "all" and slot_mode != "all" and slot_mode != slot_key_name:
        return False, "slot_filtered"

    tz_name = str(sub.get("timezone") or "UTC")
    tz = _safe_zoneinfo(tz_name)
    local_now = now_utc.astimezone(tz)

    if is_pause_active(sub.get("global_pause_until"), tz_name, now_utc=now_utc):
        return False, "global_paused"

    if is_pause_active(sub.get("pause_until"), tz_name, now_utc=now_utc):
        return False, "paused"

    if sub.get("weekdays_only") and local_now.weekday() >= 5:
        return False, "weekend_paused"

    return True, ""


_REV_RE = re.compile(r"^(?:[0-9a-fA-F]{7,64}|unknown)$")


class ProducerIdentity(BaseModel):
    """Immutable build identity of the service that composed a brief run."""

    service: str = Field(..., min_length=1, max_length=80)
    version: str = Field(..., min_length=1, max_length=40)
    source_revision: str = Field(default="unknown", min_length=1, max_length=64)

    @field_validator("service", "version")
    @classmethod
    def _clean_text(cls, v: str) -> str:
        s = " ".join(v.strip().split())
        if not s:
            raise ValueError("must be non-empty")
        return s

    @field_validator("source_revision")
    @classmethod
    def _validate_rev(cls, v: str) -> str:
        s = v.strip()
        if not s:
            return "unknown"
        if not _REV_RE.fullmatch(s):
            raise ValueError(f"invalid source_revision: {v!r}")
        return s.lower()

    @property
    def short_revision(self) -> str:
        return self.source_revision[:8] if self.source_revision != "unknown" else "unknown"


class FooterLink(BaseModel):
    """Optional domain action link rendered in the email footer and History chrome."""

    label: str = Field(..., min_length=1, max_length=40)
    url: str = Field(..., min_length=8, max_length=500)

    @field_validator("label")
    @classmethod
    def _clean_label(cls, v: str) -> str:
        s = " ".join(v.strip().split())
        if not s:
            raise ValueError("link label must be non-empty")
        return s

    @field_validator("url")
    @classmethod
    def _validate_url(cls, v: str) -> str:
        raw = v.strip()
        if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in raw):
            raise ValueError("link url must not contain whitespace or control characters")
        parsed = urlparse(raw)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("link url must be an http(s) URL")
        return raw


class RunFooter(BaseModel):
    """Structured footer & diagnostics metadata attached to a brief run."""

    scope_summary: str = Field(default="", max_length=200)
    coverage_note: str = Field(default="", max_length=600)
    model: str = Field(default="", max_length=80)
    generated_at: str = Field(default="", max_length=64)
    components: list[ProducerIdentity] = Field(default_factory=list, max_length=3)
    extra_links: list[FooterLink] = Field(default_factory=list, max_length=3)
    diagnostics: dict[str, Any] = Field(default_factory=dict)

    @field_validator("scope_summary", "coverage_note", "model", "generated_at")
    @classmethod
    def _clean_opt(cls, v: str) -> str:
        return " ".join(v.strip().split())


class ExternalEmailHeader(BaseModel):
    """Optional structured header for Fragment-in-Shell external brief publishes."""

    kicker: str = Field(default="", max_length=160)
    summary_line: str = Field(default="", max_length=240)
    preheader: str = Field(default="", max_length=240)
    pills: list[str] = Field(default_factory=list, max_length=24)

    @field_validator("kicker", "summary_line", "preheader")
    @classmethod
    def _clean_header_text(cls, v: str) -> str:
        return " ".join(v.strip().split())

    @field_validator("pills")
    @classmethod
    def _clean_pills(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for raw in v:
            cleaned = " ".join(str(raw).strip().split())
            if cleaned:
                out.append(cleaned[:40])
        return out
