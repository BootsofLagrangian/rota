"""The Next panel: what happens next across every account on the board, in time order.

The cards answer "how full is each account"; nothing on them says which reset, expiry or empty window comes
first. Facts about one account live in its details dialog (`i`)."""

from __future__ import annotations

import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from rich.text import Text
from textual.widget import Widget

from .cards import CardData, current_forecast, join_lines
from .pulse_view import _wrap_alert
from .text import _int_pct, countdown, fit, provider_color, usage_color, window_label
from .theme import FG, LINE, MUTED, PANEL, SOFT, WARN

NAMES = {"claude": "Claude", "codex": "Codex", "agy": "Antigravity"}
SAME_RESET_S = 120  # windows of one account that reset within this span are one event
EXPIRES_SOON_S = 48 * 3600
BILLED_LATELY_S = 30 * 60


@dataclass(frozen=True)
class Event:
    at: float
    provider: str
    slot: str
    what: str
    used: float | None = None  # current usage of the window the event is about
    urgent: bool = False
    rough: bool = False  # an estimate, marked with the board's `~`


def upcoming(cards: Iterable[CardData], now: float) -> list[Event]:
    """Resets of windows in use, windows that fill up before their reset, and coupon expiries."""
    out: list[Event] = []
    for data in cards:
        a = data.account
        if a.disabled:
            continue
        resets: list[tuple[float, list[str], float]] = []
        for i, w in enumerate(a.windows):
            if not w.used or w.resets_at is None or w.resets_at <= now:
                continue
            minutes = current_forecast(data, i, now).minutes
            full_at = None if minutes is None else max(now, (data.built_at or now) + minutes * 60)
            if w.used < 100 and full_at is not None and full_at < w.resets_at:
                out.append(
                    Event(full_at, a.provider, a.slot, f"{window_label(w)} at 100%", w.used, True, True)
                )
            for n, (at, names, used) in enumerate(resets):
                if abs(at - w.resets_at) <= SAME_RESET_S:
                    resets[n] = (min(at, w.resets_at), [*names, window_label(w)], max(used, w.used))
                    break
            else:
                resets.append((w.resets_at, [window_label(w)], w.used))
        for at, names, used in resets:
            verb = "reset" if len(names) > 1 else "resets"
            out.append(Event(at, a.provider, a.slot, f"{', '.join(names)} {verb}", used))
        for b in a.benefits:
            if b.expires_at is None or b.expires_at <= now:
                continue
            count = b.value.split(" ")[0]
            if count == "0":
                continue
            what = "coupon expires" if count == "1" else f"first of {count} coupons expires"
            out.append(
                Event(b.expires_at, a.provider, a.slot, what, urgent=b.expires_at - now <= EXPIRES_SOON_S)
            )
    return sorted(out, key=lambda e: (e.at, e.provider, e.slot))


def attention(misbilled: dict, stale: dict, now: float, width: int) -> list[Text]:
    """Work still going to the login used before a switch: only a restart of those sessions fixes it.

    Billing records outlive the sessions behind them, so they count only while such a session is running or was
    billed lately."""
    rows: list[Text] = []
    for provider in dict.fromkeys([*misbilled, *stale]):
        row = Text(NAMES.get(provider, provider), style=provider_color(provider))
        mb = misbilled.get(provider)
        if (
            mb is not None
            and provider not in stale
            and now - max(t for _, _, t in mb.billed) > BILLED_LATELY_S
        ):
            mb = None
        if mb is not None:
            total = sum(n for _, n, _ in mb.billed)
            slots = ", ".join(label.split(" ")[0] for label, _, _ in mb.billed)
            row.append(f" {total} requests from old sessions billed to {slots}", style=WARN)
        elif provider == "codex" and provider in stale:  # the others pick up the new login by themselves
            n = len(stale[provider].procs)
            row.append(f" {n} session{'s' if n > 1 else ''} opened before the switch", style=WARN)
        else:
            continue
        row.append(" → restart them", style=SOFT)
        rows.extend(_wrap_alert(row, width))
    return rows


def _when(event: Event, now: float) -> str:
    return ("~" if event.rough else "") + countdown(event.at - now)


def _clock(event: Event, now: float) -> str:
    at = datetime.fromtimestamp(event.at)
    return f"{at:%H:%M}" if at.date() == datetime.fromtimestamp(now).date() else f"{at:%m/%d %H:%M}"


def event_lines(events: list[Event], width: int, height: int, now: float) -> list[Text]:
    """One row per event on a shared grid, flowing into a second and third column when the panel is wide."""
    if not events:
        return [fit(Text("Nothing resets or expires soon", style=MUTED), width)]
    who = [f"{NAMES.get(e.provider, e.provider)} #{e.slot}" for e in events]
    w_when = max(len(_when(e, now)) for e in events)
    w_clock = max(len(_clock(e, now)) for e in events)
    w_who = max(Text(t).cell_len for t in who)
    w_what = max(Text(e.what).cell_len for e in events)
    natural = w_when + 2 + w_clock + 2 + w_who + 2 + w_what + 2 + 4
    if natural > width:
        natural -= w_clock + 2
        w_clock = 0
    if natural > width:
        w_what = max(8, w_what - (natural - width))
        natural = width
    cols = max(1, min(3, (width + 4) // (natural + 4)))
    room = max(1, height) * cols
    shown = events if len(events) <= room else events[: room - 1]
    cells = []
    for e, name in zip(shown, who):
        cell = fit(Text(_when(e, now), style=FG), w_when, "right") + Text("  ")
        if w_clock:
            cell += fit(Text(_clock(e, now), style=MUTED), w_clock, "right") + Text("  ")
        cell += fit(Text(name, style=provider_color(e.provider)), w_who) + Text("  ")
        cell += fit(Text(e.what, style=WARN if e.urgent else SOFT), w_what) + Text("  ")
        used = "" if e.used is None else f"{_int_pct(e.used)}%"
        cell += fit(Text(used, style=MUTED if e.used is None else usage_color(e.used)), 4, "right")
        cells.append(fit(cell, natural))
    if len(shown) < len(events):
        cells.append(fit(Text(f"+{len(events) - len(shown)} later", style=MUTED), natural))
    rows = -(-len(cells) // cols)
    lines = []
    for r in range(rows):
        line = Text("    ").join(cells[r::rows])
        lines.append(fit(line, width))
    return lines


class NextPanel(Widget):
    DEFAULT_CSS = f"""
    NextPanel {{ padding: 0 1; background: {PANEL}; border: round {LINE};
                 border-title-color: {FG}; border-title-style: bold; border-subtitle-color: {MUTED}; }}
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.border_title = " Next "
        self.border_subtitle = " i account details "

    def lines(self, width: int, height: int) -> list[Text]:
        app, now = self.app, time.time()
        providers = [s.provider for s in app.visible_states()]
        ins = app.pulse.insights if app.pulse is not None else None
        misbilled = ins.misbilled if ins is not None else {}
        rows = attention(
            {p: misbilled[p] for p in providers if misbilled.get(p) is not None},
            {p: app.stale[p] for p in providers if app.stale.get(p) is not None},
            now,
            width,
        )[: max(0, height - 1)]
        events = upcoming((d for p in providers for d in app.data.get(p, ())), now)
        return rows + event_lines(events, width, height - len(rows), now)

    def render(self):
        return join_lines(
            self.lines(max(20, self.content_size.width or 40), max(1, self.content_size.height))
        )
