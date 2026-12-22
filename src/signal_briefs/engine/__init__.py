"""Pure synthesis prompt compilation, citation verification, rendering, and legacy migration."""

from .episodes import rank_episodes
from .migrate import extract_legacy_seen_keys
from .prompts import (
    BRIEF_SCHEMA_BY_ARCHETYPE,
    build_builder_prompts,
    build_synthesis_prompts,
)
from .render import (
    render_archive_markdown,
    render_email_html,
    render_external_shell,
    render_subject,
)
from .verify import verify_citations

__all__ = [
    "BRIEF_SCHEMA_BY_ARCHETYPE",
    "build_builder_prompts",
    "build_synthesis_prompts",
    "extract_legacy_seen_keys",
    "rank_episodes",
    "render_archive_markdown",
    "render_email_html",
    "render_external_shell",
    "render_subject",
    "verify_citations",
]
