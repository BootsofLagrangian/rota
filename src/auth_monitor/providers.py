"""Provider registry. OAuth and credential writes belong to upstream backends."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from importlib.metadata import entry_points
from pathlib import Path
from typing import Protocol

from .models import Account, Benefit, ProviderState, SwitchResult, Window, number, timestamp


class Provider(Protocol):
    id: str
    title: str

    def collect(self) -> ProviderState: ...
    def switch(self, slot: str) -> SwitchResult: ...

    # Optional enrolment contract (used by the board's "add account" flow):
    # `enroll_login(workdir)` returns (argv, extra_env) for an interactive login that writes ONLY into
    # `workdir`, or None when no interactive step is needed. `enroll_register(workdir)` stores that login in
    # the upstream account store and returns a one-line message. The user's active login is never touched.
    def enroll_login(self, workdir: Path) -> tuple[list[str], dict[str, str]] | None: ...
    def enroll_register(self, workdir: Path) -> str: ...


LABELS = {
    "fiveHour": "5 hour",
    "sevenDay": "Weekly",
    "weekly": "Weekly",
    "gemini-5h": "Gemini · 5 hour",
    "gemini-weekly": "Gemini · Weekly",
    "3p-5h": "Claude/GPT · 5 hour",
    "3p-weekly": "Claude/GPT · Weekly",
}


def benefits_from_usage(usage: dict) -> tuple[Benefit, ...]:
    out = []
    coupons = usage.get("resetCredits")
    if isinstance(coupons, dict) and number(coupons.get("available")) is not None:
        value = f"{number(coupons['available']):g} available"
        expiry = timestamp(coupons.get("earliestExpiresAt"))
        if expiry:
            from datetime import datetime

            value += f" · first expiry {datetime.fromtimestamp(expiry):%m/%d %H:%M}"
        out.append(Benefit("Reset coupons", value))
    credits = usage.get("credits")
    if isinstance(credits, dict):
        if credits.get("unlimited") is True:
            out.append(Benefit("Credits", "unlimited (provider response)"))
        elif number(credits.get("balance")) is not None:
            out.append(Benefit("Credits", f"{number(credits['balance']):g}"))
        elif "hasCredits" in credits:
            out.append(
                Benefit("Credits", "available · balance not disclosed" if credits["hasCredits"] else "none")
            )
        if credits.get("limitReached") is True:
            out.append(Benefit("Credit status", "limit reached"))
    allowance = usage.get("creditAllowance")
    if isinstance(allowance, dict):
        parts = [
            f"{label} {number(allowance[key]):g}"
            for key, label in (("remaining", "remaining"), ("used", "used"), ("limit", "limit"))
            if number(allowance.get(key)) is not None
        ]
        if parts:
            out.append(Benefit("Included credits", " / ".join(parts)))
    spend = usage.get("spend")
    if isinstance(spend, dict) and number(spend.get("used")) is not None:
        value = f"{number(spend['used']):g}"
        if number(spend.get("limit")) is not None:
            value += f" / {number(spend['limit']):g}"
        out.append(Benefit("Extra usage", value + f" {spend.get('currency', '')}"))
    return tuple(out)


def parse_account(provider: str, row: dict, now: float) -> Account:
    usage = row.get("usage") or row.get("lastGoodUsage") or {}
    if not isinstance(usage, dict):
        raise ValueError("usage must be an object")
    windows = []
    for key, value in usage.items():
        if not isinstance(value, dict) or key in {"credits", "resetCredits", "creditAllowance", "spend"}:
            continue
        if "pct" not in value and "usedPct" not in value:
            continue
        used = number(value.get("usedPct", value.get("pct")))
        if used is not None and used < 0:
            used = None
        pool = key.split("-", 1)[0] if provider == "agy" else "all"
        windows.append(Window(key, LABELS.get(key, key), used, timestamp(value.get("resetsAt")), pool))
    for scoped in usage.get("scoped", []):
        name = str(scoped.get("name", "unknown"))
        used = number(scoped.get("pct"))
        windows.append(
            Window(
                f"scoped:{name}",
                name,
                used if used is not None and used >= 0 else None,
                timestamp(scoped.get("resetsAt")),
            )
        )
    # Upstream dict order varies (aswap lists weekly before 5h); show short windows first, scoped ones last.
    windows.sort(key=lambda w: (w.key.startswith("scoped:"), not w.key.endswith(("5h", "fiveHour")), w.pool))
    observed = timestamp(row.get("usageFetchedAt", row.get("lastGoodFetchedAt")))
    if observed is None:
        age = number(row.get("usageAgeSeconds"))
        if age is not None and age >= 0:
            observed = now - age
    status = str(row.get("usageStatus", "unavailable"))
    if row.get("quarantined"):
        status = "quarantined"
    api = row.get("authMode") == "api_key" or status == "api_key"
    benefits = benefits_from_usage(usage)
    if api:
        benefits += (Benefit("Auth", "API key · API balance lookup not supported"),)
    slot = str(row["number"])
    return Account(
        provider,
        slot,
        str(row.get("alias") or row.get("email") or f"Account {slot}"),
        f"{row.get('email', '')}|{row.get('organizationUuid', '')}|{api}",
        active=row.get("active") is True,
        status=status,
        observed_at=observed,
        windows=tuple(windows),
        benefits=benefits,
        disabled=row.get("disabled") is True,
        switchable=row.get("switchable", True) is True,
        limited_until=timestamp(row.get("limitedUntil")),
        api_key=api,
    )


def claude_plan(creds: str) -> str:
    """'Ultra' / 'Max' / 'Pro' / 'Team' from the OAuth credential's subscription fields; never the tokens.

    Anthropic renamed the plans on 2026-10-30: Max 20x is Ultra and Max 5x is Max (same prices). The credential
    still carries the old tier ids (`default_claude_max_20x`), so the mapping lives here."""
    try:
        oauth = json.loads(creds or "{}").get("claudeAiOauth") or {}
    except (ValueError, AttributeError):
        return ""
    tier = str(oauth.get("rateLimitTier") or "")
    sub = str(oauth.get("subscriptionType") or "")
    if "ultra" in tier or tier.endswith("_20x") or sub == "ultra":
        return "Ultra"
    if "max" in tier or sub == "max":
        return "Max"
    return sub.title() if sub else ""


def codex_plan(plan_type: str) -> str:
    known = {"pro": "Pro", "plus": "Plus", "team": "Team", "business": "Business", "enterprise": "Enterprise"}
    return known.get((plan_type or "").lower(), (plan_type or "").replace("_", " ").title())


@contextmanager
def environment(**values):
    """Temporarily point an upstream library at another profile directory."""
    saved = {k: os.environ.get(k) for k in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class CCSwapProvider:
    def __init__(self, provider: str):
        self.id = provider
        self.title = "Claude Code" if provider == "claude" else "OpenAI Codex"
        self._backend = None
        # Login CLI and the env var that redirects its config dir; CCSwap's own store ignores this var.
        self.login = (
            (["claude", "auth", "login"], "CLAUDE_CONFIG_DIR")
            if provider == "claude"
            else (["codex", "login"], "CODEX_HOME")
        )

    def enroll_login(self, workdir: Path):
        argv, var = self.login
        return argv, {var: str(workdir)}

    def enroll_register(self, workdir: Path) -> str:
        argv, var = self.login
        with environment(**{var: str(workdir)}):
            if self.id == "claude":
                from claude_swap.switcher import ClaudeAccountSwitcher

                ClaudeAccountSwitcher().add_account(assume_yes=True)
            else:
                from claude_swap.codex import CodexAccountSwitcher

                CodexAccountSwitcher().add_account(assume_yes=True)
        return f"{self.title}: account registered · your active login was not changed"

    @property
    def backend(self):
        if self._backend is None:
            if self.id == "claude":
                from claude_swap.switcher import ClaudeAccountSwitcher

                self._backend = ClaudeAccountSwitcher()
            else:
                from claude_swap.codex import CodexAccountSwitcher

                self._backend = CodexAccountSwitcher()
        return self._backend

    def collect(self) -> ProviderState:
        # Codex list --json only contains account metadata in CCSwap 0.38.0.
        # Use the dashboard snapshot API, which includes actual quota measurements.
        from claude_swap.json_output import account_row

        snap = self.backend.accounts_snapshot()
        plans = self._plans()
        ids = self._account_ids()
        accounts = []
        for a in snap.accounts:
            entry = a.usage
            value = entry.sentinel or (entry.last_good if not entry.last_error else None)
            row = account_row(
                int(a.number),
                a.email,
                a.org_name,
                a.org_uuid,
                a.is_active,
                value,
                usage_fetched_at=entry.fetched_at,
                usage_age_s=entry.age_s,
                last_good_usage=entry.last_good,
                alias=a.alias,
                disabled=a.disabled,
            )
            row.update(switchable=a.switchable, authMode=a.kind)
            account = parse_account(self.id, row, snap.taken_at)
            accounts.append(
                replace(account, plan=plans.get(str(a.number), ""), account_id=ids.get(str(a.number), ""))
            )
        return ProviderState(self.id, self.title, accounts)

    def _account_ids(self) -> dict[str, str]:
        """Codex only: slot → chatgpt account id, read from the stored auth.json copies (never the tokens)."""
        if self.id != "codex":
            return {}
        try:
            data = self.backend._read_sequence()
            out = {}
            for num in data.get("accounts") or {}:
                path = self.backend._credential_path(str(num))
                stored = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
                account_id = (stored.get("tokens") or {}).get("account_id")
                if account_id:
                    out[str(num)] = str(account_id)
            return out
        except Exception:
            return {}

    def _plans(self) -> dict[str, str]:
        """Per-slot subscription labels. Reads CCSwap's own stores; any failure just leaves the badge empty."""
        try:
            if self.id == "claude":
                return {
                    str(num): claude_plan(creds)
                    for num, _email, _org, _uuid, _active, creds, _alias in self.backend._build_accounts_info()
                }
            data = self.backend._read_sequence()
            active = data.get("activeAccountNumber")
            return {
                str(num): codex_plan(
                    self.backend._account_plan(str(num), acct, str(active) if active else None)
                )
                for num, acct in (data.get("accounts") or {}).items()
            }
        except Exception:
            return {}

    def switch(self, slot: str) -> SwitchResult:
        result = self.backend.switch_to(slot, json_output=True)
        switched = result.get("switched") is True
        return SwitchResult(
            switched,
            "Account switched · running CLIs may need a restart."
            if switched
            else "Not switched. Re-check the active account.",
        )


def family(display_name: str) -> str:
    """'Gemini 3.5 Flash (Low)' -> 'Gemini 3.5 Flash'."""
    return display_name.split("(")[0].strip()


def gemini_pools(models: dict, now: float) -> list[Window]:
    """Quota pools shared by Google models, from fetchAvailableModels' per-model quotaInfo.

    Models that report the same remaining fraction and reset time draw from one pool. Only Google-provided
    models are turned into windows here; Claude/GPT quotas come from the quota summary with 5h/weekly detail.
    The pool is a 5-hour window: observed reset stamps sit exactly 5h after the first use and drift at now+5h
    while idle. The API offers no weekly bucket for Gemini.
    """
    pools: dict[tuple[float, str], list[str]] = {}
    for model_id, model in models.items():
        if not isinstance(model, dict):
            continue
        quota = model.get("quotaInfo") or {}
        remaining = number(quota.get("remainingFraction"))
        reset = quota.get("resetTime")
        if remaining is None or not reset or model.get("modelProvider") != "MODEL_PROVIDER_GOOGLE":
            continue
        pools.setdefault((round(remaining, 6), str(reset)), []).append(
            str(model.get("displayName") or model_id)
        )
    windows = []
    for index, ((remaining, reset), names) in enumerate(sorted(pools.items(), key=lambda kv: kv[0][1])):
        families = sorted({family(n) for n in names if n and not n.startswith(("chat_", "tab_"))})
        base = (
            "Gemini" if len(pools) == 1 else families[0] if len(families) == 1 else f"Gemini pool {index + 1}"
        )
        label = f"{base} · 5 hour"
        key = "gemini-models" if len(pools) == 1 else f"gemini-models:{index + 1}"
        used = max(0.0, min(100.0, (1 - remaining) * 100))
        resets_at = timestamp(reset)
        windows.append(
            Window(key, label, used, resets_at if resets_at and resets_at > now else resets_at, "gemini")
        )
    return windows


AGY_UA_VERSION_FALLBACK = "1.4.2"
AGY_VERSION_TTL = 3600  # agy auto-updates in place; re-read the version so the User-Agent follows it
_agy_version: tuple[float, str] | None = None


def agy_version(now: float | None = None) -> str:
    """Installed agy CLI version (`agy --version`), re-read hourly; falls back to a known release."""
    global _agy_version
    now = time.time() if now is None else now
    if _agy_version is None or _agy_version[0] <= now:
        version = ""
        try:
            out = subprocess.run(
                ["agy", "--version"], capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL
            )
            if out.returncode == 0 and out.stdout.strip():
                version = out.stdout.strip().splitlines()[-1].strip()
        except (OSError, subprocess.TimeoutExpired):
            version = ""
        good = version if re.fullmatch(r"\d+(\.\d+)*", version) else AGY_UA_VERSION_FALLBACK
        _agy_version = (now + AGY_VERSION_TTL, good)
    return _agy_version[1]


def agy_rpc(host: str, path: str, body: dict, token: str) -> dict:
    """The call aswap makes, identified as the agy CLI. `daily-cloudcode-pa` (the host agy itself uses) lists
    the Gemini quota group only to a `antigravity/cli/<version>` User-Agent; any other client gets just the
    Claude/GPT group. Verified 2026-10-19 by capturing agy's own `/usage` requests: the UA was the sole
    difference."""
    req = urllib.request.Request(
        f"https://{host}{path}",
        data=json.dumps(body).encode(),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": f"antigravity/cli/{agy_version()}",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


def summary_windows(groups, now: float) -> list[Window]:
    """Quota windows from retrieveUserQuotaSummary groups: `gemini-5h`, `gemini-weekly`, `3p-5h`, `3p-weekly`.

    Each bucket's remainingFraction becomes used %, its resetTime the countdown; the bucket id's prefix is the
    pool. Exactly what agy's `/usage` prints."""
    windows: list[Window] = []
    for group in groups or []:
        if not isinstance(group, dict):
            continue
        name = str(group.get("displayName") or "").replace(" models", "").replace(" Models", "")
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, dict) or not bucket.get("bucketId"):
                continue
            key = str(bucket["bucketId"])
            remaining = number(bucket.get("remainingFraction"))
            used = max(0.0, min(100.0, (1 - remaining) * 100)) if remaining is not None else None
            period = str(bucket.get("window") or key.rsplit("-", 1)[-1])
            period = {"5h": "5 hour", "weekly": "Weekly"}.get(period, period)
            label = LABELS.get(key) or f"{name or key} · {period}"
            windows.append(Window(key, label, used, timestamp(bucket.get("resetTime")), key.split("-", 1)[0]))
    return windows


GOOGLE_TIERS = {
    "g1-ultra-lite-tier": "Ultra Lite",
    "g1-ultra-tier": "Ultra",
    "g1-pro-tier": "Pro",
    "g1-plus-tier": "Plus",
}


class AgyProvider:
    id = "agy"
    title = "Antigravity"
    INSIGHT_TTL = 3600
    MODELS_TTL = 50  # just under the board's refresh interval: one fetch per refresh per account

    def __init__(self):
        self._insight: dict[str, tuple[float, tuple[Benefit, ...]]] = {}
        self._models: dict[str, tuple[float, list[Window], list[str]]] = {}
        self._summary: dict[str, tuple[float, list[Window]]] = {}
        self._project: dict[str, str] = {}

    def _token(self, slot: str, now: float):
        from antigravity_swap.store import load_cred

        cred = load_cred(int(slot))
        if cred is None or cred.expired(now) or not cred.access_token:
            return None
        return cred.access_token

    def _call(self, slot: str, token: str, path: str, body: dict | None = None) -> dict:
        """One RPC on the hosts agy uses, with the account's Code Assist project cached per slot."""
        from antigravity_swap.usage import HOSTS

        last: Exception | None = None
        for host in HOSTS:
            try:
                project = self._project.get(slot)
                if not project:
                    project = agy_rpc(host, "/v1internal:loadCodeAssist", {}, token).get(
                        "cloudaicompanionProject"
                    )
                    if not project:
                        continue
                    self._project[slot] = project
                return agy_rpc(host, path, {"project": project, **(body or {})}, token)
            except Exception as exc:  # try the next host; never surface upstream payloads
                last = exc
                self._project.pop(slot, None)
        raise RuntimeError(f"agy RPC failed ({type(last).__name__ if last else 'no host'})")

    def quota_summary(self, slot: str, now: float) -> list[Window]:
        """The 5h/weekly buckets per model group, as agy's /usage shows them; cached per slot for MODELS_TTL."""
        cached = self._summary.get(slot)
        if cached and cached[0] > now:
            return cached[1]
        windows: list[Window] = []
        try:
            token = self._token(slot, now)
            if token:
                groups = self._call(slot, token, "/v1internal:retrieveUserQuotaSummary").get("groups") or []
                windows = summary_windows(groups, now)
        except Exception:
            windows = []
        self._summary[slot] = (now + self.MODELS_TTL, windows)
        return windows

    def quota_windows(self, slot: str, now: float) -> list[Window]:
        """Summary buckets first; the per-model Gemini pool only when the summary carries no Gemini group."""
        windows = self.quota_summary(slot, now)
        if not any(w.pool == "gemini" for w in windows):
            pools, _families = self.model_quota(slot, now)
            windows = windows + pools
        return windows

    def model_quota(self, slot: str, now: float) -> tuple[list[Window], list[str]]:
        """Gemini pool windows plus the Google model families covered; cached per slot for MODELS_TTL."""
        cached = self._models.get(slot)
        if cached and cached[0] > now:
            return cached[1], cached[2]
        windows: list[Window] = []
        families: list[str] = []
        try:
            token = self._token(slot, now)
            if token:
                models = self._call(slot, token, "/v1internal:fetchAvailableModels").get("models") or {}
                windows = gemini_pools(models, now)
                families = sorted(
                    {
                        family(str(m.get("displayName")))
                        for m in models.values()
                        if isinstance(m, dict)
                        and m.get("modelProvider") == "MODEL_PROVIDER_GOOGLE"
                        and m.get("displayName")
                        and m.get("quotaInfo")
                    }
                )
        except Exception:
            windows, families = [], []
        self._models[slot] = (now + self.MODELS_TTL, windows, families)
        return windows, families

    def enroll_login(self, workdir: Path):
        # agy signs in on first start; --gemini_dir keeps that login out of ~/.gemini.
        return ["agy", f"--gemini_dir={workdir}"], {}

    def enroll_register(self, workdir: Path) -> str:
        result = subprocess.run(
            self._command(["add", "--from-dir", str(workdir)]),
            capture_output=True,
            text=True,
            timeout=120,
            stdin=subprocess.DEVNULL,
        )
        if result.returncode:
            raise RuntimeError(f"aswap add failed (exit {result.returncode})")
        return f"{self.title}: {result.stdout.strip().splitlines()[-1] if result.stdout.strip() else 'registered'}"

    def insight(self, slot: str, now: float) -> tuple[Benefit, ...]:
        """Plan tier and which models each quota group covers, straight from the two RPCs agy uses.

        Cached per slot for an hour; any failure simply yields nothing. The quota API only lists groups
        that have limits for this account, so a missing Gemini group is reported as such rather than guessed.
        """
        cached = self._insight.get(slot)
        if cached and cached[0] > now:
            return cached[1]
        benefits: tuple[Benefit, ...] = ()
        try:
            from antigravity_swap.usage import HOSTS, _call

            token = self._token(slot, now)
            if token:
                info = {}
                for host in HOSTS:
                    try:
                        info = _call(host, "/v1internal:loadCodeAssist", {}, token)
                        break
                    except Exception:
                        continue
                if info.get("cloudaicompanionProject"):
                    self._project[slot] = info["cloudaicompanionProject"]
                summary = self._call(slot, token, "/v1internal:retrieveUserQuotaSummary") if info else {}
                benefits = self._describe(info, summary)
        except Exception:
            benefits = ()
        self._insight[slot] = (now + self.INSIGHT_TTL, benefits)
        return benefits

    @staticmethod
    def _describe(info: dict, summary: dict) -> tuple[Benefit, ...]:
        out = []
        # paidTier is the Google One AI subscription (e.g. "Google AI Ultra"); currentTier is the Code Assist
        # product tier label, which reads "free-tier" even on paid subscriptions. Show the subscription first.
        tier = info.get("currentTier") or {}
        paid = info.get("paidTier")
        parts = []
        if isinstance(paid, dict) and (paid.get("name") or paid.get("id")):
            # The id tells the tiers apart where the name does not: "Google AI Ultra" covers both
            # g1-ultra-lite-tier ($99.99, 5x Pro) and g1-ultra-tier ($199.99, 20x Pro).
            tier_id = str(paid.get("id") or "")
            badge = GOOGLE_TIERS.get(tier_id) or str(paid.get("name") or "").replace(
                "Google AI ", ""
            ).replace("Google One ", "")
            parts.append(f"{badge} ({tier_id})" if tier_id else badge)
        if isinstance(tier, dict) and (tier.get("name") or tier.get("id")):
            parts.append(f"Code Assist tier: {tier.get('id') or tier.get('name')}")
        if parts:
            out.append(Benefit("Plan", " · ".join(parts), "meta"))
        groups = summary.get("groups") or []
        for g in groups:
            if not isinstance(g, dict):
                continue
        return tuple(out)

    @staticmethod
    def _command(args: list[str]) -> list[str]:
        if getattr(sys, "frozen", False):  # single-binary build: re-enter through our own entry point
            return [sys.executable, "--run-antigravity-swap", *args]
        return [sys.executable, "-m", "antigravity_swap", *args]

    def _run(self, args: list[str]) -> dict:
        result = subprocess.run(
            self._command(args),
            capture_output=True,
            text=True,
            timeout=120,
            stdin=subprocess.DEVNULL,
        )
        if result.returncode:
            # Never propagate upstream stderr: it may contain credential material.
            raise RuntimeError(f"aswap failed (exit {result.returncode})")
        data = json.loads(result.stdout)
        if data.get("schemaVersion") != 1:
            raise ValueError("unsupported aswap schema")
        return data

    def collect(self) -> ProviderState:
        data = self._run(["list", "--json"])
        now = time.time()
        accounts = []
        parsed = [parse_account(self.id, row, now) for row in data["accounts"]]
        # The two extra RPCs per account (model quota, plan) are independent: run them all at once.
        with ThreadPoolExecutor(max_workers=max(1, 2 * len(parsed))) as pool:
            quota_jobs = {a.slot: pool.submit(self.quota_windows, a.slot, now) for a in parsed}
            insight_jobs = {a.slot: pool.submit(self.insight, a.slot, now) for a in parsed}
        for account in parsed:
            fresh = quota_jobs[account.slot].result()
            insight = insight_jobs[account.slot].result()
            benefits = account.benefits + insight
            if not any(w.pool == "gemini" for w in fresh) and account.status == "ok":
                benefits += (Benefit("Gemini", "no Gemini quota in the quota summary or the model list"),)
            plan = next((b.value.split(" · ")[0].split(" (")[0] for b in insight if b.label == "Plan"), "")
            # Our own summary call wins over aswap's reading of the same buckets; Gemini first, 5h before weekly.
            keys = {w.key for w in fresh}
            windows = sorted(
                (*fresh, *(w for w in account.windows if w.key not in keys)),
                key=lambda w: (w.pool != "gemini", w.key.startswith("scoped:"), not w.key.endswith("5h")),
            )
            accounts.append(replace(account, windows=tuple(windows), benefits=benefits, plan=plan))
        return ProviderState(self.id, self.title, accounts)

    def switch(self, slot: str) -> SwitchResult:
        result = self._run(["switch", slot, "--json"])
        switched = result.get("switched") is True
        verified = result.get("verified")
        detail = (
            "login verification failed · check status"
            if verified is False
            else "applies from the next agy session"
        )
        return SwitchResult(switched, f"{'Switched' if switched else 'No switch'} · {detail}")


def registry() -> dict[str, Provider]:
    providers = [CCSwapProvider("claude"), CCSwapProvider("codex"), AgyProvider()]
    for plugin in entry_points(group="auth_monitor.providers"):
        providers.append(plugin.load()())
    result = {}
    for provider in providers:
        if provider.id in result:
            raise ValueError(f"Duplicate provider: {provider.id}")
        result[provider.id] = provider
    return result
