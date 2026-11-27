"""Offline public-source contract checks; never reads credentials or runtime data."""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

REPOSITORY = "benjamin-di/signal-briefs"
MARKER = ".public-source.toml"

FORBIDDEN_PATHS = (
    "private",
    "publish",
    "AGENTS.md",
    ".github/jenkins",
    ".gitmodules",
    "docs/reviews",
)


def check(root: Path) -> None:
    expected = {
        "schema": 1,
        "repository": REPOSITORY,
        "images": ["signal-briefs", "signal-briefs-worker"],
    }
    if tomllib.loads((root / MARKER).read_text(encoding="utf-8")) != expected:
        raise ValueError("unexpected public source contract")
    for private in FORBIDDEN_PATHS:
        if (root / private).exists() or (root / private).is_symlink():
            raise ValueError(f"unsupported public source path: {private}")
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    if project["urls"]["Homepage"] != f"https://github.com/{REPOSITORY}":
        raise ValueError("package Homepage URL must identify the public repository")

    for page in root.rglob("*.md"):
        if any(part.startswith(".") for part in page.relative_to(root).parts):
            continue
        for target in re.findall(r"\[[^\]]+\]\(([^)]+)\)", page.read_text(encoding="utf-8")):
            if "://" in target or target.startswith("#"):
                continue
            if not (page.parent / target.split("#")[0]).exists():
                raise ValueError(f"broken documentation link in {page.relative_to(root)}: {target}")


if __name__ == "__main__":
    try:
        check(Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd())
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise SystemExit(str(error)) from error
    print("Public source contract and documentation links passed")
