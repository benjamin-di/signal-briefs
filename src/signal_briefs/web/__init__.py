"""Connections web UI package (Starlette + signin-window OIDC)."""

from .app import create_app

__all__ = ["create_app"]
