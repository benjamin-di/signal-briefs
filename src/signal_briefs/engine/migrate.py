"""Import seen X status_ids from legacy YAML-frontmatter Markdown archives."""

from __future__ import annotations

from pathlib import Path

import yaml


def extract_legacy_seen_keys(archive_dir: Path, *, max_files: int = 30) -> list[str]:
    """Read `status_ids` from recent legacy `.md` archive files -> `x:<id>` keys."""
    if not archive_dir.is_dir():
        return []
    keys: set[str] = set()
    files = sorted(archive_dir.glob("*.md"), reverse=True)[:max_files]
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        if not text.startswith("---"):
            continue
        parts = text.split("---", 2)
        if len(parts) < 3:
            continue
        try:
            meta = yaml.safe_load(parts[1]) or {}
        except yaml.YAMLError:
            continue
        if not isinstance(meta, dict):
            continue
        for sid in meta.get("status_ids") or []:
            s = str(sid).strip()
            if s.isdigit():
                keys.add(f"x:{s}")
    return sorted(keys)
