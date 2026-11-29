"""Canonical v2 email design tokens shared by native templates, external shell, and footer."""

from __future__ import annotations

EMAIL_TOKENS: dict[str, str | int] = {
    "font": "font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif;",
    "max_width": 680,
    "bg_light": "#ffffff",
    "bg_dark": "#181a1d",
    "text_light": "#1b1f24",
    "text_dark": "#e8eaed",
    "secondary_light": "#363c44",
    "secondary_dark": "#cfd5de",
    "muted_light": "#62676f",
    "muted_dark": "#9aa1ac",
    "card_bg_light": "#fbfbfc",
    "card_bg_dark": "#22252a",
    "card_border_light": "#e2e6ea",
    "card_border_dark": "#343942",
    "rule_light": "#dce1e5",
    "rule_dark": "#343942",
    "header_rule_light": "#1b1f24",
    "header_rule_dark": "#343942",
    "link_light": "#1a73e8",
    "link_dark": "#7ab4ff",
    "caveat_bg_light": "#fdf6e7",
    "caveat_text_light": "#734b00",
    "caveat_border": "#d9a036",
    "caveat_bg_dark": "#302612",
    "caveat_text_dark": "#f5c451",
    "footer_rule_light": "#cfd4dc",
    "footer_text": "#767d86",
}

CAVEAT_DARK_STYLE = (
    "<style>@media(prefers-color-scheme:dark){"
    ".briefs-caveat{background:#302612!important;color:#f5c451!important;"
    "border-left-color:#d9a036!important}"
    ".briefs-footer{border-top-color:#343942!important;color:#9aa1ac!important}"
    ".briefs-footer a{color:#7ab4ff!important}"
    "}</style>"
)
