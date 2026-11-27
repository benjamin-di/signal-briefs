"""Pluggable source adapters."""

from .base import SourceAdapter, SourceRegistry, filter_sources
from .xai import XAIWebAdapter, XHandlesAdapter, XTopicsAdapter, default_registry

__all__ = [
    "SourceAdapter",
    "SourceRegistry",
    "XAIWebAdapter",
    "XHandlesAdapter",
    "XTopicsAdapter",
    "default_registry",
    "filter_sources",
]
