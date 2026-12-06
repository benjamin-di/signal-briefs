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
            raise MailNotSent(
                f"invalid base64 attachment {att.filename!r}: {exc}", retryable=False
            ) from exc
        if total + len(raw) > MAX_ATTACHMENTS_BYTES:
            raise MailNotSent(
                f"attachment {att.filename!r} exceeds total limit "
                f"({total + len(raw)} > {MAX_ATTACHMENTS_BYTES} bytes)",
                retryable=False,
            )
        total += len(raw)
        kept.append((att, raw))
    return kept


class MailNotSent(RuntimeError):
    """Definitive pre-submission failure; never risks duplicate delivery.

    `retryable=True` means transient pre-submission failure (connect error, 429,
    explicit not_submitted transient error) eligible for automatic backoff retry.
    `retryable=False` means permanent pre-submission rejection (4xx/validation/oversize).
    """

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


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
        text_body: str = "",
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
        text_body: str = "",
    ) -> str | None:
        msg_id = f"noop-{uuid.uuid4().hex[:10]}"
        safe = _validate_attachments(attachments)
        self.sent.append(
            {
                "to": to,
                "subject": subject,
                "html_body": html_body,
                "text_body": text_body,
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
        text_body: str = "",
    ) -> str:
        msg = EmailMessage()
        msg["From"] = self._settings.from_address
        msg["To"] = to
        msg["Subject"] = subject
        msg["X-Signal-Briefs-Delivery-Key"] = delivery_key
        msg.set_content(text_body.strip() or "This email requires an HTML-capable mail client.")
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
            except (OSError, smtplib.SMTPException) as exc:
                raise SendOutcomeUnknown(f"smtp error during send: {exc}") from exc
        return msg_id

    async def send(
        self,
        *,
        to: str,
        subject: str,
        html_body: str,
        delivery_key: str,
        attachments: list[MailAttachment] | None = None,
        text_body: str = "",
    ) -> str | None:
        return await asyncio.to_thread(
            self._send_sync,
            to=to,
            subject=subject,
            html_body=html_body,
            delivery_key=delivery_key,
            attachments=attachments,
            text_body=text_body,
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
    def _extract_tool_payload(result: dict[str, Any]) -> Any:
        structured = result.get("structuredContent")
        if isinstance(structured, (dict, list)):
            return structured
        content = result.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    try:
                        parsed = json.loads(part["text"])
                        if isinstance(parsed, (dict, list)):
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
        text_body: str = "",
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
            raise MailNotSent(
                f"mail backend unreachable before submission: {exc}", retryable=True
            ) from exc
        except httpx.HTTPError as exc:
            raise SendOutcomeUnknown(f"mail transport interrupted: {exc}") from exc

        if resp.status_code >= 500:
            raise SendOutcomeUnknown(f"ambiguous server status {resp.status_code}")
        if resp.status_code == 429:
            raise MailNotSent("mail backend rate limited before send (HTTP 429)", retryable=True)
        if 400 <= resp.status_code < 500:
            raise MailNotSent(
                f"mail backend rejected request before send (HTTP {resp.status_code})",
                retryable=False,
            )
        if resp.status_code != 200:
            raise SendOutcomeUnknown(f"unexpected HTTP status {resp.status_code}")

        try:
            body = resp.json()
        except ValueError as exc:
            raise SendOutcomeUnknown(f"malformed JSON response from mail backend: {exc}") from exc
        if not isinstance(body, dict):
            raise SendOutcomeUnknown("malformed JSON-RPC response from mail backend")
        if "error" in body and body["error"] is not None:
            raise SendOutcomeUnknown(f"mail backend JSON-RPC error: {body['error']}")
        result = body.get("result")
        if not isinstance(result, dict):
            raise SendOutcomeUnknown("missing JSON-RPC result from mail backend")

        raw_payload = self._extract_tool_payload(result)
        tool_data = raw_payload if isinstance(raw_payload, dict) else {}
        outcome = str(tool_data.get("outcome") or "").strip().lower()
        code = str(tool_data.get("code") or "").strip().lower()
        status = str(tool_data.get("status") or "").strip().lower()
        submission_state = str(tool_data.get("submission_state") or "").strip().lower()

        if (
            outcome == "unknown"
            or code == "send_outcome_unknown"
            or submission_state == "unknown"
            or status == "unknown"
        ):
            raise SendOutcomeUnknown(f"mail backend reported unknown outcome: {tool_data}")

        if submission_state == "not_submitted":
            resp_key = str(tool_data.get("delivery_key") or "").strip()
            if resp_key and resp_key != wire_key:
                raise SendOutcomeUnknown(
                    f"mismatched delivery_key on not_submitted response: {resp_key!r}"
                )
            permanent = code in {"validation_error", "invalid_argument", "policy_denied"}
            raise MailNotSent(
                f"mail backend reported not submitted: {tool_data}",
                retryable=not permanent,
            )

        if result.get("isError") or tool_data.get("ok") is False or status == "error":
            # Without explicit `submission_state == "not_submitted"`, submission may have occurred.
            raise SendOutcomeUnknown(
                f"mail backend tool error (unconfirmed outcome): {tool_data or result}"
            )

        msg_id = tool_data.get("internet_message_id") or result.get("internet_message_id")
        if tool_data.get("ok") is True or status == "sent" or msg_id:
            return str(msg_id or delivery_key)
        raise SendOutcomeUnknown(f"mail backend did not confirm sent status: {tool_data}")

    @staticmethod
    def _extract_delivery_key_from_message(msg: dict[str, Any]) -> str:
        hdrs = msg.get("headers") or msg.get("internet_message_headers") or {}
        if isinstance(hdrs, dict):
            val = str(
                hdrs.get("X-Agent-Delivery-Key") or hdrs.get("x-agent-delivery-key") or ""
            ).strip()
            if val:
                return val
        elif isinstance(hdrs, list):
            for h in hdrs:
                if (
                    isinstance(h, dict)
                    and str(h.get("name") or "").lower() == "x-agent-delivery-key"
                ):
                    val = str(h.get("value") or "").strip()
                    if val:
                        return val
        return str(msg.get("delivery_key") or "").strip()

    async def reconcile_batch(
        self, *, delivery_keys: list[str]
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Batch SentItems + Drafts reconciliation for `possibly_sent` deliveries.

        Returns `(found, unsent_drafts)` where:
        - `found`: `{original_delivery_key: internet_message_id}` for keys with
          positive SentItems evidence.
        - `unsent_drafts`: `{original_delivery_key: created_at_iso}` for keys
          confirmed still sitting in Drafts (`isDraft: true`) and not in SentItems.
        """
        if not delivery_keys:
            return {}, {}
        wire_to_orig = {self._wire_delivery_key(k): k for k in delivery_keys}
        remaining = set(wire_to_orig)
        found: dict[str, str] = {}
        unsent_drafts: dict[str, str] = {}
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._settings.mcp_bearer_token:
            headers["Authorization"] = f"Bearer {self._settings.mcp_bearer_token}"

        async def _rpc(
            client: httpx.AsyncClient, tool_name: str, arguments: dict[str, Any], req_id: str
        ) -> tuple[Any, str | None]:
            resp = await client.post(
                self._settings.mcp_url,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": arguments},
                },
                headers=headers,
            )
            if resp.status_code != 200:
                logger.warning(
                    "reconcile.rpc_http_error tool=%s status=%d", tool_name, resp.status_code
                )
                return None, f"http_{resp.status_code}"
            body = resp.json()
            if not isinstance(body, dict) or body.get("error") is not None:
                err_msg = (
                    str((body or {}).get("error"))[:200] if isinstance(body, dict) else "bad_json"
                )
                logger.warning("reconcile.rpc_error tool=%s err=%s", tool_name, err_msg)
                return None, err_msg
            result = body.get("result")
            if not isinstance(result, dict):
                logger.warning("reconcile.rpc_invalid_result tool=%s", tool_name)
                return None, "invalid_result"
            if result.get("isError"):
                err_text = ""
                for item in result.get("content") or ():
                    if isinstance(item, dict) and item.get("text"):
                        err_text = str(item["text"])[:200]
                        break
                logger.warning("reconcile.tool_error tool=%s err=%s", tool_name, err_text)
                return None, err_text or "tool_error"
            return self._extract_tool_payload(result), None

        def _msg_id(msg: dict[str, Any], fallback: str) -> str:
            return str(
                msg.get("internet_message_id")
                or msg.get("internetMessageId")
                or msg.get("id")
                or fallback
            )

        try:
            async with httpx.AsyncClient(timeout=20.0, transport=self._transport) as client:
                narrow, narrow_err = await _rpc(
                    client,
                    "mail_sent_delivery_keys",
                    {"delivery_keys": sorted(remaining)[:25], "limit": 50},
                    "reconcile-keys-batch",
                )
                if isinstance(narrow, dict) and isinstance(narrow.get("found"), dict):
                    for wire_k, msg_id in narrow["found"].items():
                        k_str = str(wire_k).strip()
                        if k_str in remaining and msg_id:
                            found[wire_to_orig[k_str]] = str(msg_id)
                            remaining.discard(k_str)
                    raw_drafts = narrow.get("unsent_drafts")
                    if isinstance(raw_drafts, dict):
                        for wire_k, meta in raw_drafts.items():
                            k_str = str(wire_k).strip()
                            if k_str not in remaining:
                                continue
                            created_at = (
                                str(meta.get("created_at") or "").strip()
                                if isinstance(meta, dict)
                                else str(meta or "").strip()
                            )
                            if created_at:
                                unsent_drafts[wire_to_orig[k_str]] = created_at
                                remaining.discard(k_str)
                    return found, unsent_drafts

                # Fall back to legacy mail_search + mail_get only when the server
                # has not yet rolled out `mail_sent_delivery_keys`.
                if (
                    narrow_err
                    and "unknown tool" not in narrow_err.lower()
                    and "not found" not in narrow_err.lower()
                ):
                    return found, unsent_drafts

                raw, _ = await _rpc(
                    client,
                    "mail_search",
                    {
                        "mailbox": "bot",
                        "folder": "SentItems",
                        "limit": 25,
                        "include_body": False,
                    },
                    "reconcile-search-batch",
                )
                if isinstance(raw, list):
                    messages = raw
                elif isinstance(raw, dict):
                    messages = raw.get("messages") or raw.get("items") or raw.get("result") or []
                else:
                    return found, unsent_drafts
                if not isinstance(messages, list):
                    return found, unsent_drafts

                to_fetch: list[str] = []
                for msg in messages:
                    if not isinstance(msg, dict):
                        continue
                    found_key = self._extract_delivery_key_from_message(msg)
                    if found_key in remaining:
                        found[wire_to_orig[found_key]] = _msg_id(msg, found_key)
                        remaining.discard(found_key)
                    elif not found_key and msg.get("id"):
                        to_fetch.append(str(msg["id"]))

                for idx, mid in enumerate(to_fetch[:15]):
                    if not remaining:
                        break
                    detail, _ = await _rpc(
                        client,
                        "mail_get",
                        {"mailbox": "bot", "message_id": mid},
                        f"reconcile-get-batch-{idx}",
                    )
                    if isinstance(detail, dict):
                        found_key = self._extract_delivery_key_from_message(detail)
                        if found_key in remaining:
                            found[wire_to_orig[found_key]] = _msg_id(detail, found_key)
                            remaining.discard(found_key)
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("reconcile.transport_error err=%s: %s", type(exc).__name__, exc)
            return found, unsent_drafts
        return found, unsent_drafts

    async def lookup_sent_batch(self, *, delivery_keys: list[str]) -> dict[str, str]:
        """Batch SentItems reconciliation for `possibly_sent` deliveries."""
        found, _ = await self.reconcile_batch(delivery_keys=delivery_keys)
        return found

    async def lookup_sent(self, *, delivery_key: str) -> str | None:
        """Best-effort SentItems reconciliation for a single `possibly_sent` delivery."""
        res = await self.lookup_sent_batch(delivery_keys=[delivery_key])
        return res.get(delivery_key)


def build_mail_sink(settings: MailSettings) -> DeliverySink:
    if settings.sink == "smtp":
        return SMTPSink(settings)
    if settings.sink == "mcp_mail":
        return MCPMailSink(settings)
    return NoopSink()
