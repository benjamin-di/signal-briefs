"""Microsoft Graph Delta poller for shared newsletter mailbox ingestion."""

from __future__ import annotations

import logging
import re
import time
from typing import Any
from urllib.parse import quote, urlparse

import httpx

from ..config import NewsletterSettings
from ..store import Store
from .newsletter_clean import clean_newsletter_html

logger = logging.getLogger("signal_briefs.sources.newsletter_ingest")

_GRAPH_HOST = "graph.microsoft.com"
_TOKEN_HOST = "login.microsoftonline.com"
_DELTA_SELECT = "id,internetMessageId,subject,from,receivedDateTime,sentDateTime,body,isDraft"
_MAX_PAGES_PER_SYNC = 20
# Allows both `/v1.0/users/<mailbox>/mailFolders/.../messages/delta` and Graph's canonical
# `/v1.0/users('<id>')/mailFolders('<id>')/messages/delta` paths, and rejects all other endpoints.
_GRAPH_DELTA_PATH_RE = re.compile(
    r"^/v1\.0/users(?:/[^/]+|\('[^']+'\))/mailfolders(?:/[^/]+|\('[^']+'\))/messages/delta$",
    re.ASCII | re.IGNORECASE,
)


def _is_valid_graph_url(url: str) -> bool:
    if not url or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in url):
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme != "https":
        return False
    if parsed.netloc.lower() not in {_GRAPH_HOST, f"{_GRAPH_HOST}:443"}:
        return False
    path = parsed.path
    low_path = path.lower()
    if any(bad in low_path for bad in ("..", "%2e", "%2f", "%5c", "\\")):
        return False
    return bool(_GRAPH_DELTA_PATH_RE.fullmatch(path))


class GraphNewsletterIngestor:
    """Polls a dedicated M365 mailbox via Graph Delta API and archives scrubbed Markdown."""

    def __init__(
        self,
        settings: NewsletterSettings,
        store: Store,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._transport = transport
        self._access_token: str = ""
        self._token_expires_at: float = 0.0

    @property
    def enabled(self) -> bool:
        return self._settings.enabled

    async def _get_token(self, client: httpx.AsyncClient) -> str:
        now = time.monotonic()
        if self._access_token and now < self._token_expires_at:
            return self._access_token
        tenant = quote(self._settings.graph_tenant_id.strip(), safe="")
        token_url = f"https://{_TOKEN_HOST}/{tenant}/oauth2/v2.0/token"
        resp = await client.post(
            token_url,
            data={
                "client_id": self._settings.graph_client_id,
                "client_secret": self._settings.graph_client_secret,
                "grant_type": "client_credentials",
                "scope": "https://graph.microsoft.com/.default",
            },
        )
        resp.raise_for_status()
        payload = resp.json()
        token = str(payload.get("access_token") or "").strip()
        if not token:
            raise RuntimeError("Graph token response missing access_token")
        expires_in = int(payload.get("expires_in") or 3600)
        self._access_token = token
        self._token_expires_at = now + max(60, expires_in - 60)
        return token

    def _initial_delta_url(self) -> str:
        mailbox = quote(self._settings.mailbox.strip(), safe="@._+-")
        return (
            f"https://{_GRAPH_HOST}/v1.0/users/{mailbox}/mailFolders/Inbox/messages/delta"
            f"?$select={_DELTA_SELECT}"
        )

    def _ingest_message(self, msg: dict[str, Any]) -> bool:
        if msg.get("@removed") or msg.get("isDraft"):
            return False
        message_id = str(msg.get("id") or "").strip()
        if not message_id:
            return False
        subject = str(msg.get("subject") or "").strip()[:300] or "(no subject)"
        from_obj = msg.get("from") or {}
        email_addr = from_obj.get("emailAddress") if isinstance(from_obj, dict) else {}
        if not isinstance(email_addr, dict):
            email_addr = {}
        from_email = str(email_addr.get("address") or "").strip().lower()[:240]
        from_name = str(email_addr.get("name") or "").strip()[:160]
        publication = from_name or from_email or "Newsletter"
        received_at = str(msg.get("receivedDateTime") or "").strip()
        published_at = str(msg.get("sentDateTime") or received_at).strip()
        internet_msg_id = str(msg.get("internetMessageId") or "").strip()[:240]

        body_obj = msg.get("body") or {}
        raw_content = str(body_obj.get("content") or "") if isinstance(body_obj, dict) else ""
        cleaned = clean_newsletter_html(raw_content, from_email=from_email)
        if not cleaned.body_md:
            return False

        _, created = self._store.upsert_newsletter_issue(
            message_id=message_id,
            internet_message_id=internet_msg_id,
            publication=publication,
            from_email=from_email,
            subject=subject,
            published_at=published_at,
            received_at=received_at,
            canonical_url=cleaned.canonical_url,
            body_md=cleaned.body_md,
            char_count=cleaned.char_count,
            image_count=cleaned.image_count,
        )
        return created

    async def sync_once(self) -> dict[str, Any]:
        """Run one Graph Delta sync cycle. Returns counts of newly ingested and seen messages."""
        if not self.enabled:
            return {"enabled": False, "ingested": 0, "seen": 0}

        mailbox = self._settings.mailbox.strip()
        state = self._store.get_newsletter_sync_state(mailbox)
        stored_delta = str((state or {}).get("delta_link") or "").strip()
        cursor_to_save = stored_delta if _is_valid_graph_url(stored_delta) else ""
        url = cursor_to_save or self._initial_delta_url()

        ingested = 0
        seen = 0
        reset_attempted = False

        async with httpx.AsyncClient(
            timeout=self._settings.timeout_seconds,
            follow_redirects=False,
            transport=self._transport,
        ) as client:
            try:
                token = await self._get_token(client)
                headers = {
                    "Authorization": f"Bearer {token}",
                    "Prefer": "odata.maxpagesize=50",
                }
                pages = 0

                while url and pages < _MAX_PAGES_PER_SYNC:
                    if not _is_valid_graph_url(url):
                        raise RuntimeError("refused non-Graph pagination URL")
                    resp = await client.get(url, headers=headers)
                    if resp.status_code == 401:
                        self._access_token = ""
                        self._token_expires_at = 0.0
                    if resp.status_code == 410 and not reset_attempted:
                        # Stale delta cursor: clear dead cursor and restart fresh once.
                        logger.info("newsletter.delta_reset mailbox=%s status=410", mailbox)
                        reset_attempted = True
                        cursor_to_save = ""
                        url = self._initial_delta_url()
                        continue
                    resp.raise_for_status()
                    payload = resp.json()
                    pages += 1

                    for msg in payload.get("value") or []:
                        if isinstance(msg, dict):
                            seen += 1
                            if self._ingest_message(msg):
                                ingested += 1

                    next_link = str(payload.get("@odata.nextLink") or "").strip()
                    delta_link = str(payload.get("@odata.deltaLink") or "").strip()
                    if next_link:
                        if not _is_valid_graph_url(next_link):
                            raise RuntimeError("refused non-Graph nextLink URL")
                        # Persist validated nextLink so >20-page syncs resume cleanly on next tick.
                        cursor_to_save = next_link
                        url = next_link
                    else:
                        if delta_link and _is_valid_graph_url(delta_link):
                            cursor_to_save = delta_link
                        url = ""

                self._store.save_newsletter_sync_state(
                    mailbox,
                    delta_link=cursor_to_save,
                    last_error="",
                )
            except Exception as exc:  # noqa: BLE001
                err_msg = f"{type(exc).__name__}: {str(exc)[:200]}"
                logger.warning("newsletter.sync_failed mailbox=%s err=%s", mailbox, err_msg)
                self._store.save_newsletter_sync_state(
                    mailbox,
                    delta_link=cursor_to_save,
                    last_error=err_msg,
                )
                return {"enabled": True, "ingested": ingested, "seen": seen, "error": err_msg}

        logger.info("newsletter.sync_ok mailbox=%s seen=%d ingested=%d", mailbox, seen, ingested)
        return {"enabled": True, "ingested": ingested, "seen": seen}
