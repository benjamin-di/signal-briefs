"""Pluggable email delivery sinks with verified TLS and explicit uncertain-outcome handling."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import re
import smtplib
import ssl
import uuid
from email.message import EmailMessage
from typing import Any, Protocol

import httpx

from ..config import MailSettings
from ..models import MailAttachment

logger = logging.getLogger("signal_briefs.delivery.mail")
_WIRE_DELIVERY_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
# Stay safely below Microsoft Graph's ~3 MB inline attachment limit.
MAX_ATTACHMENTS_BYTES = 2_500_000


def _validate_attachments(
    attachments: list[MailAttachment] | None,
) -> list[tuple[MailAttachment, bytes]]:
    """Decode and cap total attachment bytes; fail closed on invalid or oversized files."""
    if not attachments:
        return []
    kept: list[tuple[MailAttachment, bytes]] = []
    total = 0
    for att in attachments:
        try:
            raw = base64.b64decode(att.content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise MailNotSent(f"invalid base64 attachment {att.filename!r}: {exc}") from exc
        if total + len(raw) > MAX_ATTACHMENTS_BYTES:
            raise MailNotSent(
                f"attachment {att.filename!r} exceeds total limit "
                f"({total + len(raw)} > {MAX_ATTACHMENTS_BYTES} bytes)"
            )
        total += len(raw)
        kept.append((att, raw))
    return kept


class MailNotSent(RuntimeError):
    """Definitive pre-submission failure; safe to retry without risking duplicate delivery."""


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
        attachments: list[MailAttachment] | None = None,
    ) -> str | None: ...


class NoopSink:
    """In-memory / dry-run sink that records nothing externally."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send(
        self,
        *,
        to: str,
        subject: str,
        html_body: str,
        delivery_key: str,
        attachments: list[MailAttachment] | None = None,
    ) -> str | None:
        msg_id = f"noop-{uuid.uuid4().hex[:10]}"
        safe = _validate_attachments(attachments)
        self.sent.append(
            {
                "to": to,
                "subject": subject,
                "html_body": html_body,
                "delivery_key": delivery_key,
                "mail_id": msg_id,
                "attachments": [att.filename for att, _ in safe],
            }
        )
        return msg_id


class SMTPSink:
    """Standard TLS SMTP delivery sink with certificate and hostname verification."""

    def __init__(self, settings: MailSettings) -> None:
        self._settings = settings

    def _send_sync(
        self,
        *,
        to: str,
        subject: str,
        html_body: str,
        delivery_key: str,
        attachments: list[MailAttachment] | None = None,
    ) -> str:
        msg = EmailMessage()
        msg["From"] = self._settings.from_address
        msg["To"] = to
        msg["Subject"] = subject
        msg["X-Signal-Briefs-Delivery-Key"] = delivery_key
        msg.set_content("This email requires an HTML-capable mail client.")
        msg.add_alternative(html_body, subtype="html")
        for att, raw in _validate_attachments(attachments):
            maintype, _, subtype = att.content_type.split(";", 1)[0].strip().partition("/")
            msg.add_attachment(
                raw,
                maintype=maintype or "application",
                subtype=subtype or "octet-stream",
                filename=att.filename,
            )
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
        attachments: list[MailAttachment] | None = None,
    ) -> str | None:
        return await asyncio.to_thread(
            self._send_sync,
            to=to,
            subject=subject,
            html_body=html_body,
            delivery_key=delivery_key,
            attachments=attachments,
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
        attachments: list[MailAttachment] | None = None,
    ) -> str | None:
        wire_key = self._wire_delivery_key(delivery_key)
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._settings.mcp_bearer_token:
            headers["Authorization"] = f"Bearer {self._settings.mcp_bearer_token}"
        arguments: dict[str, Any] = {
            "to": [to],
            "subject": subject,
            "body": html_body,
            "content_type": "HTML",
            "delivery_key": wire_key,
        }
        safe_atts = _validate_attachments(attachments)
        if safe_atts:
            arguments["attachments"] = [
                {
                    "filename": att.filename,
                    "content_type": att.content_type,
                    "content_base64": att.content_base64,
                }
                for att, _ in safe_atts
            ]
        payload = {
            "jsonrpc": "2.0",
            "id": wire_key,
            "method": "tools/call",
            "params": {
                "name": "mail_send",
                "arguments": arguments,
            },
        }
        try:
            async with httpx.AsyncClient(timeout=45.0, transport=self._transport) as client:
                resp = await client.post(self._settings.mcp_url, json=payload, headers=headers)
        except httpx.ConnectError as exc:
            raise MailNotSent(f"mail backend unreachable before submission: {exc}") from exc
        except (httpx.TimeoutException, httpx.ReadError, httpx.RemoteProtocolError) as exc:
            raise SendOutcomeUnknown(f"mail transport interrupted: {exc}") from exc

        if resp.status_code in {502, 503, 504}:
            raise SendOutcomeUnknown(f"ambiguous gateway status {resp.status_code}")
        if resp.status_code in {400, 401, 403, 404, 422, 429}:
            raise MailNotSent(
                f"mail backend rejected request before send (HTTP {resp.status_code})"
            )
        resp.raise_for_status()
        body = resp.json()
        if not isinstance(body, dict):
            raise RuntimeError("malformed JSON-RPC response from mail backend")
        if "error" in body and body["error"] is not None:
            raise RuntimeError(f"mail backend JSON-RPC error: {body['error']}")
        result = body.get("result")
        if isinstance(result, dict):
            tool_data = self._extract_tool_payload(result)
            outcome = str(tool_data.get("outcome") or "").strip().lower()
            code = str(tool_data.get("code") or "").strip().lower()
            submission_state = str(tool_data.get("submission_state") or "").strip().lower()
            if outcome == "unknown" or code == "send_outcome_unknown":
                raise SendOutcomeUnknown(f"mail backend reported unknown outcome: {tool_data}")
            if submission_state == "not_submitted" or code in {
                "validation_error",
                "invalid_argument",
                "policy_denied",
                "rate_limited",
                "graph_unavailable",
            }:
                raise MailNotSent(f"mail backend reported not submitted: {tool_data}")
            if result.get("isError"):
                raise RuntimeError(f"mail backend tool error: {result.get('content', 'rejected')}")
            if (
                tool_data.get("ok") is False
                or str(tool_data.get("status") or "").lower() == "error"
            ):
                raise RuntimeError(f"mail backend tool rejected send: {tool_data}")
            return str(
                tool_data.get("internet_message_id")
                or result.get("internet_message_id")
                or delivery_key
            )
        return delivery_key

    async def lookup_sent(self, *, delivery_key: str) -> str | None:
        """Best-effort SentItems reconciliation for `possibly_sent` deliveries.

        Returns the internet_message_id when positive SentItems evidence exists,
        or None if not found or if the configured bearer lacks search scope.
        """
        wire_key = self._wire_delivery_key(delivery_key)
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._settings.mcp_bearer_token:
            headers["Authorization"] = f"Bearer {self._settings.mcp_bearer_token}"
        payload = {
            "jsonrpc": "2.0",
            "id": f"reconcile-{wire_key}",
            "method": "tools/call",
            "params": {
                "name": "mail_search",
                "arguments": {
                    "mailbox": "bot",
                    "folder": "SentItems",
                    "limit": 50,
                    "include_body": False,
                    "query": wire_key,
                },
            },
        }
        try:
            async with httpx.AsyncClient(timeout=20.0, transport=self._transport) as client:
                resp = await client.post(self._settings.mcp_url, json=payload, headers=headers)
            if resp.status_code != 200:
                return None
            body = resp.json()
        except (httpx.HTTPError, ValueError):
            return None
        if not isinstance(body, dict) or body.get("error") is not None:
            return None
        result = body.get("result")
        if not isinstance(result, dict) or result.get("isError"):
            return None
        tool_data = self._extract_tool_payload(result)
        messages = tool_data.get("messages") or tool_data.get("items") or []
        if not isinstance(messages, list):
            return None
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            hdrs = msg.get("headers") or msg.get("internet_message_headers") or {}
            found_key = ""
            if isinstance(hdrs, dict):
                found_key = str(
                    hdrs.get("X-Agent-Delivery-Key") or hdrs.get("x-agent-delivery-key") or ""
                ).strip()
            elif isinstance(hdrs, list):
                for h in hdrs:
                    if (
                        isinstance(h, dict)
                        and str(h.get("name") or "").lower() == "x-agent-delivery-key"
                    ):
                        found_key = str(h.get("value") or "").strip()
                        break
            if not found_key:
                found_key = str(msg.get("delivery_key") or "").strip()
            if found_key == wire_key:
                return str(msg.get("internet_message_id") or msg.get("id") or wire_key)
        return None


def build_mail_sink(settings: MailSettings) -> DeliverySink:
    if settings.sink == "smtp":
        return SMTPSink(settings)
    if settings.sink == "mcp_mail":
        return MCPMailSink(settings)
    return NoopSink()
