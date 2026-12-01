"""Pure-stdlib HTML-to-Markdown cleaner and fail-closed URL/token scrubber for email newsletters."""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlunparse

from ..models import is_safe_http_url

_INVISIBLE_PADDING_RE = re.compile(r"[\u034f\u00ad\u2007\u200b\u200c\u200d\ufeff\xa0]+")
_SUBSTACK_REDIRECT_RE = re.compile(r"^https://substack\.com/redirect/2/([A-Za-z0-9_-]+)")

# Query/fragment parameter names that may carry per-subscriber auth, session, or identity tokens.
_SENSITIVE_QUERY_KEYS = frozenset(
    {
        "token",
        "jwt",
        "t",
        "auth",
        "sig",
        "signature",
        "key",
        "access_token",
        "session",
        "s",
        "code",
        "hash",
    }
)
# Matches 3-part JWS (including short signatures) and 5-part JWE tokens.
_JWT_TOKEN_RE = re.compile(r"eyJ[A-Za-z0-9_-]{10,}(?:\.[A-Za-z0-9_-]+){0,4}")
# Linear single-pass URL matcher (no nested/overlapping quantifiers -> O(n) worst case).
_URL_TOKEN_RE = re.compile(r"https?://[^\s\)\"<>]+", re.IGNORECASE)
_MATRIX_TOKEN_RE = re.compile(r"(?:[?&#]|^|\b)t=\d+:[A-Za-z0-9:_-]+", re.IGNORECASE)
_ICON_SIZE_MARKERS = (
    "w_32,",
    "w_36,",
    "w_48,",
    "w_64,",
    "w_72,",
    "w_88,",
    "w_100,",
    "w_120,",
    "w_256,",
    "h_36,",
)
_TRUSTED_IMAGE_HOSTS = frozenset({"substackcdn.com", "substack-post-media.s3.amazonaws.com"})


@dataclass(frozen=True)
class CleanedNewsletter:
    body_md: str
    canonical_url: str | None
    image_count: int
    char_count: int


def _is_trusted_image_url(src: str) -> bool:
    if not src or any(ch.isspace() or ch in "()<>" for ch in src):
        return False
    if not is_safe_http_url(src):
        return False
    try:
        parsed = urlparse(src)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if host not in _TRUSTED_IMAGE_HOSTS:
        return False
    if host == "substackcdn.com" and "substack-post-media" not in parsed.path:
        return False
    if any(marker in src for marker in _ICON_SIZE_MARKERS):
        return False
    return not _url_has_sensitive_material(src)


class _NewsletterHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self.chunks: list[str] = []
        self.links: list[str] = []
        self.image_count = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        # Recover cleanly if malformed email HTML omits `</head>` before `<body>`.
        if low == "body":
            self._skip_depth = 0
            return
        if low in {"script", "style", "head", "noscript"}:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        d = {k.lower(): (v or "") for k, v in attrs}
        if low in {"h1", "h2", "h3", "h4"}:
            level = min(int(low[1]), 3)
            self.chunks.append("\n\n" + "#" * level + " ")
        elif low in {"p", "div", "tr", "br", "section", "article"}:
            self.chunks.append("\n")
        elif low == "li":
            self.chunks.append("\n- ")
        elif low == "a":
            href = d.get("href", "").strip()
            if href:
                self.links.append(href)
        elif low == "img":
            src = d.get("src", "").strip()
            if _is_trusted_image_url(src):
                alt = re.sub(r"[\[\]\r\n]+", " ", (d.get("alt") or "chart").strip())[:80]
                self.chunks.append(f"\n![{alt or 'chart'}]({src})\n")
                self.image_count += 1

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in {"script", "style", "head", "noscript"} and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self.chunks.append(data)


def _query_blob_has_sensitive(blob: str) -> bool:
    if not blob:
        return False
    if _JWT_TOKEN_RE.search(blob) or _MATRIX_TOKEN_RE.search(blob):
        return True
    for k, v in parse_qsl(blob, keep_blank_values=True):
        if k.lower() in _SENSITIVE_QUERY_KEYS:
            return True
        if _JWT_TOKEN_RE.search(v) or _MATRIX_TOKEN_RE.search(v):
            return True
    return False


def _url_has_sensitive_material(url: str) -> bool:
    if not url:
        return False
    # Check both raw and percent-decoded forms (catches M365 Safe Links wrapping `?url=https%3A...`).
    candidates = [url]
    decoded = unquote(url)
    if decoded != url:
        candidates.append(decoded)
    for cand in candidates:
        if _JWT_TOKEN_RE.search(cand) or _MATRIX_TOKEN_RE.search(cand):
            return True
        try:
            parsed = urlparse(cand)
        except ValueError:
            return True
        if _query_blob_has_sensitive(parsed.query) or _query_blob_has_sensitive(parsed.fragment):
            return True
        # Inspect nested `url=` targets (e.g. Exchange Safe Links).
        for k, v in parse_qsl(parsed.query, keep_blank_values=True):
            if k.lower() in {"url", "u", "redirect", "target"} and v:
                nested = unquote(v)
                if _JWT_TOKEN_RE.search(nested) or _MATRIX_TOKEN_RE.search(nested):
                    return True
                try:
                    np = urlparse(nested)
                except ValueError:
                    return True
                if _query_blob_has_sensitive(np.query) or _query_blob_has_sensitive(np.fragment):
                    return True
    return False


def decode_substack_redirect(url: str) -> str | None:
    """Decode `https://substack.com/redirect/2/<base64-json>` offline."""
    m = _SUBSTACK_REDIRECT_RE.match(url.strip())
    if not m:
        return None
    b64 = m.group(1)
    b64 += "=" * (-len(b64) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(b64).decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(payload, dict):
        return None
    target = str(payload.get("e") or "").strip()
    return target if is_safe_http_url(target) else None


def _strip_query(url: str) -> str:
    parsed = urlparse(url.strip())
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))


def _sanitize_canonical_url(url: str | None) -> str | None:
    if not url:
        return None
    clean = url.strip()
    if not is_safe_http_url(clean):
        return None
    if _url_has_sensitive_material(clean):
        return None
    return clean


def _is_matrix_host(hostname: str) -> bool:
    host = hostname.strip().lower()
    return host == "matrix.ms.com" or host.endswith(".matrix.ms.com")


def extract_canonical_url(links: list[str], *, from_email: str = "") -> str | None:
    """Extract a clean, token-free canonical `https://` post URL from email links."""
    low_from = from_email.strip().lower()

    # 1. Substack: decode redirect/2 preferring `/p/<slug>`, stripping all query params.
    if "substack.com" in low_from or any("substack.com/redirect/2/" in u for u in links):
        for raw in links:
            decoded = decode_substack_redirect(raw)
            if not decoded:
                continue
            try:
                parsed = urlparse(decoded)
            except ValueError:
                continue
            if "/p/" in parsed.path and not parsed.path.rstrip("/").endswith("/subscribe"):
                cand = _sanitize_canonical_url(_strip_query(decoded))
                if cand:
                    return cand
        # Fallback: Substack app-link/post keeping ONLY publication_id and post_id (drops token=JWT).
        for raw in links:
            try:
                parsed = urlparse(raw.strip())
            except ValueError:
                continue
            if (
                parsed.hostname or ""
            ).lower() == "substack.com" and parsed.path == "/app-link/post":
                qs = dict(parse_qsl(parsed.query))
                pub_id = qs.get("publication_id", "").strip()
                post_id = qs.get("post_id", "").strip()
                if pub_id.isdigit() and post_id.isdigit():
                    rebuilt = urlunparse(
                        (
                            "https",
                            "substack.com",
                            "/app-link/post",
                            "",
                            urlencode([("publication_id", pub_id), ("post_id", post_id)]),
                            "",
                        )
                    )
                    cand = _sanitize_canonical_url(rebuilt)
                    if cand:
                        return cand

    # 2. Sell-side Matrix portal links: strict host boundary + strip per-recipient `?t=...` token.
    if "morganstanley.com" in low_from or any("matrix.ms.com" in u for u in links):
        for raw in links:
            try:
                parsed = urlparse(raw.strip())
            except ValueError:
                continue
            if _is_matrix_host(parsed.hostname or "") and "/eqr/article/webapp/" in parsed.path:
                cand = _sanitize_canonical_url(_strip_query(raw))
                if cand:
                    return cand

    return None


def scrub_sensitive_tokens(text: str) -> str:
    """Linear-time fail-closed scrubber removing subscriber JWTs and auth-bearing URLs."""

    def _replace_url(match: re.Match[str]) -> str:
        url = match.group(0)
        return "[redacted-auth-link]" if _url_has_sensitive_material(url) else url

    redacted = _URL_TOKEN_RE.sub(_replace_url, text)
    redacted = _JWT_TOKEN_RE.sub("[redacted-token]", redacted)
    return redacted


def clean_newsletter_html(raw_html: str, *, from_email: str = "") -> CleanedNewsletter:
    """Convert raw newsletter HTML into scrubbed Markdown and extract a clean canonical URL."""
    parser = _NewsletterHTMLParser()
    parser.feed(raw_html or "")
    parser.close()

    text = "".join(parser.chunks)
    text = _INVISIBLE_PADDING_RE.sub(" ", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n[ \t]+", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    text = scrub_sensitive_tokens(text)

    canonical = extract_canonical_url(parser.links, from_email=from_email)
    return CleanedNewsletter(
        body_md=text,
        canonical_url=canonical,
        image_count=parser.image_count,
        char_count=len(text),
    )
