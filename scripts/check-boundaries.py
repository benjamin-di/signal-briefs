"""Fail closed when pure engine or web serving code gains forbidden capabilities."""

from __future__ import annotations

import ast
from pathlib import Path

root = Path("src/signal_briefs")
violations: list[str] = []

for path in root.rglob("*.py"):
    relative = path.relative_to(root)
    top = relative.parts[0]
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        modules = (
            [node.module or ""]
            if isinstance(node, ast.ImportFrom)
            else [a.name for a in node.names]
            if isinstance(node, ast.Import)
            else []
        )
        for module in modules:
            head = module.split(".")[0]
            if head == "sqlite3" and top != "store":
                violations.append(f"{relative}: sqlite3 outside store/")
            if top == "engine" and head in {"httpx", "socket", "subprocess", "sqlite3", "smtplib"}:
                violations.append(f"{relative}: impure engine import {module}")
            if top == "web" and any(
                part in {"sources", "llm", "delivery", "worker", "smtplib"}
                for part in module.split(".")
            ):
                violations.append(
                    f"{relative}: web server gained worker/credential dependency {module}"
                )

if violations:
    raise SystemExit("\n".join(violations))
print("Dependency boundaries passed")
