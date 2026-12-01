"""Configuration loading from TOML + environment overrides."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .models import BriefDefinition, Visibility


@dataclass(frozen=True)
class OIDCSettings:
    issuer: str = ""
    client_id: str = ""
    client_secret: str | None = None
    required_group: str = ""
    cookie_name: str = "__Host-signal-briefs"


@dataclass(frozen=True)
class ServeSettings:
    public_url: str = "http://127.0.0.1:8080"
    allowed_hosts: tuple[str, ...] = ("localhost", "127.0.0.1")
    mcp_bearer_token: str = ""
    mcp_groups_header: str = "X-Fleet-Groups"
    mcp_person_header: str = "X-Fleet-Person"


@dataclass(frozen=True)
class XAISettings:
    base_url: str = "https://api.x.ai/v1"
    api_key: str = ""
    model: str = "grok-4.3"
    timeout_seconds: float = 45.0


@dataclass(frozen=True)
class NewsclipSettings:
    url: str = ""
    bearer_token: str = ""
    host_header: str = ""
    user_header: str = "X-Fleet-Subject"
    timeout_seconds: float = 45.0


@dataclass(frozen=True)
class PodcastSettings:
    url: str = ""
    bearer_token: str = ""
    public_url: str = ""
    timeout_seconds: float = 30.0


@dataclass(frozen=True)
class NewsletterSettings:
    graph_tenant_id: str = ""
    graph_client_id: str = ""
    graph_client_secret: str = ""
    mailbox: str = ""
    poll_interval_minutes: int = 15
    timeout_seconds: float = 30.0

    @property
    def enabled(self) -> bool:
        return bool(
            self.graph_tenant_id.strip()
            and self.graph_client_id.strip()
            and self.graph_client_secret.strip()
            and self.mailbox.strip()
        )


@dataclass(frozen=True)
class LLMSettings:
    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    model: str = "gpt-4.1"
    timeout_seconds: float = 180.0


@dataclass(frozen=True)
class MailSettings:
    sink: str = "noop"  # smtp | mcp_mail | noop
    from_address: str = "briefs@example.com"
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_use_tls: bool = True
    mcp_url: str = ""
    mcp_bearer_token: str = ""


@dataclass(frozen=True)
class PublisherSettings:
    name: str
    bearer_token: str = ""
    allowed_slugs: tuple[str, ...] = ()


@dataclass(frozen=True)
class QuotaSettings:
    max_personal_briefs: int = 5
    max_handles_per_brief: int = 20
    max_queries_per_brief: int = 5
    daily_source_call_budget: int = 60
    previews_per_hour: int = 6
    builder_drafts_per_hour: int = 12
    attachment_retention_days: int = 90
    preview_retention_days: int = 30


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    curated_config: Path | None = None
    archive_root: Path | None = None
    healthchecks_url: str = ""
    serve: ServeSettings = field(default_factory=ServeSettings)
    oidc: OIDCSettings = field(default_factory=OIDCSettings)
    xai: XAISettings = field(default_factory=XAISettings)
    newsclip: NewsclipSettings = field(default_factory=NewsclipSettings)
    podcast: PodcastSettings = field(default_factory=PodcastSettings)
    newsletter: NewsletterSettings = field(default_factory=NewsletterSettings)
    llm: LLMSettings = field(default_factory=LLMSettings)
    mail: MailSettings = field(default_factory=MailSettings)
    quotas: QuotaSettings = field(default_factory=QuotaSettings)
    publishers: tuple[PublisherSettings, ...] = ()

    @property
    def db_path(self) -> Path:
        return self.data_dir / "signal-briefs.db"

    @property
    def session_dir(self) -> Path:
        return self.data_dir / "browser-sessions"


def _read_secret_file(path_str: str) -> str:
    if not path_str:
        return ""
    p = Path(path_str)
    return p.read_text(encoding="utf-8").strip() if p.is_file() else ""


def load_settings(config_path: Path | None = None) -> Settings:
    raw: dict = {}
    env_cfg = os.environ.get("SIGNAL_BRIEFS_CONFIG", "").strip()
    resolved = config_path or (Path(env_cfg) if env_cfg else None)
    if resolved and resolved.is_file():
        raw = tomllib.loads(resolved.read_text(encoding="utf-8"))

    paths = raw.get("paths", {})
    data_dir = Path(
        os.environ.get("SIGNAL_BRIEFS_DATA_DIR", "").strip() or paths.get("data_dir", "/data")
    )
    curated_raw = os.environ.get("SIGNAL_BRIEFS_CURATED_CONFIG", "").strip() or paths.get(
        "curated_config", ""
    )
    archive_raw = os.environ.get("SIGNAL_BRIEFS_ARCHIVE_ROOT", "").strip() or paths.get(
        "archive_root", ""
    )

    serve_raw = raw.get("serve", {})
    serve = ServeSettings(
        public_url=os.environ.get("SIGNAL_BRIEFS_PUBLIC_URL", "").strip()
        or str(serve_raw.get("public_url", "http://127.0.0.1:8080")),
        allowed_hosts=tuple(serve_raw.get("allowed_hosts") or ("localhost", "127.0.0.1")),
        mcp_bearer_token=os.environ.get("SIGNAL_BRIEFS_MCP_BEARER_TOKEN", "").strip(),
        mcp_groups_header=os.environ.get("SIGNAL_BRIEFS_MCP_GROUPS_HEADER", "").strip()
        or str(serve_raw.get("mcp_groups_header", "X-Fleet-Groups")),
        mcp_person_header=os.environ.get("SIGNAL_BRIEFS_MCP_PERSON_HEADER", "").strip()
        or str(serve_raw.get("mcp_person_header", "X-Fleet-Person")),
    )

    oidc_raw = raw.get("oidc", {})
    oidc = OIDCSettings(
        issuer=os.environ.get("SIGNAL_BRIEFS_OIDC_ISSUER", "").strip()
        or str(oidc_raw.get("issuer", "")),
        client_id=os.environ.get("SIGNAL_BRIEFS_OIDC_CLIENT_ID", "").strip()
        or str(oidc_raw.get("client_id", "")),
        client_secret=os.environ.get("SIGNAL_BRIEFS_OIDC_CLIENT_SECRET", "").strip()
        or oidc_raw.get("client_secret")
        or None,
        required_group=os.environ.get("SIGNAL_BRIEFS_OIDC_REQUIRED_GROUP", "").strip()
        or str(oidc_raw.get("required_group", "")),
        cookie_name=str(oidc_raw.get("cookie_name", "__Host-signal-briefs")),
    )

    xai_raw = raw.get("xai", {})
    xai = XAISettings(
        base_url=os.environ.get("XAI_BASE_URL", "").strip()
        or str(xai_raw.get("base_url", "https://api.x.ai/v1")),
        api_key=os.environ.get("XAI_API_KEY", "").strip()
        or _read_secret_file(os.environ.get("XAI_API_KEY_FILE", "").strip()),
        model=os.environ.get("XAI_MODEL", "").strip() or str(xai_raw.get("model", "grok-4.3")),
        timeout_seconds=float(xai_raw.get("timeout_seconds", 45.0)),
    )

    nc_raw = raw.get("newsclip", {})
    newsclip = NewsclipSettings(
        url=os.environ.get("SIGNAL_BRIEFS_NEWSCLIP_URL", "").strip() or str(nc_raw.get("url", "")),
        bearer_token=os.environ.get("SIGNAL_BRIEFS_NEWSCLIP_BEARER", "").strip()
        or _read_secret_file(os.environ.get("SIGNAL_BRIEFS_NEWSCLIP_TOKEN_FILE", "").strip()),
        host_header=os.environ.get("SIGNAL_BRIEFS_NEWSCLIP_HOST_HEADER", "").strip()
        or str(nc_raw.get("host_header", "")),
        user_header=os.environ.get("SIGNAL_BRIEFS_NEWSCLIP_USER_HEADER", "").strip()
        or str(nc_raw.get("user_header", "X-Fleet-Subject")),
        timeout_seconds=float(nc_raw.get("timeout_seconds", 45.0)),
    )

    pod_raw = raw.get("podcast", {})
    podcast = PodcastSettings(
        url=os.environ.get("SIGNAL_BRIEFS_PODCAST_URL", "").strip() or str(pod_raw.get("url", "")),
        bearer_token=os.environ.get("SIGNAL_BRIEFS_PODCAST_BEARER", "").strip()
        or _read_secret_file(os.environ.get("SIGNAL_BRIEFS_PODCAST_TOKEN_FILE", "").strip()),
        public_url=os.environ.get("SIGNAL_BRIEFS_PODCAST_PUBLIC_URL", "").strip()
        or str(pod_raw.get("public_url", "")),
        timeout_seconds=float(pod_raw.get("timeout_seconds", 30.0)),
    )

    nl_raw = raw.get("newsletter", {})
    newsletter = NewsletterSettings(
        graph_tenant_id=os.environ.get("SIGNAL_BRIEFS_NEWSLETTER_GRAPH_TENANT_ID", "").strip()
        or str(nl_raw.get("graph_tenant_id", "")),
        graph_client_id=os.environ.get("SIGNAL_BRIEFS_NEWSLETTER_GRAPH_CLIENT_ID", "").strip()
        or str(nl_raw.get("graph_client_id", "")),
        graph_client_secret=os.environ.get(
            "SIGNAL_BRIEFS_NEWSLETTER_GRAPH_CLIENT_SECRET", ""
        ).strip()
        or _read_secret_file(
            os.environ.get("SIGNAL_BRIEFS_NEWSLETTER_GRAPH_CLIENT_SECRET_FILE", "").strip()
        ),
        mailbox=os.environ.get("SIGNAL_BRIEFS_NEWSLETTER_MAILBOX", "").strip()
        or str(nl_raw.get("mailbox", "")),
        poll_interval_minutes=max(
            1,
            int(
                os.environ.get("SIGNAL_BRIEFS_NEWSLETTER_POLL_INTERVAL_MINUTES", "").strip()
                or nl_raw.get("poll_interval_minutes", 15)
            ),
        ),
        timeout_seconds=float(nl_raw.get("timeout_seconds", 30.0)),
    )

    llm_raw = raw.get("llm", {})
    llm = LLMSettings(
        base_url=os.environ.get("SIGNAL_BRIEFS_LLM_BASE_URL", "").strip()
        or str(llm_raw.get("base_url", "https://api.openai.com/v1")),
        api_key=os.environ.get("SIGNAL_BRIEFS_LLM_API_KEY", "").strip()
        or _read_secret_file(os.environ.get("SIGNAL_BRIEFS_LLM_KEY_FILE", "").strip()),
        model=os.environ.get("SIGNAL_BRIEFS_LLM_MODEL", "").strip()
        or str(llm_raw.get("model", "gpt-4.1")),
        timeout_seconds=float(llm_raw.get("timeout_seconds", 180.0)),
    )

    mail_raw = raw.get("mail", {})
    mail = MailSettings(
        sink=os.environ.get("SIGNAL_BRIEFS_MAIL_SINK", "").strip()
        or str(mail_raw.get("sink", "noop")),
        from_address=str(mail_raw.get("from_address", "briefs@example.com")),
        smtp_host=os.environ.get("SMTP_HOST", "").strip() or str(mail_raw.get("smtp_host", "")),
        smtp_port=int(os.environ.get("SMTP_PORT", "") or mail_raw.get("smtp_port", 587)),
        smtp_username=os.environ.get("SMTP_USERNAME", "").strip()
        or str(mail_raw.get("smtp_username", "")),
        smtp_password=os.environ.get("SMTP_PASSWORD", "").strip(),
        smtp_use_tls=bool(mail_raw.get("smtp_use_tls", True)),
        mcp_url=os.environ.get("SIGNAL_BRIEFS_MAIL_MCP_URL", "").strip()
        or str(mail_raw.get("mcp_url", "")),
        mcp_bearer_token=os.environ.get("SIGNAL_BRIEFS_MAIL_MCP_BEARER", "").strip(),
    )

    q_raw = raw.get("quotas", {})
    quotas = QuotaSettings(
        max_personal_briefs=int(q_raw.get("max_personal_briefs", 5)),
        max_handles_per_brief=int(q_raw.get("max_handles_per_brief", 20)),
        max_queries_per_brief=int(q_raw.get("max_queries_per_brief", 5)),
        daily_source_call_budget=int(q_raw.get("daily_source_call_budget", 60)),
        previews_per_hour=int(q_raw.get("previews_per_hour", 6)),
        builder_drafts_per_hour=int(q_raw.get("builder_drafts_per_hour", 12)),
        attachment_retention_days=max(
            1,
            int(
                os.environ.get("SIGNAL_BRIEFS_ATTACHMENT_RETENTION_DAYS", "").strip()
                or q_raw.get("attachment_retention_days", 90)
            ),
        ),
        preview_retention_days=max(
            1,
            int(
                os.environ.get("SIGNAL_BRIEFS_PREVIEW_RETENTION_DAYS", "").strip()
                or q_raw.get("preview_retention_days", 30)
            ),
        ),
    )

    pubs_raw = raw.get("publishers", {})
    publishers: list[PublisherSettings] = []
    if isinstance(pubs_raw, dict):
        for pub_name, pub_cfg in pubs_raw.items():
            if not isinstance(pub_cfg, dict):
                continue
            token_env = str(pub_cfg.get("token_env") or "").strip()
            token = os.environ.get(token_env, "").strip() if token_env else ""
            raw_slugs = pub_cfg.get("allowed_slugs", [])
            if not isinstance(raw_slugs, list):
                raise ValueError(f"publishers.{pub_name}.allowed_slugs must be a list")
            slugs = tuple(str(s).strip().lower() for s in raw_slugs if str(s).strip())
            if slugs:
                publishers.append(
                    PublisherSettings(
                        name=str(pub_name).strip(),
                        bearer_token=token,
                        allowed_slugs=slugs,
                    )
                )

    return Settings(
        data_dir=data_dir,
        curated_config=Path(curated_raw) if curated_raw else None,
        archive_root=Path(archive_raw) if archive_raw else None,
        healthchecks_url=os.environ.get("SIGNAL_BRIEFS_HEALTHCHECKS_URL", "").strip(),
        serve=serve,
        oidc=oidc,
        xai=xai,
        newsclip=newsclip,
        podcast=podcast,
        newsletter=newsletter,
        llm=llm,
        mail=mail,
        quotas=quotas,
        publishers=tuple(publishers),
    )


def load_curated_briefs(path: Path) -> list[BriefDefinition]:
    """Load operator-curated brief definitions from a TOML file."""
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    briefs: list[BriefDefinition] = []
    for entry in data.get("briefs", []):
        entry_copy = dict(entry)
        entry_copy["visibility"] = Visibility.CURATED
        entry_copy["owner_sub"] = None
        briefs.append(BriefDefinition.model_validate(entry_copy))
    return briefs
