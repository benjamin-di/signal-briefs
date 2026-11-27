"""Tool-free OpenAI-compatible Responses/Chat HTTP client with 1 JSON repair pass."""

from __future__ import annotations

import json
import re
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from ..config import LLMSettings

T = TypeVar("T", bound=BaseModel)

_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)\s*```", re.IGNORECASE)


class LLMError(RuntimeError):
    """Raised when synthesis or builder generation fails."""


def extract_json(text: str) -> dict[str, Any]:
    """Parse a JSON object from model output, tolerating accidental markdown fences."""
    cleaned = text.strip()
    m = _FENCE_RE.search(cleaned)
    if m:
        cleaned = m.group(1).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise json.JSONDecodeError("no JSON object found", cleaned, 0)
    obj = json.loads(cleaned[start : end + 1])
    if not isinstance(obj, dict):
        raise ValueError("top-level JSON value must be an object")
    return obj


def _extract_response_text(body: dict[str, Any]) -> str:
    """Support both OpenAI Responses API (/v1/responses) and Chat Completions."""
    if isinstance(body.get("output_text"), str) and body["output_text"].strip():
        return str(body["output_text"])
    parts: list[str] = []
    for block in body.get("output") or []:
        if not isinstance(block, dict) or block.get("type") != "message":
            continue
        for item in block.get("content") or []:
            if isinstance(item, dict) and item.get("type") in {"output_text", "text"}:
                t = item.get("text")
                if isinstance(t, str) and t.strip():
                    parts.append(t)
    if parts:
        return "\n".join(parts)
    for choice in body.get("choices") or []:
        msg = choice.get("message") if isinstance(choice, dict) else None
        if isinstance(msg, dict) and isinstance(msg.get("content"), str):
            return msg["content"]
    return ""


class LLMClient:
    """Strict tool-free JSON completion client (`tools=[]`, `tool_choice='none'`)."""

    def __init__(
        self,
        settings: LLMSettings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._transport = transport

    async def _raw_call(self, *, system_prompt: str, user_prompt: str) -> str:
        if not self._settings.api_key and self._transport is None:
            raise LLMError("SIGNAL_BRIEFS_LLM_API_KEY is not configured")
        payload: dict[str, Any] = {
            "model": self._settings.model,
            "instructions": system_prompt,
            "input": [{"role": "user", "content": user_prompt}],
            "tools": [],
            "tool_choice": "none",
        }
        async with httpx.AsyncClient(
            base_url=self._settings.base_url.rstrip("/"),
            timeout=self._settings.timeout_seconds,
            headers={
                "Authorization": f"Bearer {self._settings.api_key}",
                "Content-Type": "application/json",
            },
            transport=self._transport,
        ) as client:
            resp = await client.post("/responses", json=payload)
            resp.raise_for_status()
            text = _extract_response_text(resp.json())
            if not text.strip():
                raise LLMError("model returned empty response")
            return text

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        schema: type[T],
    ) -> tuple[T, str, bool]:
        """Call the model and validate JSON against `schema`, with at most one repair pass.

        Returns `(validated_model, model_name, used_repair_pass)`.
        """
        raw = await self._raw_call(system_prompt=system_prompt, user_prompt=user_prompt)
        try:
            obj = extract_json(raw)
            return schema.model_validate(obj), self._settings.model, False
        except (json.JSONDecodeError, ValidationError, ValueError) as first_err:
            repair_prompt = (
                "Your previous output failed JSON schema validation:\n"
                f"{str(first_err)[:600]}\n\n"
                "Return ONLY a single valid JSON object matching the required schema. "
                "No prose, no code fences.\n\n"
                f"Previous output:\n{raw[:8000]}"
            )
            repaired = await self._raw_call(
                system_prompt=system_prompt,
                user_prompt=repair_prompt,
            )
            try:
                obj = extract_json(repaired)
                return schema.model_validate(obj), self._settings.model, True
            except (json.JSONDecodeError, ValidationError, ValueError) as second_err:
                raise LLMError(
                    f"JSON synthesis failed after repair pass: {second_err}"
                ) from second_err
