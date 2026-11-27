"""Pluggable email delivery sinks with verified TLS and explicit uncertain-outcome handling."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import smtplib
import ssl
import uuid
from email.message import EmailMessage
from typing import Any, Protocol

import httpx

from ..config import MailSettings

_WIRE_DELIVERY_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


class SendOutcomeUnknown(RuntimeError):
    """Transport timed out or disconnected after submitting the send request."""


class DeliverySink(Protocol):
    async def send(
        self,
        *,
        to: str,
        subject: str,
        html_body: str,
        delivery_key: str,
    ) -> str | None: ...


class NoopSink:
    """In-memory / dry-run sink that records nothing externally."""

    def __init__(self) -> None:
        self.sent: list[dict[str, str]] = []

    async def send(
        self,
        *,
        to: str,
        subject: str,
        html_body: str,
        delivery_key: str,
    ) -> str | None:
        msg_id = f"noop-{uuid.uuid4().hex[:10]}"
        self.sent.append(
            {
                "to": to,
                "subject": subject,
                "html_body": html_body,
                "delivery_key": delivery_key,
                "mail_id": msg_id,
            }
        )
        return msg_id


class SMTPSink:
    """Standard TLS SMTP delivery sink with certificate and hostname verification."""

    def __init__(self, settings: MailSettings) -> None:
        self._settings = settings

    def _send_sync(self, *, to: str, subject: str, html_body: str, delivery_key: str) -> str:
        msg = EmailMessage()
        msg["From"] = self._settings.from_address
        msg["To"] = to
        msg["Subject"] = subject
        msg["X-Signal-Briefs-Delivery-Key"] = delivery_key
        msg.set_content("This email requires an HTML-capable mail client.")
        msg.add_alternative(html_body, subtype="html")
        msg_id = f"<{delivery_key}@signal-briefs>"
        msg["Message-ID"] = msg_id
        with smtplib.SMTP(self._settings.smtp_host, self._settings.smtp_port, timeout=30) as srv:
            if self._settings.smtp_use_tls:
                srv.starttls(context=ssl.create_default_context())
            if self._settings.smtp_username:
                srv.login(self._settings.smtp_username, self._settings.smtp_password)
            try:
                srv.send_message(msg)
            except (TimeoutError, smtplib.SMTPServerDisconnected, ConnectionResetError) as exc:
                raise SendOutcomeUnknown(f"smtp disconnect during send: {exc}") from exc
        return msg_id

    async def send(
        self,
        *,
        to: str,
        subject: str,
        html_body: str,
        delivery_key: str,
    ) -> str | None:
        return await asyncio.to_thread(
            self._send_sync,
            to=to,
            subject=subject,
            html_body=html_body,
            delivery_key=delivery_key,
        )


class MCPMailSink:
    """HTTP JSON-RPC mail_send sink for MCP mail backends."""

    def __init__(
        self,
        settings: MailSettings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._transport = transport

    @staticmethod
    def _extract_tool_payload(result: dict[str, Any]) -> dict[str, Any]:
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured
        content = result.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    try:
                        parsed = json.loads(part["text"])
                        if isinstance(parsed, dict):
                            return parsed
                    except json.JSONDecodeError:
                        continue
        return result

    @staticmethod
    def _wire_delivery_key(delivery_key: str) -> str:
        """Normalize to ben365-mcp's `[A-Za-z0-9_-]{1,128}` delivery_key contract."""
        if _WIRE_DELIVERY_KEY_RE.fullmatch(delivery_key):
            return delivery_key
        cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", delivery_key).strip("_")
        digest = hashlib.sha256(delivery_key.encode("utf-8")).hexdigest()[:12]
        prefix = cleaned[: 128 - 1 - len(digest)] if cleaned else "dk"
        return f"{prefix}_{digest}"

    async def send(
        self,
        *,
        to: str,
        subject: str,
        html_body: str,
        delivery_key: str,
    ) -> str | None:
        wire_key = self._wire_delivery_key(delivery_key)
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._settings.mcp_bearer_token:
            headers["Authorization"] = f"Bearer {self._settings.mcp_bearer_token}"
        payload = {
            "jsonrpc": "2.0",
            "id": wire_key,
            "method": "tools/call",
            "params": {
                "name": "mail_send",
                "arguments": {
                    "to": [to],
                    "subject": subject,
                    "body": html_body,
                    "content_type": "HTML",
                    "delivery_key": wire_key,
                },
            },
        }
        try:
            async with httpx.AsyncClient(timeout=45.0, transport=self._transport) as client:
                resp = await client.post(self._settings.mcp_url, json=payload, headers=headers)
        except (httpx.TimeoutException, httpx.ReadError, httpx.RemoteProtocolError) as exc:
            raise SendOutcomeUnknown(f"mail transport interrupted: {exc}") from exc

        if resp.status_code in {502, 503, 504}:
            raise SendOutcomeUnknown(f"ambiguous gateway status {resp.status_code}")
        resp.raise_for_status()
        body = resp.json()
        if not isinstance(body, dict):
            raise RuntimeError("malformed JSON-RPC response from mail backend")
        if "error" in body and body["error"] is not None:
            raise RuntimeError(f"mail backend JSON-RPC error: {body['error']}")
        result = body.get("result")
        if isinstance(result, dict):
            tool_data = self._extract_tool_payload(result)
            if str(tool_data.get("outcome") or "").lower() == "unknown":
                raise SendOutcomeUnknown(f"mail backend reported unknown outcome: {tool_data}")
            if result.get("isError"):
                raise RuntimeError(f"mail backend tool error: {result.get('content', 'rejected')}")
            if tool_data.get("ok") is False:
                raise RuntimeError(f"mail backend tool rejected send: {tool_data}")
            return str(
                tool_data.get("internet_message_id")
                or result.get("internet_message_id")
                or delivery_key
            )
        return delivery_key


def build_mail_sink(settings: MailSettings) -> DeliverySink:
    if settings.sink == "smtp":
        return SMTPSink(settings)
    if settings.sink == "mcp_mail":
        return MCPMailSink(settings)
    return NoopSink()
