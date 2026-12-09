"""Price book: per-token API rates and subscription prices, with built-in defaults, a refreshable remote snapshot
and local overrides.

Priority (highest first): `<data-dir>/prices.local.json` (yours) → `<data-dir>/prices.json` (snapshot fetched with
`rota prices update`) → BUILTIN below. Rates are USD per 1M tokens: input, output, cache read, cache write
(5-minute TTL), cache write (1-hour TTL). Model lookup is longest-prefix, so `claude-opus-5-5-20270101` finds
`claude-opus-5-5` and an unknown `gpt-7-x` falls back to the `gpt` row.
"""

from __future__ import annotations

import json
import os
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

RATE_KEYS = ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h")
DEFAULT_URL = "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
STALE_AFTER = 7 * 86400

# Fallback rates (USD per 1M tokens). Claude: platform.claude.com (2026-10). OpenAI/Gemini: public trackers (2026-10).
BUILTIN = {
    "claude-fable-5-1": (10.0, 50.0, 0.25, 12.5, 20.0),
    "claude-fable-5": (10.0, 50.0, 1.0, 12.5, 20.0),
    "claude-opus-5-5": (4.0, 20.0, 0.20, 5.0, 8.0),
    "claude-opus-5": (5.0, 25.0, 0.50, 6.25, 10.0),
    "claude-opus-4": (5.0, 25.0, 0.50, 6.25, 10.0),
    "claude-sonnet-5-5": (2.0, 10.0, 0.20, 2.5, 4.0),
    "claude-sonnet-5": (2.0, 10.0, 0.20, 2.5, 4.0),
    "claude-sonnet-4": (3.0, 15.0, 0.30, 3.75, 6.0),
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125, 0.20),
    "claude-haiku-4": (1.0, 5.0, 0.10, 1.25, 2.0),
    "claude": (4.0, 20.0, 0.20, 5.0, 8.0),
    "gpt-6-astra": (10.0, 50.0, 1.0, 0.0, 0.0),
    "gpt-6.1-sol": (2.0, 10.0, 0.20, 0.0, 0.0),
    "gpt-6-sol": (2.0, 10.0, 0.20, 0.0, 0.0),
    "gpt-6-luna": (0.10, 0.50, 0.01, 0.0, 0.0),
    "gpt-5.6-luna": (0.20, 1.20, 0.02, 0.0, 0.0),
    "gpt-5": (1.25, 10.0, 0.125, 0.0, 0.0),
    "gpt": (1.25, 10.0, 0.125, 0.0, 0.0),
    "gemini-4-argon": (2.0, 10.0, 0.10, 0.0, 0.0),
    "gemini-3.8-flash": (0.75, 3.75, 0.075, 0.0, 0.0),
    "gemini-3.5-flash-lite": (0.30, 2.50, 0.03, 0.0, 0.0),
    "gemini-3.5-flash": (1.50, 9.0, 0.15, 0.0, 0.0),
    "gemini-3.1-pro": (2.0, 12.0, 0.20, 0.0, 0.0),
    "gemini-3-flash": (0.50, 3.0, 0.05, 0.0, 0.0),
    "gemini-2.5-pro": (1.25, 10.0, 0.125, 0.0, 0.0),
    "gemini": (1.50, 9.0, 0.15, 0.0, 0.0),
}
# Subscription prices, USD per month: ("provider", "plan badge") → price. Used as the "paid" denominator.
BUILTIN_PLANS = {
    "claude:Pro": 20.0,
    "claude:Max": 100.0,  # formerly Max 5x
    "claude:Ultra": 200.0,  # formerly Max 20x (renamed 2026-10-30)
    "claude:Max 5x": 100.0,  # old badge names, kept for price books written before the rename
    "claude:Max 20x": 200.0,
    "codex:Plus": 20.0,
    "codex:Pro": 200.0,
    "codex:Pro-": 100.0,
    "codex:Pro+": 500.0,
    "codex:Pro $100": 100.0,
    "codex:Pro $200": 200.0,
    "codex:Pro $500": 500.0,
    "codex:Team": 30.0,
    "agy:Plus": 4.99,
    "agy:Pro": 19.99,
    "agy:Ultra-": 99.99,
    "agy:Ultra Lite": 99.99,  # paidTier id g1-ultra-lite-tier (5x Pro limits)
    "agy:Ultra": 199.99,  # paidTier id g1-ultra-tier (20x Pro limits)
}
PLAN_KEY_ALIASES = {
    "codex:Pro+": "codex:Pro $500",
    "codex:Pro $500": "codex:Pro+",
    "codex:Pro-": "codex:Pro $100",
    "codex:Pro $100": "codex:Pro-",
    "agy:Ultra-": "agy:Ultra Lite",
    "agy:Ultra Lite": "agy:Ultra-",
    "codex:Education": "codex:Edu",
    "codex:Edu": "codex:Education",
    "codex:Ent": "codex:Enterprise",
    "codex:Enterprise": "codex:Ent",
    "codex:Biz": "codex:Business",
    "codex:Business": "codex:Biz",
}
FAMILIES = ("claude", "gpt", "gemini")


def from_litellm(table: dict) -> dict[str, tuple]:
    """LiteLLM's model_prices_and_context_window.json → {bare model id: rates per 1M}. Bare ids win over
    provider-prefixed duplicates (`gemini/gemini-4-argon`, `anthropic.claude-opus-5-5`, `azure/gpt-6-astra`)."""
    out: dict[str, tuple] = {}
    prefixed: dict[str, tuple] = {}
    for key, entry in table.items():
        if not isinstance(entry, dict) or "input_cost_per_token" not in entry:
            continue
        bare = key.rsplit("/", 1)[-1]
        bare = (
            bare.split(".", 1)[1]
            if bare.startswith(("anthropic.", "global.", "us.", "eu.")) and "claude" in bare
            else bare
        )
        if not bare.startswith(FAMILIES):
            continue

        def per_m(name):
            value = entry.get(name)
            return round(float(value) * 1_000_000, 6) if isinstance(value, (int, float)) else 0.0

        rates = (
            per_m("input_cost_per_token"),
            per_m("output_cost_per_token"),
            per_m("cache_read_input_token_cost"),
            per_m("cache_creation_input_token_cost"),
            per_m("cache_creation_input_token_cost_above_1hr") or per_m("cache_creation_input_token_cost"),
        )
        if key == bare:
            out[bare] = rates
        else:
            prefixed.setdefault(bare, rates)
    for bare, rates in prefixed.items():
        out.setdefault(bare, rates)
    return out


@dataclass
class PriceBook:
    rates: dict[str, tuple] = field(default_factory=dict)  # effective table
    origin: dict[str, str] = field(default_factory=dict)  # model id → "local" | "snapshot" | "built-in"
    plans: dict[str, float] = field(default_factory=dict)
    fetched_at: float | None = None  # snapshot timestamp
    source: str = ""

    @classmethod
    def load(cls, directory: Path | None) -> PriceBook:
        book = cls(dict(BUILTIN), {k: "built-in" for k in BUILTIN}, dict(BUILTIN_PLANS))
        if directory is None:
            return book
        snapshot = _read_json(Path(directory) / "prices.json")
        if snapshot:
            book.fetched_at = snapshot.get("fetched_at")
            book.source = str(snapshot.get("source") or "snapshot")
            for model, rates in (snapshot.get("models") or {}).items():
                book._set(model, rates, "snapshot")
        local = _read_json(Path(directory) / "prices.local.json")
        if local:
            for model, rates in (local.get("models") or {}).items():
                book._set(model, rates, "local")
            for plan, price in (local.get("plans") or {}).items():
                try:
                    pval = float(price)
                except (TypeError, ValueError):
                    continue
                pkey = str(plan)
                book.plans[pkey] = pval
                alias = PLAN_KEY_ALIASES.get(pkey)
                if alias and alias not in (local.get("plans") or {}):
                    book.plans[alias] = pval
        return book

    def _set(self, model, rates, origin):
        try:
            values = tuple(
                float(rates[k]) if isinstance(rates, dict) else float(v)
                for k, v in zip(
                    RATE_KEYS,
                    rates if not isinstance(rates, dict) else [rates.get(k, 0.0) for k in RATE_KEYS],
                )
            )
        except (TypeError, ValueError, KeyError):
            return
        if len(values) == 5:
            self.rates[str(model).lower()] = values
            self.origin[str(model).lower()] = origin

    def match(self, model: str) -> str | None:
        model = (model or "").lower()
        best = ""
        for key in self.rates:
            if model.startswith(key) and len(key) > len(best):
                best = key
        return best or None

    def rates_for(self, model: str):
        key = self.match(model)
        return self.rates[key] if key else None

    def cost(
        self, model, input_tokens, output_tokens, cache_read=0.0, cache_write_5m=0.0, cache_write_1h=0.0
    ) -> float:
        rates = self.rates_for(model)
        if rates is None:
            return 0.0
        p_in, p_out, p_read, p_w5, p_w1 = rates
        return (
            input_tokens * p_in
            + output_tokens * p_out
            + cache_read * p_read
            + cache_write_5m * p_w5
            + cache_write_1h * p_w1
        ) / 1_000_000

    def split(
        self, model, input_tokens, output_tokens, cache_read=0.0, cache_write_5m=0.0, cache_write_1h=0.0
    ):
        """(generation USD, cache-read USD): what the model actually produced/ingested vs re-read context."""
        rates = self.rates_for(model)
        if rates is None:
            return 0.0, 0.0
        p_in, p_out, p_read, p_w5, p_w1 = rates
        generation = (
            input_tokens * p_in + output_tokens * p_out + cache_write_5m * p_w5 + cache_write_1h * p_w1
        ) / 1e6
        return generation, cache_read * p_read / 1e6

    def plan_price(self, provider: str, plan: str) -> float | None:
        return self.plans.get(f"{provider}:{plan}")

    def describe(self, models=(), now: float | None = None) -> str:
        """One line for the UI: where the rates in use come from and how old the snapshot is."""
        now = now or time.time()
        origins = (
            {self.origin.get(self.match(m) or "", "unknown") for m in models}
            if models
            else set(self.origin.values())
        )
        if self.fetched_at:
            age = now - self.fetched_at
            when = (
                f"{int(age // 86400)} days ago"
                if age >= 172800
                else "1 day ago"
                if age >= 86400
                else f"{int(age // 3600)}h ago"
            )
            label = f"API rates from {self.source or 'saved prices'} · fetched {when}"
            if age > STALE_AFTER:
                label += " → run rota prices update"
        else:
            label = "Built-in API rates → run rota prices update"
        if "local" in origins:
            label += " · includes custom rates"
        if models and "built-in" in origins and self.fetched_at:
            label += " · some models use built-in rates"
        return label


def _read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def update(directory: Path, url: str = DEFAULT_URL, timeout: float = 20.0) -> tuple[int, float]:
    """Fetch the public LiteLLM price table and store a slim snapshot. Returns (models stored, fetched_at)."""
    request = urllib.request.Request(url, headers={"User-Agent": "rota"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        table = json.loads(response.read().decode("utf-8"))
    models = {model: dict(zip(RATE_KEYS, rates)) for model, rates in from_litellm(table).items()}
    if not models:
        raise ValueError("no usable model prices in the fetched table")
    directory.mkdir(parents=True, exist_ok=True)
    now = time.time()
    payload = {"fetched_at": now, "source": "LiteLLM", "url": url, "models": models}
    tmp = directory / "prices.json.tmp"
    tmp.write_text(json.dumps(payload, indent=1, sort_keys=True))
    os.replace(tmp, directory / "prices.json")
    return len(models), now


def set_override(directory: Path, model: str, rates, plan: str | None = None, price: float | None = None):
    """Write one model rate row or one plan price into prices.local.json."""
    path = directory / "prices.local.json"
    data = _read_json(path) or {}
    if model and rates:
        data.setdefault("models", {})[model] = dict(zip(RATE_KEYS, [float(r) for r in rates]))
    if plan and price is not None:
        data.setdefault("plans", {})[plan] = float(price)
    directory.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1, sort_keys=True))
