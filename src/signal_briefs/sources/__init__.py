"""Pluggable source adapters."""

from .base import SourceAdapter, SourceRegistry, filter_sources
from .newsclip import NewsclipAdapter
from .podcast import PodcastAdapter
from .xai import XAIWebAdapter, XHandlesAdapter, XTopicsAdapter, default_registry

__all__ = [
    "NewsclipAdapter",
    "PodcastAdapter",
    "SourceAdapter",
    "SourceRegistry",
    "XAIWebAdapter",
    "XHandlesAdapter",
    "XTopicsAdapter",
    "default_registry",
    "filter_sources",
]
