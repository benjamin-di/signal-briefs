"""Atomic YAML-frontmatter Markdown archive writer (optional post-delivery exporter)."""

from __future__ import annotations

import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml


def write_markdown_archive(
    archive_root: Path,
    target_subdir: str,
    *,
    now: datetime,
    label: str,
    frontmatter: dict[str, Any],
    markdown_body: str,
) -> Path:
    """Atomically write `<archive_root>/<target_subdir>/<ISO>-<LABEL>.md`."""
    safe_sub = Path(target_subdir).name
    if not safe_sub or safe_sub in {".", ".."}:
        raise ValueError(f"invalid archive_target: {target_subdir!r}")
    out_dir = archive_root / safe_sub
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = now.strftime("%Y-%m-%dT%H%M")
    dest = out_dir / f"{ts}-{label}.md"
    fm_yaml = yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True).strip()
    content = f"---\n{fm_yaml}\n---\n\n{markdown_body.strip()}\n"
    fd, tmp_name = tempfile.mkstemp(dir=str(out_dir), prefix=".tmp-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, dest)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return dest
