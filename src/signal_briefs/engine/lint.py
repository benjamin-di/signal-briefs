"""Stdlib HTML/CSS email linter: structural checks + light/dark CSS cascade + WCAG contrast."""

from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser

_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_STYLE_TAG_RE = re.compile(r"<style\b[^>]*>([\s\S]*?)</style>", re.IGNORECASE)
_DARK_MEDIA_RE = re.compile(
    r"@media\s*\([^)]*prefers-color-scheme\s*:\s*dark[^)]*\)\s*\{",
    re.IGNORECASE,
)
_HEX_RE = re.compile(r"^#([0-9a-f]{3}|[0-9a-f]{6})$", re.IGNORECASE)
_RGB_RE = re.compile(
    r"^rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})(?:\s*,\s*([0-9.]+))?\s*\)$",
    re.IGNORECASE,
)
_FONT_PX_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*px", re.IGNORECASE)

_NAMED_COLORS: dict[str, tuple[int, int, int, float]] = {
    "white": (255, 255, 255, 1.0),
    "black": (0, 0, 0, 1.0),
    "transparent": (0, 0, 0, 0.0),
}


@dataclass(frozen=True)
class _CssRule:
    tag: str | None
    classes: frozenset[str]
    specificity: int
    order: int
    decls: dict[str, tuple[str, bool]]


@dataclass(frozen=True)
class _NodeState:
    tag: str
    bg: tuple[int, int, int]
    color: tuple[int, int, int]
    font_px: float
    bold: bool
    hidden: bool


def _parse_color(raw: str) -> tuple[int, int, int, float] | None:
    val = raw.strip().lower()
    if not val:
        return None
    if val in _NAMED_COLORS:
        return _NAMED_COLORS[val]
    # Handle shorthand like "#fff none" or "rgb(1,2,3) no-repeat"
    m_hex = re.search(r"#[0-9a-f]{3,6}\b", val)
    if m_hex and _HEX_RE.match(m_hex.group(0)):
        h = m_hex.group(0)[1:]
        if len(h) == 3:
            return (int(h[0] * 2, 16), int(h[1] * 2, 16), int(h[2] * 2, 16), 1.0)
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), 1.0)
    m_rgb = _RGB_RE.match(val)
    if m_rgb:
        r, g, b = int(m_rgb.group(1)), int(m_rgb.group(2)), int(m_rgb.group(3))
        a = float(m_rgb.group(4)) if m_rgb.group(4) is not None else 1.0
        return (min(255, r), min(255, g), min(255, b), max(0.0, min(1.0, a)))
    return None


def _blend(fg: tuple[int, int, int, float], bg: tuple[int, int, int]) -> tuple[int, int, int]:
    a = fg[3]
    if a >= 0.999:
        return (fg[0], fg[1], fg[2])
    return (
        round(fg[0] * a + bg[0] * (1.0 - a)),
        round(fg[1] * a + bg[1] * (1.0 - a)),
        round(fg[2] * a + bg[2] * (1.0 - a)),
    )


def _luminance(rgb: tuple[int, int, int]) -> float:
    def _chan(c: int) -> float:
        s = c / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    return 0.2126 * _chan(rgb[0]) + 0.7152 * _chan(rgb[1]) + 0.0722 * _chan(rgb[2])


def _contrast_ratio(c1: tuple[int, int, int], c2: tuple[int, int, int]) -> float:
    l1, l2 = _luminance(c1), _luminance(c2)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def _parse_decls(block: str) -> dict[str, tuple[str, bool]]:
    out: dict[str, tuple[str, bool]] = {}
    for item in block.split(";"):
        if ":" not in item:
            continue
        prop, val = item.split(":", 1)
        prop_k = prop.strip().lower()
        val_s = val.strip()
        if not prop_k or not val_s:
            continue
        important = False
        if re.search(r"!important\s*$", val_s, re.IGNORECASE):
            important = True
            val_s = re.sub(r"!important\s*$", "", val_s, flags=re.IGNORECASE).strip()
        out[prop_k] = (val_s, important)
    return out


def _extract_dark_rules(html: str) -> list[_CssRule]:
    rules: list[_CssRule] = []
    order = 0
    for style_m in _STYLE_TAG_RE.finditer(html):
        css = re.sub(r"/\*[\s\S]*?\*/", "", style_m.group(1))
        pos = 0
        while True:
            m = _DARK_MEDIA_RE.search(css, pos)
            if not m:
                break
            start = m.end()
            depth = 1
            i = start
            while i < len(css) and depth > 0:
                if css[i] == "{":
                    depth += 1
                elif css[i] == "}":
                    depth -= 1
                i += 1
            body = css[start : i - 1]
            pos = i
            for rule_m in re.finditer(r"([^{}]+)\{([^{}]*)\}", body):
                sel_list = rule_m.group(1).strip()
                decls = _parse_decls(rule_m.group(2))
                if not decls:
                    continue
                for raw_sel in sel_list.split(","):
                    sel = raw_sel.strip()
                    if not sel or " " in sel or ">" in sel or ":" in sel:
                        continue
                    parts = sel.split(".")
                    tag = parts[0].lower() if parts[0] else None
                    classes = frozenset(p for p in parts[1:] if p)
                    spec = len(classes) * 10 + (1 if tag else 0)
                    order += 1
                    rules.append(_CssRule(tag, classes, spec, order, decls))
    return rules


def _match_rules(rules: list[_CssRule], tag: str, classes: frozenset[str]) -> list[_CssRule]:
    matched = [
        r
        for r in rules
        if (r.tag is None or r.tag == tag) and (not r.classes or r.classes <= classes)
    ]
    matched.sort(key=lambda r: (r.specificity, r.order))
    return matched


class _DomContrastAuditor(HTMLParser):
    def __init__(self, *, dark_rules: list[_CssRule], dark_mode: bool) -> None:
        super().__init__(convert_charrefs=True)
        self._dark_rules = dark_rules
        self._dark_mode = dark_mode
        default_bg = (24, 26, 29) if dark_mode else (255, 255, 255)
        default_fg = (232, 234, 237) if dark_mode else (32, 37, 42)
        self._stack: list[_NodeState] = [
            _NodeState("root", default_bg, default_fg, 14.5, False, False)
        ]
        self.issues: list[str] = []
        self._seen_issues: set[str] = set()

    def _record(self, msg: str) -> None:
        if msg not in self._seen_issues:
            self._seen_issues.add(msg)
            self.issues.append(msg)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        parent = self._stack[-1]
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        classes = frozenset(attr_map.get("class", "").split())
        inline = _parse_decls(attr_map.get("style", ""))

        hidden = parent.hidden or tag_l in {"head", "style", "script", "title"}
        disp = inline.get("display", ("", False))[0].lower()
        if disp == "none":
            hidden = True
        if inline.get("max-height", ("", False))[0].strip() in {"0", "0px"}:
            hidden = True

        # Combine inline + dark-mode CSS rules (CSS !important overrides non-important inline).
        effective: dict[str, tuple[str, bool]] = dict(inline)
        if self._dark_mode:
            for rule in _match_rules(self._dark_rules, tag_l, classes):
                for prop, (val, imp) in rule.decls.items():
                    existing = effective.get(prop)
                    if existing is None or (imp and not existing[1]) or imp:
                        effective[prop] = (val, imp)

        bg = parent.bg
        raw_bg = effective.get("background-color", effective.get("background"))
        if raw_bg:
            parsed_bg = _parse_color(raw_bg[0])
            if parsed_bg is not None and parsed_bg[3] > 0.0:
                bg = _blend(parsed_bg, parent.bg)

        # Flag elements that explicitly declare a light background without dark-mode override.
        if self._dark_mode and not hidden:
            inline_bg = inline.get("background-color", inline.get("background"))
            if inline_bg:
                parsed_in = _parse_color(inline_bg[0])
                if (
                    parsed_in is not None
                    and parsed_in[3] > 0.5
                    and _luminance(_blend(parsed_in, (255, 255, 255))) > 0.65
                    and _luminance(bg) > 0.65
                ):
                    self._record(f"dark_unthemed_light_bg:{tag_l}({inline_bg[0]})")

        color = parent.color
        raw_col = effective.get("color")
        if raw_col:
            parsed_col = _parse_color(raw_col[0])
            if parsed_col is not None and parsed_col[3] > 0.0:
                color = _blend(parsed_col, bg)

        font_px = parent.font_px
        raw_fs = effective.get("font-size")
        if raw_fs:
            m_fs = _FONT_PX_RE.search(raw_fs[0])
            if m_fs:
                font_px = float(m_fs.group(1))

        bold = parent.bold or tag_l in {"b", "strong", "h1", "h2", "h3", "th"}
        raw_fw = effective.get("font-weight")
        if raw_fw:
            fw = raw_fw[0].lower()
            bold = fw in {"bold", "600", "700", "800", "900"}

        state = _NodeState(tag_l, bg, color, font_px, bold, hidden)
        if tag_l not in {"br", "hr", "img", "meta", "link", "input"}:
            self._stack.append(state)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        for idx in range(len(self._stack) - 1, 0, -1):
            if self._stack[idx].tag == tag_l:
                del self._stack[idx:]
                break

    def handle_data(self, data: str) -> None:
        cur = self._stack[-1]
        if cur.hidden:
            return
        text = " ".join(data.split())
        if len(text) < 2 or text in {"·", "—", "↗", "→", "↑", "↓", "•"}:
            return
        ratio = _contrast_ratio(cur.color, cur.bg)
        is_large = cur.font_px >= 18.0 or (cur.bold and cur.font_px >= 14.0)
        threshold = 3.0 if is_large else 4.5
        if ratio < threshold:
            mode = "dark" if self._dark_mode else "light"
            sample = text[:28]
            self._record(
                f"{mode}_low_contrast:{cur.tag}({ratio:.2f}:1<{threshold:.1f}:1 '{sample}')"
            )


def lint_email_html(html: str, *, require_footer: bool = True) -> list[str]:
    """Return structural, dark-mode, and WCAG contrast issues for a rendered email HTML doc."""
    raw = (html or "").strip()
    if not raw:
        return ["empty_html"]

    issues: list[str] = []
    if "<!--" in _HTML_COMMENT_RE.sub("", raw):
        issues.append("unclosed_html_comment")
    if "prefers-color-scheme:dark" not in raw.replace(" ", "").lower():
        issues.append("missing_dark_mode_css")
    if "<!--[if mso]>" not in raw:
        issues.append("missing_mso_wrapper")
    if require_footer and "<!-- BRIEFS_FOOTER -->" not in raw and "briefs-footer" not in raw:
        issues.append("missing_footer_or_slot")

    dark_rules = _extract_dark_rules(raw)
    for dark_mode in (False, True):
        auditor = _DomContrastAuditor(dark_rules=dark_rules, dark_mode=dark_mode)
        auditor.feed(raw)
        auditor.close()
        issues.extend(auditor.issues)
    return issues
