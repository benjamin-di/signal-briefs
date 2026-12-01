"""Pluggable source adapters."""

from .base import SourceAdapter, SourceRegistry, filter_sources
from .newsclip import NewsclipAdapter
from .newsletter import NewsletterAdapter
from .newsletter_clean import CleanedNewsletter, clean_newsletter_html
from .newsletter_ingest import GraphNewsletterIngestor
from .podcast import PodcastAdapter
from .xai import XAIWebAdapter, XHandlesAdapter, XTopicsAdapter, default_registry

__all__ = [
    "CleanedNewsletter",
    "GraphNewsletterIngestor",
    "NewsclipAdapter",
    "NewsletterAdapter",
    "PodcastAdapter",
    "SourceAdapter",
    "SourceRegistry",
    "XAIWebAdapter",
    "XHandlesAdapter",
    "XTopicsAdapter",
    "clean_newsletter_html",
    "default_registry",
    "filter_sources",
]
