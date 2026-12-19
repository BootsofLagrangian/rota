"""Claude and Codex lifecycle tests in isolated stores, with simulated server responses."""

import base64
import json
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from rota.providers.builtin import CodingProvider
from rota.providers.claude import oauth
from rota.providers.claude.snapshot import Platform
from rota.providers.codex import switcher as codex
from rota.providers.codex import usage as codex_usage
from rota.providers.codex.usage import CodexUsageError
from rota.providers.errors import ConfigError, SwitchError
from rota.system.profiles import profile_directory


def cc_credential(name, generation=0):
    return json.dumps(
        {
            "claudeAiOauth": {
                "accessToken": f"at-{name}-{generation}",
                "refreshToken": f"rt-{name}-{generation}",
                "expiresAt": 4102444800000,
                "subscriptionType": "max",
                "rateLimitTier": "default_claude_max_20x",
                "scopes": ["user:inference", "user:profile"],
            },
            "extra": {"keep": True},
        }
    )


def cc_config(name):
    return {
        "oauthAccount": {
            "emailAddress": f"{name}@example.test",
            "accountUuid": f"uuid-{name}",
            "organizationUuid": f"org-{name}",
            "organizationName": name.title(),
        },
        "hasCompletedOnboarding": True,
        "unrelated": {"keep": name},
    }


def put_claude(directory, name, credential=None):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / ".credentials.json").write_text(credential or cc_credential(name))
    (directory / ".claude.json").write_text(json.dumps(cc_config(name)))


def codex_auth(name, workspace="work-one", generation=0):
    claims = {
        "email": f"{name}@example.test",
        "aud": ["app_test_client"],
        "https://api.openai.com/auth": {"chatgpt_account_id": workspace, "chatgpt_plan_type": "pro"},
    }
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return {
        "auth_mode": "chatgpt",
        "tokens": {
            "id_token": f"h.{payload}.s",
            "access_token": f"at-{name}-{generation}",
            "refresh_token": f"rt-{name}-{generation}",
            "account_id": workspace,
        },
        "extra": {"keep": True},
    }


def put_codex(directory, auth):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "auth.json").write_text(json.dumps(auth))


@pytest.fixture
def homes(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.delenv("CLAUDE_SECURESTORAGE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("ROTA_HOME", str(tmp_path / "data" / "rota"))
    monkeypatch.setattr("rota.providers.claude.switcher.core.get_running_instances", lambda: [])
    monkeypatch.setattr("rota.providers.claude.session.scan_live_sessions", lambda *a: ([], False))
    monkeypatch.setattr(codex, "_codex_restart_hint", lambda: "restart if needed")

    def profile(token):
        name = token.split("-")[1]
        return {"email": f"{name}@example.test", "uuid": f"uuid-{name}", "organizationUuid": f"org-{name}"}

    monkeypatch.setattr(oauth, "fetch_oauth_profile", profile)
    monkeypatch.setattr(
        oauth,
        "request_usage_data",
        lambda *a: {
            "five_hour": {"utilization": 20, "resets_at": "2099-01-01T00:00:00Z"},
            "seven_day": {"utilization": 40, "resets_at": "2099-01-07T00:00:00Z"},
        },
    )
    monkeypatch.setattr(
        codex,
        "fetch_codex_usage",
        lambda *a, **kw: {"weekly": {"pct": 30, "resets_at": "2099-01-07T00:00:00Z"}},
    )
    # Tests must explicitly opt into refresh POST behavior.
    monkeypatch.setattr(
        oauth, "try_refresh_oauth_credentials", lambda *a: pytest.fail("unexpected refresh POST")
    )
    monkeypatch.setattr(codex, "refresh_codex_auth", lambda *a: pytest.fail("unexpected Codex refresh POST"))
    return home / ".claude", home / ".codex"


def seed_claude(homes):
    directory, _ = homes
    provider = CodingProvider("claude")
    for name in ("one", "two"):
        put_claude(directory, name)
        provider.register()
    put_claude(directory, "one")
    return provider


def seed_codex(homes):
    _, directory = homes
    provider = CodingProvider("codex")
    for name in ("one", "two"):
        put_codex(directory, codex_auth(name))
        provider.register()
    put_codex(directory, codex_auth("one"))
    return provider


def test_claude_collect_register_switch_and_preserve_config(homes):
    provider = seed_claude(homes)
    state = provider.collect()
    assert [a.active for a in state.accounts] == [True, False]
    assert state.accounts[0].plan == "Ultra" and state.accounts[1].status == "ok"
    assert state.accounts[1].windows[0].used == 20
    assert provider.switch("2").switched
    directory, _ = homes
    assert (
        json.loads((directory / ".claude.json").read_text())["oauthAccount"]["emailAddress"]
        == "two@example.test"
    )
    assert oauth.extract_access_token((directory / ".credentials.json").read_text()) == "at-two-0"
    assert provider.backend._read_account_credentials("1", "one@example.test") == cc_credential("one")
    assert not provider.switch("2").switched


def test_codex_collect_identity_switch_and_preserve_document(homes):
    provider = seed_codex(homes)
    state = provider.collect()
    assert [a.active for a in state.accounts] == [True, False]
    assert state.accounts[0].plan == "Pro" and state.accounts[0].account_id == "work-one"
    assert state.accounts[1].windows[0].used == 30
    assert provider.switch("2").switched
    assert json.loads((homes[1] / "auth.json").read_text()) == codex_auth("two")
    assert provider.backend._read_account_auth("1") == codex_auth("one")


@pytest.mark.parametrize("provider_id", ["claude", "codex"])
def test_isolated_registration_preserves_active_login(homes, tmp_path, provider_id):
    provider = seed_claude(homes) if provider_id == "claude" else seed_codex(homes)
    directory = homes[0 if provider_id == "claude" else 1]
    before = {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()}
    profile = tmp_path / "new-profile"
    if provider_id == "claude":
        put_claude(profile, "three")
    else:
        put_codex(profile, codex_auth("three"))
    provider.enroll_register(profile)
    assert {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()} == before
    assert len(provider.collect().accounts) == 3


def test_profile_routing_is_local_to_its_thread(homes, tmp_path):
    from rota.providers.claude.paths import get_claude_config_home

    with profile_directory("claude", tmp_path / "enroll"):
        assert get_claude_config_home() == tmp_path / "enroll"
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(get_claude_config_home).result() == homes[0]
    assert get_claude_config_home() == homes[0]


def test_login_routes_claude_secure_store_and_codex_file_store(homes, tmp_path):
    _, env = CodingProvider("claude").enroll_login(tmp_path)
    assert env["CLAUDE_CONFIG_DIR"] == env["CLAUDE_SECURESTORAGE_CONFIG_DIR"] == str(tmp_path)
    argv, env = CodingProvider("codex").enroll_login(tmp_path)
    assert argv == ["codex", "login"] and env["CODEX_HOME"] == str(tmp_path)
    assert 'cli_auth_credentials_store = "file"' in (tmp_path / "config.toml").read_text()


def test_codex_same_email_separate_workspaces_and_shared_workspace_seats(homes):
    provider = seed_codex(homes)
    put_codex(homes[1], codex_auth("one", "work-two"))
    provider.register()
    assert len(provider.backend._read_sequence()["accounts"]) == 3
    assert provider.backend.current_account_number() == "3"
    put_codex(homes[1], codex_auth("unmanaged"))
    with pytest.raises(SwitchError, match="unmanaged"):
        provider.switch("1")


def test_codex_keyring_switch_refused(homes):
    provider = seed_codex(homes)
    before = (homes[1] / "auth.json").read_bytes()
    (homes[1] / "config.toml").write_text('cli_auth_credentials_store = "keyring"')
    with pytest.raises(ConfigError, match="keyring"):
        provider.switch("2")
    assert (homes[1] / "auth.json").read_bytes() == before


def test_corrupt_codex_roster_not_replaced(homes):
    provider = seed_codex(homes)
    provider.backend.sequence_file.write_text("{broken")
    with pytest.raises(ConfigError, match="unreadable"):
        provider.register()
    assert provider.backend.sequence_file.read_text() == "{broken"


def test_codex_inactive_401_refresh_persist_and_retry(homes, monkeypatch):
    provider = seed_codex(homes)
    requests, refreshed = [], []

    def fetch(auth, **kw):
        token = auth["tokens"]["access_token"]
        requests.append(token)
        if token == "at-two-0":
            raise CodexUsageError("expired", status_code=401)
        return {"weekly": {"pct": 31}}

    def refresh(auth):
        refreshed.append(auth)
        return codex_auth("two", generation=1)

    monkeypatch.setattr(codex, "fetch_codex_usage", fetch)
    monkeypatch.setattr(codex, "refresh_codex_auth", refresh)
    state = provider.collect()
    assert len(refreshed) == 1 and "at-two-1" in requests
    assert state.accounts[1].status == "ok"
    assert provider.backend._read_account_auth("2") == codex_auth("two", generation=1)
    assert json.loads((homes[1] / "auth.json").read_text()) == codex_auth("one")


def test_codex_active_401_does_not_consume_refresh_token(homes, monkeypatch):
    provider = seed_codex(homes)
    monkeypatch.setattr(
        codex,
        "fetch_codex_usage",
        lambda *a, **kw: (_ for _ in ()).throw(CodexUsageError("expired", status_code=401)),
    )
    # Inactive account is made ineligible to isolate the active-account behavior.
    state = provider.backend.accounts_snapshot(fetch={"1"})
    assert state.accounts[0].usage.last_error
    assert json.loads((homes[1] / "auth.json").read_text()) == codex_auth("one")


def test_codex_login_failures_read_as_login_trouble_not_lookup_failed(homes, monkeypatch):
    """2026-12-19: a dead Codex login showed "lookup failed · rota retries", so nobody signed in again."""
    from rota.domain.diagnostics import status_label

    provider = seed_codex(homes)
    monkeypatch.setattr(
        codex,
        "fetch_codex_usage",
        lambda *a, **kw: (_ for _ in ()).throw(CodexUsageError("expired", status_code=401, kind="http-401")),
    )
    monkeypatch.setattr(
        codex,
        "refresh_codex_auth",
        lambda *a: (_ for _ in ()).throw(CodexUsageError("used", status_code=400, kind="invalid_grant")),
    )
    now = time.time()
    active, inactive = provider.collect().accounts
    assert status_label(active, now) == "login expired" and "HTTP 401" in active.diagnostic
    assert status_label(inactive, now) == "sign in again"


def test_codex_http_errors_carry_login_kinds(monkeypatch):
    def reject(code):
        def urlopen(*a, **kw):
            raise urllib.error.HTTPError("https://example.test", code, "x", {}, None)

        return urlopen

    auth = codex_auth("one")
    monkeypatch.setattr(codex_usage.urllib.request, "urlopen", reject(401))
    with pytest.raises(CodexUsageError) as usage_err:
        codex_usage.fetch_codex_usage(auth)
    monkeypatch.setattr(codex_usage, "codex_client_id", lambda a: "client-4242")
    monkeypatch.setattr(codex_usage.urllib.request, "urlopen", reject(400))
    with pytest.raises(CodexUsageError) as refresh_err:
        codex_usage.refresh_codex_auth(auth)
    monkeypatch.setattr(codex_usage.urllib.request, "urlopen", reject(500))
    with pytest.raises(CodexUsageError) as other_err:
        codex_usage.fetch_codex_usage(auth)
    assert (usage_err.value.kind, refresh_err.value.kind, other_err.value.kind) == (
        "http-401",
        "invalid_grant",
        None,
    )


def test_codex_failed_usage_retains_timestamp_and_blocks_rotation(homes, monkeypatch):
    provider = seed_codex(homes)
    first = provider.collect().accounts[1]
    backend = provider.backend
    backend._usage_cache["2"] = __import__("dataclasses").replace(
        backend._usage_cache["2"], fetched_at=time.time() - 1000
    )

    def unavailable(*args, **kw):
        raise CodexUsageError("network failed")

    monkeypatch.setattr(codex, "fetch_codex_usage", unavailable)
    second = provider.collect().accounts[1]
    assert second.status != "ok" and second.windows == first.windows
    assert second.observed_at < first.observed_at


def test_claude_refresh_gate_adopts_stashed_successor_without_post(homes):
    provider = seed_claude(homes)
    backend = provider.backend
    old = backend._read_account_credentials("2", "two@example.test")
    successor = cc_credential("two", 1)
    backend._store._write_unclaimed_credential(
        successor,
        {
            "reason": "consume-gate-persist-failed",
            "configSlot": "2",
            "consumedFp": oauth.credential_fingerprint(old),
        },
    )
    outcome = backend.consume_backup_grant("2", "two@example.test", old)
    assert outcome.credentials == successor
    assert backend._read_account_credentials("2", "two@example.test") == successor
    assert backend._store._list_unclaimed_credentials() == {}


def test_claude_refresh_gate_rechecks_lineage_and_stashes_on_cas_conflict(homes, monkeypatch):
    provider = seed_claude(homes)
    backend = provider.backend
    old = backend._read_account_credentials("2", "two@example.test")
    successor, racing = cc_credential("two", 1), cc_credential("two", 2)

    def refresh(creds):
        backend._write_account_credentials("2", "two@example.test", racing)
        return oauth.RefreshOutcome(successor, None)

    monkeypatch.setattr(oauth, "try_refresh_oauth_credentials", refresh)
    outcome = backend.consume_backup_grant("2", "two@example.test", old)
    assert outcome.credentials == racing
    assert backend._read_account_credentials("2", "two@example.test") == racing
    assert any(
        row["reason"] == "consume-gate-cas-conflict"
        for row in backend._store._list_unclaimed_credentials().values()
    )


def test_claude_switch_rolls_back_failed_config_write(homes, monkeypatch):
    provider = seed_claude(homes)
    original_credentials = (homes[0] / ".credentials.json").read_text()
    original_config = (homes[0] / ".claude.json").read_text()
    backend = provider.backend
    write = backend._write_json

    def fail_on_new_config(path, data):
        if path == homes[0] / ".claude.json":
            raise OSError("simulated disk failure")
        return write(path, data)

    monkeypatch.setattr(backend, "_write_json", fail_on_new_config)
    with pytest.raises((SwitchError, OSError)):
        provider.switch("2")
    assert (homes[0] / ".credentials.json").read_text() == original_credentials
    assert (homes[0] / ".claude.json").read_text() == original_config


def test_claude_refuses_live_session_target(homes, monkeypatch):
    provider = seed_claude(homes)
    from types import SimpleNamespace

    monkeypatch.setattr(
        "rota.providers.claude.session.scan_live_sessions", lambda *a: ([SimpleNamespace(pid=123)], False)
    )
    monkeypatch.setattr(provider.backend, "_session_profile_ahead", lambda *a: True)
    with pytest.raises(SwitchError, match="session"):
        provider.switch("2")


def test_codex_backup_identity_mismatch_is_not_queried_or_switched(homes, monkeypatch):
    provider = seed_codex(homes)
    provider.backend._write_json(provider.backend._credential_path("2"), codex_auth("foreign"))

    def fetch(auth, **kwargs):
        assert auth["tokens"]["access_token"] != "at-foreign-0"
        return {"weekly": {"pct": 10}}

    monkeypatch.setattr(codex, "fetch_codex_usage", fetch)
    state = provider.collect()
    assert not state.accounts[1].switchable and state.accounts[1].status != "ok"
    before = (homes[1] / "auth.json").read_bytes()
    with pytest.raises(SwitchError, match="identity"):
        provider.switch("2")
    assert (homes[1] / "auth.json").read_bytes() == before


def test_codex_reused_slot_does_not_reuse_previous_quota(homes, monkeypatch):
    provider = seed_codex(homes)
    assert provider.collect().accounts[1].windows[0].used == 30
    backend = provider.backend
    data = backend._read_sequence()
    data["accounts"]["2"]["email"] = "three@example.test"
    backend._write_sequence(data)
    backend._write_json(backend._credential_path("2"), codex_auth("three"))
    monkeypatch.setattr(codex, "fetch_codex_usage", lambda *a, **kw: {"weekly": {"pct": 85}})
    assert provider.collect().accounts[1].windows[0].used == 85


def test_codex_readd_preserves_disabled_flag_and_extra_metadata(homes):
    provider = seed_codex(homes)
    backend = provider.backend
    data = backend._read_sequence()
    data["accounts"]["1"].update(disabled=True, future="keep")
    backend._write_sequence(data)
    provider.register()
    row = backend._read_sequence()["accounts"]["1"]
    assert row["disabled"] and row["future"] == "keep"


def test_codex_does_not_refresh_when_active_file_is_unreadable(homes):
    provider = seed_codex(homes)
    (homes[1] / "auth.json").write_text("{broken")
    with pytest.raises(ConfigError, match="unreadable"):
        provider.backend._refresh_inactive_auth("1", codex_auth("one"))


def test_claude_consumed_successor_survives_failed_backup_write(homes, monkeypatch):
    provider = seed_claude(homes)
    backend = provider.backend
    old = backend._read_account_credentials("2", "two@example.test")
    successor = cc_credential("two", 1)
    monkeypatch.setattr(
        oauth, "try_refresh_oauth_credentials", lambda *a: oauth.RefreshOutcome(successor, None)
    )
    original = backend._write_account_credentials
    monkeypatch.setattr(
        backend, "_write_account_credentials", lambda *a: (_ for _ in ()).throw(OSError("disk failure"))
    )
    result = backend.consume_backup_grant("2", "two@example.test", old)
    assert result.stashed and result.error
    monkeypatch.setattr(backend, "_write_account_credentials", original)
    assert backend._adopt_stashed_successor("2", "two@example.test", old) == successor
    assert backend._read_account_credentials("2", "two@example.test") == successor


def test_claude_mac_keychain_timeout_remains_degraded(homes, monkeypatch):
    from rota.system import keychain as macos_keychain

    provider = seed_claude(homes)
    backend = provider.backend
    backend.platform = Platform.MACOS

    def unavailable(*args):
        raise macos_keychain.KeychainError("locked")

    monkeypatch.setattr(macos_keychain, "get_password", unavailable)
    active = backend._read_active_credentials()
    assert active.degraded or active.keychain_unavailable
    assert not active.value or oauth.extract_access_token(active.value) == "at-one-0"


def test_mac_keychain_wrapper_timeout_and_missing_are_distinct(monkeypatch):
    import subprocess

    from rota.system import keychain as macos_keychain

    def timeout(argv, **kwargs):
        assert kwargs["timeout"] == 5
        raise subprocess.TimeoutExpired(argv, 5, output="SECRET")

    monkeypatch.setattr(macos_keychain.subprocess, "run", timeout)
    with pytest.raises(macos_keychain.KeychainError, match="timed out") as error:
        macos_keychain.get_password("service", "account")
    assert "SECRET" not in str(error.value)
    monkeypatch.setattr(
        macos_keychain.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 44, "", "")
    )
    assert macos_keychain.get_password("service", "account") is None


@pytest.mark.parametrize("has_login", [True, False])
def test_codex_switch_rolls_back_failed_roster_write(homes, monkeypatch, has_login):
    provider = seed_codex(homes)
    auth_file = homes[1] / "auth.json"
    if not has_login:
        auth_file.unlink()
    before = json.loads(auth_file.read_text()) if has_login else None
    backend = provider.backend
    monkeypatch.setattr(
        backend, "_write_sequence", lambda *args: (_ for _ in ()).throw(OSError("disk failure"))
    )
    with pytest.raises(OSError):
        provider.switch("2")
    assert (json.loads(auth_file.read_text()) if auth_file.exists() else None) == before


@pytest.mark.parametrize("operation", ["usage", "refresh"])
def test_codex_transport_normalizes_socket_timeout(homes, monkeypatch, operation):
    from rota.providers.codex import usage as codex_usage

    def timeout(*args, **kwargs):
        raise TimeoutError("SECRET network details")

    monkeypatch.setattr(codex_usage.urllib.request, "urlopen", timeout)
    function = codex_usage.fetch_codex_usage if operation == "usage" else codex_usage.refresh_codex_auth
    with pytest.raises(CodexUsageError, match="TimeoutError") as error:
        function(codex_auth("one"))
    assert "SECRET" not in str(error.value)


@pytest.mark.parametrize("kind", ["claude", "codex"])
@pytest.mark.parametrize("slot", ["1", "2"])
def test_remove_saved_account_preserves_live_login_and_other_accounts(homes, kind, slot):
    provider = seed_claude(homes) if kind == "claude" else seed_codex(homes)
    account = next(a for a in provider.collect().accounts if a.slot == slot)
    directory = homes[0 if kind == "claude" else 1]
    before = {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()}
    session = None
    if kind == "claude":
        session = provider.backend._session_dir(slot, f"{'one' if slot == '1' else 'two'}@example.test")
        session.mkdir(parents=True)
        (session / ".credentials.json").write_text(cc_credential("one" if slot == "1" else "two"))
        (session / "conversation.jsonl").write_text("history must survive")
    result = provider.remove(slot, account.key)
    assert "could not" not in result
    assert "Removed" in result
    assert {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()} == before
    state = provider.collect()
    assert [a.slot for a in state.accounts] == (["2"] if slot == "1" else ["1"])
    if kind == "claude":
        assert not provider.backend._read_account_credentials(
            slot, f"{'one' if slot == '1' else 'two'}@example.test"
        )
        assert not (session / ".credentials.json").exists()
        assert (session / "conversation.jsonl").read_text() == "history must survive"
    else:
        assert not provider.backend._credential_path(slot).exists()


@pytest.mark.parametrize("kind", ["claude", "codex"])
def test_remove_refuses_stale_slot_and_failed_registry_write_keeps_credentials(homes, monkeypatch, kind):
    provider = seed_claude(homes) if kind == "claude" else seed_codex(homes)
    target = provider.collect().accounts[1]
    with pytest.raises(Exception, match="Account list changed"):
        provider.remove("2", "outdated-key")
    backend = provider.backend
    if kind == "claude":
        original = backend._read_account_credentials("2", "two@example.test")
        monkeypatch.setattr(backend, "_write_json", lambda *a: (_ for _ in ()).throw(OSError("disk failure")))
    else:
        original = backend._read_account_auth("2")
        monkeypatch.setattr(
            backend, "_write_sequence", lambda *a: (_ for _ in ()).throw(OSError("disk failure"))
        )
    with pytest.raises(OSError):
        provider.remove("2", target.key)
    stored = (
        backend._read_account_credentials("2", "two@example.test")
        if kind == "claude"
        else backend._read_account_auth("2")
    )
    assert stored == original


def test_claude_remove_refuses_live_session(homes, monkeypatch):
    from rota.providers.errors import SessionError

    provider = seed_claude(homes)
    target = provider.collect().accounts[1]

    def live(*args):
        raise SessionError("A live session is using this account")

    monkeypatch.setattr(provider.backend, "_ensure_no_live_session", live)
    with pytest.raises(SessionError):
        provider.remove("2", target.key)
    assert "2" in provider.backend._get_sequence_data()["accounts"]


def test_claude_diagnostics_preserve_failure_kind_and_token_expiry(homes, monkeypatch):
    from rota.providers.claude.rows import USAGE_RELOGIN_REQUIRED
    from rota.providers.claude.usage.store import UsageEntry

    provider = seed_claude(homes)
    monkeypatch.setattr(
        provider.backend,
        "_collect_usage_entries",
        lambda *a, **k: {
            "1": UsageEntry(last_error="http-403"),
            "2": UsageEntry(sentinel=USAGE_RELOGIN_REQUIRED),
        },
    )
    state = provider.collect()
    assert "HTTP 403" in state.accounts[0].diagnostic
    assert "does not establish" in state.accounts[0].diagnostic
    assert state.accounts[0].access_expires_at
    assert "sign in again" in state.accounts[1].diagnostic


def test_claude_removal_reports_failed_session_keychain_cleanup(homes, monkeypatch):
    from rota.system import keychain as macos_keychain

    provider = seed_claude(homes)
    target = provider.collect().accounts[1]
    backend = provider.backend
    backend.platform = Platform.MACOS
    monkeypatch.setattr(backend._store, "delete_account_credentials_strict", lambda *args: None)
    monkeypatch.setattr(backend._store, "_kc_delete_backup", lambda *args: None)
    monkeypatch.setattr(backend._store, "_kc_delete_backup_prev", lambda *args: None)

    def locked(*args):
        raise macos_keychain.KeychainError("locked")

    monkeypatch.setattr(macos_keychain, "delete_password", locked)
    message = provider.remove("2", target.key)
    assert "some saved files could not be cleaned up" in message
    assert "2" not in backend._get_sequence_data()["accounts"]
    assert (homes[0] / ".credentials.json").read_text() == cc_credential("one")


def test_claude_removal_preserves_redirected_current_secure_store(homes, monkeypatch):
    from rota.providers.claude.credentials.kinds import keychain_service_name
    from rota.system import keychain as macos_keychain

    provider = seed_claude(homes)
    target = provider.collect().accounts[1]
    backend = provider.backend
    session = backend._session_dir("2", "two@example.test")
    session.mkdir(parents=True)
    (session / ".credentials.json").write_text(cc_credential("two"))
    monkeypatch.setenv("CLAUDE_SECURESTORAGE_CONFIG_DIR", str(session))
    backend.platform = Platform.MACOS
    monkeypatch.setattr(backend._store, "delete_account_credentials_strict", lambda *a: None)
    monkeypatch.setattr(backend._store, "_kc_delete_backup", lambda *a: None)
    monkeypatch.setattr(backend._store, "_kc_delete_backup_prev", lambda *a: None)
    removed_services = []
    monkeypatch.setattr(
        macos_keychain, "delete_password", lambda service, account: removed_services.append(service)
    )
    message = provider.remove("2", target.key)
    assert "could not" not in message
    assert keychain_service_name(session) not in removed_services
    assert (session / ".credentials.json").read_text() == cc_credential("two")


def test_claude_removal_reports_failed_stash_unlink(homes, monkeypatch):
    provider = seed_claude(homes)
    target = provider.collect().accounts[1]
    store = provider.backend._store
    entry = store._write_unclaimed_credential(cc_credential("two", 1), {"configSlot": "2"})
    saved = store._stash_entry_path(entry)
    unlink = Path.unlink

    def denied(path, *a, **kw):
        if path == saved:
            raise PermissionError("locked")
        return unlink(path, *a, **kw)

    monkeypatch.setattr(Path, "unlink", denied)
    message = provider.remove("2", target.key)
    assert "some saved files could not be cleaned up" in message
    assert saved.exists()


def test_pro_price_setting_persists_for_one_identity_through_reregistration(homes):
    from rota.providers.codex.tiers import set_pro_tier

    provider = seed_codex(homes)
    backend = provider.backend
    assert set_pro_tier(backend, "2", 500) == "2"
    state = provider.collect()
    assert state.accounts[0].plan == "Pro"
    assert state.accounts[1].plan == "Pro $500"
    assert "saved by you" in next(b.value for b in state.accounts[1].benefits if b.label == "Plan source")
    put_codex(homes[1], codex_auth("two"))
    provider.register()
    assert backend._read_sequence()["accounts"]["2"]["rotaProTierUsd"] == 500
    assert set_pro_tier(backend, "2", None) == "2"
    assert "rotaProTierUsd" not in backend._read_sequence()["accounts"]["2"]


def test_pro_tier_cli_changes_only_saved_metadata(homes, capsys):
    from rota.cli import main

    provider = seed_codex(homes)
    before = (homes[1] / "auth.json").read_bytes()
    assert main(["prices", "account", "codex", "2", "--usd", "500"]) == 0
    assert "Pro $500" in capsys.readouterr().out
    assert provider.backend._read_sequence()["accounts"]["2"]["rotaProTierUsd"] == 500
    assert (homes[1] / "auth.json").read_bytes() == before
    assert main(["prices", "account", "codex", "2", "--clear"]) == 0
    assert "rotaProTierUsd" not in provider.backend._read_sequence()["accounts"]["2"]


def test_plan_label_enrichment_refuses_metadata_for_a_replaced_snapshot_slot(homes, monkeypatch):
    provider = seed_codex(homes)
    backend = provider.backend
    snapshot = backend.accounts_snapshot()
    data = backend._read_sequence()
    data["accounts"]["2"].update(email="replacement@example.test", rotaProTierUsd=500)
    backend._write_sequence(data)
    monkeypatch.setattr(backend, "accounts_snapshot", lambda: snapshot)
    state = provider.collect()
    assert state.accounts[1].label == "two@example.test"
    assert state.accounts[1].plan != "Pro $500"
    assert not any(b.label == "Plan source" for b in state.accounts[1].benefits)


def test_client_ids_come_from_local_installs(tmp_path, monkeypatch):
    import base64

    from rota.providers import client_ids

    def jwt(claims):
        body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        return f"h.{body}.s"

    assert client_ids.codex_client_id({"tokens": {"access_token": jwt({"client_id": "app_x"})}}) == "app_x"
    assert client_ids.codex_client_id({"tokens": {"id_token": jwt({"aud": ["app_y"]})}}) == "app_y"
    assert client_ids.codex_client_id({"tokens": {}}) is None

    uuid = "42424242-4242-4242-4242-424242424242"  # 4242 test-value convention, not a real client id
    exe = tmp_path / "claude"
    exe.write_bytes(b"\x00junk" + f'{{REDIRECT:"x",CLIENT_ID:"{uuid}",OTHER_CLIENT_ID:"y"}}'.encode())
    monkeypatch.setenv("ROTA_HOME", str(tmp_path / "rota"))
    monkeypatch.delenv("ROTA_CLAUDE_CLIENT_ID", raising=False)
    monkeypatch.setattr(client_ids, "_claude_candidates", lambda: [exe])
    monkeypatch.setattr(client_ids, "_memo", {})
    assert client_ids.claude_client_id() == uuid
    cache = json.loads((tmp_path / "rota" / "cc" / "cache" / "claude-client.json").read_text())
    assert cache["entries"][str(exe)]["client_id"] == uuid and cache["last_client_id"] == uuid
    monkeypatch.setattr(client_ids, "_memo", {})
    real_scan = client_ids.scan_claude_executable
    monkeypatch.setattr(client_ids, "scan_claude_executable", lambda p: pytest.fail("cache ignored"))
    assert client_ids.claude_client_id() == uuid
    monkeypatch.setattr(client_ids, "scan_claude_executable", real_scan)

    # 2.1.339+: no CLIENT_ID label; the id follows the OAuth success return URL in the string table, often
    # after a zero placeholder UUID that sits between them (taking the placeholder broke every refresh).
    placeholder = "00000000-0000-4000-8000-000000004242"
    other = "42424242-4242-4242-4242-000000000002"
    native = tmp_path / "2.1.340"
    native.write_bytes(
        b"\x00x/buy_credits?returnUrl=/oauth/code/success%3Fapp%3Dclaude-code"
        + f"{placeholder}{other}https://platform.claude.com/oauth/authorize".encode()
    )
    assert client_ids.scan_claude_executable(native) == other
    only_placeholder = tmp_path / "2.1.341"
    only_placeholder.write_bytes(
        b"/oauth/code/success%3Fapp%3Dclaude-code" + placeholder.encode() + b"\x00"
        b"returnUrl=/oauth/code/success%3Fapp%3Dclaude-code" + placeholder.encode() + other.encode()
    )
    assert client_ids.scan_claude_executable(only_placeholder) == other

    # An unknown layout falls back to the last id found; it never stops refreshing on an update.
    unknown = tmp_path / "2.1.999"
    unknown.write_bytes(b"\x00nothing here")
    monkeypatch.setattr(client_ids, "_claude_candidates", lambda: [unknown])
    monkeypatch.setattr(client_ids, "_memo", {})
    assert client_ids.claude_client_id() == uuid

    # A "not found" cached by an older scanner is rescanned once the scanner learns a layout.
    cache_file = tmp_path / "rota" / "cc" / "cache" / "claude-client.json"
    st = native.stat()
    cache_file.write_text(
        json.dumps({"path": str(native), "size": st.st_size, "mtime_ns": st.st_mtime_ns, "client_id": None})
    )
    monkeypatch.setattr(client_ids, "_claude_candidates", lambda: [native])
    monkeypatch.setattr(client_ids, "_memo", {})
    assert client_ids.claude_client_id() == other

    # A placeholder cached by scanner version 2 is neither reused nor kept as the fallback id.
    cache_file.write_text(
        json.dumps(
            {
                "scan": 2,
                "entries": {
                    str(native): {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "client_id": placeholder}
                },
                "last_client_id": placeholder,
            }
        )
    )
    monkeypatch.setattr(client_ids, "_memo", {})
    assert client_ids.claude_client_id() == other
    assert json.loads(cache_file.read_text())["last_client_id"] == other

    monkeypatch.setenv("ROTA_CLAUDE_CLIENT_ID", "override")
    assert client_ids.claude_client_id() == "override"


def test_cli_codex_cap_and_tier_commands(homes, tmp_path, capsys):
    """`prices cap` / `prices account` (engine.commands) save to the stores and report usage errors."""
    from rota.cli import main
    from rota.records import credits as credit_prefs
    from rota.records.history import History

    provider = seed_codex(homes)
    number = provider.backend.current_account_number()
    data = tmp_path / "state"
    data.mkdir()
    base = ["--data-dir", str(data)]

    with pytest.raises(SystemExit) as exc:
        main(["prices", "cap", number, "--credits", "0", *base])
    assert exc.value.code == 2
    assert "--credits must be greater than 0" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main(["prices", "cap", number, "--credits", "7000", "--reset-day", "32", *base])
    assert "--reset-day must be 'auto' or 1..31" in capsys.readouterr().err

    assert main(["prices", "cap", number, "--credits", "7000", "--reset-day", "5", *base]) == 0
    assert "monthly cap 7,000 cr · saved · day 5 UTC" in capsys.readouterr().out
    caps, _ = credit_prefs.load_codex_credit_prefs(History(data))
    assert [(c.limit, c.reset_day) for c in caps.values()] == [(7000.0, 5)]
    assert main(["prices", "cap", number, "--clear", *base]) == 0
    assert "cleared monthly credit cap" in capsys.readouterr().out
    assert credit_prefs.load_codex_credit_prefs(History(data))[0] == {}

    assert main(["prices", "account", "codex", number, "--usd", "200", *base]) == 0
    assert f"Codex #{number}: Pro $200 (saved by you)" in capsys.readouterr().out
    assert provider.backend._read_sequence()["accounts"][number]["rotaProTierUsd"] == 200
    assert main(["prices", "account", "codex", number, "--clear", *base]) == 0
    assert f"Codex #{number}: automatic label (" in capsys.readouterr().out
