"""Tool-free LLM HTTP client for synthesis and the AI Brief Builder."""

from .client import LLMClient, LLMError, extract_json

__all__ = ["LLMClient", "LLMError", "extract_json"]
