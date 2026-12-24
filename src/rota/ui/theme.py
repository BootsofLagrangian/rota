"""Palette, layout constants and plan badges shared by every board module."""

from __future__ import annotations

import re

# ── palette (4-layer semantic system · dual-verified for 24-bit Truecolor & tmux-256color) ─────────────
BG, PANEL, RAISED = "#0b0e14", "#10141b", "#171d27"
FG, SOFT, MUTED = "#e8edf4", "#b4bdcb", "#7d8799"
TRACK, LINE, CAP = "#303846", "#262e3b", "#455268"
# CVD-safe status scale (seafoam-teal carries strong blue S-cone signal for Deuteranopia/Protanopia):
OK_BAR, OK, WARN, BAD = "#2eb8ac", "#3ecf8e", "#f5be41", "#ff5964"
ACCENT, PULSE_GOLD, RHYTHM_TICK = "#8b95ff", "#f5d487", "#7dc4e4"
COLORS = {"claude": "#e0825a", "codex": "#4fd1b5", "agy": "#7fb3ff"}
FAMILY_DIM = {"claude": "#9c523e", "codex": "#165752", "agy": "#4a5378"}
ALERT_BAD = "bold #ffe4e6 on #87262c"
ALERT_WARN = "bold #fff0ad on #785c22"
ALERT_OK = "bold #d4fff3 on #1b7862"
ALERT_ROUTE = "bold #e3eeff on #295a96"

# window key → (regular label, dense label)
PROVIDER_TITLES = {"claude": "Claude", "codex": "Codex", "agy": "Antigravity"}

LABELS = {
    "fiveHour": ("5 hour", "5h"),
    "sevenDay": ("Weekly", "7d"),
    "weekly": ("Weekly", "7d"),
    "gemini-5h": ("Gemini 5h", "Gem 5h"),
    "gemini-weekly": ("Gemini weekly", "Gem 7d"),
    "3p-5h": ("Claude/GPT 5h", "C/G 5h"),
    "3p-weekly": ("Claude/GPT weekly", "C/G 7d"),
    "gemini-models": ("Gemini 5h", "Gem 5h"),  # the shared Google-model pool; a 5-hour window
}
# One glyph per coupon/credit fact (all single-cell in Rich): ¤ balance, ⟲ reset coupons, + extra usage, ◈ included.
GLYPH = {
    "Credits": "¤",
    "Credit status": "¤",
    "Reset coupons": "⟲",
    "Extra usage": "+",
    "Included credits": "◈",
}
# Benefit rows share the label column with quota windows; avoid the word "reset" there (it names the countdown).
BENEFIT_LABEL = {
    "Credits": "¤ Credits",
    "Reset coupons": "⟲ Coupons",
    "Extra usage": "+ Extra",
    "Included credits": "◈ Included",
    "Credit status": "¤ Credit",
    "Gemini models": "Gemini",
    "Gemini pool covers": "Gemini covers",
    "Claude and GPT models": "Claude/GPT covers",
}
RATIO = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)")
# roomy = compact lines plus coupon/credit/plan rows and breathing room; it soaks up spare height in a row.
DENSITIES = ("full", "roomy", "compact", "dense", "micro")
MIN_INNER = {"full": 66, "roomy": 44, "compact": 44, "dense": 24, "micro": 16}
MICRO_NAME = 12  # longest account name on a one-line micro card
PANEL_MAX = 72  # beyond this a panel column only stretches whitespace; the surplus becomes the Pulse column
PULSE_MIN = 38
COMFORT_INNER = 54  # a card this wide shows every column with a bar of ten cells or more
BELOW_PULSE_WIDTH = 110  # from this width Next and Pulse fit side by side under the cards
BLOCKS = "▁▂▃▄▅▆▇█"


# Two-level family badge scales (1 hue per provider stepped by tier + single antique gold crown for `$500 Pro+`):
# Dual-verified in 24-bit Truecolor AND `tmux-256color` (`bg` 8-bit indices: 95, 131, 23, 29, 60, 24, 136).
BADGE_CLAUDE_LITE = "#f0c7b4 on #7d4a44"  # Claude Pro / Max / Plus (warm rose-clay; 256-idx 217 on 95)
BADGE_CLAUDE_HIGH = "bold #ffe8dc on #9c523e"  # Claude Ultra (rich terracotta; 256-idx 224 on 131)
BADGE_CODEX_LITE = "#a6e3d6 on #165752"  # Codex Edu / Team / Plus / Pro- (deep pine-teal; 256-idx 152 on 23)
BADGE_CODEX_HIGH = "#d4fff3 on #1b7862"  # Codex Pro (crisp viridian; 256-idx 194 on 29)
BADGE_AGY_LITE = "#b8ccf0 on #4a5378"  # AGY Ultra- / Pro / Plus (dusk slate-indigo; 256-idx 153 on 60)
BADGE_AGY_HIGH = "bold #e3eeff on #295a96"  # AGY Ultra (deep celestial cobalt; 256-idx 195 on 24)
BADGE_AGY_STARTER = "#b4c0d8 on #33425f"  # AGY Starter, no paid plan (faded slate; 256-idx bg 59)
BADGE_AGY_SPECIAL = (
    "bold #efe6ff on #6b46a8"  # AGY Special, quota granted without a plan (violet; 256-idx bg 61)
)
BADGE_APEX = "bold #fff0ad on #9e7316"  # $500 Pro+ crown (warm champagne on antique gold; 256-idx 229 on 136)
BADGE_STD = "#e4e4e4 on #3b3e45"  # Fallback neutral pill (256-idx 254 on 237)
BADGE_HIGH = BADGE_AGY_HIGH
BADGE_LITE = BADGE_CODEX_LITE


def plan_badge(provider: str, plan: str | None) -> tuple[str, str]:
    """Return `(compact_label, rich_style)` using each provider family's tinted pill scale (`Pro+` = crown gold)."""
    raw = (plan or "").strip()
    if not raw:
        return "", ""
    short_map = {
        "Pro $500": "Pro+",
        "Pro+": "Pro+",
        "Pro $200": "Pro",
        "Pro $100": "Pro-",
        "Pro-": "Pro-",
        "Ultra Lite": "Ultra-",
        "Ultra-": "Ultra-",
        "Max 20x": "Ultra",
        "Max 5x": "Max",
        "Education": "Edu",
        "Enterprise": "Ent",
        "Business": "Biz",
    }
    label = short_map.get(raw, raw)
    if label == "Pro+":
        return label, BADGE_APEX
    if provider == "claude":
        return label, BADGE_CLAUDE_HIGH if label == "Ultra" else BADGE_CLAUDE_LITE
    if provider == "codex":
        return label, BADGE_CODEX_HIGH if label == "Pro" else BADGE_CODEX_LITE
    if provider == "agy":
        styles = {"Ultra": BADGE_AGY_HIGH, "Special": BADGE_AGY_SPECIAL, "Starter": BADGE_AGY_STARTER}
        return label, styles.get(label, BADGE_AGY_LITE)
    return label, BADGE_STD
