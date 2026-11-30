"""Provider registry for the internal Claude, Codex and Antigravity backends."""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from importlib.metadata import entry_points
from pathlib import Path
from typing import Protocol

from .agy.backend import AgyBackend
from .agy.rpc import agy_rpc
from .agy.usage import HOSTS
from .diagnostics import credential_time, diagnostic
from .models import Account, Benefit, ProviderState, SwitchResult, Window, number, timestamp


class Provider(Protocol):
    id: str
    title: str

    def collect(self) -> ProviderState: ...
    def switch(self, slot: str) -> SwitchResult: ...

    # Optional enrolment contract (used by the board's "add account" flow):
    # `enroll_login(workdir)` returns (argv, extra_env) for an interactive login that writes ONLY into
    # `workdir`, or None when no interactive step is needed. `enroll_register(workdir)` stores that login in
    # the account store and returns a one-line message. The user's active login is never touched.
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
        approx_parts = [
            f"≈ {number(credits[k]):,.0f} {lbl}"
            for k, lbl in (("approxLocalMessages", "local msgs"), ("approxCloudMessages", "cloud msgs"))
            if number(credits.get(k)) is not None and number(credits.get(k)) > 0
        ]
        approx_suffix = f" ({', '.join(approx_parts)})" if approx_parts else ""
        if credits.get("unlimited") is True:
            out.append(Benefit("Credits", "unlimited (provider response)"))
        elif number(credits.get("balance")) is not None:
            out.append(Benefit("Credits", f"{number(credits['balance']):g}{approx_suffix}"))
        elif "hasCredits" in credits:
            out.append(
                Benefit(
                    "Credits",
                    f"available · balance not disclosed{approx_suffix}" if credits["hasCredits"] else "none",
                )
            )
        if credits.get("limitReached") is True:
            out.append(Benefit("Credit status", "limit reached"))
    allowance = usage.get("creditAllowance")
    if isinstance(allowance, dict):
        used_val = number(allowance.get("used"))
        limit_val = number(allowance.get("limit"))
        rem_val = number(allowance.get("remaining"))
        reset_ts = timestamp(allowance.get("resetsAt"))
        reset_suffix = ""
        if reset_ts:
            from datetime import datetime

            reset_suffix = f" · resets {datetime.fromtimestamp(reset_ts):%m/%d}"
        if used_val is not None and limit_val is not None and limit_val > 0:
            effective_rem = rem_val if rem_val is not None else max(0.0, limit_val - used_val)
            rem_note = f" ({effective_rem:g} left)"
            out.append(Benefit("Included credits", f"{used_val:g} / {limit_val:g}{rem_note}{reset_suffix}"))
        else:
            parts = [
                f"{label} {number(allowance[key]):g}"
                for key, label in (("remaining", "remaining"), ("used", "used"), ("limit", "limit"))
                if number(allowance.get(key)) is not None
            ]
            if parts:
                out.append(Benefit("Included credits", " / ".join(parts) + reset_suffix))
        if allowance.get("limitReached") is True and not any(b.label == "Credit status" for b in out):
            out.append(Benefit("Credit status", "limit reached"))
        if reset_ts:
            out.append(Benefit("Allow reset", str(allowance["resetsAt"]), "meta"))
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
        diagnostic=diagnostic(status, row.get("usageError")),
        access_expires_at=timestamp(row.get("accessExpiresAt")),
        login_expires_at=timestamp(row.get("loginExpiresAt")),
        retry_at=timestamp(row.get("usageRetryAt")),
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
    known = {
        "pro": "Pro",
        "prolite": "Pro $100",
        "pro_lite": "Pro $100",
        "pro_100": "Pro $100",
        "pro100": "Pro $100",
        "pro_200": "Pro $200",
        "pro200": "Pro $200",
        "promax": "Pro $500",
        "pro_max": "Pro $500",
        "pro_500": "Pro $500",
        "pro500": "Pro $500",
        "plus": "Plus",
        "team": "Team",
        "business": "Business",
        "enterprise": "Enterprise",
        "edu": "Edu",
        "education": "Edu",
    }
    return known.get((plan_type or "").lower(), (plan_type or "").replace("_", " ").title())


class CodingProvider:
    def __init__(self, provider: str):
        self.id = provider
        self.title = "Claude Code" if provider == "claude" else "OpenAI Codex"
        self._backend = None
        from .codex_plans import PlanLabels

        self._plan_labels = PlanLabels()
        # CLI profile routing is separate from the shared compatible account store.
        self.login = (
            (["claude", "auth", "login"], "CLAUDE_CONFIG_DIR")
            if provider == "claude"
            else (["codex", "login"], "CODEX_HOME")
        )

    def enroll_login(self, workdir: Path):
        argv, var = self.login
        env = {var: str(workdir)}
        if self.id == "claude":
            env["CLAUDE_SECURESTORAGE_CONFIG_DIR"] = str(workdir)
        else:
            (workdir / "config.toml").write_text('cli_auth_credentials_store = "file"\n', encoding="utf-8")
        return argv, env

    def register(self, workdir: Path | None = None) -> str:
        from contextlib import nullcontext

        from .cc.codex import CodexAccountSwitcher
        from .cc.locking import FileLock
        from .cc.profiles import profile_directory
        from .cc.switcher import ClaudeAccountSwitcher

        with profile_directory(self.id, workdir) if workdir is not None else nullcontext():
            backend = ClaudeAccountSwitcher() if self.id == "claude" else CodexAccountSwitcher()
            # Codex locks inside add_account; Claude's original CLI supplied this lock.
            with FileLock(backend.lock_file) if self.id == "claude" else nullcontext():
                backend.add_account(assume_yes=True)
        return f"{self.title}: account registered · your active login was not changed"

    def register_current(self) -> str:
        return self.register()

    def enroll_register(self, workdir: Path) -> str:
        return self.register(workdir)

    @property
    def backend(self):
        if self._backend is None:
            if self.id == "claude":
                from rota.cc.switcher import ClaudeAccountSwitcher

                self._backend = ClaudeAccountSwitcher()
            else:
                from rota.cc.codex import CodexAccountSwitcher

                self._backend = CodexAccountSwitcher()
        return self._backend

    def collect(self, force: bool = False) -> ProviderState:
        # One snapshot keeps account identity and quota measurements in the same collection pass.
        from rota.cc.json_output import account_row

        snap = (
            self.backend.accounts_snapshot(force=True)
            if force
            else self.backend.accounts_snapshot()
        )
        plans = self._plans()
        ids = self._account_ids()
        metadata = (
            self.backend._read_sequence().get("accounts", {})
            if self.id == "codex" and hasattr(self.backend, "_read_sequence")
            else {}
        )
        codex_live_auth = (
            self.backend._read_json(self.backend.auth_file)
            if self.id == "codex" and hasattr(self.backend, "_read_json") and hasattr(self.backend, "auth_file")
            else None
        )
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
            row.update(
                switchable=a.switchable,
                authMode=a.kind,
                usageError=entry.last_error,
                usageRetryAt=entry.backoff_until,
            )
            sub_meta = ()
            try:
                if self.id == "claude":
                    from .cc.oauth import extract_oauth_data

                    cred = (
                        extract_oauth_data(self.backend._read_account_credentials(str(a.number), a.email))
                        or {}
                    )
                    row["accessExpiresAt"] = credential_time(cred.get("expiresAt"), milliseconds=True)
                    row["loginExpiresAt"] = credential_time(
                        cred.get("refreshTokenExpiresAt"), milliseconds=True
                    )
                else:
                    from .cc.codex import _decode_jwt_payload, read_verified_codex_auth

                    slot_str = str(a.number)
                    meta_row = (
                        metadata[slot_str]
                        if slot_str in metadata
                        else {
                            "email": a.email,
                            "accountId": a.org_uuid,
                            "authMode": "api_key" if a.kind == "api_key" else "oauth",
                        }
                    )
                    auth = read_verified_codex_auth(
                        self.backend, slot_str, meta_row, is_active=a.is_active, live_auth=codex_live_auth
                    )
                    tokens = auth.get("tokens") if isinstance(auth.get("tokens"), dict) else {}
                    claims = _decode_jwt_payload(tokens.get("access_token"))
                    row["accessExpiresAt"] = credential_time(claims.get("exp"))
                    id_claims = _decode_jwt_payload(tokens.get("id_token"))
                    ns = id_claims.get("https://api.openai.com/auth")
                    sub_start = ns.get("chatgpt_subscription_active_start") if isinstance(ns, dict) else None
                    if sub_start and timestamp(sub_start) is not None:
                        sub_meta = (Benefit("Subscription start", str(sub_start), "meta"),)
            except (AttributeError, ValueError, OSError):
                pass
            account = parse_account(self.id, row, snap.taken_at)
            label = plans.get(str(a.number), "")
            benefits = ()
            if (
                self.id == "codex"
                and str(a.number) in metadata
                and metadata[str(a.number)].get("email", "") == a.email
                and metadata[str(a.number)].get("accountId", "") == a.org_uuid
                and ("api_key" if metadata[str(a.number)].get("authMode") == "api_key" else "oauth") == a.kind
            ):
                label, benefits = self._plan_labels.label(
                    self.backend, str(a.number), metadata[str(a.number)], label
                )
            accounts.append(
                replace(
                    account,
                    plan=label,
                    account_id=ids.get(str(a.number), ""),
                    benefits=account.benefits + benefits + sub_meta,
                    fresh_until=(
                        entry.next_poll_at + 90.0
                        if account.status == "ok" and entry.next_poll_at is not None
                        else None
                    ),
                )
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
        """Per-slot subscription labels. Reads the compatible account stores; any failure just leaves the badge empty."""
        try:
            if self.id == "claude":
                return {
                    str(num): claude_plan(creds)
                    for num, _email, _org, _uuid, _active, creds, _alias in self.backend._build_accounts_info()
                }
            data = self.backend._read_sequence()
            active = self.backend.current_account_number()
            return {
                str(num): codex_plan(
                    self.backend._account_plan(str(num), acct, str(active) if active else None)
                )
                for num, acct in (data.get("accounts") or {}).items()
            }
        except Exception:
            return {}

    def remove(self, slot: str, expected_key: str) -> str:
        from .removal import remove_coding

        return remove_coding(self, slot, expected_key)

    def switch(self, slot: str) -> SwitchResult:
        result = self.backend.switch_to(slot, json_output=True)
        switched = result.get("switched") is True
        return SwitchResult(
            switched,
            "Account switched · running CLIs may need a restart."
            if switched
            else "Already active · no switch needed",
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
    INSIGHT_TTL = 600  # 10 min so subscription upgrades (e.g. Ultra Lite -> Ultra) surface promptly
    INSIGHT_EMPTY_TTL = 60  # retry transient loadCodeAssist failures on the next refresh instead of waiting
    MODELS_TTL = 50  # just under the board's refresh interval: one fetch per refresh per account

    def __init__(self):
        self._backend: AgyBackend | None = None
        self._insight: dict[str, tuple[float, tuple[Benefit, ...]]] = {}
        self._models: dict[str, tuple[float, list[Window], list[str]]] = {}
        self._models_since: dict[tuple[str, str], float] = {}
        self._project: dict[str, str] = {}

    @property
    def backend(self) -> AgyBackend:
        if self._backend is None:
            self._backend = AgyBackend()
        return self._backend

    def _token(self, slot: str, now: float):
        from .agy.store import load_cred

        cred = load_cred(int(slot))
        if cred is None or cred.expired(now) or not cred.access_token:
            return None
        return cred.access_token

    def _call(self, slot: str, token: str, path: str, body: dict | None = None) -> dict:
        """One RPC on the hosts agy uses, with the account's Code Assist project cached per slot."""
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

    def _stabilize_model_windows(
        self, slot: str, prev_ts: float, prev_windows: list[Window], windows: list[Window], now: float
    ) -> list[Window]:
        if now < prev_ts or not prev_windows:
            return windows
        prev_map = {w.key: w for w in prev_windows}
        out: list[Window] = []
        for w in windows:
            pw = prev_map.get(w.key)
            since_ts = self._models_since.get((slot, w.key), prev_ts)
            if pw is not None and 0 <= now - since_ts <= 300.0:
                if pw.resets_at and w.resets_at and pw.resets_at - w.resets_at > 60 and pw.resets_at > now:
                    self._models_since[(slot, w.key)] = since_ts
                    out.append(pw)
                    continue
                if (
                    pw.resets_at
                    and w.resets_at
                    and abs(w.resets_at - pw.resets_at) <= 15
                    and pw.used is not None
                    and w.used is not None
                    and 0 < pw.used - w.used <= 2.0
                ):
                    self._models_since[(slot, w.key)] = since_ts
                    out.append(replace(w, used=pw.used))
                    continue
            self._models_since.pop((slot, w.key), None)
            out.append(w)
        return out

    def model_quota(self, slot: str, now: float, force: bool = False) -> tuple[list[Window], list[str]]:
        """Gemini pool windows plus the Google model families covered; cached per slot for MODELS_TTL."""
        cached = self._models.get(slot)
        if not force and cached and cached[0] > now:
            return cached[1], cached[2]
        windows: list[Window] = []
        families: list[str] = []
        try:
            token = self._token(slot, now)
            if token:
                models = self._call(slot, token, "/v1internal:fetchAvailableModels").get("models") or {}
                windows = gemini_pools(models, now)
                if cached:
                    windows = self._stabilize_model_windows(
                        slot, cached[0] - self.MODELS_TTL, cached[1], windows, now
                    )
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
        self.backend.check_enrollment()
        # The file backend honors --gemini_dir; global keyrings cannot isolate this login.
        return ["agy", f"--gemini_dir={workdir}"], {}

    def register_current(self) -> str:
        return f"{self.title}: {self.backend.register()}"

    def enroll_register(self, workdir: Path) -> str:
        return f"{self.title}: {self.backend.register(workdir)}"

    def insight(self, slot: str, now: float, force: bool = False) -> tuple[Benefit, ...]:
        """Plan tier and which models each quota group covers, straight from the two RPCs agy uses.

        Cached per slot for INSIGHT_TTL (bypassed when force=True); any failure preserves the prior
        cached plan if one exists and retries after INSIGHT_EMPTY_TTL.
        """
        cached = self._insight.get(slot)
        if not force and cached and cached[0] > now:
            return cached[1]
        benefits: tuple[Benefit, ...] = ()
        try:
            token = self._token(slot, now)
            if token:
                info = {}
                for host in HOSTS:
                    try:
                        info = agy_rpc(host, "/v1internal:loadCodeAssist", {}, token)
                        break
                    except Exception:
                        continue
                if info.get("cloudaicompanionProject"):
                    self._project[slot] = info["cloudaicompanionProject"]
                benefits = self._describe(info)
        except Exception:
            benefits = ()
        if not benefits and cached and cached[1]:
            self._insight[slot] = (now + self.INSIGHT_EMPTY_TTL, cached[1])
            return cached[1]
        ttl = self.INSIGHT_TTL if benefits else self.INSIGHT_EMPTY_TTL
        self._insight[slot] = (now + ttl, benefits)
        return benefits

    @staticmethod
    def _describe(info: dict) -> tuple[Benefit, ...]:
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
        return tuple(out)

    def collect(self, force: bool = False) -> ProviderState:
        rows = self.backend.snapshot(force=True) if force else self.backend.snapshot()
        now = time.time()
        accounts = []
        parsed = [parse_account(self.id, row, now) for row in rows]
        # The two extra RPCs per account (model quota, plan) are independent: run them all at once.
        with ThreadPoolExecutor(max_workers=max(1, 2 * len(parsed))) as pool:
            quota_jobs = {
                a.slot: (
                    pool.submit(self.model_quota, a.slot, now, True)
                    if force
                    else pool.submit(self.model_quota, a.slot, now)
                )
                for a in parsed
                if a.status == "ok" and not any(w.pool == "gemini" for w in a.windows)
            }
            insight_jobs = {
                a.slot: (
                    pool.submit(self.insight, a.slot, now, True)
                    if force
                    else pool.submit(self.insight, a.slot, now)
                )
                for a in parsed
            }
        for account in parsed:
            fresh = quota_jobs[account.slot].result()[0] if account.slot in quota_jobs else []
            insight = insight_jobs[account.slot].result()
            benefits = account.benefits + insight
            if not any(w.pool == "gemini" for w in (*account.windows, *fresh)) and account.status == "ok":
                benefits += (Benefit("Gemini", "no Gemini quota in the quota summary or the model list"),)
            plan = next((b.value.split(" · ")[0].split(" (")[0] for b in insight if b.label == "Plan"), "")
            # Supplement the summary with model pools only when it has no Gemini buckets.
            keys = {w.key for w in fresh}
            windows = sorted(
                (*fresh, *(w for w in account.windows if w.key not in keys)),
                key=lambda w: (w.pool != "gemini", w.key.startswith("scoped:"), not w.key.endswith("5h")),
            )
            accounts.append(replace(account, windows=tuple(windows), benefits=benefits, plan=plan))
        return ProviderState(self.id, self.title, accounts)

    def remove(self, slot: str, expected_key: str) -> str:
        from .removal import remove_agy

        message = remove_agy(self.backend, slot, expected_key)
        for cache in (self._models, self._project, self._insight):
            cache.pop(slot, None)
        return message

    def switch(self, slot: str) -> SwitchResult:
        result = self.backend.switch(slot)
        switched = result.get("switched") is True
        verified = result.get("verified")
        if not switched:
            return SwitchResult(
                False,
                "Switch not verified · check status"
                if verified is False
                else "Already active · no switch needed",
            )
        detail = (
            "login verification failed · check status"
            if verified is False
            else "applies from the next agy session"
        )
        return SwitchResult(True, f"Switched · {detail}")


def registry() -> dict[str, Provider]:
    providers = [CodingProvider("claude"), CodingProvider("codex"), AgyProvider()]
    for plugin in entry_points(group="rota.providers"):
        providers.append(plugin.load()())
    result = {}
    for provider in providers:
        if provider.id in result:
            raise ValueError(f"Duplicate provider: {provider.id}")
        result[provider.id] = provider
    return result
